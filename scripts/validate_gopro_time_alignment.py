#!/usr/bin/env python3
"""Valida la alineacion temporal de un MP4 de GoPro contra el anchor GNSS.

El processor deja tres piezas comparables:

* el sidecar de frames, con el UTC estimado de cada frame;
* el sidecar de telemetria cruda, con el instante GPMF, de video y UTC de
  cada sample;
* el modelo de alineacion, con el UTC del frame 0 y los offsets GPMF.

Este script contrasta el UTC estimado de los frames con el reloj GNSS
(``GPSU``) y comprueba que las series temporales son monotonas.

Ejemplo:

    python scripts/validate_gopro_time_alignment.py \\
        /home/jetson/gopro_media/cam2/GX010678.MP4

Requiere que los sidecars ya esten generados (process_gopro_telemetry.py).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Permite ejecutar el script desde la raiz del repositorio.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.telemetry.alignment import compute_drift, parse_gpsu  # noqa: E402
from services.telemetry.api import (  # noqa: E402
    frames_path_for,
    get_time_alignment,
    load_frames,
    load_telemetry_rows,
    telemetry_path_for,
)

# Un bloque GNSS con un residual mayor que esto se considera obsoleto (fix
# viejo) y no se mezcla con la deriva real del reloj.
OUTLIER_THRESHOLD_MS = 250.0


def _strictly_increasing(values: list[float]) -> bool:
    return all(a < b for a, b in zip(values, values[1:]))


def _duplicates(values: list[float]) -> int:
    return len(values) - len(set(values))


def _gps_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("kind") == "gps"]


def _blocks_by_gpsu(
    gps_rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Primer sample de cada bloque GNSS (agrupados por su ``GPSU``)."""
    blocks: dict[str, dict[str, Any]] = {}
    for row in gps_rows:
        gpsu = row.get("camera_utc")
        if not isinstance(gpsu, str) or gpsu in blocks:
            continue
        blocks[gpsu] = row
    return blocks


def _nearest_gps(
    gps_rows: list[dict[str, Any]],
    video_time_s: float,
) -> dict[str, Any] | None:
    """Sample GPS mas cercano en el reloj de video."""
    best = None
    best_delta = None
    for row in gps_rows:
        candidate = row.get("video_time_s")
        if candidate is None:
            continue
        delta = abs(float(candidate) - video_time_s)
        if best_delta is None or delta < best_delta:
            best = row
            best_delta = delta
    return best


