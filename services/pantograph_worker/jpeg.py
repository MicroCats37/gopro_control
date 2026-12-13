"""Codificación JPEG de la imagen procesada.

Sólo se codifica el resultado renderizado: el fotograma original nunca sale
del worker. Se intenta Pillow primero y torchvision como alternativa, porque
la AGX no siempre tiene Pillow en el entorno del worker.
"""

from __future__ import annotations

import io
from typing import Any

DEFAULT_QUALITY = 80


class JpegEncoderUnavailableError(RuntimeError):
    """No hay ningún codificador JPEG disponible en el entorno."""


def encode_jpeg(image: Any, *, quality: int = DEFAULT_QUALITY) -> bytes:
    """Codifica un array HWC uint8 en bytes JPEG."""

    payload = _encode_with_pillow(image, quality)
    if payload is not None:
        return payload

    payload = _encode_with_torchvision(image, quality)
    if payload is not None:
        return payload

    raise JpegEncoderUnavailableError(
        "no hay codificador JPEG: instala Pillow (pip install pillow) "
        "o torchvision en el entorno del worker."
    )


def _encode_with_pillow(image: Any, quality: int) -> bytes | None:
    try:
        from PIL import Image  # noqa: PLC0415 - import opcional y perezoso
    except ImportError:
        return None

    buffer = io.BytesIO()
    Image.fromarray(image).save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def _encode_with_torchvision(image: Any, quality: int) -> bytes | None:
    try:
        import torch  # noqa: PLC0415 - import opcional y perezoso
        import torchvision.io as torchvision_io  # noqa: PLC0415 - import opcional
    except ImportError:
        return None

    tensor = torch.from_numpy(image).permute(2, 0, 1).contiguous()
    encoded = torchvision_io.encode_jpeg(tensor, quality=quality)
    return bytes(encoded.tobytes())
