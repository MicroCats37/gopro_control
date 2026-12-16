"""Framing multipart MJPEG (``multipart/x-mixed-replace``).

Es lo que entiende un ``<img src="...">`` del navegador: una respuesta
perpetua donde cada parte es una imagen JPEG.
"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

from services.pantograph_worker.frame_store import LatestFrameStore

DEFAULT_BOUNDARY = "pantographframe"
DEFAULT_CONTENT_TYPE = "image/jpeg"
MIXED_CONTENT_TYPE = f"multipart/x-mixed-replace; boundary={DEFAULT_BOUNDARY}"


def build_multipart_part(
    payload: bytes,
    *,
    boundary: str = DEFAULT_BOUNDARY,
    content_type: str = DEFAULT_CONTENT_TYPE,
) -> bytes:
    """Construye una parte multipart con su cabecera y su carga útil."""

    if not payload:
        raise ValueError("una parte multipart no puede ir vacía")

    header = (
        f"--{boundary}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"\r\n"
    )
    return header.encode("ascii") + payload + b"\r\n"


async def multipart_stream(
    store: LatestFrameStore,
    *,
    boundary: str = DEFAULT_BOUNDARY,
    poll_interval: float = 0.05,
    repeat_interval: float = 1.0,
    max_frames: int | None = None,
) -> AsyncIterator[bytes]:
    """Emite las imágenes nuevas del almacén como flujo multipart.

    ``max_frames`` existe para las pruebas: corta el flujo tras ese número
    de partes. En producción es ``None`` y el flujo termina cuando el
    cliente se desconecta.
    """

    emitted = 0
    last_sequence = -1
    last_emitted_at = 0.0
    loop = asyncio.get_running_loop()

    while max_frames is None or emitted < max_frames:
        snapshot = store.snapshot()

        if snapshot is None:
            await asyncio.sleep(poll_interval)
            continue

        now = loop.time()
        if (
            snapshot.sequence == last_sequence
            and now - last_emitted_at < repeat_interval
        ):
            await asyncio.sleep(poll_interval)
            continue

        last_sequence = snapshot.sequence
        last_emitted_at = now
        emitted += 1
        yield build_multipart_part(
            snapshot.payload,
            boundary=boundary,
            content_type=snapshot.content_type,
        )