def validate(video_path: str | Path) -> dict[str, Any]:
    """Ejecuta la validacion completa sobre los sidecars de un MP4."""
    video = Path(video_path)
    frames_path = frames_path_for(video)
    telemetry_path = telemetry_path_for(video)

    if not frames_path.is_file():
        raise FileNotFoundError(
            f"no existe {frames_path}: ejecuta antes "
            f"scripts/process_gopro_telemetry.py {video}"
        )
    if not telemetry_path.is_file():
        raise FileNotFoundError(
            f"no existe {telemetry_path}: ejecuta antes "
            f"scripts/process_gopro_telemetry.py {video}"
        )

    frames = load_frames(frames_path)
    rows = load_telemetry_rows(telemetry_path)
    alignment = get_time_alignment(video)

    gps_rows = _gps_rows(rows)

    # --- anchor GNSS por bloque -------------------------------------
    anchors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in gps_rows:
        gpsu = row.get("camera_utc")
        if not isinstance(gpsu, str) or gpsu in seen:
            continue
        seen.add(gpsu)
        epoch_s = parse_gpsu(gpsu)
        video_time_s = row.get("video_time_s")
        if epoch_s is None or video_time_s is None:
            continue
        anchors.append({
            "gpsu": gpsu,
            "epoch_s": epoch_s,
            "video_time_s": float(video_time_s),
        })
    anchors.sort(key=lambda item: item["video_time_s"])

    video_start_utc_ns = (alignment or {}).get("video_start_utc_ns")
    residual_samples: list[tuple[float, float]] = []
    block_residuals: list[dict[str, Any]] = []
    if video_start_utc_ns is not None:
        for anchor in anchors:
            error_ms = (
                anchor["epoch_s"]
                - anchor["video_time_s"]
                - video_start_utc_ns / 1e9
            ) * 1000.0
            residual_samples.append((anchor["video_time_s"], error_ms))
            block_residuals.append({**anchor, "residual_ms": error_ms})

    drift = compute_drift(residual_samples)

    # Los bloques con un GPSU obsoleto (el primero de la grabacion puede
    # llevar un fix viejo) se separan para no mezclar un salto de 1 s con
    # la deriva real del reloj GNSS.
    outliers = [
        item for item in block_residuals
        if abs(item["residual_ms"]) > OUTLIER_THRESHOLD_MS
    ]
    robust_samples = [
        (item["video_time_s"], item["residual_ms"])
        for item in block_residuals
        if abs(item["residual_ms"]) <= OUTLIER_THRESHOLD_MS
    ]
    robust_drift = compute_drift(robust_samples)

    # Salto mayor entre bloques consecutivos (step del reloj GNSS).
    max_step_ms = 0.0
    max_step_at = None
    ordered = sorted(block_residuals, key=lambda item: item["video_time_s"])
    for previous, current in zip(ordered, ordered[1:]):
        step = current["residual_ms"] - previous["residual_ms"]
        if abs(step) > abs(max_step_ms):
            max_step_ms = step
            max_step_at = {
                "from_gpsu": previous["gpsu"],
                "to_gpsu": current["gpsu"],
                "at_video_time_s": current["video_time_s"],
            }

    # --- comparacion frame <-> GPSU ---------------------------------
    #
    # El ``GPSU`` de un bloque marca el instante UTC de su PRIMER sample
    # GNSS. Para comparar el UTC estimado de un frame con ese ``GPSU`` hay
    # que descontar el intervalo entre el frame y el anchor del bloque:
    # lo que queda es el error de alineacion del propio bloque.
    block_first = _blocks_by_gpsu(gps_rows)
    frame_checks: list[dict[str, Any]] = []
    if frames:
        positions = [0, 25, 50, 75, 100]
        for percent in positions:
            index = min(
                len(frames) - 1,
                max(0, round((percent / 100.0) * (len(frames) - 1))),
            )
            frame = frames[index]
            utc_ns = frame.get("utc_ns")
            video_time_s = frame.get("pts_time_s")
            nearest = _nearest_gps(gps_rows, float(video_time_s or 0.0))
            entry: dict[str, Any] = {
                "percent": percent,
                "frame_index": index,
                "pts_time_s": video_time_s,
                "utc_ns": utc_ns,
                "utc_iso": frame.get("utc_iso"),
            }
            if nearest is not None:
                gpsu = nearest.get("camera_utc")
                epoch_s = parse_gpsu(gpsu) if isinstance(gpsu, str) else None
                nearest_video_s = float(nearest.get("video_time_s"))
                anchor = block_first.get(gpsu) if isinstance(gpsu, str) else None
                anchor_video_s = (
                    float(anchor.get("video_time_s"))
                    if anchor is not None
                    else nearest_video_s
                )
                raw_error_ms = None
                if epoch_s is not None and utc_ns is not None:
                    raw_error_ms = (utc_ns / 1e9 - epoch_s) * 1000.0
                offset_ms = (float(video_time_s or 0.0) - anchor_video_s) * 1000.0
                entry.update({
                    "nearest_gps_video_time_s": nearest_video_s,
                    "nearest_gps_gpsu": gpsu,
                    "block_anchor_video_time_s": anchor_video_s,
                    "offset_from_block_anchor_ms": offset_ms,
                    "raw_error_vs_gpsu_ms": raw_error_ms,
                    "alignment_error_ms": (
                        raw_error_ms - offset_ms
                        if raw_error_ms is not None
                        else None
                    ),
                })
            frame_checks.append(entry)

    # --- monotonias --------------------------------------------------
    frame_utc = [frame.get("utc_ns") for frame in frames]
    frame_utc = [value for value in frame_utc if value is not None]
    monotonic = {
        "frames": len(frames),
        "frame_utc_strictly_increasing": _strictly_increasing(frame_utc),
        "frame_utc_duplicates": _duplicates(frame_utc),
        "gps_strictly_increasing": _strictly_increasing(
            [row["sensor_time_s"] for row in gps_rows]
        ),
        "gps_duplicates": _duplicates([row["sensor_time_s"] for row in gps_rows]),
        "accel_strictly_increasing": _strictly_increasing(
            [row["sensor_time_s"] for row in rows if row.get("kind") == "accel"]
        ),
        "gyro_strictly_increasing": _strictly_increasing(
            [row["sensor_time_s"] for row in rows if row.get("kind") == "gyro"]
        ),
    }

    return {
        "video_path": str(video),
        "frames_path": str(frames_path),
        "telemetry_path": str(telemetry_path),
        "time_alignment": alignment,
        "gnss_blocks": len(anchors),
        "drift": drift,
        "drift_without_outliers": robust_drift,
        "outlier_blocks": outliers,
        "max_step_ms": max_step_ms,
        "max_step_at": max_step_at,
        "block_residuals": block_residuals,
        "frame_checks": frame_checks,
        "monotonic": monotonic,
    }


