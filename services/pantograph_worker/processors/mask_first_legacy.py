"""Mask-first pantograph contact detector with rigid upper-bar tracking.

**Prototipo legacy.** Es la implementación actual, tal cual estaba, pero
**no** es la versión canónica v16.1: aquélla llega en su propio paquete
(``processors/mask_first_v16_1``) con su procedencia y su informe de
conformidad. Aquí el algoritmo sigue siendo heurístico y sin validar, y su
nombre público (``kornia-mask-first``) no cambia.

El módulo **es dueño de su implementación**: la generación de candidatos del
perfil oscuro vertical está aquí dentro, con sus constantes, y no depende de
ningún otro algoritmo. Antes tomaba prestada la rutina privada del detector
de doble borde; ahora tiene la suya. El coste es duplicar esa lógica, y es
un coste aceptado a propósito: un algoritmo que se apoya en la implementación
privada de otro deja de ser reproducible por sí solo.

Lo único que se comparte entre algoritmos son los contratos
(``contracts.py``) y la geometría (``geometry.py``).
"""

from __future__ import annotations

import math
from typing import Any

from services.pantograph_worker.contracts import (
    Detection,
    ProcessingBackendUnavailableError,
)
from services.pantograph_worker.geometry import LineSegment

DEFAULT_DARK_MASK_CONTRAST = 1.5
DEFAULT_DARK_MASK_THRESHOLD = 0.75
DEFAULT_DARK_MASK_GAUSSIAN_HW = (9, 9)
DEFAULT_DARK_MASK_GAUSSIAN_SIGMA = (2.5, 2.5)
DEFAULT_DARK_MASK_MERGE_THRESHOLD = 0.35
DEFAULT_DARK_MASK_CLOSING_HW = (11, 5)
DEFAULT_DARK_MASK_OPENING_HW = (3, 3)
DEFAULT_DARK_BLOCK_MIN_COLUMN_SUPPORT = 0.14
DEFAULT_DARK_BLOCK_MIN_SPAN_PX = 32.0
DEFAULT_DARK_BLOCK_MAX_WIDTH_PX = 48
DEFAULT_DARK_BLOCK_CONTACT_TOLERANCE_PX = 12
DEFAULT_DARK_BLOCK_MAX_SLOPE = 0.35
DEFAULT_DARK_BLOCK_MIN_ASPECT = 1.75
DEFAULT_DARK_BLOCK_MIN_CONTINUITY = 0.65
DEFAULT_DARK_BLOCK_PAIR_MAX_GAP_PX = 72.0
DEFAULT_DARK_BLOCK_PAIR_SLOPE_TOLERANCE = 0.12


