"""Registro centralizado de procesadores del pantógrafo.

El registro es el dueño de la construcción: qué nombres existen, qué fábrica
corresponde a cada uno, qué alias se aplica a la configuración desplegada,
qué variables de entorno ajustan cada detector y qué valores por defecto usa
el despliegue. El código HTTP no decide detectores: pregunta al registro.

No es un marco de plugins: la tabla es estática y explícita, y un nombre
desconocido es un error, no una búsqueda dinámica.

Hay dos niveles, y la diferencia importa:

- ``build_processor`` es la API de **biblioteca**: el nombre es literal.
  ``kornia-contact-strip`` construye el detector de contacto.
- ``build_configured_processor`` es la API de **despliegue**: resuelve el
  nombre *configurado* (entorno o línea de órdenes) aplicando los alias. El
  AGX arranca con ``PANTOGRAPH_DETECTOR=kornia-contact-strip`` y espera el
  detector de doble borde, así que ese alias se aplica en este nivel y no en
  la biblioteca.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from services.pantograph_worker.calibration import PantographCalibration

DETECTOR_ENV = "PANTOGRAPH_DETECTOR"
DEFAULT_DETECTOR_NAME = "none"

DOUBLE_EDGE_THICKNESS_ENV = "PANTOGRAPH_DOUBLE_EDGE_THICKNESS_PX"
DOUBLE_EDGE_TOLERANCE_ENV = "PANTOGRAPH_DOUBLE_EDGE_TOLERANCE_PX"
DOUBLE_EDGE_MIN_SUPPORT_ENV = "PANTOGRAPH_DOUBLE_EDGE_MIN_SUPPORT"
DOUBLE_EDGE_AMBIGUITY_ENV = "PANTOGRAPH_DOUBLE_EDGE_AMBIGUITY_MARGIN"
DOUBLE_EDGE_GRADIENT_ENV = "PANTOGRAPH_DOUBLE_EDGE_GRADIENT_THRESHOLD"
DOUBLE_EDGE_DARK_CONTRAST_ENV = "PANTOGRAPH_DOUBLE_EDGE_DARK_CONTRAST_REFERENCE"
DOUBLE_EDGE_STRIP_ROI_ENV = "PANTOGRAPH_DOUBLE_EDGE_STRIP_ROI"

#: Alias de la configuración desplegada: nombre configurado -> nombre canónico.
#: El AGX despliega ``kornia-contact-strip`` significando ``kornia-double-edge``.
DEPLOYED_ALIASES: Mapping[str, str] = {
    "kornia-contact-strip": "kornia-double-edge",
}

_FLOAT = "float"
_INT_TUPLE = "int_tuple"


class UnknownProcessorError(ValueError):
    """El nombre de procesador no existe en el registro."""


class ProcessorConfigError(ValueError):
    """La configuración del procesador no se puede interpretar."""


@dataclass(frozen=True)
class ProcessorSpec:
    """Nombre, fábrica y configuración de un procesador.

    ``deployment_defaults`` son los valores con los que arranca el despliegue
    (no los del detector), y ``env_params`` mapea cada parámetro ajustable a
    su variable de entorno y al tipo con el que se interpreta.
    """

    name: str
    factory: Callable[..., Any]
    description: str = ""
    validated: bool = False
    deployment_defaults: Mapping[str, Any] = field(default_factory=dict)
    env_params: Mapping[str, tuple[str, str]] = field(default_factory=dict)


def _null_detector(**_kwargs: Any) -> Any:
    from services.pantograph_worker.processors.legacy import NullDetector

    return NullDetector()


def _gradient_detector(**kwargs: Any) -> Any:
    from services.pantograph_worker.processors.legacy import KorniaGradientDetector

    return KorniaGradientDetector(**kwargs)


def _contact_strip_detector(**kwargs: Any) -> Any:
    from services.pantograph_worker.processors.legacy import KorniaContactStripDetector

    return KorniaContactStripDetector(**kwargs)


def _double_edge_detector(**kwargs: Any) -> Any:
    from services.pantograph_worker.processors.double_edge import KorniaDoubleEdgeDetector

    return KorniaDoubleEdgeDetector(**kwargs)


def _mask_first_detector(**kwargs: Any) -> Any:
    from services.pantograph_worker.processors.mask_first_legacy import (
        KorniaMaskFirstDetector,
    )

    return KorniaMaskFirstDetector(**kwargs)


def _canonical_mask_first_detector(**kwargs: Any) -> Any:
    from services.pantograph_worker.processors.mask_first_v16_1 import (
        MaskFirstV16Detector,
    )

    return MaskFirstV16Detector(**kwargs)


PROCESSOR_REGISTRY: Mapping[str, ProcessorSpec] = {
    "none": ProcessorSpec(
        name="none",
        factory=_null_detector,
        description="Sin detector: el ángulo y la centralidad quedan indisponibles.",
    ),
    "kornia-gradient-orientation": ProcessorSpec(
        name="kornia-gradient-orientation",
        factory=_gradient_detector,
        description="Orientaciones de gradiente ajustadas por PCA (heurístico).",
    ),
    "kornia-contact-strip": ProcessorSpec(
        name="kornia-contact-strip",
        factory=_contact_strip_detector,
        description="Patín y perfil superior por gradientes direccionales (heurístico).",
    ),
    "kornia-double-edge": ProcessorSpec(
        name="kornia-double-edge",
        factory=_double_edge_detector,
        description="Par de bordes opuestos con espesor esperado (heurístico).",
        deployment_defaults={
            "expected_thickness_px": 37.0,
            "thickness_tolerance_px": 6.0,
            "gradient_threshold": 0.06,
            "min_support_fraction": 0.08,
            "ambiguity_margin": 0.05,
            "dark_contrast_reference": 0.04,
            "strip_roi": (420, 140, 940, 285),
        },
        env_params={
            "expected_thickness_px": (DOUBLE_EDGE_THICKNESS_ENV, _FLOAT),
            "thickness_tolerance_px": (DOUBLE_EDGE_TOLERANCE_ENV, _FLOAT),
            "min_support_fraction": (DOUBLE_EDGE_MIN_SUPPORT_ENV, _FLOAT),
            "ambiguity_margin": (DOUBLE_EDGE_AMBIGUITY_ENV, _FLOAT),
            "gradient_threshold": (DOUBLE_EDGE_GRADIENT_ENV, _FLOAT),
            "dark_contrast_reference": (DOUBLE_EDGE_DARK_CONTRAST_ENV, _FLOAT),
            "strip_roi": (DOUBLE_EDGE_STRIP_ROI_ENV, _INT_TUPLE),
        },
    ),
    "kornia-mask-first": ProcessorSpec(
        name="kornia-mask-first",
        factory=_mask_first_detector,
        description="Barra rígida primero y después su perfil de contacto (heurístico).",
    ),
    "kornia-mask-first-v16.1": ProcessorSpec(
        name="kornia-mask-first-v16.1",
        factory=_canonical_mask_first_detector,
        description=(
            "Camino canónico v16.1 con su procedencia. Es opt-in por nombre y "
            "está **acotado por la evidencia**: no afirma conformidad ni "
            "precisión validada mientras su provenance.json no lo diga."
        ),
    ),
}


def processor_names() -> tuple[str, ...]:
    """Nombres canónicos que el registro conoce."""

    return tuple(PROCESSOR_REGISTRY)


def aliases() -> Mapping[str, str]:
    """Alias de la configuración desplegada (nombre configurado -> canónico)."""

    return dict(DEPLOYED_ALIASES)


def resolve_processor_name(name: str, *, apply_aliases: bool = True) -> str:
    """Nombre canónico de un nombre configurado.

    Los alias del despliegue se aplican aquí: ``kornia-contact-strip`` en la
    configuración significa ``kornia-double-edge``. Un nombre desconocido es
    un error explícito, nunca un detector por defecto.
    """

    canonical = DEPLOYED_ALIASES.get(name, name) if apply_aliases else name

    if canonical not in PROCESSOR_REGISTRY:
        raise UnknownProcessorError(f"detector de pantógrafo no soportado: {name!r}")

    return canonical


def build_processor(
    name: str = DEFAULT_DETECTOR_NAME,
    *,
    calibration: PantographCalibration | None = None,
    **overrides: Any,
) -> Any:
    """Construye el procesador de un nombre canónico (API de biblioteca).

    Los alias **no** se aplican aquí: el nombre es literal. Los overrides van
    al detector, igual que antes de que existiera el registro.
    """

    spec = PROCESSOR_REGISTRY[resolve_processor_name(name, apply_aliases=False)]
    detector = spec.factory(**overrides)

    from services.pantograph_worker.processors.legacy import KorniaPantographProcessor

    return KorniaPantographProcessor(detector, calibration=calibration)


def configured_processor_name(env: Mapping[str, str] | None = None) -> str:
    """Nombre canónico del procesador que pide la configuración."""

    environ = os.environ if env is None else env
    configured = environ.get(DETECTOR_ENV, DEFAULT_DETECTOR_NAME)

    return resolve_processor_name(configured)


def processor_kwargs_from_env(
    name: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Umbrales que el entorno ajusta para un detector.

    Sólo devuelve lo que el entorno fija: los valores por defecto del
    despliegue se añaden al construir el procesador configurado.
    """

    environ = os.environ if env is None else env
    spec = PROCESSOR_REGISTRY[resolve_processor_name(name, apply_aliases=False)]

    overrides: dict[str, Any] = {}
    for parameter, (variable, kind) in spec.env_params.items():
        raw = environ.get(variable)
        if raw is None or not raw.strip():
            continue
        overrides[parameter] = _parse_env_value(variable, raw, kind)

    return overrides


