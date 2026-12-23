"""Calibración del pantógrafo: ROI de búsqueda y eje de trabajo (schema v1).

El contrato es deliberadamente pequeño y verificable sin cámara:

- ``schema_version``: vale ``1``. Cualquier otra versión se rechaza: un
  cambio de formato tiene que ser explícito.
- ``roi``: rectángulo **normalizado** (``0..1`` respecto al fotograma) donde
  el detector busca el contacto. Es una zona amplia con margen: el detector
  trabaja dinámicamente dentro, no hay seguimiento automático todavía.
- ``work_axis``: dos puntos normalizados. El primero es el origen de la
  medida y el segundo el extremo. La separación entre ambos puntos
  representa ``span_mm`` milímetros de catenaria (600 mm por defecto).
- ``span_mm``: longitud real del eje en milímetros.

Todos los números se guardan normalizados para que la calibración no dependa
de la resolución de la cámara: la conversión a píxel se hace al usar el
calibrador, con el tamaño del fotograma en ese momento.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from services.pantograph_worker.geometry import Point, project_point_on_axis

SCHEMA_VERSION = 1
DEFAULT_SPAN_MM = 600.0
MIN_SPAN_MM = 1.0
MAX_SPAN_MM = 100_000.0

CAMERA_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

# Tolerancia para los bordes: el editor puede dejar un rectángulo que
# sobresalga una fracción de píxel por redondeo.
EDGE_EPSILON = 1e-6


class CalibrationError(ValueError):
    """La calibración no cumple el contrato del schema v1."""


def _require_mapping(payload: Any, *, name: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise CalibrationError(f"{name} debe ser un objeto JSON")
    return payload


def _require_number(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationError(f"{name} debe ser un número: {value!r}")
    return float(value)


def _require_unit(value: Any, *, name: str) -> float:
    number = _require_number(value, name=name)
    if number < -EDGE_EPSILON or number > 1.0 + EDGE_EPSILON:
        raise CalibrationError(f"{name} fuera de [0, 1]: {number}")
    return min(1.0, max(0.0, number))


@dataclass(frozen=True)
class NormalizedPoint:
    """Punto en coordenadas normalizadas del fotograma (``0..1``)."""

    x: float
    y: float

    def to_dict(self) -> dict:
        return {"x": self.x, "y": self.y}

    def to_pixels(self, width: float, height: float) -> Point:
        """Convierte a píxel del fotograma."""

        return (self.x * width, self.y * height)

    @classmethod
    def from_dict(cls, payload: Any, *, name: str) -> "NormalizedPoint":
        mapping = _require_mapping(payload, name=name)
        if "x" not in mapping or "y" not in mapping:
            raise CalibrationError(f"{name} necesita x e y")

        return cls(
            x=_require_unit(mapping["x"], name=f"{name}.x"),
            y=_require_unit(mapping["y"], name=f"{name}.y"),
        )


@dataclass(frozen=True)
class NormalizedRect:
    """Rectángulo normalizado: origen en la esquina superior izquierda."""

    x: float
    y: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    def to_dict(self) -> dict:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
        }

    def to_pixels(self, width: float, height: float) -> tuple[float, float, float, float]:
        """Rectángulo en píxeles: ``(x0, y0, x1, y1)``."""

        return (
            self.x * width,
            self.y * height,
            self.right * width,
            self.bottom * height,
        )

    def pixel_bounds(self, width: int, height: int) -> tuple[int, int, int, int]:
        """Límites de recorte enteros y acotados al fotograma.

        Devuelve ``(x0, y0, x1, y1)`` con ``x1``/``y1`` **excluidos**, como
        hace el slicing de un tensor. Un ROI degenerado (menos de un píxel)
        devuelve el fotograma entero: es mejor buscar en toda la imagen que
        no buscar nada.
        """

        if width <= 0 or height <= 0:
            raise CalibrationError("el fotograma no tiene tamaño")

        x0 = max(0, min(width, int(round(self.x * width))))
        y0 = max(0, min(height, int(round(self.y * height))))
        x1 = max(0, min(width, int(round(self.right * width))))
        y1 = max(0, min(height, int(round(self.bottom * height))))

        if x1 <= x0 or y1 <= y0:
            return (0, 0, width, height)

        return (x0, y0, x1, y1)

    @classmethod
    def from_dict(cls, payload: Any, *, name: str = "roi") -> "NormalizedRect":
        mapping = _require_mapping(payload, name=name)

        for field in ("x", "y", "width", "height"):
            if field not in mapping:
                raise CalibrationError(f"{name} necesita {field}")

        x = _require_unit(mapping["x"], name=f"{name}.x")
        y = _require_unit(mapping["y"], name=f"{name}.y")
        width = _require_unit(mapping["width"], name=f"{name}.width")
        height = _require_unit(mapping["height"], name=f"{name}.height")

        if width <= 0.0 or height <= 0.0:
            raise CalibrationError(f"{name} no puede tener tamaño cero")

        if x + width > 1.0 + EDGE_EPSILON or y + height > 1.0 + EDGE_EPSILON:
            raise CalibrationError(f"{name} se sale del fotograma")

        return cls(x=x, y=y, width=width, height=height)


@dataclass(frozen=True)
class WorkAxis:
    """Eje de trabajo: dos puntos normalizados y su longitud en milímetros."""

    start: NormalizedPoint
    end: NormalizedPoint
    span_mm: float = DEFAULT_SPAN_MM

    @property
    def normalized_length(self) -> float:
        dx = self.end.x - self.start.x
        dy = self.end.y - self.start.y
        return (dx * dx + dy * dy) ** 0.5

    @property
    def midpoint(self) -> NormalizedPoint:
        return NormalizedPoint(
            x=(self.start.x + self.end.x) / 2.0,
            y=(self.start.y + self.end.y) / 2.0,
        )

    def to_pixels(self, width: float, height: float) -> tuple[Point, Point]:
        """Extremos del eje en píxel del fotograma."""

        return (
            self.start.to_pixels(width, height),
            self.end.to_pixels(width, height),
        )

    def to_dict(self) -> dict:
        return {
            "start": self.start.to_dict(),
            "end": self.end.to_dict(),
            "span_mm": self.span_mm,
        }

    @classmethod
    def from_dict(cls, payload: Any, *, name: str = "work_axis") -> "WorkAxis":
        mapping = _require_mapping(payload, name=name)

        if "start" not in mapping or "end" not in mapping:
            raise CalibrationError(f"{name} necesita start y end")

        start = NormalizedPoint.from_dict(mapping["start"], name=f"{name}.start")
        end = NormalizedPoint.from_dict(mapping["end"], name=f"{name}.end")

        span = mapping.get("span_mm", DEFAULT_SPAN_MM)
        span_mm = _require_number(span, name=f"{name}.span_mm")
        if span_mm < MIN_SPAN_MM or span_mm > MAX_SPAN_MM:
            raise CalibrationError(f"{name}.span_mm fuera de rango: {span_mm}")

        axis = cls(start=start, end=end, span_mm=span_mm)

        if axis.normalized_length <= 0.0:
            raise CalibrationError(f"{name} no puede tener longitud cero")

        return axis


@dataclass(frozen=True)
class CentralityMeasurement:
    """Medida de centralidad del contacto respecto al eje de trabajo.

    - ``position_mm``: distancia desde el origen del eje, en milímetros.
      Crudo: puede quedar fuera de ``[0, span_mm]``.
    - ``offset_mm``: posición menos el punto medio del eje, con signo.
      Crudo: puede quedar fuera de ``[-span_mm/2, span_mm/2]``.
    - ``centrality``: ``offset_mm`` normalizado a la mitad del eje, así que
      ``-1`` es el origen, ``0`` el centro y ``1`` el extremo. Crudo también.
    - ``in_range``: dice explícitamente si el contacto cae entre los dos
      extremos. Fuera de rango **no** se recorta: se marca.
    """

    position_mm: float
    offset_mm: float
    centrality: float
    in_range: bool
    perpendicular_mm: float
    projected_point: Point

    def to_dict(self) -> dict:
        return {
            "position_mm": self.position_mm,
            "offset_mm": self.offset_mm,
            "centrality": self.centrality,
            "in_range": self.in_range,
            "perpendicular_mm": self.perpendicular_mm,
            "projected_point": [self.projected_point[0], self.projected_point[1]],
        }


def measure_contact_on_axis(
    contact_point: Point,
    axis_start: Point,
    axis_end: Point,
    span_mm: float,
) -> CentralityMeasurement:
    """Measure a contact against a detected physical work axis."""

    projection = project_point_on_axis(contact_point, axis_start, axis_end)
    half_span = span_mm / 2.0
    position_mm = projection.parameter * span_mm
    offset_mm = position_mm - half_span
    return CentralityMeasurement(
        position_mm=position_mm,
        offset_mm=offset_mm,
        centrality=offset_mm / half_span,
        in_range=projection.in_range,
        perpendicular_mm=projection.perpendicular * span_mm / projection.axis_length,
        projected_point=projection.point,
    )


@dataclass(frozen=True)
class PantographCalibration:
    """Calibración completa de una cámara: ROI + eje de trabajo."""

    camera_id: str
    roi: NormalizedRect
    work_axis: WorkAxis
    schema_version: int = SCHEMA_VERSION
    created_at: str | None = None

    # ------------------------------------------------------------------
    # Conversión a píxeles
    # ------------------------------------------------------------------
    def pixel_bounds(self, width: int, height: int) -> tuple[int, int, int, int]:
        """Límites del ROI en píxel, acotados al fotograma."""

        return self.roi.pixel_bounds(width, height)

    def axis_pixels(self, width: float, height: float) -> tuple[Point, Point]:
        """Extremos del eje en píxel del fotograma."""

        return self.work_axis.to_pixels(width, height)

    def measure(
        self,
        contact_point: Point,
        width: float,
        height: float,
    ) -> CentralityMeasurement:
        """Mide la centralidad de un punto de contacto (en píxel)."""

        axis_start, axis_end = self.axis_pixels(width, height)
        return measure_contact_on_axis(
            contact_point,
            axis_start,
            axis_end,
            self.work_axis.span_mm,
        )

    # ------------------------------------------------------------------
    # Serialización
    # ------------------------------------------------------------------
    def to_dict(self) -> dict:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "camera_id": self.camera_id,
            "roi": self.roi.to_dict(),
            "work_axis": self.work_axis.to_dict(),
        }

        if self.created_at:
            payload["created_at"] = self.created_at

        return payload

    def to_json(self, *, indent: int = 2) -> str:
        """Calibración como JSON (estable y legible)."""

        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, payload: Any) -> "PantographCalibration":
        """Valida y construye una calibración desde un diccionario."""

        mapping = _require_mapping(payload, name="calibration")

        version = mapping.get("schema_version")
        if version != SCHEMA_VERSION:
            raise CalibrationError(
                f"schema_version no soportado: {version!r} (se espera {SCHEMA_VERSION})"
            )

        camera_id = mapping.get("camera_id")
        if not isinstance(camera_id, str) or not CAMERA_ID_PATTERN.match(camera_id):
            raise CalibrationError(f"camera_id no válido: {camera_id!r}")

        if "roi" not in mapping:
            raise CalibrationError("la calibración necesita roi")
        if "work_axis" not in mapping:
            raise CalibrationError("la calibración necesita work_axis")

        roi = NormalizedRect.from_dict(mapping["roi"])
        work_axis = WorkAxis.from_dict(mapping["work_axis"])

        created_at = mapping.get("created_at")
        if created_at is not None and not isinstance(created_at, str):
            raise CalibrationError("created_at debe ser texto")

        return cls(
            camera_id=camera_id,
            roi=roi,
            work_axis=work_axis,
            schema_version=SCHEMA_VERSION,
            created_at=created_at,
        )

    @classmethod
    def from_json(cls, text: str) -> "PantographCalibration":
        """Valida y construye una calibración desde texto JSON."""

        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CalibrationError(f"la calibración no es JSON válido: {exc}") from exc

        return cls.from_dict(payload)

    @classmethod
    def from_file(cls, path: str | Path) -> "PantographCalibration":
        """Carga la calibración de un fichero JSON."""

        target = Path(path)

        try:
            text = target.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise CalibrationError(f"no existe la calibración: {target}") from exc
        except OSError as exc:  # pragma: no cover - depende del sistema
            raise CalibrationError(f"no se puede leer la calibración: {target}") from exc

        return cls.from_json(text)

    def to_file(self, path: str | Path) -> Path:
        """Escribe la calibración en un fichero JSON."""

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json() + "\n", encoding="utf-8")
        return target


def load_calibration_file(path: str | Path | None) -> PantographCalibration | None:
    """Carga una calibración; ``None`` si no hay ruta configurada."""

    if not path:
        return None

    return PantographCalibration.from_file(path)


__all__ = [
    "DEFAULT_SPAN_MM",
    "SCHEMA_VERSION",
    "CalibrationError",
    "CentralityMeasurement",
    "NormalizedPoint",
    "NormalizedRect",
    "PantographCalibration",
    "WorkAxis",
    "load_calibration_file",
]
