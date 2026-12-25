"""Fachada de compatibilidad del detector mask-first.

La implementación vive en ``processors.mask_first_legacy``, que la declara
como **prototipo legacy**: no es la versión canónica v16.1.
"""

from __future__ import annotations

from services.pantograph_worker.processors import mask_first_legacy as _implementation
from services.pantograph_worker.processors.mask_first_legacy import (
    KorniaMaskFirstDetector,
)

__all__ = ["KorniaMaskFirstDetector"]


def __getattr__(name: str):
    """Delega en la implementación los nombres que ya no están aquí."""

    return getattr(_implementation, name)
