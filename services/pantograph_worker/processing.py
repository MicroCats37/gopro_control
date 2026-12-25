"""Fachada de compatibilidad del procesamiento del pantógrafo.

La implementación ya no vive aquí:

- ``processors.legacy``: los detectores legacy (``none``, orientación de
  gradiente, banda de contacto) y el armazón del procesador;
- ``processors.double_edge``: el detector de doble borde;
- ``processors.mask_first_legacy``: el prototipo mask-first legacy.

Este módulo conserva las imports de siempre (``Detection``,
``KorniaPantographProcessor``, ``build_processor``…) para que nada de lo
exterior se rompa durante la migración.
"""

from __future__ import annotations

from typing import Any

from services.pantograph_worker.calibration import PantographCalibration
from services.pantograph_worker.contracts import (
    Detection,
    GeometryDetector,
    ProcessingBackendUnavailableError,
)
from services.pantograph_worker.processors.legacy import (
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_SEARCH_ROI,
    KorniaContactStripDetector,
    KorniaGradientDetector,
    KorniaPantographProcessor,
    NullDetector,
)


def build_processor(
    detector_name: str = "none",
    *,
    calibration: PantographCalibration | None = None,
    **kwargs: Any,
) -> KorniaPantographProcessor:
    """Construye el procesador a partir del nombre del detector.

    Fachada de compatibilidad: el registro es el dueño de la construcción.
    El nombre es literal (sin alias) y los ``kwargs`` van al detector, igual
    que antes de que existiera el registro.

    ``none`` es el valor por defecto y seguro: sin detector no hay centralidad
    ni ángulo. Los detectores heurísticos hay que pedirlos explícitamente.
    """

    from services.pantograph_worker.registry import (  # noqa: PLC0415 - import perezoso
        build_processor as build_registered_processor,
    )

    return build_registered_processor(
        detector_name,
        calibration=calibration,
        **kwargs,
    )


__all__ = [
    "DEFAULT_MIN_CONFIDENCE",
    "DEFAULT_SEARCH_ROI",
    "Detection",
    "GeometryDetector",
    "KorniaContactStripDetector",
    "KorniaGradientDetector",
    "KorniaPantographProcessor",
    "NullDetector",
    "ProcessingBackendUnavailableError",
    "build_processor",
]
