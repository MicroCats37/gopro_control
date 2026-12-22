"""Indexa los segmentos de MediaMTX terminados en el catálogo de la AGX.

El indexer es una tarea de fondo "best effort": nunca bloquea una petición
de la API y solo registra segmentos que ya no cambian. Un segmento se
considera estable cuando conserva tamaño y fecha de modificación entre dos
escaneos consecutivos, y además es reproducible con ``ffprobe``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from services.agx_core.media_catalog import MediaCatalog
from services.agx_core.media_storage import (
    CAMERA_ID_PATTERN,
    STREAM_SEGMENT_DIR,
    media_root,
    probe_media,
    sha256_file,
)

STREAM_SOURCE = "mediamtx_stream"

_SEGMENT_TIMESTAMP = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{6})$"
)


def segment_start_utc_ns(path: Path) -> int | None:
    """Lee la marca UTC que MediaMTX escribe en el nombre del segmento.

    MediaMTX nombra los segmentos ``%Y-%m-%d_%H-%M-%S-%f`` (``%f`` son
    microsegundos) usando la hora local del contenedor, que en la AGX es UTC.
    """
    match = _SEGMENT_TIMESTAMP.fullmatch(path.stem)
    if match is None:
        return None
    moment = datetime.strptime(
        match.group("timestamp"), "%Y-%m-%d_%H-%M-%S-%f"
    ).replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1_000_000_000)


@dataclass
class _SegmentState:
    """Estado de un segmento entre escaneos."""

    size: int
    mtime_ns: int
    sha256: str | None = None
    metadata: dict[str, Any] | None = None

    def matches(self, other: "_SegmentState") -> bool:
        return self.size == other.size and self.mtime_ns == other.mtime_ns


class StreamArchiveIndexer:
    """Indexa solo los segmentos que permanecen iguales entre dos escaneos."""

    def __init__(
        self,
        catalog: MediaCatalog,
        *,
        root: Path | None = None,
        prober: Callable[[Path], dict[str, Any]] = probe_media,
        hasher: Callable[[Path], str] = sha256_file,
    ):
        self.catalog = catalog
        self.root = (root or media_root()).resolve()
        self.prober = prober
        self.hasher = hasher
        self._states: dict[str, _SegmentState] = {}

    @staticmethod
    def _fingerprint(path: Path) -> tuple[int, int] | None:
        """Tamaño y fecha de modificación actuales del archivo."""
        try:
            stat = path.stat()
        except OSError:
            return None
        return (stat.st_size, stat.st_mtime_ns)

    def scan(self) -> dict[str, int]:
        """Escanea el árbol de segmentos y sincroniza el catálogo."""
        stats = {
            "discovered": 0,
            "waiting_for_stability": 0,
            "invalid": 0,
            "indexed": 0,
            "already_catalogued": 0,
            "pruned": 0,
        }
        if not self.root.is_dir():
            return stats

        previous_states = self._states
        states: dict[str, _SegmentState] = {}

        for path in sorted(self.root.glob(f"*/{STREAM_SEGMENT_DIR}/*.mp4")):
            if not path.is_file():
                continue
            try:
                relative_path = path.relative_to(self.root).as_posix()
                camera_id = path.parts[-3]
            except (OSError, ValueError):
                stats["invalid"] += 1
                continue
            if not CAMERA_ID_PATTERN.fullmatch(camera_id):
                stats["invalid"] += 1
                continue

            fingerprint = self._fingerprint(path)
            if fingerprint is None:
                stats["invalid"] += 1
                continue

            state = _SegmentState(size=fingerprint[0], mtime_ns=fingerprint[1])
            previous = previous_states.get(relative_path)
            if previous is not None and previous.matches(state):
                # Solo reutilizamos el trabajo previo si el archivo no cambió.
                state.sha256 = previous.sha256
                state.metadata = previous.metadata
            states[relative_path] = state

            stats["discovered"] += 1
            if previous is None or not previous.matches(state):
                stats["waiting_for_stability"] += 1
                continue

            sha256 = state.sha256
            metadata = state.metadata
            if sha256 is None or metadata is None:
                try:
                    probed = self.prober(path)
                    duration_s = (probed or {}).get("duration_s")
                    if not probed or not duration_s or float(duration_s) <= 0:
                        stats["invalid"] += 1
                        continue
                    sha256 = self.hasher(path)
                except (OSError, TypeError, ValueError):
                    stats["invalid"] += 1
                    continue

                # El segmento pudo crecer mientras lo leíamos: en ese caso no
                # es un archivo terminado y no debe entrar en el catálogo.
                if self._fingerprint(path) != fingerprint:
                    stats["waiting_for_stability"] += 1
                    continue

                metadata = dict(probed)

            start_utc_ns = segment_start_utc_ns(path)
            if start_utc_ns is None:
                stats["invalid"] += 1
                continue

            metadata = dict(metadata)
            metadata["start_utc_ns"] = start_utc_ns
            metadata["end_utc_ns"] = start_utc_ns + int(
                float(metadata["duration_s"]) * 1_000_000_000
            )
            title = self.catalog.capture_title_for(
                camera_id=camera_id,
                source=STREAM_SOURCE,
                captured_at_utc_ns=start_utc_ns,
            )

            outcome = self.catalog.upsert_video(
                camera_id=camera_id,
                filename=path.name,
                title=title,
                relative_path=relative_path,
                size_bytes=state.size,
                sha256=sha256,
                metadata=metadata,
                source=STREAM_SOURCE,
            )
            state.sha256 = sha256
            state.metadata = metadata
            if outcome["created"]:
                stats["indexed"] += 1
            else:
                stats["already_catalogued"] += 1

        self._states = states
        stats["pruned"] = self.catalog.prune_missing_paths(
            source=STREAM_SOURCE,
            existing_relative_paths=set(states),
        )
        return stats