def _dark_block_axis(
    gray: Any,
    *,
    contact_y: float,
    strip_y_top: float,
    target_x: float,
    contact_x_bounds: tuple[float, float],
) -> dict[str, Any]:
    """Perfil oscuro vertical que sube desde el contacto.

    Segmenta los bloques oscuros sobre el patín, ajusta una recta a cada uno
    y devuelve el mismo informe que publicaba la implementación de la que
    este prototipo heredó: los candidatos geométricos con su puntuación y el
    diagnóstico de la búsqueda.

    El prototipo hace su propio filtrado temporal con ``_ContactTracker``,
    así que aquí no hay referencia del fotograma anterior: la rama de
    discontinuidad nunca se ejecutó en esta ruta y por eso no se arrastra.
    """

    import kornia  # noqa: PLC0415 - import opcional y perezoso
    import torch  # noqa: PLC0415 - import opcional y perezoso
    import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso

    contact_row = round(contact_y)
    analysis_height = min(
        int(gray.shape[0]),
        contact_row + DEFAULT_DARK_BLOCK_CONTACT_TOLERANCE_PX + 1,
    )
    support_bottom = min(analysis_height, max(1, round(strip_y_top)))
    result: dict[str, Any] = {
        "state": "UNAVAILABLE",
        "reason": "sin bloque oscuro vertical plausible",
        "pipeline": {},
        "strips": [],
        "pairs": [],
        "candidates": [],
        "rejections": [],
        "selected": None,
    }
    if support_bottom < DEFAULT_DARK_BLOCK_MIN_SPAN_PX:
        result["reason"] = "tramo vertical insuficiente sobre el contacto"
        return result

    crop = gray[:analysis_height][None, None]
    inverted = 1.0 - crop
    contrast = kornia.enhance.adjust_contrast(
        inverted,
        DEFAULT_DARK_MASK_CONTRAST,
    )
    binary = (contrast > DEFAULT_DARK_MASK_THRESHOLD).float()
    blurred = kornia.filters.gaussian_blur2d(
        binary,
        DEFAULT_DARK_MASK_GAUSSIAN_HW,
        DEFAULT_DARK_MASK_GAUSSIAN_SIGMA,
    )
    merged = (blurred > DEFAULT_DARK_MASK_MERGE_THRESHOLD).float()
    close_kernel = torch.ones(
        DEFAULT_DARK_MASK_CLOSING_HW,
        dtype=merged.dtype,
        device=merged.device,
    )
    closed = kornia.morphology.closing(merged, close_kernel)
    open_kernel = torch.ones(
        DEFAULT_DARK_MASK_OPENING_HW,
        dtype=closed.dtype,
        device=closed.device,
    )
    opened = kornia.morphology.opening(closed, open_kernel)
    mask = opened[0, 0]
    result["pipeline"] = {
        "analysis_height": analysis_height,
        "support_bottom": support_bottom,
        "binary_fraction": float(binary.mean().item()),
        "merged_fraction": float(merged.mean().item()),
        "closed_fraction": float(closed.mean().item()),
        "opened_fraction": float(opened.mean().item()),
    }

    vertical_mask = mask[:support_bottom]
    column_support = vertical_mask.mean(dim=0)
    smoothed_support = F.avg_pool1d(
        column_support[None, None], kernel_size=5, stride=1, padding=2
    )[0, 0]
    eligible_columns = torch.where(
        smoothed_support >= DEFAULT_DARK_BLOCK_MIN_COLUMN_SUPPORT
    )[0].to("cpu").tolist()
    if not eligible_columns:
        result["reason"] = "la máscara procesada no tiene soporte vertical"
        return result

    runs: list[tuple[int, int]] = []
    start = previous = int(eligible_columns[0])
    for column in eligible_columns[1:]:
        column = int(column)
        if column - previous > 4:
            runs.append((start, previous))
            start = column
        previous = column
    runs.append((start, previous))

    strips: list[dict[str, Any]] = []

    for start, end in runs:
        reasons: list[str] = []
        block_width = end - start + 1
        if not 2 <= block_width <= DEFAULT_DARK_BLOCK_MAX_WIDTH_PX:
            reasons.append(
                f"ancho {block_width}px fuera de [2, {DEFAULT_DARK_BLOCK_MAX_WIDTH_PX}]"
            )

        low = max(0, start - 2)
        high = min(int(gray.shape[1]), end + 3)
        region = vertical_mask[:, low:high]
        row_support = region.mean(dim=1)
        valid_rows = row_support >= 0.20
        valid_count = int(valid_rows.sum().item())
        if valid_count < 3:
            reasons.append("menos de tres filas con soporte")
            y_min = y_max = span = continuity = 0.0
            slope_value = 0.0
            intercept_value = float(0.5 * (start + end))
        else:
            rows_local = torch.where(valid_rows)[0].to(torch.float32)
            y_min = float(rows_local.min().item())
            y_max = float(rows_local.max().item())
            span = y_max - y_min + 1.0
            continuity = valid_count / max(1.0, span)
            if span < DEFAULT_DARK_BLOCK_MIN_SPAN_PX:
                reasons.append(
                    f"tramo vertical {span:.1f}px < {DEFAULT_DARK_BLOCK_MIN_SPAN_PX:.0f}px"
                )
            if continuity < DEFAULT_DARK_BLOCK_MIN_CONTINUITY:
                reasons.append(
                    f"continuidad {continuity:.3f} < {DEFAULT_DARK_BLOCK_MIN_CONTINUITY:.3f}"
                )
            columns = torch.arange(low, high, device=gray.device, dtype=torch.float32)
            weights = region[valid_rows]
            centers = (weights * columns).sum(dim=1) / weights.sum(dim=1).clamp_min(1.0)
            rows = torch.where(valid_rows)[0].to(torch.float32)
            centered_rows = rows - rows.mean()
            slope = (
                centered_rows * (centers - centers.mean())
            ).sum() / centered_rows.square().sum().clamp_min(1e-6)
            intercept = centers.mean() - slope * rows.mean()
            slope_value = float(slope.item())
            intercept_value = float(intercept.item())

        axis_x = slope_value * contact_y + intercept_value
        reach_gap = max(0.0, strip_y_top - y_max)
        aspect = span / max(1.0, block_width)
        if reach_gap > DEFAULT_DARK_BLOCK_CONTACT_TOLERANCE_PX:
            reasons.append(
                f"termina {reach_gap:.1f}px antes del borde superior del patín"
            )
        if abs(slope_value) > DEFAULT_DARK_BLOCK_MAX_SLOPE:
            reasons.append(
                f"pendiente {slope_value:.3f} excede {DEFAULT_DARK_BLOCK_MAX_SLOPE:.3f}"
            )
        if aspect < DEFAULT_DARK_BLOCK_MIN_ASPECT:
            reasons.append(
                f"aspecto vertical {aspect:.2f} < {DEFAULT_DARK_BLOCK_MIN_ASPECT:.2f}"
            )
        if not contact_x_bounds[0] <= axis_x <= contact_x_bounds[1]:
            reasons.append(
                f"contacto x={axis_x:.1f} fuera del patín "
                f"[{contact_x_bounds[0]:.1f}, {contact_x_bounds[1]:.1f}]"
            )

        span_score = min(1.0, span / max(DEFAULT_DARK_BLOCK_MIN_SPAN_PX, 0.55 * support_bottom))
        aspect_score = min(1.0, aspect / 4.0)
        verticality = max(0.0, 1.0 - abs(slope_value) / DEFAULT_DARK_BLOCK_MAX_SLOPE)
        reach_score = max(
            0.0,
            1.0 - reach_gap / DEFAULT_DARK_BLOCK_CONTACT_TOLERANCE_PX,
        )
        geometry_score = (
            0.30 * continuity
            + 0.25 * span_score
            + 0.20 * verticality
            + 0.15 * aspect_score
            + 0.10 * reach_score
        )
        strip = {
            "a": slope_value,
            "b": intercept_value,
            "support": continuity,
            "y_min": y_min,
            "y_max": max(y_max, contact_y) if not reasons else y_max,
            "support_y_max": y_max,
            "width": block_width,
            "span": span,
            "continuity": continuity,
            "aspect": aspect,
            "reach_gap": reach_gap,
            "axis_x": axis_x,
            "geometry_score": geometry_score,
            "kind": "single",
            "source": "dark_block",
        }
        if reasons:
            result["rejections"].append(
                {"x": axis_x, "width": block_width, "reasons": reasons}
            )
        else:
            strips.append(strip)

    strips.sort(key=lambda strip: strip["axis_x"])
    result["strips"] = strips
    if not strips:
        return result

    compatible_pairs: list[dict[str, Any]] = []
    pair_rejections: list[dict[str, Any]] = []
    for index in range(len(strips) - 1):
        left, right = strips[index], strips[index + 1]
        gap = right["axis_x"] - left["axis_x"]
        overlap = max(
            0.0,
            min(left["support_y_max"], right["support_y_max"])
            - max(left["y_min"], right["y_min"])
            + 1.0,
        )
        overlap_ratio = overlap / max(1.0, min(left["span"], right["span"]))
        reasons: list[str] = []
        if not 3.0 <= gap <= DEFAULT_DARK_BLOCK_PAIR_MAX_GAP_PX:
            reasons.append(
                f"separación {gap:.1f}px fuera de [3, {DEFAULT_DARK_BLOCK_PAIR_MAX_GAP_PX:.0f}]"
            )
        if abs(left["a"] - right["a"]) > DEFAULT_DARK_BLOCK_PAIR_SLOPE_TOLERANCE:
            reasons.append("pendientes incompatibles")
        if overlap_ratio < 0.60:
            reasons.append(f"solapamiento vertical {overlap_ratio:.3f} < 0.600")
        if reasons:
            pair_rejections.append({"left": index, "right": index + 1, "reasons": reasons})
            continue

        pair_a = 0.5 * (left["a"] + right["a"])
        pair_b = 0.5 * (left["b"] + right["b"])
        compatible_pairs.append(
            {
                "a": pair_a,
                "b": pair_b,
                "support": min(left["support"], right["support"]),
                "y_min": max(left["y_min"], right["y_min"]),
                "y_max": contact_y,
                "support_y_max": min(
                    left["support_y_max"], right["support_y_max"]
                ),
                "width": gap,
                "span": overlap,
                "continuity": min(left["continuity"], right["continuity"]),
                "aspect": overlap / max(1.0, gap),
                "reach_gap": max(left["reach_gap"], right["reach_gap"]),
                "axis_x": pair_a * contact_y + pair_b,
                "geometry_score": min(
                    1.0,
                    0.5 * (left["geometry_score"] + right["geometry_score"]) + 0.08,
                ),
                "kind": "pair",
                "members": (index, index + 1),
                "source": "dark_block",
            }
        )

    result["pairs"] = {
        "compatible": compatible_pairs,
        "rejections": pair_rejections,
    }
    paired_members: set[int] = set()
    selected_pairs: list[dict[str, Any]] = []
    for pair in sorted(
        compatible_pairs,
        key=lambda candidate: candidate["geometry_score"],
        reverse=True,
    ):
        left_index, right_index = pair["members"]
        if left_index in paired_members or right_index in paired_members:
            continue
        paired_members.update((left_index, right_index))
        selected_pairs.append(pair)

    candidates = list(selected_pairs)
    candidates.extend(
        strip for index, strip in enumerate(strips) if index not in paired_members
    )

    scored: list[dict[str, Any]] = []
    search_width = max(1.0, contact_x_bounds[1] - contact_x_bounds[0])
    for candidate in candidates:
        center_distance = abs(candidate["axis_x"] - target_x)
        center_score = max(0.0, 1.0 - center_distance / search_width)
        candidate["axis_distance"] = center_distance
        candidate["axis_score"] = candidate["geometry_score"] + 0.04 * center_score
        scored.append(candidate)

    result["candidates"] = scored
    if not scored:
        result["reason"] = "candidatos geométricos rechazados por continuidad temporal"
        return result

    selected = max(scored, key=lambda candidate: candidate["axis_score"])
    result.update(
        {
            "state": "VALID",
            "reason": f"perfil oscuro vertical {selected['kind']} seleccionado",
            "selected": selected,
        }
    )
    return result


