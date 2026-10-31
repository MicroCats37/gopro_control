#!/usr/bin/env python3
"""Procesa un MP4 de GoPro y genera la telemetria por frame.

Ejemplo:

    python scripts/process_gopro_telemetry.py /home/jetson/gopro_media/cam2/GX010678.MP4

Genera junto al MP4 (sin modificarlo):

    GX010678.MP4.frames.jsonl    - un JSON por frame de video
    GX010678.MP4.telemetry.jsonl  - un JSON por sample original de sensor

Opciones utiles:

    --output-dir DIR              escribe los sidecars en DIR
    --gps-direct-threshold-ms MS  umbral de fix GPS "directo" (por defecto 50)
    --keep-gpmf RUTA              guarda el track GPMF extraido
    --dry-run                     no escribe nada, solo informa
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Permite ejecutar el script desde la raiz del repositorio.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.telemetry.pipeline import process_video  # noqa: E402
from services.telemetry.timeline import (  # noqa: E402
    DEFAULT_GPS_DIRECT_THRESHOLD_S,
    build_timeline,
)


def _format(value: object, digits: int = 3) -> str:
    if value is None:
        return "n/d"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _print_human(outcome) -> None:
    stats = outcome.result.stats
    meta = outcome.result.metadata
    alignment = meta.get("time_alignment") or {}
    video = meta.get("video_metadata") or {}
    print(f"video            : {outcome.video_path}")
    print(f"frames           : {stats['total_frames']}")
    print(f"fps              : {_format(stats['video_fps'])}")
    print(f"duracion (s)     : {_format(stats['video_duration_s'])}")
    print(f"gps samples      : {stats['gps_samples']} "
          f"({_format(stats['gps_hz'], 2)} Hz)")
    print(f"gps keys         : {', '.join(stats['gps_keys'] or []) or 'n/d'}")
    print(f"accel samples    : {stats['accel_samples']} "
          f"({_format(stats['accel_hz'], 2)} Hz)")
    print(f"gyro samples     : {stats['gyro_samples']} "
          f"({_format(stats['gyro_hz'], 2)} Hz)")
    print(f"frames gps directo      : {stats['frames_direct_gps']}")
    print(f"frames gps interpolado  : {stats['frames_interpolated_gps']}")
    print(f"frames sin gps          : {stats['frames_without_gps']}")
    print(f"gap gps maximo (ms)     : {_format(stats['max_gps_gap_ms'])}")
    print(f"gap gps mediana (ms)    : {_format(stats['median_gps_gap_ms'])}")
    print(f"umbral directo (ms)      : "
          f"{_format((stats['gps_direct_threshold_s'] or 0) * 1000)}")
    print("-- alineacion temporal --")
    print(f"creacion (camara)  : {meta.get('creation_time')}")
    print(f"utc frame 0        : {alignment.get('video_start_utc')}")
    print(f"origen utc         : {alignment.get('time_origin_method')} "
          f"({alignment.get('time_origin_confidence')})")
    print(f"zona horaria       : {alignment.get('inferred_camera_timezone')}")
    print(f"utc offset (s)     : {_format(alignment.get('utc_offset_applied_s'), 3)}")
    print(f"residual reloj (s) : {_format(alignment.get('clock_residual_s'), 3)}")
    print(f"gpmf->video (ms)   : "
          f"{_format(alignment.get('gpmf_to_video_offset_ms'), 3)}")
    print(f"anchors gnss       : {alignment.get('gpsu_anchor_count')}")
    print("-- metadatos de video --")
    print(f"codec / size       : {video.get('codec')} "
          f"{video.get('width')}x{video.get('height')}")
    print(f"avg_frame_rate     : {_format(video.get('avg_frame_rate'), 3)}")
    print(f"time_base          : {video.get('time_base')}")
    print(f"nb_frames          : {video.get('nb_frames')}")
    print(f"frames jsonl      : {outcome.frames_path}")
    print(f"telemetry jsonl   : {outcome.telemetry_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extrae GPMF de un MP4 de GoPro y genera el timeline de frames.",
    )
    parser.add_argument("video", help="ruta del MP4 de GoPro")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="directorio donde escribir los sidecars (por defecto junto al MP4)",
    )
    parser.add_argument(
        "--gps-direct-threshold-ms",
        type=float,
        default=DEFAULT_GPS_DIRECT_THRESHOLD_S * 1000,
        help=(
            "distancia maxima (ms) entre el frame y un fix GPS para que el "
            "fix se considere directo; por defecto la mitad del periodo GPS"
        ),
    )
    parser.add_argument(
        "--keep-gpmf",
        default=None,
        help="ruta donde guardar el track GPMF extraido",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="no escribe los sidecars, solo informa",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="imprime el resumen en JSON",
    )
    args = parser.parse_args(argv)

    video = Path(args.video)
    if not video.exists():
        print(f"error: no existe {video}", file=sys.stderr)
        return 2

    threshold_s = args.gps_direct_threshold_ms / 1000.0

    outcome: Any
    if args.dry_run:
        result = build_timeline(
            video,
            gps_direct_threshold_s=threshold_s,
            gpmf_path=args.keep_gpmf,
        )
        outcome = _DryOutcome(video, result)
    else:
        outcome = process_video(
            video,
            output_dir=args.output_dir,
            gps_direct_threshold_s=threshold_s,
            gpmf_path=args.keep_gpmf,
        )

    if args.json:
        print(json.dumps(outcome.summary(), ensure_ascii=False, indent=2))
    else:
        _print_human(outcome)
    return 0


class _DryOutcome:
    """Resultado sin escritura de sidecars."""

    def __init__(self, video_path: Path, result) -> None:
        self.video_path = video_path
        self.result = result
        self.frames_path = Path("-")
        self.telemetry_path = Path("-")

    def summary(self) -> dict:
        return {
            "ok": True,
            "video_path": str(self.video_path),
            "dry_run": True,
            "metadata": self.result.metadata,
            "stats": self.result.stats,
        }


if __name__ == "__main__":
    raise SystemExit(main())
