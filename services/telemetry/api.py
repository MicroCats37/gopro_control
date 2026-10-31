"""API reutilizable sobre el timeline de telemetria generado.

``get_frame_telemetry(frame_index)`` es el punto de entrada que usan el
frontend, la capa de fusion y los tests: lee el JSONL de frames ya generado
y devuelve la telemetria de un frame concreto sin reprocesar el MP4.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

__all__ = [
    "FRAMES_SUFFIX",
    "TELEMETRY_SUFFIX",
    "frames_path_for",
    "get_frame_telemetry",
    "load_frames",
    "telemetry_path_for",
]

FRAMES_SUFFIX = ".frames.jsonl"
TELEMETRY_SUFFIX = ".telemetry.jsonl"

# Cache por (ruta, mtime, tamaño) para no releer el JSONL en cada consulta.
_CACHE: dict[tuple[str, int, int], list[dict[str, Any]]] = {}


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