def build_configured_processor(
    env: Mapping[str, str] | None = None,
    *,
    calibration: PantographCalibration | None = None,
) -> Any:
    """Construye el procesador que pide la configuración (API de despliegue).

    Resuelve el nombre configurado aplicando los alias, parte de los valores
    por defecto del despliegue y los ajusta con lo que fije el entorno.
    """

    environ = os.environ if env is None else env
    canonical = configured_processor_name(environ)
    spec = PROCESSOR_REGISTRY[canonical]

    overrides: dict[str, Any] = dict(spec.deployment_defaults)
    overrides.update(processor_kwargs_from_env(canonical, environ))

    return build_processor(canonical, calibration=calibration, **overrides)


def _parse_env_value(variable: str, raw: str, kind: str) -> Any:
    """Interpreta un valor de entorno con el tipo que declara el registro."""

    if kind == _FLOAT:
        try:
            return float(raw)
        except ValueError as exc:
            raise ProcessorConfigError(f"{variable} no es un número: {raw!r}") from exc

    if kind == _INT_TUPLE:
        try:
            values = tuple(int(part.strip()) for part in raw.split(","))
        except ValueError as exc:
            raise ProcessorConfigError(
                f"{variable} debe ser x1,y1,x2,y2: {raw!r}"
            ) from exc
        if len(values) != 4:
            raise ProcessorConfigError(f"{variable} debe tener 4 enteros: {raw!r}")
        return values

    raise ProcessorConfigError(f"tipo de configuración desconocido: {kind!r}")
