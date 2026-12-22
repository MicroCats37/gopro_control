"""Overlay del pantógrafo sobre la imagen procesada.

El overlay se dibuja con operaciones de tensor: una recta por tramo
detectado y una banda de estado en el borde superior. El ángulo numérico
**no** se hornea en la imagen (haría falta una fuente); lo muestra el
frontend con el dato del endpoint de estado, que además distingue
``unavailable`` de ``unvalidated``.

Con una calibración el overlay dibuja además el ROI de búsqueda, el eje de
trabajo, su punto medio, la proyección del contacto y el punto de contacto
detectado. Sigue sin usar OpenCV: todo son operaciones de tensor.
"""

from __future__ import annotations

from typing import Any, Sequence

from services.pantograph_worker.calibration import NormalizedRect, PantographCalibration
from services.pantograph_worker.contracts import AngleState
from services.pantograph_worker.geometry import LineSegment

STATE_COLORS: dict[str, tuple[float, float, float]] = {
    "ok": (0.16, 0.85, 0.40),
    "unvalidated": (1.00, 0.72, 0.15),
    "unavailable": (0.95, 0.30, 0.30),
}

ROI_COLOR: tuple[float, float, float] = (0.30, 0.60, 1.00)
AXIS_COLOR: tuple[float, float, float] = (0.10, 0.85, 0.85)
CENTER_COLOR: tuple[float, float, float] = (1.00, 1.00, 1.00)
PROJECTION_COLOR: tuple[float, float, float] = (1.00, 0.45, 0.85)
STRIP_COLOR: tuple[float, float, float] = (0.10, 0.85, 1.00)
LOWER_EDGE_COLOR: tuple[float, float, float] = (0.10, 0.55, 1.00)
UPPER_PROFILE_COLOR: tuple[float, float, float] = (1.00, 0.72, 0.15)
CONTACT_OUTLINE_COLOR: tuple[float, float, float] = (1.00, 1.00, 1.00)

DEFAULT_THICKNESS = 3.0
DEFAULT_BAND_HEIGHT = 26
MARKER_RADIUS = 6


def state_color(angle_state: str) -> tuple[float, float, float]:
    return STATE_COLORS.get(angle_state, STATE_COLORS["unavailable"])


def detection_line_color(
    detector: str,
    index: int,
    state: str,
) -> tuple[float, float, float]:
    """Colores semánticos para las rectas del detector de contacto."""

    if detector == "kornia-contact-strip":
        if index == 0:
            return STRIP_COLOR
        if index == 1:
            return UPPER_PROFILE_COLOR
    if detector == "kornia-double-edge":
        if index == 0:
            return STRIP_COLOR
        if index == 1:
            return LOWER_EDGE_COLOR
        if index == 2:
            return UPPER_PROFILE_COLOR
    return state_color(state)


def _draw_segment(
    image: Any,
    segment: LineSegment,
    color: tuple[float, float, float],
    thickness: float,
) -> Any:
    import torch  # noqa: PLC0415 - import opcional y perezoso

    height, width = image.shape[-2:]
    rows = torch.arange(height, dtype=image.dtype, device=image.device).view(height, 1)
    columns = torch.arange(width, dtype=image.dtype, device=image.device).view(1, width)

    dx = segment.x2 - segment.x1
    dy = segment.y2 - segment.y1
    denominator = dx * dx + dy * dy
    if denominator <= 0.0:
        return image

    projection = ((columns - segment.x1) * dx + (rows - segment.y1) * dy) / denominator
    projection = projection.clamp(0.0, 1.0)

    closest_x = segment.x1 + projection * dx
    closest_y = segment.y1 + projection * dy
    distance = torch.sqrt((columns - closest_x) ** 2 + (rows - closest_y) ** 2)

    mask = (distance <= thickness / 2.0).to(image.dtype).view(1, height, width)
    color_tensor = torch.tensor(color, dtype=image.dtype, device=image.device).view(3, 1, 1)

    return image * (1.0 - mask) + color_tensor * mask


def _draw_band(
    image: Any,
    color: tuple[float, float, float],
    band_height: int,
    alpha: float = 0.55,
) -> Any:
    import torch  # noqa: PLC0415 - import opcional y perezoso

    height = image.shape[-2]
    if band_height <= 0 or height <= 0:
        return image

    band_height = min(band_height, height)
    color_tensor = torch.tensor(color, dtype=image.dtype, device=image.device).view(3, 1, 1)

    band = image[:, :band_height, :]
    blended = band * (1.0 - alpha) + color_tensor * alpha

    return torch.cat([blended, image[:, band_height:, :]], dim=1)


