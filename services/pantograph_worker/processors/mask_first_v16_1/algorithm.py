"""Canonical mask-first v16.1: the ported algorithm.

Ported from the experiment that defined the canonical path
(``mask_first_catenary_experiment.py``, recorded in ``provenance.json``).
The port keeps the algorithmic path intact: mask with ``height_limit=420``,
slope bank, proposal runs, corridor sampling, robust fit, rigid upper-line
cache with its 120-observation rolling median, and a contact tracker that is
**separate** from the line cache.

The module is self-contained: it imports no other algorithm, neither
publicly nor privately. Torch and Kornia are imported lazily, so the
package can be loaded (and audited) without them.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from services.pantograph_worker.contracts import Detection
from services.pantograph_worker.geometry import LineSegment

#: Versión canónica del algoritmo. La declara la procedencia, no el código.
ALGORITHM_VERSION = "16.1"

#: Altura máxima que se mira al construir las máscaras: por encima hay
#: estructura que no es el pantógrafo.
DEFAULT_HEIGHT_LIMIT = 420

#: Banda vertical donde se busca el hierro superior (y1, y2).
DEFAULT_BAND_BOUNDS = (140, 285)

#: Longitud física del hierro superior, en centímetros.
PANTOGRAPH_LENGTH_CM = 120.0

PROVENANCE_FILENAME = "provenance.json"


@dataclass(frozen=True)
class GeometryConfig:
    """Parámetros geométricos del camino canónico."""

    slopes: tuple[float, ...] = (
        -0.30,
        -0.20,
        -0.10,
        0.0,
        0.10,
        0.20,
        0.30,
    )
    max_runs_per_slope: int = 4
    max_run_slots: int = 16
    corridor_half_width: int = 48
    contact_band_rows: int = 12
    proposal_min_support: float = 0.14
    proposal_min_contact_support: float = 0.45
    min_width_px: float = 24.0
    max_width_px: float = 90.0
    min_span_px: float = 40.0
    min_continuity: float = 0.62
    max_width_mad_ratio: float = 0.65
    max_slope: float = 0.35
    min_aspect: float = 1.50
    max_fit_residual_px: float = 8.0
    max_hypotheses: int = 5
    max_track_mask_fraction: float = 0.35


@dataclass(frozen=True)
class Candidate:
    """Una hipótesis de contacto con su geometría y su veredicto."""

    contact_x: float
    contact_y: float
    slope: float
    intercept: float
    span: float
    continuity: float
    median_width: float
    width_mad: float
    fit_residual: float
    contact_support: float
    score: float
    accepted: bool
    reasons: tuple[str, ...]
    kind: str = "single"
    members: tuple[int, ...] = ()


class AlphaBetaTracker:
    """Rastreador del contacto: acquired, predicted, lost."""

    def __init__(self, *, gate_px: float = 24.0, max_misses: int = 4) -> None:
        self.gate_px = gate_px
        self.max_misses = max_misses
        self.x: float | None = None
        self.velocity = 0.0
        self.slope = 0.0
        self.width = 0.0
        self.misses = 0
        self.tentative: Candidate | None = None
        self.tentative_count = 0

    def reset(self) -> None:
        """Olvida el contacto. Idempotente."""

        self._forget()

    def _forget(self) -> None:
        self.x = None
        self.velocity = 0.0
        self.slope = 0.0
        self.width = 0.0
        self.misses = 0
        self.tentative = None
        self.tentative_count = 0

    def predicted_x(self) -> float | None:
        if self.x is None:
            return None
        return self.x + self.velocity

    def _acquire(
        self,
        candidates: list[Candidate],
        gate_px: float,
    ) -> tuple[Candidate | None, str]:
        selected = max(candidates, key=lambda candidate: candidate.score)
        if self.tentative is None:
            self.tentative = selected
            self.tentative_count = 1
            return None, "tentative"
        consistent = (
            abs(selected.contact_x - self.tentative.contact_x) <= gate_px
            and abs(selected.slope - self.tentative.slope) <= 0.10
            and abs(math.log(selected.median_width / self.tentative.median_width))
            <= 0.35
        )
        if not consistent:
            self.tentative = selected
            self.tentative_count = 1
            return None, "tentative"
        self.tentative_count += 1
        if self.tentative_count < 2:
            return None, "tentative"
        self.x = selected.contact_x
        self.velocity = 0.0
        self.slope = selected.slope
        self.width = selected.median_width
        self.misses = 0
        self.tentative = None
        self.tentative_count = 0
        return selected, "detected"

    def select(
        self,
        candidates: list[Candidate],
        *,
        max_jump_px: float | None = None,
    ) -> tuple[Candidate | None, str]:
        gate_px = max(1.0, float(max_jump_px or self.gate_px))
        if not candidates:
            self.tentative = None
            self.tentative_count = 0
            self.misses += 1
            if self.x is not None and self.misses > self.max_misses:
                self._forget()
            return None, "predicted" if self.x is not None else "lost"

        if self.x is None:
            return self._acquire(candidates, gate_px)

        prediction = self.x + self.velocity
        gated = [
            candidate
            for candidate in candidates
            if abs(candidate.contact_x - prediction) <= gate_px
        ]
        if not gated:
            self.x = prediction
            self.misses += 1
            if self.misses > self.max_misses:
                self._forget()
                return None, "lost"
            return None, "predicted"

        selected = max(
            gated,
            key=lambda candidate: candidate.score
            - 0.30 * abs(candidate.contact_x - prediction) / gate_px
            - 0.20 * abs(candidate.slope - self.slope) / 0.10
            - 0.20 * abs(math.log(candidate.median_width / max(1.0, self.width))),
        )
        residual = selected.contact_x - prediction
        self.x = prediction + 0.70 * residual
        self.velocity = self.velocity + 0.15 * residual
        self.slope = selected.slope
        self.width = selected.median_width
        self.misses = 0
        return selected, "detected"


def _mean_y(points: list[tuple[int, int]]) -> float:
    """Altura media de una polilínea."""

    return sum(point[1] for point in points) / max(1, len(points))


class UpperLineCache:
    """Caché corta de la geometría estable del hierro superior.

    Los bordes exteriores se guardan como una mediana móvil de las últimas
    120 observaciones: así una oclusión puntual no cambia la escala.
    """

    def __init__(self, *, max_misses: int = 4) -> None:
        self.max_misses = max_misses
        self.points: list[tuple[int, int]] | None = None
        self.velocity_y = 0.0
        self.misses = 0
        self.candidate_points: list[tuple[int, int]] | None = None
        self.candidate_count = 0
        self.edge_history: list[tuple[int, int]] = []

    def reset(self) -> None:
        """Olvida la geometría estable. Idempotente."""

        self.points = None
        self.velocity_y = 0.0
        self.misses = 0
        self.candidate_points = None
        self.candidate_count = 0
        self.edge_history = []

    def _consistent(
        self,
        left: list[tuple[int, int]],
        right: list[tuple[int, int]],
    ) -> bool:
        if self.edge_history:
            ordered_left = sorted(bounds[0] for bounds in self.edge_history)
            ordered_right = sorted(bounds[1] for bounds in self.edge_history)
            middle = len(self.edge_history) // 2
            reference_left = ordered_left[middle]
            reference_right = ordered_right[middle]
        else:
            reference_left = right[0][0]
            reference_right = right[-1][0]
        return (
            abs(left[0][0] - reference_left) <= 16
            and abs(left[-1][0] - reference_right) <= 16
            and abs(_mean_y(left) - _mean_y(right))
            <= 8
        )

    def _accept(self, points: list[tuple[int, int]]) -> None:
        if self.points is not None:
            delta = _mean_y(points) - _mean_y(self.points)
            self.velocity_y = 0.5 * self.velocity_y + 0.5 * delta
        self.points = list(points)
        self.edge_history.append((points[0][0], points[-1][0]))
        self.edge_history = self.edge_history[-120:]
        self.misses = 0
        self.candidate_points = None
        self.candidate_count = 0

    def bounds(self) -> tuple[float, float] | None:
        if not self.edge_history:
            return None
        ordered_left = sorted(bounds[0] for bounds in self.edge_history)
        ordered_right = sorted(bounds[1] for bounds in self.edge_history)
        middle = len(self.edge_history) // 2
        return float(ordered_left[middle]), float(ordered_right[middle])

    def update(self, points: list[tuple[int, int]]) -> bool:
        if self.points is None or self._consistent(points, self.points):
            self._accept(points)
            return True
        if self.candidate_points is not None and self._consistent(
            points, self.candidate_points
        ):
            self.candidate_count += 1
        else:
            self.candidate_points = list(points)
            self.candidate_count = 1
        return False

    def predict(self) -> list[tuple[int, int]] | None:
        if self.points is None or self.misses >= self.max_misses:
            return None
        self.misses += 1
        shift = self.velocity_y * self.misses
        return [(point[0], int(round(point[1] + shift))) for point in self.points]


def _masked_median(values: Any, valid: Any) -> Any:
    """Mediana de cada columna, ignorando los valores no válidos."""

    import torch  # noqa: PLC0415 - import opcional y perezoso

    count = valid.sum(dim=1)
    ordered = torch.sort(
        torch.where(valid, values, torch.full_like(values, float("inf"))),
        dim=1,
    ).values
    index = ((count - 1).clamp_min(0) // 2).unsqueeze(1)
    median = ordered.gather(1, index).squeeze(1)
    return torch.where(count > 0, median, torch.zeros_like(median))


def build_masks(
    image: Any,
    *,
    height_limit: int | None = None,
) -> tuple[Any, Any]:
    """Máscara bruta y máscara de seguimiento.

    ``height_limit`` recorta la imagen por arriba: por encima del límite hay
    estructura que no es el pantógrafo y sólo añadiría ruido.
    """

    import kornia  # noqa: PLC0415 - import opcional y perezoso
    import torch  # noqa: PLC0415 - import opcional y perezoso

    if height_limit is not None:
        image = image[:, : max(1, min(int(height_limit), int(image.shape[1])))]
    pixels = image.unsqueeze(0).float() / 255.0
    gray = kornia.color.rgb_to_grayscale(pixels)
    inverted = 1.0 - gray
    contrast = kornia.enhance.adjust_contrast(inverted, 1.5)
    raw = (contrast > 0.75).float()
    blurred = kornia.filters.gaussian_blur2d(raw, (9, 9), (2.5, 2.5))
    merged = (blurred > 0.35).float()
    close_kernel = torch.ones((11, 5), device=image.device, dtype=merged.dtype)
    closed = kornia.morphology.closing(merged, close_kernel)
    open_kernel = torch.ones((3, 3), device=image.device, dtype=closed.dtype)
    opened = kornia.morphology.opening(closed, open_kernel)
    return raw[0, 0], opened[0, 0]


def detect_upper_band(
    raw_mask: Any,
    *,
    y_bounds: tuple[int, int],
    minimum_run_px: int = 250,
    minimum_band_height_px: int = 20,
) -> tuple[int, int] | None:
    """Banda vertical del hierro superior, si la hay."""

    import torch  # noqa: PLC0415 - import opcional y perezoso
    import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso

    y_start = max(0, int(y_bounds[0]))
    y_end = min(int(raw_mask.shape[0]), int(y_bounds[1]))
    mask = raw_mask[y_start:y_end] >= 0.5
    padded = F.pad(mask, (1, 1), value=False)
    transitions = padded[:, 1:].to(torch.int8) - padded[:, :-1].to(torch.int8)
    positions = torch.arange(
        transitions.shape[1], device=raw_mask.device, dtype=torch.float32
    )
    starts = transitions == 1
    ends = transitions == -1
    start_positions = torch.where(
        starts,
        positions[None, :],
        torch.full_like(transitions, -1, dtype=torch.float32),
    ).cummax(dim=1).values
    lengths = torch.where(
        ends,
        positions[None, :] - start_positions,
        torch.zeros_like(start_positions),
    )
    longest = lengths.max(dim=1).values
    eligible = torch.where(longest >= minimum_run_px)[0].to("cpu").tolist()
    if not eligible:
        return None

    groups: list[list[int]] = []
    for row_index in eligible:
        if groups and row_index == groups[-1][-1] + 1:
            groups[-1].append(row_index)
        else:
            groups.append([row_index])
    for group in groups:
        if len(group) >= minimum_band_height_px:
            return y_start + group[0], y_start + group[-1]
    return None


def track_band_top(
    raw_mask: Any,
    *,
    expected_y: float,
    x_bounds: tuple[int, int],
    tolerance_px: int = 4,
    minimum_thickness_px: int = 12,
    max_gap_px: int = 8,
) -> list[tuple[int, int]]:
    """Sigue el borde superior de la banda hacia los dos lados."""

    full_height = int(raw_mask.shape[0])
    row_start = max(0, int(round(expected_y)) - 60)
    row_end = min(full_height, int(round(expected_y)) + 60 + minimum_thickness_px)
    field = raw_mask[row_start:row_end].detach().to("cpu").tolist()
    height = len(field)
    width = len(field[0])
    x_start = max(0, int(x_bounds[0]))
    x_end = min(width - 1, int(x_bounds[1]))
    start_column = (x_start + x_end) // 2

    def top_at(column: int, expected: int) -> int | None:
        low = max(0, expected - tolerance_px)
        high = min(height, expected + tolerance_px + 1)
        candidates: list[int] = []
        for row in range(low, high):
            if field[row][column] < 0.5:
                continue
            run = 0
            cursor = row
            while cursor < height and field[cursor][column] >= 0.5:
                run += 1
                cursor += 1
            if run >= minimum_thickness_px:
                candidates.append(row)
        if not candidates:
            return None
        return min(candidates, key=lambda row: abs(row - expected))

    start_row = top_at(start_column, int(round(expected_y)) - row_start)
    if start_row is None:
        return []

    def track(step: int) -> list[tuple[int, int]]:
        points: list[tuple[int, int]] = []
        current_row = start_row
        history = [start_row]
        gaps = 0
        column = start_column + step
        while x_start <= column <= x_end:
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

    left = list(reversed(track(-1)))
    right = track(1)
    return left + [(start_column, start_row + row_start)] + right


def straight_extent_from_blocks(
    raw_mask: Any,
    line_points: list[tuple[int, int]],
) -> tuple[list[tuple[int, int]], dict[str, float | int | bool]]:
    """Recorta la línea a los bloques exteriores (los Support del hierro)."""

    if len(line_points) < 40:
        return line_points, {"blocks_detected": False}

    row_start = max(0, min(point[1] for point in line_points) - 2)
    row_end = min(
        int(raw_mask.shape[0]),
        max(point[1] for point in line_points) + 120,
    )
    column_start = max(0, line_points[0][0])
    column_end = min(int(raw_mask.shape[1]) - 1, line_points[-1][0])
    field = raw_mask[
        row_start:row_end,
        column_start : column_end + 1,
    ].detach().to("cpu").tolist()
    height = len(field)
    thickness: list[int] = []
    for column, row in line_points:
        run = 0
        cursor = row - row_start
        local_column = column - column_start
        while cursor < height and field[cursor][local_column] >= 0.5:
            run += 1
            cursor += 1
        thickness.append(run)

    def median(values: list[int]) -> float:
        ordered = sorted(values)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return float(ordered[middle])
        return 0.5 * (ordered[middle - 1] + ordered[middle])

    count = len(thickness)
    central = thickness[count // 4 : max(count // 4 + 1, 3 * count // 4)]
    baseline = median(central)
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
    left_block = len(left_high) >= 3
    right_block = len(right_high) >= 3
    outer_start = min(left_high) if left_block else 0
    outer_end = max(right_high) if right_block else count - 1
    inner_start = max(left_high) + 1 if left_block else 0
    inner_end = min(right_high) - 1 if right_block else count - 1
    if outer_end - outer_start < 40:
        return line_points, {
            "blocks_detected": False,
            "baseline_thickness": baseline,
            "block_threshold": threshold,
        }
    return line_points[outer_start : outer_end + 1], {
        "blocks_detected": bool(left_block and right_block),
        "baseline_thickness": baseline,
        "block_threshold": threshold,
        "left_outer_x": line_points[outer_start][0],
        "right_outer_x": line_points[outer_end][0],
        "left_inner_x": line_points[inner_start][0],
        "right_inner_x": line_points[inner_end][0],
    }


def shear_bank(
    mask: Any,
    slopes: Any,
    *,
    contact_y: float,
) -> Any:
    """Banco de máscaras cizalladas, una por pendiente."""

    import torch  # noqa: PLC0415 - import opcional y perezoso
    import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso

    height, width = mask.shape
    rows = torch.arange(height, device=mask.device, dtype=torch.float32)
    columns = torch.arange(width, device=mask.device, dtype=torch.float32)
    sample_x = columns[None, None, :] + slopes[:, None, None] * (
        rows[None, :, None] - contact_y
    )
    sample_y = rows[None, :, None].expand(slopes.numel(), height, width)
    normalized_x = 2.0 * sample_x / max(1, width - 1) - 1.0
    normalized_y = 2.0 * sample_y / max(1, height - 1) - 1.0
    grid = torch.stack((normalized_x, normalized_y), dim=-1)
    source = mask[None, None].expand(slopes.numel(), 1, height, width)
    return F.grid_sample(
        source,
        grid,
        mode="nearest",
        padding_mode="zeros",
        align_corners=True,
    )[:, 0]


def proposal_runs(
    track_bank: Any,
    config: GeometryConfig,
) -> tuple[Any, Any, Any]:
    """Propuestas: tramos promising en cada pendiente cizallada."""

    import torch  # noqa: PLC0415 - import opcional y perezoso
    import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso

    slope_count, height, width = track_bank.shape
    support = track_bank.mean(dim=1)
    bottom = track_bank[:, -min(config.contact_band_rows, height) :].mean(dim=1)
    eligible = (support >= config.proposal_min_support) & (
        bottom >= config.proposal_min_contact_support
    )

    left = F.pad(eligible[:, :-1], (1, 0), value=False)
    starts = eligible & ~left
    run_id = starts.to(torch.int64).cumsum(dim=1) - 1
    slots = config.max_run_slots
    bounded = eligible & (run_id >= 0) & (run_id < slots)
    membership = F.one_hot(run_id.clamp(0, slots - 1), slots).to(torch.bool)
    membership &= bounded.unsqueeze(-1)

    widths = membership.sum(dim=1).to(torch.float32)
    columns = torch.arange(width, device=track_bank.device, dtype=torch.float32)
    centers = (membership.to(torch.float32) * columns[None, :, None]).sum(dim=1)
    centers /= widths.clamp_min(1.0)
    mean_support = (membership.to(torch.float32) * support.unsqueeze(-1)).sum(dim=1)
    mean_support /= widths.clamp_min(1.0)
    mean_bottom = (membership.to(torch.float32) * bottom.unsqueeze(-1)).sum(dim=1)
    mean_bottom /= widths.clamp_min(1.0)
    score = 0.65 * mean_support + 0.35 * mean_bottom
    score = torch.where(widths > 0, score, torch.full_like(score, -1.0))

    per_slope = min(config.max_runs_per_slope, slots)
    values, indices = torch.topk(score, per_slope, dim=1)
    selected_centers = centers.gather(1, indices)
    slope_indices = torch.arange(
        slope_count, device=track_bank.device
    )[:, None].expand(slope_count, per_slope)
    valid = values >= 0.0
    return slope_indices[valid], selected_centers[valid], values[valid]


def sample_corridors(
    mask: Any,
    slopes: Any,
    centers: Any,
    *,
    contact_y: float,
    half_width: int,
) -> Any:
    """Muestrea los corredores a lo largo de cada propuesta."""

    import torch  # noqa: PLC0415 - import opcional y perezoso
    import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso

    count = centers.numel()
    height, width = mask.shape
    rows = torch.arange(height, device=mask.device, dtype=torch.float32)
    offsets = torch.arange(
        -half_width,
        half_width + 1,
        device=mask.device,
        dtype=torch.float32,
    )
    sample_x = (
        centers[:, None, None]
        + slopes[:, None, None] * (rows[None, :, None] - contact_y)
        + offsets[None, None, :]
    )
    sample_y = rows[None, :, None].expand(count, height, offsets.numel())
    normalized_x = 2.0 * sample_x / max(1, width - 1) - 1.0
    normalized_y = 2.0 * sample_y / max(1, height - 1) - 1.0
    grid = torch.stack((normalized_x, normalized_y), dim=-1)
    source = mask[None, None].expand(count, 1, height, width)
    return F.grid_sample(
        source,
        grid,
        mode="nearest",
        padding_mode="zeros",
        align_corners=True,
    )[:, 0]


def fit_candidates(
    raw_mask: Any,
    track_mask: Any,
    *,
    track_bottom_y: float,
    contact_y: float,
    contact_line_points: list[tuple[int, int]],
    contact_x_bounds: tuple[float, float],
    config: GeometryConfig,
) -> tuple[list[Candidate], list[Candidate]]:
    """Ajusta las hipótesis de contacto sobre los corredores.

    El ajuste es robusto: tres iteraciones de pesos de Huber, así que un
    punto suelto no arrastra la recta.
    """

    import torch  # noqa: PLC0415 - import opcional y perezoso
    import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso

    track_height = min(int(raw_mask.shape[0]), max(1, round(track_bottom_y)))
    raw = raw_mask[:track_height]
    track = track_mask[:track_height]
    slopes_bank = torch.tensor(config.slopes, device=raw.device, dtype=torch.float32)
    coarse_track = (
        F.avg_pool2d(track[None, None], kernel_size=2, stride=2)[0, 0] > 0.5
    ).float()
    coarse_config = replace(
        config,
        contact_band_rows=max(3, config.contact_band_rows // 2),
    )
    track_sheared = shear_bank(
        coarse_track,
        slopes_bank,
        contact_y=(contact_y - 0.5) / 2.0,
    )
    slope_indices, proposal_centers, proposal_scores = proposal_runs(
        track_sheared, coarse_config
    )
    proposal_centers = 2.0 * proposal_centers + 0.5
    if proposal_centers.numel() == 0:
        return [], []

    proposal_slopes = slopes_bank[slope_indices]
    raw_corridors = sample_corridors(
        raw,
        proposal_slopes,
        proposal_centers,
        contact_y=contact_y,
        half_width=config.corridor_half_width,
    ) > 0.5
    track_corridors = sample_corridors(
        track,
        proposal_slopes,
        proposal_centers,
        contact_y=contact_y,
        half_width=config.corridor_half_width,
    ) > 0.5

    corridor_width = raw_corridors.shape[-1]
    center_index = config.corridor_half_width
    positions = torch.arange(corridor_width, device=raw.device)
    distances = (positions - center_index).abs()[None, None, :]
    nearest = torch.where(
        raw_corridors,
        distances,
        torch.full_like(distances, corridor_width + 1),
    ).argmin(dim=2)
    has_raw = raw_corridors.any(dim=2)
    starts = raw_corridors & ~F.pad(raw_corridors[:, :, :-1], (1, 0), value=False)
    run_ids = starts.to(torch.int64).cumsum(dim=2) - 1
    selected_ids = run_ids.gather(2, nearest.unsqueeze(2)).squeeze(2)
    members = raw_corridors & (run_ids == selected_ids.unsqueeze(2)) & has_raw.unsqueeze(2)
    widths = members.sum(dim=2).to(torch.float32)
    offsets = torch.arange(
        -config.corridor_half_width,
        config.corridor_half_width + 1,
        device=raw.device,
        dtype=torch.float32,
    )
    offset_centers = (members.to(torch.float32) * offsets[None, None]).sum(dim=2)
    offset_centers /= widths.clamp_min(1.0)

    rows = torch.arange(track_height, device=raw.device, dtype=torch.float32)
    row_centers = (
        proposal_centers[:, None]
        + proposal_slopes[:, None] * (rows[None] - contact_y)
        + offset_centers
    )
    valid = has_raw & track_corridors.any(dim=2)
    count = valid.sum(dim=1)
    first = torch.where(
        valid, rows[None], torch.full_like(row_centers, track_height)
    ).min(dim=1).values
    last = torch.where(valid, rows[None], torch.full_like(row_centers, -1.0)).max(dim=1).values
    span = (last - first + 1.0).clamp_min(0.0)
    continuity = count.to(torch.float32) / span.clamp_min(1.0)
    median_width = _masked_median(widths, valid)
    width_mad = _masked_median((widths - median_width[:, None]).abs(), valid)

    weights = valid.to(torch.float32)
    slope = proposal_slopes.clone()
    intercept = proposal_centers - slope * contact_y
    residual = torch.zeros_like(row_centers)
    for _ in range(3):
        weight_sum = weights.sum(dim=1).clamp_min(1e-6)
        mean_y = (weights * rows[None]).sum(dim=1) / weight_sum
        mean_x = (weights * row_centers).sum(dim=1) / weight_sum
        centered_y = rows[None] - mean_y[:, None]
        slope = (
            weights * centered_y * (row_centers - mean_x[:, None])
        ).sum(dim=1) / (weights * centered_y.square()).sum(dim=1).clamp_min(1e-6)
        intercept = mean_x - slope * mean_y
        residual = row_centers - (slope[:, None] * rows[None] + intercept[:, None])
        scale = _masked_median(residual.abs(), valid).clamp_min(1.0)
        delta = 1.5 * scale
        huber = torch.where(
            residual.abs() <= delta[:, None],
            torch.ones_like(residual),
            delta[:, None] / residual.abs().clamp_min(1e-6),
        )
        weights = valid.to(torch.float32) * huber

    fit_residual = (residual.abs() * valid).sum(dim=1) / count.clamp_min(1)
    contact_rows = min(config.contact_band_rows, track_height)
    contact_support = valid[:, -contact_rows:].to(torch.float32).mean(dim=1)
    contact_x = slope * contact_y + intercept
    contact_y_values = torch.full_like(contact_x, float(contact_y))
    if len(contact_line_points) >= 2:
        line_x = torch.tensor(
            [point[0] for point in contact_line_points],
            device=raw.device,
            dtype=torch.float32,
        )
        line_y = torch.tensor(
            [point[1] for point in contact_line_points],
            device=raw.device,
            dtype=torch.float32,
        )
        for _ in range(4):
            clamped_x = contact_x.clamp(line_x[0], line_x[-1])
            right_index = torch.searchsorted(line_x, clamped_x).clamp(1, line_x.numel() - 1)
            left_index = right_index - 1
            left_x = line_x[left_index]
            right_x = line_x[right_index]
            left_y = line_y[left_index]
            right_y = line_y[right_index]
            ratio = (clamped_x - left_x) / (right_x - left_x).clamp_min(1e-6)
            contact_y_values = left_y + ratio * (right_y - left_y)
            contact_x = slope * contact_y_values + intercept
    stability = (1.0 - width_mad / median_width.clamp_min(1.0)).clamp(0.0, 1.0)
    span_score = (span / max(config.min_span_px * 3.0, 1.0)).clamp(0.0, 1.0)
    width_score = (median_width / max(2.0 * config.min_width_px, 1.0)).clamp(0.0, 1.0)
    residual_score = (1.0 - fit_residual / config.max_fit_residual_px).clamp(0.0, 1.0)
    score = (
        0.24 * continuity
        + 0.22 * contact_support
        + 0.18 * span_score
        + 0.16 * stability
        + 0.12 * width_score
        + 0.08 * residual_score
        + 0.02 * proposal_scores
    )

    accepted: list[tuple[int, Candidate]] = []
    rejected: list[Candidate] = []
    metric_names = (
        "contact_x",
        "contact_y",
        "slope",
        "intercept",
        "span",
        "continuity",
        "median_width",
        "width_mad",
        "fit_residual",
        "contact_support",
        "score",
    )
    metric_rows = torch.stack(
        (
            contact_x,
            contact_y_values,
            slope,
            intercept,
            span,
            continuity,
            median_width,
            width_mad,
            fit_residual,
            contact_support,
            score,
        ),
        dim=1,
    ).detach().to("cpu").tolist()
    for index, metric_row in enumerate(metric_rows):
        reasons: list[str] = []
        values = dict(zip(metric_names, (float(value) for value in metric_row)))
        if values["span"] < config.min_span_px:
            reasons.append("short_span")
        if values["continuity"] < config.min_continuity:
            reasons.append("low_continuity")
        if values["median_width"] < config.min_width_px:
            reasons.append("thin_wire")
        if values["median_width"] > config.max_width_px:
            reasons.append("too_wide")
        if values["width_mad"] / max(1.0, values["median_width"]) > config.max_width_mad_ratio:
            reasons.append("unstable_width")
        if abs(values["slope"]) > config.max_slope:
            reasons.append("implausible_slope")
        if values["span"] / max(1.0, values["median_width"]) < config.min_aspect:
            reasons.append("beam_like")
        if values["fit_residual"] > config.max_fit_residual_px:
            reasons.append("poor_fit")
        if values["contact_support"] < config.proposal_min_contact_support:
            reasons.append("missing_contact_support")
        if not contact_x_bounds[0] <= values["contact_x"] <= contact_x_bounds[1]:
            reasons.append("outside_strip")
        candidate = Candidate(**values, accepted=not reasons, reasons=tuple(reasons))
        if candidate.accepted:
            accepted.append((index, candidate))
        else:
            rejected.append(candidate)

    accepted.sort(key=lambda item: item[1].score, reverse=True)
    centers_cpu = row_centers.detach().to("cpu")
    valid_cpu = valid.detach().to("cpu")
    distinct: list[Candidate] = []
    distinct_indices: list[int] = []
    for index, candidate in accepted:
        duplicate = False
        for previous_index, previous in zip(distinct_indices, distinct):
            overlap = valid_cpu[index] & valid_cpu[previous_index]
            overlap_count = int(overlap.sum().item())
            minimum_count = min(
                int(valid_cpu[index].sum().item()),
                int(valid_cpu[previous_index].sum().item()),
            )
            if overlap_count < 0.5 * minimum_count:
                continue
            mean_distance = float(
                (centers_cpu[index] - centers_cpu[previous_index]).abs()[overlap].mean().item()
            )
            width_ratio = max(candidate.median_width, previous.median_width) / max(
                1.0, min(candidate.median_width, previous.median_width)
            )
            if mean_distance <= 0.5 * min(
                candidate.median_width, previous.median_width
            ) and width_ratio <= 1.5:
                duplicate = True
                break
        if not duplicate:
            distinct.append(candidate)
            distinct_indices.append(index)
        if len(distinct) >= config.max_hypotheses:
            break
    pair_candidates: list[Candidate] = []
    ordered = sorted(enumerate(distinct), key=lambda item: item[1].contact_x)
    for position in range(len(ordered) - 1):
        left_index, left = ordered[position]
        right_index, right = ordered[position + 1]
        gap = right.contact_x - left.contact_x
        maximum_width = max(left.median_width, right.median_width)
        minimum_width = min(left.median_width, right.median_width)
        compatible = (
            0.75 * maximum_width <= gap <= 3.0 * maximum_width
            and maximum_width / max(1.0, minimum_width) <= 1.35
            and abs(left.slope - right.slope) <= 0.25
            and abs(left.contact_y - right.contact_y) <= 6.0
            and min(left.continuity, right.continuity) >= config.min_continuity
            and min(left.contact_support, right.contact_support)
            >= config.proposal_min_contact_support
        )
        if not compatible:
            continue
        pair_candidates.append(
            Candidate(
                contact_x=0.5 * (left.contact_x + right.contact_x),
                contact_y=0.5 * (left.contact_y + right.contact_y),
                slope=0.5 * (left.slope + right.slope),
                intercept=0.5 * (left.intercept + right.intercept),
                span=min(left.span, right.span),
                continuity=min(left.continuity, right.continuity),
                median_width=0.5 * (left.median_width + right.median_width),
                width_mad=0.5 * (left.width_mad + right.width_mad),
                fit_residual=0.5 * (left.fit_residual + right.fit_residual),
                contact_support=min(left.contact_support, right.contact_support),
                score=min(1.1, 0.5 * (left.score + right.score) + 0.04),
                accepted=True,
                reasons=(),
                kind="pair",
                members=(left_index, right_index),
            )
        )
    return distinct + pair_candidates, rejected


def load_provenance() -> dict:
    """Lee el artefacto de procedencia del paquete.

    Es la **única** fuente de verdad sobre la versión del algoritmo y sobre
    la evidencia: si el artefacto dice que no hay conformidad, no la hay.
    """

    path = Path(__file__).with_name(PROVENANCE_FILENAME)
    return json.loads(path.read_text(encoding="utf-8"))


class MaskFirstV16Detector:
    """El detector canónico v16.1.

    A diferencia del prototipo legacy, éste es el camino canónico: máscara
    con ``height_limit=420``, banco de pendientes, propuestas, corredores,
    ajuste robusto, caché de la línea con mediana móvil de 120
    observaciones y rastreador de contacto **separado**.

    Lo que **no** hace es declararse conforme: ``conformant`` y
    ``accuracy_validated`` salen de la procedencia, y hoy son ``False``.
    """

    name = "kornia-mask-first-v16.1"
    validated = False
    uses_full_frame = True

    def __init__(
        self,
        *,
        config: GeometryConfig | None = None,
        height_limit: int = DEFAULT_HEIGHT_LIMIT,
        band_bounds: tuple[int, int] = DEFAULT_BAND_BOUNDS,
        pantograph_length_cm: float = PANTOGRAPH_LENGTH_CM,
        provenance: dict | None = None,
    ) -> None:
        self._config = config or GeometryConfig()
        self._height_limit = int(height_limit)
        self._band_bounds = band_bounds
        self._pantograph_length_cm = float(pantograph_length_cm)
        self._provenance = provenance if provenance is not None else load_provenance()
        self._tracker = AlphaBetaTracker()
        self._line_cache = UpperLineCache()
        self.last_diagnostics: dict[str, Any] = {}

    # --- identidad y evidencia (salen de la procedencia) ---
    @property
    def algorithm_version(self) -> str:
        return str(self._provenance.get("algorithm_version", ALGORITHM_VERSION))

    @property
    def conformant(self) -> bool:
        """¿Hay un informe de conformidad que haya pasado? De momento, no."""

        return bool(self._provenance.get("evidence", {}).get("conformant", False))

    @property
    def accuracy_validated(self) -> bool:
        """¿Hay etiquetas de referencia? Todavía no."""

        return bool(
            self._provenance.get("evidence", {}).get("accuracy_validated", False)
        )

    @property
    def provenance(self) -> dict:
        return dict(self._provenance)

    @property
    def config(self) -> GeometryConfig:
        return self._config

    def reset(self) -> None:
        """Olvida el estado temporal. Idempotente."""

        self._tracker.reset()
        self._line_cache.reset()

    def detect(self, image: Any) -> Detection:
        """Analiza un fotograma CHW ``(3, H, W)`` y devuelve la detección."""

        try:
            shape = tuple(image.shape)
        except (AttributeError, TypeError) as exc:
            raise ValueError(
                "MaskFirstV16Detector expected CHW input with shape (3, H, W); "
                "got an object without a usable shape"
            ) from exc
        if len(shape) != 3 or shape[0] != 3:
            raise ValueError(
                "MaskFirstV16Detector expected CHW input with shape (3, H, W); "
                f"got shape {shape!r}"
            )

        raw_mask, track_mask = build_masks(image, height_limit=self._height_limit)
        band = detect_upper_band(raw_mask, y_bounds=self._band_bounds)

        line_points: list[tuple[int, int]] = []
        block_info: dict[str, Any] = {}
        line_state = "unavailable"
        line_geometry_reason = "band_unavailable"
        line_geometry_accepted = False
        proposed_bounds: tuple[float, float] | None = None
        edge_delta: float | None = None
        track_bottom_y: float | None = None
        contact_y: float | None = None
        outer_x_bounds: tuple[float, float] | None = None
        line_length_px: float | None = None
        cm_per_px: float | None = None
        center_x: float | None = None
        track_fraction: float | None = None
        candidates: list[Candidate] = []
        rejected: list[Candidate] = []
        frame_state = "line_unavailable"

        if band is not None:
            line_geometry_reason = "track_unavailable"
            tracked_points = track_band_top(
                raw_mask,
                expected_y=float(band[0]),
                x_bounds=(0, int(raw_mask.shape[1]) - 1),
            )
            straight_points, block_info = straight_extent_from_blocks(
                raw_mask,
                tracked_points,
            )
            if straight_points and block_info.get("blocks_detected"):
                proposed_bounds = (
                    float(straight_points[0][0]),
                    float(straight_points[-1][0]),
                )
                stable_before = self._line_cache.bounds()
                if stable_before is not None:
                    edge_delta = max(
                        abs(proposed_bounds[0] - stable_before[0]),
                        abs(proposed_bounds[1] - stable_before[1]),
                    )
                line_geometry_accepted = self._line_cache.update(straight_points)
                if line_geometry_accepted:
                    line_points = straight_points
                    line_state = "detected"
                    line_geometry_reason = "accepted"
                else:
                    line_geometry_reason = "temporal_geometry_outlier"
            elif tracked_points:
                line_geometry_reason = "outer_blocks_unavailable"

        if not line_points:
            predicted_points = self._line_cache.predict()
            if predicted_points:
                line_points = predicted_points
                line_state = "predicted"

        if line_points:
            track_bottom_y = float(max(point[1] for point in line_points) + 1)
            contact_y = sum(point[1] for point in line_points) / len(line_points)
            outer_x_bounds = self._line_cache.bounds()
            if outer_x_bounds is None:
                outer_x_bounds = (
                    float(line_points[0][0]),
                    float(line_points[-1][0]),
                )
            line_length_px = outer_x_bounds[1] - outer_x_bounds[0]
            cm_per_px = self._pantograph_length_cm / max(1.0, line_length_px)
            center_x = 0.5 * (outer_x_bounds[0] + outer_x_bounds[1])
            track_height = max(1, round(track_bottom_y))
            track_fraction = float(track_mask[:track_height].mean().item())
            if track_fraction > self._config.max_track_mask_fraction:
                frame_state = "mask_clutter"
            else:
                frame_state = "candidate_search"
                candidates, rejected = fit_candidates(
                    raw_mask,
                    track_mask,
                    track_bottom_y=track_bottom_y,
                    contact_y=contact_y,
                    contact_line_points=line_points,
                    contact_x_bounds=outer_x_bounds,
                    config=self._config,
                )

        max_jump_px = (
            max(8.0, 0.02 * line_length_px) if line_length_px is not None else None
        )
        if line_points:
            selected, tracking_state = self._tracker.select(
                candidates,
                max_jump_px=max_jump_px,
            )
        else:
            self._tracker.select([])
            selected, tracking_state = None, "line_unavailable"

        contact = None
        lines: list[LineSegment] = []
        work_axis = None
        confidence = 0.0
        if line_points and outer_x_bounds is not None and contact_y is not None:
            work_axis = LineSegment(
                outer_x_bounds[0],
                contact_y,
                outer_x_bounds[1],
                contact_y,
            )
            lines.append(work_axis)
        if selected is not None:
            contact = (selected.contact_x, selected.contact_y)
            lines.append(
                LineSegment(
                    selected.slope * selected.contact_y + selected.intercept,
                    selected.contact_y,
                    selected.contact_x,
                    selected.contact_y,
                )
            )
            confidence = max(0.0, min(1.0, selected.score))

        notes = (
            "contacto mask-first v16.1 medido"
            if contact is not None
            else f"sin contacto medido: línea={line_state}, seguimiento={tracking_state}"
        )

        rejection_counts: dict[str, int] = {}
        for candidate in rejected:
            for reason in candidate.reasons:
                rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

        self.last_diagnostics = {
            "algorithm_version": self.algorithm_version,
            "line_state": line_state,
            "line_geometry_reason": line_geometry_reason,
            "line_geometry_accepted": line_geometry_accepted,
            "frame_state": frame_state,
            "tracking_state": tracking_state,
            "proposed_outer_x_bounds": proposed_bounds,
            "stable_outer_x_bounds": outer_x_bounds,
            "proposed_edge_delta_px": edge_delta,
            "block_info": block_info,
            "track_bottom_y": track_bottom_y,
            "contact_y": contact_y,
            "line_length_px": line_length_px,
            "cm_per_px": cm_per_px,
            "line_center_x": center_x,
            "track_mask_fraction": track_fraction,
            "contact_x": contact[0] if contact is not None else None,
            "contact_y_measured": contact[1] if contact is not None else None,
            "score": selected.score if selected is not None else None,
            "candidate_count": len(candidates),
            "candidates": [asdict(candidate) for candidate in candidates],
            "rejection_counts": rejection_counts,
        }

        return Detection(
            lines=tuple(lines),
            keypoints=(contact,) if contact is not None else (),
            confidence=confidence,
            notes=notes,
            contact_point=contact,
            work_axis=work_axis,
            work_axis_span_mm=(
                self._pantograph_length_cm * 10.0 if work_axis is not None else None
            ),
        )


__all__ = [
    "ALGORITHM_VERSION",
    "DEFAULT_BAND_BOUNDS",
    "DEFAULT_HEIGHT_LIMIT",
    "PANTOGRAPH_LENGTH_CM",
    "AlphaBetaTracker",
    "Candidate",
    "GeometryConfig",
    "MaskFirstV16Detector",
    "UpperLineCache",
    "load_provenance",
]
