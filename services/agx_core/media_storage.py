"""Rutas, hashing y metadatos de los videos almacenados en la AGX.

El almacenamiento físico sigue siendo ``AGX_MEDIA_ROOT``. El catálogo
SQLite guarda rutas relativas, nunca rutas absolutas. La disposición por
fecha es opcional (``AGX_MEDIA_DATE_LAYOUT=1``) para no romper los paths
``camN/filename.MP4`` ya validados por la transferencia y la telemetría.
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from services.telemetry.extract import FfmpegError, probe_container

DEFAULT_MEDIA_ROOT = "/data/gopro"

CAMERA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,255}$")

# Carpeta donde MediaMTX deja los segmentos grabados de cada cámara.
# El layout es ``camN/stream/<segmento>.mp4`` bajo la raíz de media.
STREAM_SEGMENT_DIR = "stream"

_TRUE_VALUES = {"1", "true", "yes", "on"}


def media_root() -> Path:
    """Raíz de media configurable de la AGX."""
    return Path(os.getenv("AGX_MEDIA_ROOT", DEFAULT_MEDIA_ROOT)).expanduser()


def catalog_path() -> Path:
    """Ruta del catálogo SQLite; por defecto vive dentro de la raíz de media."""
    configured = os.getenv("AGX_MEDIA_CATALOG_DB")
    if configured:
        return Path(configured).expanduser()
    return media_root() / "catalog.db"


def date_layout_enabled() -> bool:
    return os.getenv("AGX_MEDIA_DATE_LAYOUT", "").strip().lower() in _TRUE_VALUES


def relative_media_path(
    camera_id: str,
    filename: str,
    *,
    now: datetime | None = None,
) -> str:
    """Ruta relativa de destino para un archivo nuevo."""
    if date_layout_enabled():
        moment = now or datetime.now(timezone.utc)
        return f"{camera_id}/{moment.strftime('%Y-%m-%d')}/{filename}"
    return f"{camera_id}/{filename}"


def resolve_media_path(relative_path: str) -> Path:
    """Resuelve una ruta relativa y garantiza que queda dentro de la raíz.

    Lanza ``ValueError`` si la ruta es absoluta, contiene ``..`` o escapa
    de la raíz (incluidos symlinks que apunten fuera).
    """
    if not relative_path or "\x00" in relative_path:
        raise ValueError("ruta de media vacía o inválida")

    raw = Path(relative_path)
    if raw.is_absolute():
        raise ValueError("la ruta de media debe ser relativa")
    if any(part in ("..", "") for part in raw.parts):
        raise ValueError("la ruta de media no puede salir de la raíz")

    root = media_root().resolve()
    candidate = (root / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("la ruta de media escapa de la raíz configurada") from exc
    return candidate


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rate(value: Any) -> float | None:
    if not value:
        return None
    text = str(value)
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        try:
            num, den = float(numerator), float(denominator)
        except ValueError:
            return None
        return num / den if den else None
    return _float(value)


def parse_utc_ns(value: Any) -> int | None:
    """Convierte un timestamp ISO-8601 del contenedor a nanosegundos UTC."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1_000_000_000)


def probe_media(path: str | Path) -> dict[str, Any]:
    """Metadatos de video con ffprobe; devuelve ``{}`` si no se puede leer."""
    try:
        container = probe_container(path)
    except (FfmpegError, OSError, ValueError, TypeError):
        return {}

    streams = container.get("streams", []) or []
    video_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "video"),
        {},
    )
    container_format = container.get("format", {}) or {}
    tags = container_format.get("tags") or {}
    stream_tags = video_stream.get("tags") or {}

    duration_s = _float(container_format.get("duration"))
    if duration_s is None:
        duration_s = _float(video_stream.get("duration"))

    start_utc_ns = parse_utc_ns(
        tags.get("creation_time") or stream_tags.get("creation_time")
    )
    end_utc_ns = None
    if start_utc_ns is not None and duration_s is not None:
        end_utc_ns = start_utc_ns + int(duration_s * 1_000_000_000)

    fps = _rate(video_stream.get("avg_frame_rate"))
    if fps is None:
        fps = _rate(video_stream.get("r_frame_rate"))

    return {
        "duration_s": duration_s,
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "fps": fps,
        "codec": video_stream.get("codec_name"),
        "start_utc_ns": start_utc_ns,
        "end_utc_ns": end_utc_ns,
    }


def is_stream_segment_path(relative_path: str) -> bool:
    """Indica si la ruta relativa es un segmento de MediaMTX.

    Solo los layout ``camN/stream/<segmento>.mp4`` se consideran segmentos
    de stream. Los MP4 nativos (``camN/<archivo>.MP4``) no lo son.
    """
    parts = Path(relative_path).parts
    return len(parts) >= 3 and parts[1] == STREAM_SEGMENT_DIR


def iter_media_files(root: str | Path | None = None) -> Iterator[Path]:
    """Itera archivos MP4 nativos bajo la raíz, sin tocar nada.

    Los segmentos de MediaMTX (``camN/stream/...``) quedan fuera: los
    indexa ``media_indexer`` como ``mediamtx_stream`` y no son descargas
    nativas de GoPro.
    """
    base = Path(root) if root is not None else media_root()
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if path.name.startswith("."):
            continue
        if path.suffix.lower() != ".mp4":
            continue
        try:
            relative_path = path.relative_to(base).as_posix()
        except ValueError:
            continue
        if is_stream_segment_path(relative_path):
            continue
        yield path