def _draw_marker(
    image: Any,
    x: float,
    y: float,
    color: tuple[float, float, float],
    radius: int = MARKER_RADIUS,
) -> Any:
    """Dibuja un punto relleno (disco) sobre la imagen."""

    import torch  # noqa: PLC0415 - import opcional y perezoso

    height, width = image.shape[-2:]
    center_x = int(round(x))
    center_y = int(round(y))

    x0 = max(0, center_x - radius)
    x1 = min(width, center_x + radius + 1)
    y0 = max(0, center_y - radius)
    y1 = min(height, center_y + radius + 1)

    if x1 <= x0 or y1 <= y0:
        return image

    region = image[:, y0:y1, x0:x1]

    rows = (
        torch.arange(y0, y1, dtype=image.dtype, device=image.device).view(-1, 1) - y
    )
    columns = (
        torch.arange(x0, x1, dtype=image.dtype, device=image.device).view(1, -1) - x
    )
    distance = torch.sqrt(rows * rows + columns * columns)
    mask = (distance <= radius).to(image.dtype).view(1, y1 - y0, x1 - x0)

    color_tensor = torch.tensor(color, dtype=image.dtype, device=image.device).view(3, 1, 1)
    blended = region * (1.0 - mask) + color_tensor * mask

    result = image.clone()
    result[:, y0:y1, x0:x1] = blended
    return result


def _draw_rect_outline(
    image: Any,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    color: tuple[float, float, float],
    thickness: float,
) -> Any:
    """Dibuja el contorno de un rectángulo alineado con los ejes."""

    corners = (
        (x0, y0, x1, y0),
        (x1, y0, x1, y1),
        (x1, y1, x0, y1),
        (x0, y1, x0, y0),
    )

    result = image
    for ax, ay, bx, by in corners:
        result = _draw_segment(result, LineSegment(ax, ay, bx, by), color, thickness)

    return result


def draw_overlay(
    image: Any,
    *,
    lines: Sequence[LineSegment] = (),
    angle_state: AngleState = "unavailable",
    thickness: float = DEFAULT_THICKNESS,
    band_height: int = DEFAULT_BAND_HEIGHT,
    calibration: PantographCalibration | None = None,
    search_roi: NormalizedRect | None = None,
    detector: str = "none",
    contact_point: tuple[float, float] | None = None,
    projected_point: tuple[float, float] | None = None,
    centrality_state: AngleState | None = None,
) -> Any:
    """Devuelve la imagen con el overlay aplicado.

    ``image`` es un tensor ``(3, H, W)`` en coma flotante ``[0, 1]``. La
    banda superior lleva el color del estado, para que el operador sepa de
    un vistazo si el ángulo es real, heurístico o inexistente.

    La ROI de búsqueda se dibuja aunque todavía no haya calibración física.
    Con ``calibration`` se añaden el eje de trabajo, su punto medio y la
    proyección. Todos los puntos están en coordenadas del fotograma completo.
    """

    color = state_color(angle_state)
    result = _draw_band(image, color, band_height)

    for index, segment in enumerate(lines):
        result = _draw_segment(
            result,
            segment,
            detection_line_color(detector, index, angle_state),
            thickness,
        )

    effective_roi = calibration.roi if calibration is not None else search_roi
    if effective_roi is not None:
        height, width = result.shape[-2:]
        frame_width = float(width)
        frame_height = float(height)

        roi_x0, roi_y0, roi_x1, roi_y1 = effective_roi.to_pixels(
            frame_width,
            frame_height,
        )
        result = _draw_rect_outline(
            result,
            roi_x0,
            roi_y0,
            roi_x1,
            roi_y1,
            ROI_COLOR,
            thickness,
        )

    if calibration is not None:
        height, width = result.shape[-2:]
        frame_width = float(width)
        frame_height = float(height)
        axis_start, axis_end = calibration.axis_pixels(frame_width, frame_height)
        result = _draw_segment(
            result,
            LineSegment(axis_start[0], axis_start[1], axis_end[0], axis_end[1]),
            AXIS_COLOR,
            thickness,
        )

        middle = (
            (axis_start[0] + axis_end[0]) / 2.0,
            (axis_start[1] + axis_end[1]) / 2.0,
        )
        result = _draw_marker(result, middle[0], middle[1], CENTER_COLOR)

        if projected_point is not None:
            result = _draw_marker(
                result,
                projected_point[0],
                projected_point[1],
                PROJECTION_COLOR,
            )

    if contact_point is not None:
        height, width = result.shape[-2:]
        contact_radius = max(MARKER_RADIUS, int(round(min(height, width) * 0.012)))
        result = _draw_marker(
            result,
            contact_point[0],
            contact_point[1],
            CONTACT_OUTLINE_COLOR,
            radius=contact_radius + 3,
        )
        result = _draw_marker(
            result,
            contact_point[0],
            contact_point[1],
            state_color(centrality_state or angle_state),
            radius=contact_radius,
        )

    return result
