"""Almacén en memoria de la última imagen procesada.

El navegador sólo recibe la imagen **procesada** (con el overlay); la fuente
original nunca se encodes para la web.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class FrameSnapshot:
    """La última imagen publicada, con su número de secuencia."""

    payload: bytes
    content_type: str
    sequence: int
    published_at: float
    published_at_utc: str

    @property
    def size(self) -> int:
        return len(self.payload)


class LatestFrameStore:
    """Guarda sólo la última imagen: el navegador siempre va al día."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: FrameSnapshot | None = None
        self._sequence = 0

    def publish(self, payload: bytes, content_type: str = "image/jpeg") -> FrameSnapshot:
        if not payload:
            raise ValueError("una imagen vacía no se publica")

        with self._lock:
            self._sequence += 1
            self._latest = FrameSnapshot(
                payload=payload,
                content_type=content_type,
                sequence=self._sequence,
                published_at=time.monotonic(),
                published_at_utc=datetime.now(timezone.utc).isoformat(),
            )
            return self._latest

    def snapshot(self) -> FrameSnapshot | None:
        with self._lock:
            return self._latest

    def clear(self) -> None:
        with self._lock:
            self._latest = None

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence
