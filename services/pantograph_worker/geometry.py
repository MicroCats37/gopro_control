"""Geometría del pantógrafo en Python puro.

Ninguna función de este módulo depende de ``torch``, ``kornia`` o ``numpy``:
la geometría es la parte que se puede verificar sin cámara, sin GPU y sin
modelo entrenado.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

Point = tuple[float, float]


@dataclass(frozen=True)
class LineSegment:
    """Un segmento en coordenadas de píxel de la imagen."""

    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def length(self) -> float:
        return math.hypot(self.x2 - self.x1, self.y2 - self.y1)

    @property
    def direction(self) -> Point:
        return (self.x2 - self.x1, self.y2 - self.y1)

    @property
    def orientation_degrees(self) -> float:
        """Orientación de la recta en ``[0, 180)`` (una recta no tiene signo)."""

        dx, dy = self.direction
        if dx == 0.0 and dy == 0.0:
            return 0.0
        return math.degrees(math.atan2(dy, dx)) % 180.0

    @property
    def midpoint(self) -> Point:
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.x1, self.y1, self.x2, self.y2)

    def to_dict(self) -> dict:
        return {
            "x1": self.x1,
            "y1": self.y1,
            "x2": self.x2,
            "y2": self.y2,
            "length": self.length,
            "orientation_degrees": self.orientation_degrees,
        }


def normalize_degrees(value: float) -> float:
    """Normaliza un ángulo de recta al rango ``[0, 180)``."""

    return value % 180.0


def angle_between_orientations(first: float, second: float) -> float:
    """Ángulo agudo entre dos rectas, en ``[0, 90]``."""

    delta = abs(normalize_degrees(first) - normalize_degrees(second))
    if delta > 90.0:
        delta = 180.0 - delta
    return delta


def angle_between_lines(first: LineSegment, second: LineSegment) -> float:
    """Ángulo agudo entre dos segmentos."""

    return angle_between_orientations(
        first.orientation_degrees,
        second.orientation_degrees,
    )


def line_intersection(
    first: LineSegment,
    second: LineSegment,
    *,
    epsilon: float = 1e-9,
) -> Point | None:
    """Intersección de las rectas infinitas definidas por dos segmentos.

    Devuelve ``None`` cuando las rectas son paralelas o casi paralelas. Los
    límites de los segmentos no se aplican aquí: el detector valida después
    que el punto resultante pertenezca al ROI.
    """

    px, py = first.x1, first.y1
    rx, ry = first.direction
    qx, qy = second.x1, second.y1
    sx, sy = second.direction

    denominator = rx * sy - ry * sx
    if abs(denominator) <= epsilon:
        return None

    qpx = qx - px
    qpy = qy - py
    parameter = (qpx * sy - qpy * sx) / denominator
    return (px + parameter * rx, py + parameter * ry)


def is_near_vertical(
    line: LineSegment,
    *,
    tolerance_degrees: float = 35.0,
) -> bool:
    """True cuando la recta está dentro de la tolerancia de la vertical.

    La vertical son 90 grados y, como la orientación de una recta vive en
    ``[0, 180)``, la distancia a la vertical se mide contra 90.
    """

    orientation = line.orientation_degrees
    distance = min(abs(orientation - 90.0), 180.0 - abs(orientation - 90.0))
    return distance <= tolerance_degrees


def select_pantograph_arms(
    lines: Iterable[LineSegment],
    *,
    min_length: float = 40.0,
    vertical_tolerance_degrees: float = 35.0,
) -> tuple[LineSegment, LineSegment] | None:
    """Elige el par de brazos del pantógrafo entre las rectas detectadas.

    Un pantógrafo se ve como una ``V``: dos brazos casi verticales. Se
    descartan las rectas cortas y las que no están cerca de la vertical, y
    se devuelve el par con más separación angular, que es el que abre la
    ``V``. Devuelve ``None`` cuando no hay un par con sentido.
    """

    candidates = [
        line
        for line in lines
        if line.length >= min_length
        and is_near_vertical(line, tolerance_degrees=vertical_tolerance_degrees)
    ]

    if len(candidates) < 2:
        return None

    best: tuple[float, LineSegment, LineSegment] | None = None
    for index, first in enumerate(candidates):
        for second in candidates[index + 1 :]:
            separation = angle_between_lines(first, second)
            if best is None or separation > best[0]:
                best = (separation, first, second)

    if best is None:
        return None

    return (best[1], best[2])


def pantograph_angle_degrees(arms: Sequence[LineSegment]) -> float | None:
    """Ángulo de apertura del pantógrafo a partir de sus dos brazos."""

    if len(arms) != 2:
        return None

    return angle_between_lines(arms[0], arms[1])


@dataclass(frozen=True)
class AxisProjection:
    """Proyección ortogonal de un punto sobre un eje.

    ``parameter`` es la coordenada a lo largo del eje: ``0`` en el origen,
    ``1`` en el extremo. Puede quedar fuera de ``[0, 1]`` cuando el punto
    cae más allá de los extremos: ese es el caso "fuera de rango" y no se
    recorta en silencio.
    """

    point: Point
    parameter: float
    perpendicular: float
    axis_length: float

    @property
    def in_range(self) -> bool:
        """True cuando la proyección cae entre los dos extremos del eje."""

        return 0.0 <= self.parameter <= 1.0


def project_point_on_axis(
    point: Point,
    axis_start: Point,
    axis_end: Point,
) -> AxisProjection:
    """Proyecta ``point`` ortogonalmente sobre el eje ``axis_start``-``axis_end``.

    La distancia perpendicular sale con signo: positiva cuando el punto
    queda a la derecha del eje (sentido antihorario en coordenadas de
    imagen, donde la ``y`` crece hacia abajo).

    Lanza ``ValueError`` si el eje tiene longitud cero: un eje degenerado
    no define una posición y debe rechazarse al validar la calibración.
    """

    dx = axis_end[0] - axis_start[0]
    dy = axis_end[1] - axis_start[1]
    length = math.hypot(dx, dy)

    if length <= 0.0:
        raise ValueError("el eje de trabajo no puede tener longitud cero")

    ux = dx / length
    uy = dy / length
    vx = point[0] - axis_start[0]
    vy = point[1] - axis_start[1]

    distance = vx * ux + vy * uy
    parameter = distance / length
    perpendicular = ux * vy - uy * vx

    return AxisProjection(
        point=(axis_start[0] + distance * ux, axis_start[1] + distance * uy),
        parameter=parameter,
        perpendicular=perpendicular,
        axis_length=length,
    )


def point_to_segment_distance(point: Point, line: LineSegment) -> float:
    """Distancia euclídea de un punto al segmento (para validar detecciones)."""

    px, py = point
    x1, y1, x2, y2 = line.as_tuple()
    dx, dy = x2 - x1, y2 - y1
    squared = dx * dx + dy * dy

    if squared == 0.0:
        return math.hypot(px - x1, py - y1)

    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / squared))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