def _print_human(report: dict[str, Any]) -> None:
    alignment = report.get("time_alignment") or {}
    drift = report.get("drift") or {}
    print(f"video                : {report['video_path']}")
    print(f"frames               : {report['monotonic']['frames']}")
    print(f"bloques GNSS         : {report['gnss_blocks']}")
    print(f"time origin method   : {alignment.get('time_origin_method')}")
    print(f"time origin conf.    : {alignment.get('time_origin_confidence')}")
    print(f"zona horaria         : {alignment.get('inferred_camera_timezone')}")
    print(f"utc offset (s)       : {alignment.get('utc_offset_applied_s')}")
    print(f"gpmf->video (ms)     : "
          f"{alignment.get('gpmf_to_video_offset_ms')}")
    print(f"error medio (ms)     : {drift.get('mean_error_ms')}")
    print(f"error mediana (ms)   : {drift.get('median_error_ms')}")
    print(f"error maximo (ms)    : {drift.get('max_error_ms')}")
    print(f"deriva ini->fin (ms) : {drift.get('start_to_end_drift_ms')}")
    print(f"pendiente (ms/s)     : {drift.get('slope_ms_per_s')}")
    robust = report.get("drift_without_outliers") or {}
    print("-- sin bloques GNSS obsoletos --")
    print(f"error medio (ms)     : {robust.get('mean_error_ms')}")
    print(f"error mediana (ms)   : {robust.get('median_error_ms')}")
    print(f"error maximo (ms)    : {robust.get('max_error_ms')}")
    print(f"deriva ini->fin (ms) : {robust.get('start_to_end_drift_ms')}")
    print(f"pendiente (ms/s)     : {robust.get('slope_ms_per_s')}")
    print(f"bloques obsoletos    : {len(report.get('outlier_blocks') or [])}")
    print(f"salto maximo (ms)    : {report.get('max_step_ms')}")
    print("monotonia            :")
    for key, value in report["monotonic"].items():
        if key != "frames":
            print(f"  {key:32s}: {value}")
    print("frames de referencia:")
    for check in report["frame_checks"]:
        print(
            f"  {check['percent']:3d}% frame={check['frame_index']:5d} "
            f"pts={check['pts_time_s']:.6f} utc={check.get('utc_iso')} "
            f"gpsu={check.get('nearest_gps_gpsu')} "
            f"raw_error_ms={check.get('raw_error_vs_gpsu_ms')} "
            f"alignment_error_ms={check.get('alignment_error_ms')}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Valida la alineacion temporal de un MP4 de GoPro contra el "
            "anchor GNSS (GPSU)."
        ),
    )
    parser.add_argument("video", help="ruta del MP4 de GoPro")
    parser.add_argument(
        "--json",
        action="store_true",
        help="imprime el informe en JSON",
    )
    args = parser.parse_args(argv)

    try:
        report = validate(args.video)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        _print_human(report)

    monotonic = report["monotonic"]
    ok = (
        monotonic["frame_utc_strictly_increasing"]
        and monotonic["gps_strictly_increasing"]
        and monotonic["accel_strictly_increasing"]
        and monotonic["gyro_strictly_increasing"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
