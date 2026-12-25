"""Arnés de conformidad **por tolerancia**.

Compara dos secuencias de fotogramas —el puerto canónico y una ejecución de
referencia— sin exigir igualdad bit a bit:

- las **secuencias de estado** deben ser iguales (son estados discretos:
  ``line_state``, ``frame_state``, ``tracking_state``, ``strip_state``);
- la **geometría** debe estar dentro de 1 píxel;
- las **puntuaciones** deben estar dentro de 1e-4.

El informe dice si pasa y, si no, qué fotograma y qué campo fallaron.

**Un informe no es evidencia por sí solo.** La procedencia del puerto sólo
da ``conformant`` cuando existe un informe que ha pasado; ejecutar el arnés
no cambia la procedencia por sí mismo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_GEOMETRY_TOLERANCE_PX = 1.0
DEFAULT_SCORE_TOLERANCE = 1e-4

#: Estados discretos: tienen que coincidir exactamente.
DEFAULT_STATE_FIELDS = ("strip_state", "line_state", "frame_state", "tracking_state")

#: Magnitudes en píxeles: admiten la tolerancia de geometría. Los campos
#: que terminan en ``_bounds`` son pares de bordes y se comparan elemento
#: a elemento.
DEFAULT_GEOMETRY_FIELDS = (
    "contact_x",
    "contact_y",
    "line_length_px",
    "track_bottom_y",
    "outer_x_bounds",
    "proposed_outer_x_bounds",
)

#: Puntuaciones: admiten la tolerancia de puntuación.
DEFAULT_SCORE_FIELDS = ("score",)


@dataclass(frozen=True)
class ConformanceTolerances:
    """Tolerancias de la comparación."""

    geometry_px: float = DEFAULT_GEOMETRY_TOLERANCE_PX
    score: float = DEFAULT_SCORE_TOLERANCE

    def to_dict(self) -> dict:
        return {"geometry_px": self.geometry_px, "score": self.score}


@dataclass(frozen=True)
class ConformanceMismatch:
    """Una diferencia entre la referencia y el puerto."""

    frame: int
    field: str
    expected: Any
    actual: Any
    tolerance: float | None = None
    delta: float | None = None
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "frame": self.frame,
            "field": self.field,
            "expected": self.expected,
            "actual": self.actual,
            "tolerance": self.tolerance,
            "delta": self.delta,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ConformanceReport:
    """Resultado de comparar dos ejecuciones."""

    conformant: bool
    frames_compared: int
    mismatches: tuple[ConformanceMismatch, ...] = ()
    tolerances: ConformanceTolerances = field(default_factory=ConformanceTolerances)

    @property
    def passed(self) -> bool:
        return self.conformant

    def to_dict(self) -> dict:
        return {
            "conformant": self.conformant,
            "frames_compared": self.frames_compared,
            "mismatch_count": len(self.mismatches),
            "mismatches": [mismatch.to_dict() for mismatch in self.mismatches],
            "tolerances": self.tolerances.to_dict(),
        }


def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _compare_scalar(
    frame: int,
    name: str,
    expected: Any,
    actual: Any,
    tolerance: float | None,
) -> ConformanceMismatch | None:
    """Compara un valor escalar con tolerancia (o igualdad si no la hay)."""

    if expected == actual:
        return None

    if tolerance is None:
        return ConformanceMismatch(
            frame=frame,
            field=name,
            expected=expected,
            actual=actual,
            detail="estado distinto",
        )

    expected_number = _numeric(expected)
    actual_number = _numeric(actual)
    if expected_number is None or actual_number is None:
        return ConformanceMismatch(
            frame=frame,
            field=name,
            expected=expected,
            actual=actual,
            tolerance=tolerance,
            detail="valor no numérico",
        )

    delta = abs(expected_number - actual_number)
    if delta <= tolerance:
        return None

    return ConformanceMismatch(
        frame=frame,
        field=name,
        expected=expected_number,
        actual=actual_number,
        tolerance=tolerance,
        delta=delta,
        detail=f"se pasó por {delta:.6g} px (tolerancia {tolerance:g})",
    )


def _compare_bounds(
    frame: int,
    name: str,
    expected: Any,
    actual: Any,
    tolerance: float,
) -> list[ConformanceMismatch]:
    """Compara un par de bordes (x0, x1) con la tolerancia de geometría."""

    if expected is None and actual is None:
        return []
    if expected is None or actual is None:
        return [
            ConformanceMismatch(
                frame=frame,
                field=name,
                expected=expected,
                actual=actual,
                tolerance=tolerance,
                detail="un lado tiene bordes y el otro no",
            )
        ]

    try:
        expected_values = [float(value) for value in expected]
        actual_values = [float(value) for value in actual]
    except (TypeError, ValueError):
        mismatch = _compare_scalar(frame, name, expected, actual, None)
        return [mismatch] if mismatch is not None else []

    if len(expected_values) != len(actual_values):
        return [
            ConformanceMismatch(
                frame=frame,
                field=name,
                expected=expected,
                actual=actual,
                tolerance=tolerance,
                detail="distinto número de bordes",
            )
        ]

    mismatches: list[ConformanceMismatch] = []
    for index, (left, right) in enumerate(zip(expected_values, actual_values)):
        mismatch = _compare_scalar(
            frame, f"{name}[{index}]", left, right, tolerance
        )
        if mismatch is not None:
            mismatches.append(mismatch)
    return mismatches


def compare_runs(
    expected: Sequence[Mapping[str, Any]],
    actual: Sequence[Mapping[str, Any]],
    *,
    tolerances: ConformanceTolerances | None = None,
    state_fields: Iterable[str] = DEFAULT_STATE_FIELDS,
    geometry_fields: Iterable[str] = DEFAULT_GEOMETRY_FIELDS,
    score_fields: Iterable[str] = DEFAULT_SCORE_FIELDS,
) -> ConformanceReport:
    """Compara dos ejecuciones y devuelve el informe.

    ``expected`` es la referencia y ``actual`` el puerto. La comparación es
    por tolerancia: la geometría dentro de ``tolerances.geometry_px`` y las
    puntuaciones dentro de ``tolerances.score``; los estados tienen que
    coincidir.
    """

    limits = tolerances or ConformanceTolerances()
    mismatches: list[ConformanceMismatch] = []

    if len(expected) != len(actual):
        mismatches.append(
            ConformanceMismatch(
                frame=-1,
                field="frame_count",
                expected=len(expected),
                actual=len(actual),
                detail="distinto número de fotogramas",
            )
        )

    frames = min(len(expected), len(actual))
    state_names = tuple(state_fields)
    geometry_names = tuple(geometry_fields)
    score_names = tuple(score_fields)

    for index in range(frames):
        reference = expected[index]
        candidate = actual[index]
        frame = int(reference.get("frame", index))

        for name in state_names:
            mismatch = _compare_scalar(
                frame,
                name,
                reference.get(name),
                candidate.get(name),
                None,
            )
            if mismatch is not None:
                mismatches.append(mismatch)

        for name in geometry_names:
            if name.endswith("_bounds"):
                mismatches.extend(
                    _compare_bounds(
                        frame,
                        name,
                        reference.get(name),
                        candidate.get(name),
                        limits.geometry_px,
                    )
                )
                continue
            mismatch = _compare_scalar(
                frame,
                name,
                reference.get(name),
                candidate.get(name),
                limits.geometry_px,
            )
            if mismatch is not None:
                mismatches.append(mismatch)

        for name in score_names:
            mismatch = _compare_scalar(
                frame,
                name,
                reference.get(name),
                candidate.get(name),
                limits.score,
            )
            if mismatch is not None:
                mismatches.append(mismatch)

    return ConformanceReport(
        conformant=not mismatches,
        frames_compared=frames,
        mismatches=tuple(mismatches),
        tolerances=limits,
    )


__all__ = [
    "DEFAULT_GEOMETRY_FIELDS",
    "DEFAULT_GEOMETRY_TOLERANCE_PX",
    "DEFAULT_SCORE_FIELDS",
    "DEFAULT_SCORE_TOLERANCE",
    "DEFAULT_STATE_FIELDS",
    "ConformanceMismatch",
    "ConformanceReport",
    "ConformanceTolerances",
    "compare_runs",
]