class _ContactTracker:
    def __init__(self, *, max_misses: int = 4) -> None:
        self.max_misses = max_misses
        self.reset()

    def reset(self) -> None:
        self.x: float | None = None
        self.velocity = 0.0
        self.slope = 0.0
        self.width = 0.0
        self.misses = 0
        self.tentative: dict[str, Any] | None = None
        self.tentative_count = 0

    def predicted_x(self) -> float | None:
        return None if self.x is None else self.x + self.velocity

    def select(
        self,
        candidates: list[dict[str, Any]],
        *,
        gate_px: float,
    ) -> tuple[dict[str, Any] | None, str]:
        if not candidates:
            self.tentative = None
            self.tentative_count = 0
            self.misses += 1
            if self.x is not None and self.misses > self.max_misses:
                self.reset()
            return None, "predicted" if self.x is not None else "lost"

        if self.x is None:
            selected = max(candidates, key=lambda item: item["score"])
            if self.tentative is None:
                self.tentative = selected
                self.tentative_count = 1
                return None, "tentative"
            consistent = (
                abs(selected["contact_x"] - self.tentative["contact_x"]) <= gate_px
                and abs(selected["slope"] - self.tentative["slope"]) <= 0.10
                and abs(
                    math.log(
                        max(1.0, selected["width"])
                        / max(1.0, self.tentative["width"])
                    )
                )
                <= 0.35
            )
            if not consistent:
                self.tentative = selected
                self.tentative_count = 1
                return None, "tentative"
            self.tentative_count += 1
            self.x = selected["contact_x"]
            self.slope = selected["slope"]
            self.width = selected["width"]
            self.misses = 0
            self.tentative = None
            self.tentative_count = 0
            return selected, "detected"

        prediction = self.x + self.velocity
        gated = [
            candidate
            for candidate in candidates
            if abs(candidate["contact_x"] - prediction) <= gate_px
        ]
        if not gated:
            self.x = prediction
            self.misses += 1
            if self.misses > self.max_misses:
                self.reset()
                return None, "lost"
            return None, "predicted"

        selected = max(
            gated,
            key=lambda item: item["score"]
            - 0.30 * abs(item["contact_x"] - prediction) / gate_px
            - 0.20 * abs(item["slope"] - self.slope) / 0.10
            - 0.20 * abs(math.log(max(1.0, item["width"]) / max(1.0, self.width))),
        )
        residual = selected["contact_x"] - prediction
        self.x = prediction + 0.70 * residual
        self.velocity += 0.15 * residual
        self.slope = selected["slope"]
        self.width = selected["width"]
        self.misses = 0
        return selected, "detected"


