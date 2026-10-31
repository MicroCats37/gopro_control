"""API reutilizable sobre el timeline de telemetria generado.

``get_frame_telemetry(frame_index)`` es el punto de entrada que usan el
frontend, la capa de fusion y los tests: lee el JSONL de frames ya generado
y devuelve la telemetria de un frame concreto sin reprocesar el MP4.

``get_time_alignment(video_path)`` devuelve el modelo de alineacion temporal
(video <-> GPMF <-> UTC) que el processor escribio en el sidecar de frames.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from services.telemetry.alignment import compute_drift, parse_gpsu

__all__ = [
    "FRAMES_SUFFIX",
    "TELEMETRY_SUFFIX",
    "frames_path_for",
    "get_frame_telemetry",
    "get_time_alignment",
    "gnss_alignment_drift",
    "load_frames",
    "load_telemetry_rows",
    "load_time_alignment",
    "telemetry_path_for",
]

FRAMES_SUFFIX = ".frames.jsonl"
TELEMETRY_SUFFIX = ".telemetry.jsonl"

# Cache por (ruta, mtime, tamaño) para no releer el JSONL en cada consulta.
_CACHE: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
_TELEMETRY_CACHE: dict[tuple[str, int, int], list[dict[str, Any]]] = {}


def frames_path_for(video_path: str | Path) -> Path:
    """Ruta del sidecar de frames asociado a un MP4."""
    return Path(str(video_path) + FRAMES_SUFFIX)


def telemetry_path_for(video_path: str | Path) -> Path:
    """Ruta del sidecar de telemetria cruda asociado a un MP4."""
    return Path(str(video_path) + TELEMETRY_SUFFIX)


def load_frames(frames_path: str | Path) -> list[dict[str, Any]]:
    """Carga el JSONL de frames (con cache por mtime/tamaño)."""
    path = Path(frames_path)
    stat = path.stat()
    key = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    frames: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            frames.append(json.loads(line))
    _CACHE[key] = frames
    return frames


def get_frame_telemetry(
    frame_index: int,
    video_path: str | Path | None = None,
    *,
    frames_path: str | Path | None = None,
) -> dict[str, Any]:
    """Telemetria de un frame a partir del timeline generado.

    ``frames_path`` tiene prioridad; si no se indica se deriva de
    ``video_path`` (``<video>.frames.jsonl``). Lanza ``FileNotFoundError`` si
    el timeline no existe todavia (hay que ejecutar antes el processor).
    """
    if frames_path is None:
        if video_path is None:
            raise ValueError(
                "hace falta video_path o frames_path para consultar un frame"
            )
        frames_path = frames_path_for(video_path)

    path = Path(frames_path)
    if not path.exists():
        raise FileNotFoundError(
            f"no existe el timeline {path}: ejecuta el processor de telemetria "
            f"para generar los sidecars"
        )

    frames = load_frames(path)
    if frame_index < 0 or frame_index >= len(frames):
        raise IndexError(
            f"frame_index {frame_index} fuera de rango: el timeline tiene "
            f"{len(frames)} frames"
        )
    return frames[frame_index]


# ---------------------------------------------------------------------------
# Alineacion temporal
# ---------------------------------------------------------------------------

def load_time_alignment(frames_path: str | Path) -> dict[str, Any] | None:
    """Modelo de alineacion temporal leido del sidecar de frames.

    El processor escribe el mismo bloque en todos los frames; se lee el
    primero. Devuelve ``None`` si el sidecar no existe o fue generado por
    una version anterior sin alineacion.
    """
    path = Path(frames_path)
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                frame = json.loads(line)
                break
            else:
                return None
    except (OSError, json.JSONDecodeError):
        return None
    block = frame.get("time_alignment")
    return block if isinstance(block, dict) else None


def get_time_alignment(
    video_path: str | Path | None = None,
    *,
    frames_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Modelo de alineacion temporal de un MP4 ya procesado."""
    if frames_path is None:
        if video_path is None:
            raise ValueError(
                "hace falta video_path o frames_path para consultar la "
                "alineacion"
            )
        frames_path = frames_path_for(video_path)
    return load_time_alignment(frames_path)


def load_telemetry_rows(telemetry_path: str | Path) -> list[dict[str, Any]]:
    """Carga el JSONL de telemetria cruda (con cache por mtime/tamaño)."""
    path = Path(telemetry_path)
    stat = path.stat()
    key = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
    cached = _TELEMETRY_CACHE.get(key)
    if cached is not None:
        return cached

    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    _TELEMETRY_CACHE[key] = rows
    return rows


def gnss_alignment_drift(
    rows: list[dict[str, Any]],
    video_start_utc_ns: int | None,
) -> dict[str, Any]:
    """Residual del anchor GNSS por bloque y deriva resultante.

    Cada fix GPS lleva el ``GPSU`` (UTC del fix) de su bloque. El residual es
    la diferencia entre ese UTC y el que predice el modelo para el instante
    de video del sample: dice si el error es de offset o una deriva real.
    """
    result: dict[str, Any] = {
        "blocks": [],
        "count": 0,
        "mean_error_ms": None,
        "median_error_ms": None,
        "max_error_ms": None,
        "start_to_end_drift_ms": None,
        "slope_ms_per_s": None,
    }
    if not rows or video_start_utc_ns is None:
        return result

    samples: list[tuple[float, float]] = []
    blocks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if row.get("kind") != "gps":
            continue
        gpsu = row.get("camera_utc")
        if not isinstance(gpsu, str) or gpsu in seen:
            continue
        seen.add(gpsu)
        epoch_s = parse_gpsu(gpsu)
        video_time_s = row.get("video_time_s")
        if epoch_s is None or video_time_s is None:
            continue
        error_ms = ((epoch_s - video_time_s) - video_start_utc_ns / 1e9) * 1000.0
        samples.append((float(video_time_s), error_ms))
        blocks.append({
            "gpsu": gpsu,
            "video_time_s": video_time_s,
            "error_ms": error_ms,
        })

    if not samples:
        return result

    samples.sort(key=lambda item: item[0])
    stats = compute_drift(samples)
    result.update(stats)
    result["blocks"] = blocks
    return result
