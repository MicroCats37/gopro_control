"""Mask-first pantograph contact detector with rigid upper-bar tracking."""

from __future__ import annotations

import math
from typing import Any

from services.pantograph_worker.double_edge import KorniaDoubleEdgeDetector
from services.pantograph_worker.geometry import LineSegment
from services.pantograph_worker.processing import (
    Detection,
    ProcessingBackendUnavailableError,
)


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
    """Detect the rigid 120 cm bar first, then track its contact profile."""

    name = "kornia-mask-first"
    validated = False
    uses_full_frame = True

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
        self._profile_detector = KorniaDoubleEdgeDetector(profile_gradient_threshold=1.0)
        self.last_diagnostics: dict[str, Any] = {}

    def reset(self) -> None:
        self._line_cache.reset()
        self._contact_tracker.reset()
        self._profile_detector.reset()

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
                dark_block = self._profile_detector._dark_block_axis(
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