class _UpperLineCache:
    def __init__(self, *, max_predictions: int = 4, history_size: int = 120) -> None:
        self.max_predictions = max_predictions
        self.history_size = history_size
        self.reset()

    def reset(self) -> None:
        self.points: list[tuple[int, int]] | None = None
        self.velocity_y = 0.0
        self.misses = 0
        self.edge_history: list[tuple[int, int]] = []

    @staticmethod
    def _median(values: list[int]) -> float:
        ordered = sorted(values)
        return float(ordered[len(ordered) // 2])

    @staticmethod
    def _mean_y(points: list[tuple[int, int]]) -> float:
        return sum(point[1] for point in points) / max(1, len(points))

    def bounds(self) -> tuple[float, float] | None:
        if not self.edge_history:
            return None
        return (
            self._median([bounds[0] for bounds in self.edge_history]),
            self._median([bounds[1] for bounds in self.edge_history]),
        )

    def update(self, points: list[tuple[int, int]]) -> bool:
        stable = self.bounds()
        consistent = self.points is None or (
            stable is not None
            and abs(points[0][0] - stable[0]) <= 16
            and abs(points[-1][0] - stable[1]) <= 16
            and abs(self._mean_y(points) - self._mean_y(self.points)) <= 8
        )
        if not consistent:
            return False
        if self.points is not None:
            delta = self._mean_y(points) - self._mean_y(self.points)
            self.velocity_y = 0.5 * self.velocity_y + 0.5 * delta
        self.points = list(points)
        self.edge_history.append((points[0][0], points[-1][0]))
        self.edge_history = self.edge_history[-self.history_size :]
        self.misses = 0
        return True

    def predict(self) -> list[tuple[int, int]] | None:
        if self.points is None or self.misses >= self.max_predictions:
            return None
        self.misses += 1
        shift = self.velocity_y * self.misses
        return [(x, round(y + shift)) for x, y in self.points]


def _build_masks(image: Any, kornia: Any, torch: Any) -> tuple[Any, Any, Any]:
    pixels = image.float()
    if not image.is_floating_point():
        pixels = pixels / 255.0
    else:
        pixels = pixels.clamp(0.0, 1.0)
    gray = kornia.color.rgb_to_grayscale(pixels)
    inverted = 1.0 - gray
    contrast = kornia.enhance.adjust_contrast(inverted, 1.5)
    raw = (contrast > 0.75).float()
    blurred = kornia.filters.gaussian_blur2d(raw, (9, 9), (2.5, 2.5))
    merged = (blurred > 0.35).float()
    closed = kornia.morphology.closing(
        merged,
        torch.ones((11, 5), device=image.device, dtype=merged.dtype),
    )
    opened = kornia.morphology.opening(
        closed,
        torch.ones((3, 3), device=image.device, dtype=closed.dtype),
    )
    return gray[0, 0], raw[0, 0], opened[0, 0]


def _detect_upper_band(
    raw_mask: Any,
    functional: Any,
    torch: Any,
    *,
    y_bounds: tuple[int, int],
    minimum_run_px: int,
    minimum_band_height_px: int,
) -> tuple[int, int] | None:
    y_start = max(0, y_bounds[0])
    y_end = min(int(raw_mask.shape[0]), y_bounds[1])
    mask = raw_mask[y_start:y_end] >= 0.5
    padded = functional.pad(mask, (1, 1), value=False)
    transitions = padded[:, 1:].to(torch.int8) - padded[:, :-1].to(torch.int8)
    positions = torch.arange(transitions.shape[1], device=raw_mask.device).float()
    starts = transitions == 1
    ends = transitions == -1
    start_positions = torch.where(
        starts,
        positions[None],
        torch.full_like(transitions, -1, dtype=torch.float32),
    ).cummax(dim=1).values
    lengths = torch.where(
        ends,
        positions[None] - start_positions,
        torch.zeros_like(start_positions),
    )
    eligible = torch.where(lengths.max(dim=1).values >= minimum_run_px)[0]
    rows = eligible.detach().to("cpu").tolist()
    if not rows:
        return None
    groups: list[list[int]] = []
    for row in rows:
        if groups and row == groups[-1][-1] + 1:
            groups[-1].append(row)
        else:
            groups.append([row])
    for group in groups:
        if len(group) >= minimum_band_height_px:
            return y_start + group[0], y_start + group[-1]
    return None


def _track_band_top(
    raw_mask: Any,
    *,
    expected_y: float,
    tolerance_px: int = 4,
    minimum_thickness_px: int = 12,
    max_gap_px: int = 8,
) -> list[tuple[int, int]]:
    full_height, full_width = int(raw_mask.shape[0]), int(raw_mask.shape[1])
    row_start = max(0, round(expected_y) - 60)
    row_end = min(full_height, round(expected_y) + 60 + minimum_thickness_px)
    field = raw_mask[row_start:row_end].detach().to("cpu").tolist()
    height = len(field)
    start_column = full_width // 2

    def top_at(column: int, expected: int) -> int | None:
        low = max(0, expected - tolerance_px)
        high = min(height, expected + tolerance_px + 1)
        candidates: list[int] = []
        for row in range(low, high):
            if field[row][column] < 0.5:
                continue
            cursor = row
            while cursor < height and field[cursor][column] >= 0.5:
                cursor += 1
            if cursor - row >= minimum_thickness_px:
                candidates.append(row)
        return min(candidates, key=lambda row: abs(row - expected)) if candidates else None

    start_row = top_at(start_column, round(expected_y) - row_start)
    if start_row is None:
        return []

    def track(step: int) -> list[tuple[int, int]]:
        points: list[tuple[int, int]] = []
        current_row = start_row
        history = [start_row]
        gaps = 0
        column = start_column + step
        while 0 <= column < full_width:
            candidate = top_at(column, current_row)
            if candidate is None:
                gaps += 1
                if gaps > max_gap_px:
                    break
                column += step
                continue
            if abs(candidate - current_row) > 2:
                break
            current_row = candidate
            gaps = 0
            history.append(current_row)
            if len(history) > 8 and abs(current_row - history[-9]) > 3:
                break
            points.append((column, current_row + row_start))
            column += step
        return points

    return list(reversed(track(-1))) + [
        (start_column, start_row + row_start)
    ] + track(1)


def _straight_extent_from_blocks(
    raw_mask: Any,
    line_points: list[tuple[int, int]],
) -> tuple[list[tuple[int, int]], dict[str, Any]]:
    if len(line_points) < 40:
        return line_points, {"blocks_detected": False}
    row_start = max(0, min(y for _, y in line_points) - 2)
    row_end = min(int(raw_mask.shape[0]), max(y for _, y in line_points) + 120)
    column_start, column_end = line_points[0][0], line_points[-1][0]
    field = raw_mask[row_start:row_end, column_start : column_end + 1]
    thickness: list[int] = []
    for column, row in line_points:
        cursor = row - row_start
        local_column = column - column_start
        while cursor < int(field.shape[0]) and float(field[cursor, local_column]) >= 0.5:
            cursor += 1
        thickness.append(cursor - (row - row_start))

    def median(values: list[int]) -> float:
        ordered = sorted(values)
        middle = len(ordered) // 2
        return float(ordered[middle]) if len(ordered) % 2 else 0.5 * (
            ordered[middle - 1] + ordered[middle]
        )

    count = len(thickness)
    baseline = median(thickness[count // 4 : max(count // 4 + 1, 3 * count // 4)])
    threshold = max(1.30 * baseline, baseline + 10.0)
    smoothed = [
        median(thickness[max(0, index - 2) : min(count, index + 3)])
        for index in range(count)
    ]
    quarter = max(8, count // 4)
    left_high = [index for index in range(quarter) if smoothed[index] > threshold]
    right_high = [
        index for index in range(count - quarter, count) if smoothed[index] > threshold
    ]
    if len(left_high) < 3 or len(right_high) < 3:
        return line_points, {"blocks_detected": False, "baseline_thickness": baseline}
    outer_start, outer_end = min(left_high), max(right_high)
    if outer_end - outer_start < 40:
        return line_points, {"blocks_detected": False, "baseline_thickness": baseline}
    return line_points[outer_start : outer_end + 1], {
        "blocks_detected": True,
        "baseline_thickness": baseline,
        "block_threshold": threshold,
        "left_outer_x": line_points[outer_start][0],
        "right_outer_x": line_points[outer_end][0],
    }


class KorniaMaskFirstDetector:
    """Detect the rigid 120 cm bar first, then track its contact profile.

    Prototipo **legacy**: heurístico y sin validar contra una cámara real.
    ``algorithm_version`` dice la verdad sobre qué es esto, para que nadie lo
    confunda con la versión canónica v16.1.
    """

    name = "kornia-mask-first"
    validated = False
    uses_full_frame = True
    algorithm_version = "legacy-prototype"

    def __init__(
        self,
        *,
        span_mm: float = 1200.0,
        y_bounds: tuple[int, int] = (140, 285),
        minimum_run_px: int = 250,
        minimum_band_height_px: int = 20,
        max_track_mask_fraction: float = 0.35,
    ) -> None:
        self.span_mm = float(span_mm)
        self.y_bounds = y_bounds
        self.minimum_run_px = int(minimum_run_px)
        self.minimum_band_height_px = int(minimum_band_height_px)
        self.max_track_mask_fraction = float(max_track_mask_fraction)
        self._line_cache = _UpperLineCache()
        self._contact_tracker = _ContactTracker()
        self.last_diagnostics: dict[str, Any] = {}

    def reset(self) -> None:
        self._line_cache.reset()
        self._contact_tracker.reset()

    def detect(self, image: Any) -> Detection:
        try:
            import kornia
            import torch
            import torch.nn.functional as F
        except ImportError as exc:  # pragma: no cover
            raise ProcessingBackendUnavailableError(
                "Kornia no está instalado: el procesamiento necesita kornia."
            ) from exc
        if image.dim() == 3:
            image = image.unsqueeze(0)
        gray, raw_mask, track_mask = _build_masks(image, kornia, torch)
        band = _detect_upper_band(
            raw_mask,
            F,
            torch,
            y_bounds=self.y_bounds,
            minimum_run_px=self.minimum_run_px,
            minimum_band_height_px=self.minimum_band_height_px,
        )
        proposed_bounds = None
        edge_delta = None
        block_info: dict[str, Any] = {}
        line_points: list[tuple[int, int]] = []
        line_state = "unavailable"
        geometry_reason = "band_unavailable"
        if band is not None:
            tracked = _track_band_top(raw_mask, expected_y=float(band[0]))
            straight, block_info = _straight_extent_from_blocks(raw_mask, tracked)
            if straight and block_info.get("blocks_detected"):
                proposed_bounds = (float(straight[0][0]), float(straight[-1][0]))
                stable_before = self._line_cache.bounds()
                if stable_before is not None:
                    edge_delta = max(
                        abs(proposed_bounds[0] - stable_before[0]),
                        abs(proposed_bounds[1] - stable_before[1]),
                    )
                if self._line_cache.update(straight):
                    line_points = straight
                    line_state = "detected"
                    geometry_reason = "accepted"
                else:
                    geometry_reason = "temporal_geometry_outlier"
            elif tracked:
                geometry_reason = "outer_blocks_unavailable"
            else:
                geometry_reason = "track_unavailable"
        if not line_points:
            predicted = self._line_cache.predict()
            if predicted:
                line_points = predicted
                line_state = "predicted"
        stable_bounds = self._line_cache.bounds() if line_points else None
        tracking_state = "line_unavailable"
        dark_block: dict[str, Any] = {}
        selected = None
        candidates: list[dict[str, Any]] = []
        contact_y = None
        track_fraction = None
        if line_points and stable_bounds is not None:
            contact_y = sum(y for _, y in line_points) / len(line_points)
            track_bottom = min(int(track_mask.shape[0]), round(max(y for _, y in line_points) + 1))
            track_fraction = float(track_mask[:track_bottom].mean().item())
            if track_fraction <= self.max_track_mask_fraction:
                dark_block = _dark_block_axis(
                    gray[:track_bottom],
                    contact_y=contact_y,
                    strip_y_top=min(y for _, y in line_points),
                    target_x=0.5 * (stable_bounds[0] + stable_bounds[1]),
                    contact_x_bounds=stable_bounds,
                )
                for item in dark_block.get("candidates", []):
                    candidates.append(
                        {
                            "contact_x": float(item["axis_x"]),
                            "slope": float(item["a"]),
                            "width": float(item["width"]),
                            "score": float(item["axis_score"]),
                            "source": item,
                        }
                    )
                selected, tracking_state = self._contact_tracker.select(
                    candidates,
                    gate_px=max(8.0, 0.02 * (stable_bounds[1] - stable_bounds[0])),
                )
            else:
                self._contact_tracker.select([], gate_px=8.0)
                tracking_state = "mask_clutter"
        else:
            self._contact_tracker.select([], gate_px=8.0)
        contact = None
        lines: list[LineSegment] = []
        work_axis = None
        confidence = 0.0
        if line_points and stable_bounds is not None and contact_y is not None:
            work_axis = LineSegment(stable_bounds[0], contact_y, stable_bounds[1], contact_y)
            lines.append(work_axis)
        if selected is not None and contact_y is not None:
            contact = (selected["contact_x"], contact_y)
            source = selected["source"]
            lines.append(
                LineSegment(
                    source["a"] * source["y_min"] + source["b"],
                    source["y_min"],
                    selected["contact_x"],
                    contact_y,
                )
            )
            confidence = max(0.0, min(1.0, selected["score"]))
        notes = (
            "contacto mask-first medido"
            if contact is not None
            else f"sin contacto medido: línea={line_state}, seguimiento={tracking_state}"
        )
        self.last_diagnostics = {
            "line_state": line_state,
            "line_geometry_reason": geometry_reason,
            "proposed_outer_x_bounds": proposed_bounds,
            "stable_outer_x_bounds": stable_bounds,
            "proposed_edge_delta_px": edge_delta,
            "block_info": block_info,
            "track_mask_fraction": track_fraction,
            "tracking_state": tracking_state,
            "candidate_count": len(candidates),
            "dark_block": dark_block,
            "contact": contact,
        }
        return Detection(
            lines=tuple(lines),
            keypoints=(contact,) if contact is not None else (),
            confidence=confidence,
            notes=notes,
            contact_point=contact,
            work_axis=work_axis,
            work_axis_span_mm=self.span_mm if work_axis is not None else None,
        )


__all__ = ["KorniaMaskFirstDetector"]
