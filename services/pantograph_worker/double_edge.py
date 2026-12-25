"""Fachada de compatibilidad del detector de doble borde.

La implementación vive en ``processors.double_edge``. Los nombres públicos
del módulo nuevo (la clase y sus constantes) se resuelven aquí, así que
``from services.pantograph_worker.double_edge import ...`` sigue
funcionando sin cambios.
"""

from __future__ import annotations

from services.pantograph_worker.processors import double_edge as _implementation
from services.pantograph_worker.processors.double_edge import KorniaDoubleEdgeDetector

__all__ = ["KorniaDoubleEdgeDetector"]


def __getattr__(name: str):
    """Delega en la implementación los nombres que ya no están aquí."""

    return getattr(_implementation, name)
