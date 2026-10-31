"""Extraccion del track GPMF y sondeo del contenedor MP4 con ffmpeg/ffprobe.

No se modifica el MP4 original: el track ``gpmd`` se copia a un fichero
temporal y el MP4 solo se lee.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

__all__ = [
    "FfmpegError",
    "extract_gpmf_track",
    "find_gpmd_stream_index",
    "probe_container",
    "probe_packets",
]

DEFAULT_FFMPEG = "ffmpeg"
DEFAULT_FFPROBE = "ffprobe"

# Etiquetas de codec que GoPro usa para el track de metadatos GPMF.
GPMD_CODEC_TAGS = ("gpmd", "GPMD")


class FfmpegError(RuntimeError):
    """Fallo al ejecutar ffmpeg o ffprobe."""


def _require(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        raise FfmpegError(
            f"no se encuentra {tool!r} en el PATH: hace falta ffmpeg/ffprobe "
            f"para leer el track GPMF"
        )
    return path


def _run(args: list[str]) -> str:
    tool = _require(args[0])
    process = subprocess.run(
        args,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if process.returncode != 0:
        raise FfmpegError(
            f"{tool} fallo con codigo {process.returncode}: "
            f"{process.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return process.stdout.decode("utf-8", errors="replace")


def probe_container(
    video_path: str | Path,
    ffprobe: str = DEFAULT_FFPROBE,
) -> dict[str, Any]:
    """Devuelve ``{"format": {...}, "streams": [...]}`` del contenedor."""
    path = Path(video_path)
    output = _run([
        ffprobe,
        "-hide_banner",
        "-v", "error",
        "-show_format",
        "-show_streams",
        "-of", "json",
        str(path),
    ])
    return json.loads(output)


def find_gpmd_stream_index(streams: list[dict[str, Any]]) -> int | None:
    """Indice del stream de metadatos GPMF (``codec_tag_string == 'gpmd'``)."""
    for stream in streams:
        tag = str(stream.get("codec_tag_string", "")).lower()
        if tag in GPMD_CODEC_TAGS:
            return int(stream["index"])
    return None


def extract_gpmf_track(
    video_path: str | Path,
    destination: str | Path,
    *,
    stream_index: int | None = None,
    ffmpeg: str = DEFAULT_FFMPEG,
) -> Path:
    """Copia el track ``gpmd`` a ``destination`` sin tocar el MP4.

    Si no se indica ``stream_index`` se localiza automaticamente el stream con
    ``codec_tag_string == 'gpmd'``.
    """
    source = Path(video_path)
    target = Path(destination)

    if stream_index is None:
        container = probe_container(source)
        stream_index = find_gpmd_stream_index(container.get("streams", []))
        if stream_index is None:
            raise FfmpegError(
                f"{source.name} no tiene track GPMD: no hay stream con "
                f"codec_tag_string 'gpmd'"
            )

    target.parent.mkdir(parents=True, exist_ok=True)
    _run([
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(source),
        "-map", f"0:{stream_index}",
        "-c", "copy",
        "-f", "data",
        str(target),
    ])
    return target


def probe_packets(
    video_path: str | Path,
    *,
    stream_specifier: str = "v:0",
    ffprobe: str = DEFAULT_FFPROBE,
) -> list[dict[str, Any]]:
    """Paquetes de un stream con ``pts``/``dts``/``duration``.

    Se usa ``-show_packets`` (rapido) en lugar de ``-count_frames``, que
    decodifica el video entero y puede tardar mas de un minuto en 4K.
    """
    path = Path(video_path)
    output = _run([
        ffprobe,
        "-hide_banner",
        "-v", "error",
        "-show_packets",
        "-select_streams", stream_specifier,
        "-show_entries",
        "packet=pts,pts_time,dts,dts_time,duration,duration_time,flags,size",
        "-of", "json",
        str(path),
    ])
    return json.loads(output).get("packets", [])
