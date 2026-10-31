"""Procesado de un MP4 de GoPro: extrae GPMF y escribe los sidecars.

El MP4 original NO se modifica. Se generan dos ficheros JSONL nuevos:

* ``<video>.frames.jsonl``   - un JSON por frame de video.
* ``<video>.telemetry.jsonl`` - un JSON por sample original de sensor.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services.telemetry.api import frames_path_for, telemetry_path_for
from services.telemetry.timeline import (
    DEFAULT_GPS_DIRECT_THRESHOLD_S,
    TelemetryResult,
    build_timeline,
    write_frames_jsonl,
    write_telemetry_jsonl,
)

__all__ = ["ProcessOutcome", "process_video"]


@dataclass
class ProcessOutcome:
    """Resultado del procesado de un MP4."""

    video_path: Path
    frames_path: Path
    telemetry_path: Path
    result: TelemetryResult

    def summary(self) -> dict[str, Any]:
        return {
            "ok": True,
            "video_path": str(self.video_path),
            "frames_path": str(self.frames_path),
            "telemetry_path": str(self.telemetry_path),
            "metadata": self.result.metadata,
            "stats": self.result.stats,
            "time_alignment": self.result.metadata.get("time_alignment"),
            "video_metadata": self.result.metadata.get("video_metadata"),
        }


def process_video(
    video_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    gps_direct_threshold_s: float = DEFAULT_GPS_DIRECT_THRESHOLD_S,
    gpmf_path: str | Path | None = None,
) -> ProcessOutcome:
    """Procesa un MP4 y escribe los sidecars JSONL.

    Por defecto los sidecars se escriben junto al MP4; ``output_dir`` permite
    enviarlos a otra carpeta.
    """
    source = Path(video_path)
    if not source.exists():
        raise FileNotFoundError(f"no existe el video {source}")

    result = build_timeline(
        source,
        gps_direct_threshold_s=gps_direct_threshold_s,
        gpmf_path=gpmf_path,
    )

    if output_dir is None:
        frames_target = frames_path_for(source)
        telemetry_target = telemetry_path_for(source)
    else:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        frames_target = directory / f"{source.name}.frames.jsonl"
        telemetry_target = directory / f"{source.name}.telemetry.jsonl"

    write_frames_jsonl(frames_target, result.frames)
    write_telemetry_jsonl(telemetry_target, result)

    return ProcessOutcome(
        video_path=source,
        frames_path=frames_target,
        telemetry_path=telemetry_target,
        result=result,
    )
