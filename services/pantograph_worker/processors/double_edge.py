"""Detector de doble borde firmado para el patín del pantógrafo.

Es un detector **alternativo** y modular: no sustituye a
``KorniaContactStripDetector``. Se elige explícitamente con
``build_processor("kornia-double-edge", ...)`` y el valor por defecto sigue
siendo el detector anterior.

Diferencia con el detector de contacto actual: aquí no se busca "la fila con
más gradiente", sino un **par de bordes opuestos** (uno con gradiente
positivo y otro negativo) separados por un espesor esperado. Cada polaridad se
umbraliza y se cierra por separado, se exige soporte a izquierda y derecha, y
las parejas ambiguas se rechazan en lugar de elegir una a ciegas.

Sin calibración física el resultado se publica como ``unvalidated``:
``validated`` es ``False`` y los umbrales son heurísticos.

Vive en su propio módulo del paquete ``processors`` y **es dueño de su
implementación**: la segmentación del perfil oscuro vertical está aquí
dentro, con sus constantes. No hay ninguna lógica de imagen compartida con
otro algoritmo: lo único que se comparte son los contratos y la geometría.
"""

from __future__ import annotations

from typing import Any

from services.pantograph_worker.contracts import (
    Detection,
    ProcessingBackendUnavailableError,
)
from services.pantograph_worker.geometry import LineSegment, Point

DEFAULT_EXPECTED_THICKNESS_PX = 37.0
DEFAULT_THICKNESS_TOLERANCE_PX = 6.0
DEFAULT_GRADIENT_THRESHOLD = 0.08
DEFAULT_MIN_SUPPORT_FRACTION = 0.20
DEFAULT_AMBIGUITY_MARGIN = 0.05
DEFAULT_MIN_PAIR_SCORE = 0.60
DEFAULT_CLOSING_HW = (1, 15)
DEFAULT_DARK_CONTRAST_REFERENCE = 0.04
DEFAULT_TEMPORAL_MAX_JUMP_PX = 12.0
DEFAULT_TEMPORAL_WEIGHT = 0.20
DEFAULT_TEMPORAL_RESET_AFTER_MISSES = 5
DEFAULT_PROFILE_GRADIENT_THRESHOLD = 0.06
DEFAULT_PROFILE_MIN_SUPPORT_FRACTION = 0.25
DEFAULT_PROFILE_PAIR_MAX_GAP_PX = 56.0
DEFAULT_PROFILE_SLOPE_TOLERANCE = 0.10
DEFAULT_PROFILE_AXIS_MAX_DISTANCE_PX = 160.0
DEFAULT_PROFILE_AXIS_DISTANCE_WEIGHT = 0.25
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
DEFAULT_PARALLEL_EPSILON = 0.10
DEFAULT_MAX_CANDIDATES = 12
DEFAULT_MAX_PROFILE_EDGES = 24
DEFAULT_MIN_ROW_GAP = 3
MIN_CROP_SIZE = 8


class KorniaDoubleEdgeDetector:
    """Par de bordes opuestos con espesor esperado, íntegramente en CUDA.

    El detector recibe el recorte del ROI (el procesador lo traslada al
    fotograma completo) y devuelve:

    - dos rectas de borde (superior e inferior) del patín,
    - el eje del perfil superior cuando se puede medir,
    - el punto de contacto como intersección del eje del patín con el perfil.

    El diagnóstico completo de la última detección queda en
    ``last_diagnostics`` (candidatos, parejas, motivos de rechazo, margen de
    ambigüedad) sin tocar el contrato ``Detection``.
    """

    name = "kornia-double-edge"
    validated = False
    uses_full_frame = True

    def __init__(
        self,
        *,
        expected_thickness_px: float = DEFAULT_EXPECTED_THICKNESS_PX,
        thickness_tolerance_px: float = DEFAULT_THICKNESS_TOLERANCE_PX,
        gradient_threshold: float = DEFAULT_GRADIENT_THRESHOLD,
        min_support_fraction: float = DEFAULT_MIN_SUPPORT_FRACTION,
        ambiguity_margin: float = DEFAULT_AMBIGUITY_MARGIN,
        min_pair_score: float = DEFAULT_MIN_PAIR_SCORE,
        closing_hw: tuple[int, int] = DEFAULT_CLOSING_HW,
        closing_enabled: bool = True,
        dark_contrast_reference: float = DEFAULT_DARK_CONTRAST_REFERENCE,
        temporal_max_jump_px: float = DEFAULT_TEMPORAL_MAX_JUMP_PX,
        temporal_weight: float = DEFAULT_TEMPORAL_WEIGHT,
        temporal_reset_after_misses: int = DEFAULT_TEMPORAL_RESET_AFTER_MISSES,
        profile_gradient_threshold: float = DEFAULT_PROFILE_GRADIENT_THRESHOLD,
        profile_min_support_fraction: float = DEFAULT_PROFILE_MIN_SUPPORT_FRACTION,
        profile_pair_max_gap_px: float = DEFAULT_PROFILE_PAIR_MAX_GAP_PX,
        profile_slope_tolerance: float = DEFAULT_PROFILE_SLOPE_TOLERANCE,
        profile_axis_max_distance_px: float = DEFAULT_PROFILE_AXIS_MAX_DISTANCE_PX,
        profile_axis_distance_weight: float = DEFAULT_PROFILE_AXIS_DISTANCE_WEIGHT,
        parallel_epsilon: float = DEFAULT_PARALLEL_EPSILON,
        slope: float = 0.0,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        min_row_gap: int = DEFAULT_MIN_ROW_GAP,
        strip_roi: tuple[int, int, int, int] | None = None,
    ) -> None:
        self.expected_thickness_px = self._positive(
            expected_thickness_px, "expected_thickness_px"
        )
        self.thickness_tolerance_px = self._positive(
            thickness_tolerance_px, "thickness_tolerance_px"
        )
        self.gradient_threshold = self._positive(gradient_threshold, "gradient_threshold")
        self.min_support_fraction = self._fraction(
            min_support_fraction, "min_support_fraction"
        )
        self.ambiguity_margin = max(0.0, float(ambiguity_margin))
        self.min_pair_score = self._fraction(min_pair_score, "min_pair_score")
        self.closing_hw = self._kernel(closing_hw)
        self.closing_enabled = bool(closing_enabled)
        self.dark_contrast_reference = self._positive(
            dark_contrast_reference, "dark_contrast_reference"
        )
        self.temporal_max_jump_px = self._positive(
            temporal_max_jump_px, "temporal_max_jump_px"
        )
        self.temporal_weight = float(temporal_weight)
        if not 0.0 <= self.temporal_weight <= 1.0:
            raise ValueError(f"temporal_weight debe estar en [0, 1]: {temporal_weight!r}")
        self.temporal_reset_after_misses = max(1, int(temporal_reset_after_misses))
        self.profile_gradient_threshold = self._positive(
            profile_gradient_threshold, "profile_gradient_threshold"
        )
        self.profile_min_support_fraction = self._fraction(
            profile_min_support_fraction, "profile_min_support_fraction"
        )
        self.profile_pair_max_gap_px = self._positive(
            profile_pair_max_gap_px, "profile_pair_max_gap_px"
        )
        self.profile_slope_tolerance = max(0.0, float(profile_slope_tolerance))
        self.profile_axis_max_distance_px = self._positive(
            profile_axis_max_distance_px, "profile_axis_max_distance_px"
        )
        self.profile_axis_distance_weight = max(
            0.0, float(profile_axis_distance_weight)
        )
        self.parallel_epsilon = max(1e-6, float(parallel_epsilon))
        self.slope = float(slope)
        self.max_candidates = max(1, int(max_candidates))
        self.min_row_gap = max(1, int(min_row_gap))
        self.strip_roi = strip_roi
        self.last_diagnostics: dict[str, Any] = {}
        self.reset()

    def reset(self) -> None:
        """Olvida la geometría temporal al cambiar o reconectar la fuente."""

        self._previous_center_y: float | None = None
        self._previous_axis_x: float | None = None
        self._temporal_misses = 0
        self._profile_misses = 0

    def _record_temporal_miss(self) -> None:
        self._temporal_misses += 1
        if self._temporal_misses >= self.temporal_reset_after_misses:
            self.reset()

    def _record_profile_miss(self) -> None:
        self._profile_misses += 1
        if self._profile_misses >= self.temporal_reset_after_misses:
            self._previous_axis_x = None
            self._profile_misses = 0

    @staticmethod
    def _positive(value: Any, name: str) -> float:
        number = float(value)
        if number <= 0.0:
            raise ValueError(f"{name} debe ser positivo: {value!r}")
        return number

    @staticmethod
    def _fraction(value: Any, name: str) -> float:
        number = float(value)
        if not 0.0 < number <= 1.0:
            raise ValueError(f"{name} debe estar en (0, 1]: {value!r}")
        return number

    @staticmethod
    def _kernel(value: Any) -> tuple[int, int]:
        try:
            height, width = (int(part) for part in value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"closing_hw debe ser (alto, ancho): {value!r}") from exc
        if height < 1 or width < 1:
            raise ValueError(f"closing_hw debe ser positivo: {value!r}")
        return (height, width)

    @staticmethod
    def _bounds(
        roi: tuple[int, int, int, int] | None,
        width: int,
        height: int,
        name: str,
    ) -> tuple[int, int, int, int]:
        if roi is None:
            return (0, 0, width, height)
        try:
            x1, y1, x2, y2 = (int(value) for value in roi)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} debe ser x1,y1,x2,y2: {roi!r}") from exc
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise ValueError(
                f"{name} {roi!r} fuera del fotograma {width}x{height}"
            )
        return (x1, y1, x2, y2)

    def detect(self, image: Any) -> Detection:
        try:
            import kornia  # noqa: PLC0415 - import opcional y perezoso
            import torch.nn.functional as F  # noqa: PLC0415 - import opcional y perezoso
        except ImportError as exc:  # pragma: no cover - depende del entorno
            raise ProcessingBackendUnavailableError(
                "Kornia no está instalado: el procesamiento necesita kornia."
            ) from exc

        if image.dim() == 3:
            image = image.unsqueeze(0)

        pixels = image.float()
        if not image.is_floating_point():
            pixels = pixels / 255.0
        else:
            pixels = pixels.clamp(0.0, 1.0)

        gray = kornia.color.rgb_to_grayscale(pixels)
        gradients = kornia.filters.spatial_gradient(
            gray,
            mode="sobel",
            order=1,
            normalized=True,
        )
        gx = gradients[0, 0, 0]
        gy = gradients[0, 0, 1]

        height, width = int(gy.shape[0]), int(gy.shape[1])
        if height < MIN_CROP_SIZE or width < MIN_CROP_SIZE:
            return self._empty("el ROI es demasiado pequeño para buscar el doble borde")

        strip_x1, strip_y1, strip_x2, strip_y2 = self._bounds(
            self.strip_roi, width, height, "strip_roi"
        )
        if strip_y2 - strip_y1 < MIN_CROP_SIZE or strip_x2 - strip_x1 < MIN_CROP_SIZE:
            return self._empty("strip_roi es demasiado pequeño")

        strip_gray = gray[0, 0, strip_y1:strip_y2, strip_x1:strip_x2]
        signed = self._align_to_slope(gy[strip_y1:strip_y2, strip_x1:strip_x2], F)
        pair = self._select_pair(
            signed,
            F,
            y_offset=strip_y1,
            intensity=strip_gray,
        )
        diagnostics: dict[str, Any] = {
            "state": pair["state"],
            "reason": pair["reason"],
            "candidates": pair["candidates"],
            "pairs": pair["pairs"],
            "y_sup": pair["y_sup"],
            "y_inf": pair["y_inf"],
            "thickness": pair["thickness"],
            "score": pair["score"],
            "runner_up": pair["runner_up"],
            "margin": pair["margin"],
            "strip_roi": [strip_x1, strip_y1, strip_x2, strip_y2],
            "profiles": {},
        }

        if pair["state"] != "VALID":
            self.last_diagnostics = diagnostics
            return self._empty(pair["reason"])

        center_x = 0.5 * (strip_x1 + strip_x2 - 1)
        center_row = 0.5 * (pair["y_sup"] + pair["y_inf"])
        profile_y2 = min(
            height,
            round(center_row) + DEFAULT_DARK_BLOCK_CONTACT_TOLERANCE_PX + 1,
        )
        diagnostics["profile_search"] = [0, 0, width, profile_y2]
        upper = self._edge_line(pair["y_sup"], center_x, strip_x1, strip_x2)
        lower = self._edge_line(pair["y_inf"], center_x, strip_x1, strip_x2)

        profiles = self._profile_axes(
            gx[:profile_y2, :],
            F,
            x_offset=0,
            y_offset=0,
        )
        diagnostics["profiles"] = profiles

        signed_axis = self._select_axis(
            profiles["groups"],
            target_x=center_x,
            contact_y=center_row,
            contact_x_bounds=(float(strip_x1), float(strip_x2 - 1)),
        )
        lines: list[LineSegment] = [upper, lower]
        axis = signed_axis
        contact = (
            self._intersect(center_row, center_x, axis, width, height)
            if axis is not None
            else None
        )
        axis_source = "signed_edges" if contact is not None else None
        notes = pair["reason"]

        if contact is None:
            dark_block = self._dark_block_axis(
                gray[0, 0, :profile_y2, :],
                contact_y=center_row,
                strip_y_top=pair["y_sup"],
                target_x=center_x,
                contact_x_bounds=(float(strip_x1), float(strip_x2 - 1)),
            )
            profiles["dark_block"] = dark_block
            axis = dark_block["selected"]
            contact = (
                self._intersect(center_row, center_x, axis, width, height)
                if axis is not None
                else None
            )
            if contact is not None:
                axis_source = "dark_block"

        if contact is None:
            signed_reason = (
                "sin pareja de aristas de perfil"
                if signed_axis is None
                else "intersección de aristas fuera del soporte"
            )
            fallback_reason = profiles.get("dark_block", {}).get(
                "reason", "fallback no ejecutado"
            )
            notes = f"{pair['reason']}; {signed_reason}; {fallback_reason}"
            self._record_profile_miss()
        else:
            axis_line = self._axis_line(axis)
            if axis_line is not None:
                lines.append(axis_line)
            self._previous_axis_x = contact[0]
            self._profile_misses = 0

        confidence = self._confidence(pair["score"], axis)
        diagnostics["contact"] = contact
        diagnostics["axis_source"] = axis_source
        diagnostics["confidence"] = confidence
        self.last_diagnostics = diagnostics

        return Detection(
            lines=tuple(lines),
            keypoints=(contact,) if contact is not None else (),
            confidence=confidence,
            notes=notes,
            contact_point=contact,
        )

    def _empty(self, notes: str) -> Detection:
        return Detection(confidence=0.0, notes=notes)

    def _align_to_slope(self, field: Any, functional: Any) -> Any:
        """Alinea el campo con la pendiente de referencia del patín."""

        if self.slope == 0.0:
            return field

        import torch  # noqa: PLC0415 - import opcional y perezoso

        height, width = field.shape
        device, dtype = field.device, field.dtype
        rows = torch.arange(height, device=device, dtype=dtype)[:, None].expand(height, width)
        columns = torch.arange(width, device=device, dtype=dtype)[None, :].expand(height, width)
        center_x = 0.5 * (width - 1)
        sample_y = rows + self.slope * (columns - center_x)
        grid = torch.stack(
            (
                2.0 * columns / max(width - 1, 1) - 1.0,
                2.0 * sample_y / max(height - 1, 1) - 1.0,
            ),
            dim=-1,
        )[None]
        return functional.grid_sample(
            field[None, None],
            grid,
            mode="bilinear",
            padding_mode="zeros",
            align_corners=True,
        )[0, 0]

    def _close(self, mask: Any) -> Any:
        import kornia  # noqa: PLC0415 - import opcional y perezoso
        import torch  # noqa: PLC0415 - import opcional y perezoso

        if not self.closing_enabled:
            return mask
        kernel = torch.ones(self.closing_hw, dtype=mask.dtype, device=mask.device)
        return kornia.morphology.closing(mask[None, None].float(), kernel)[0, 0]

    def _peaks(
        self,
        response: Any,
        support: Any,
        left_support: Any,
        right_support: Any,
        polarity: str,
        functional: Any,
        y_offset: int,
    ) -> list[dict[str, Any]]:
        import torch  # noqa: PLC0415 - import opcional y perezoso

        pooled = functional.max_pool1d(
            response[None, None], kernel_size=5, stride=1, padding=2
        )[0, 0]
        eligible = (response >= pooled - 1e-9) & (support >= self.min_support_fraction)
        indices = torch.where(eligible)[0]
        if indices.numel() == 0:
            return []
        order = torch.argsort(response[indices], descending=True)

        candidates: list[dict[str, Any]] = []
        kept_rows: list[int] = []
        for index in indices[order].tolist():
            if len(candidates) >= self.max_candidates:
                break
            if any(abs(index - row) <= self.min_row_gap for row in kept_rows):
                continue
            kept_rows.append(int(index))
            candidates.append(
                {
                    "row": int(index),
                    "y": float(index + y_offset),
                    "polarity": polarity,
                    "response": float(response[index].item()),
                    "support": float(support[index].item()),
                    "left_support": float(left_support[index].item()),
                    "right_support": float(right_support[index].item()),
                }
            )
        return candidates

    def _refine_row(self, candidate: dict[str, Any], signed: Any) -> float:
        import torch  # noqa: PLC0415 - import opcional y perezoso

        center = candidate["row"]
        low = max(0, center - 2)
        high = min(int(signed.shape[0]), center + 3)
        band = signed[low:high]
        response = (
            band.clamp_min(0).mean(dim=1)
            if candidate["polarity"] == "+"
            else (-band).clamp_min(0).mean(dim=1)
        )
        return float(low + int(torch.argmax(response).item()))

    def _select_pair(
        self,
        signed: Any,
        functional: Any,
        *,
        y_offset: int,
        intensity: Any,
    ) -> dict[str, Any]:
        width = int(signed.shape[1])
        split = max(1, width // 2)
        row_intensity = intensity.mean(dim=1).tolist()
        intensity_prefix = [0.0]
        for value in row_intensity:
            intensity_prefix.append(intensity_prefix[-1] + float(value))

        def band_mean(start: int, end: int) -> tuple[float, int]:
            start = max(0, min(len(row_intensity), start))
            end = max(start, min(len(row_intensity), end))
            count = end - start
            if not count:
                return (0.0, 0)
            total = intensity_prefix[end] - intensity_prefix[start]
            return (total / count, count)

        positive_mask = self._close((signed >= self.gradient_threshold).float())
        negative_mask = self._close((signed <= -self.gradient_threshold).float())

        positive = self._peaks(
            signed.clamp_min(0).mean(dim=1),
            positive_mask.mean(dim=1),
            positive_mask[:, :split].mean(dim=1),
            positive_mask[:, split:].mean(dim=1),
            "+",
            functional,
            y_offset,
        )
        negative = self._peaks(
            (-signed).clamp_min(0).mean(dim=1),
            negative_mask.mean(dim=1),
            negative_mask[:, :split].mean(dim=1),
            negative_mask[:, split:].mean(dim=1),
            "-",
            functional,
            y_offset,
        )

        edges = positive + negative
        tolerance = max(self.thickness_tolerance_px, 1e-6)
        required = self.min_support_fraction
        pairs: list[dict[str, Any]] = []
        valid: list[dict[str, Any]] = []

        for upper in edges:
            for lower in edges:
                if upper["polarity"] == lower["polarity"] or upper["y"] >= lower["y"]:
                    continue
                observed = lower["y"] - upper["y"]
                error = abs(observed - self.expected_thickness_px)
                reasons: list[str] = []
                if error > tolerance:
                    reasons.append(
                        f"espesor {observed:.2f}px fuera de "
                        f"{self.expected_thickness_px:.2f}±{tolerance:.2f}px"
                    )
                for label, edge in (("superior", upper), ("inferior", lower)):
                    if edge["left_support"] < required:
                        reasons.append(
                            f"soporte izquierdo {label} {edge['left_support']:.3f} < {required:.3f}"
                        )
                    if edge["right_support"] < required:
                        reasons.append(
                            f"soporte derecho {label} {edge['right_support']:.3f} < {required:.3f}"
                        )

                support_score = min(
                    upper["left_support"],
                    upper["right_support"],
                    lower["left_support"],
                    lower["right_support"],
                )
                base_score = (
                    0.55 * max(0.0, 1.0 - error / tolerance)
                    + 0.45 * min(1.0, support_score / max(required, 1e-6))
                )

                upper_row = int(upper["row"])
                lower_row = int(lower["row"])
                interior_mean, interior_rows = band_mean(upper_row + 1, lower_row)
                above_mean, above_rows = band_mean(upper_row - 4, upper_row)
                below_mean, below_rows = band_mean(lower_row + 1, lower_row + 5)
                exterior_rows = above_rows + below_rows
                exterior_mean = (
                    (above_mean * above_rows + below_mean * below_rows) / exterior_rows
                    if exterior_rows
                    else interior_mean
                )
                if not interior_rows:
                    interior_mean = exterior_mean
                dark_contrast = max(0.0, exterior_mean - interior_mean)
                dark_score = min(1.0, dark_contrast / self.dark_contrast_reference)
                score = 0.80 * base_score + 0.20 * dark_score
                item = {
                    "y_sup": upper["y"],
                    "y_inf": lower["y"],
                    "polarities": f"{upper['polarity']}{lower['polarity']}",
                    "thickness": observed,
                    "score": score,
                    "base_score": base_score,
                    "interior_mean": interior_mean,
                    "exterior_mean": exterior_mean,
                    "dark_contrast": dark_contrast,
                    "status": "ACCEPTED" if not reasons else "REJECTED",
                    "reasons": reasons,
                }
                pairs.append(item)
                if not reasons:
                    valid.append(item)

        for item in valid:
            center_y = 0.5 * (item["y_sup"] + item["y_inf"])
            temporal_distance = (
                None
                if self._previous_center_y is None
                else abs(center_y - self._previous_center_y)
            )
            temporal_score = (
                0.0
                if temporal_distance is None
                else max(0.0, 1.0 - temporal_distance / self.temporal_max_jump_px)
            )
            item["temporal_distance"] = temporal_distance
            item["temporal_score"] = temporal_score
            item["selection_score"] = item["score"] + self.temporal_weight * temporal_score

        valid.sort(key=lambda item: item["selection_score"], reverse=True)
        result: dict[str, Any] = {
            "state": "INDETERMINATE",
            "reason": "no hay pareja de bordes opuestos geométricamente válida",
            "candidates": {"positive": positive, "negative": negative},
            "pairs": pairs,
            "y_sup": None,
            "y_inf": None,
            "thickness": None,
            "score": None,
            "runner_up": None,
            "margin": None,
        }

        if not valid:
            self._record_temporal_miss()
            return result

        best = valid[0]
        runner_up = valid[1]["selection_score"] if len(valid) > 1 else None
        margin = (
            float("inf")
            if runner_up is None
            else best["selection_score"] - runner_up
        )
        result["score"] = best["score"]
        result["selection_score"] = best["selection_score"]
        result["runner_up"] = runner_up
        result["margin"] = margin

        if best["score"] < self.min_pair_score:
            result["reason"] = (
                f"mejor pareja {best['score']:.3f} por debajo de {self.min_pair_score:.3f}"
            )
            self._record_temporal_miss()
            return result

        if margin < self.ambiguity_margin:
            result["reason"] = (
                f"margen de ambigüedad {margin:.3f} por debajo de {self.ambiguity_margin:.3f}"
            )
            self._record_temporal_miss()
            return result

        upper_edge = next(
            edge for edge in edges if edge["y"] == best["y_sup"] and edge["polarity"] == best["polarities"][0]
        )
        lower_edge = next(
            edge for edge in edges if edge["y"] == best["y_inf"] and edge["polarity"] == best["polarities"][1]
        )
        y_sup = self._refine_row(upper_edge, signed) + y_offset
        y_inf = self._refine_row(lower_edge, signed) + y_offset
        self._previous_center_y = 0.5 * (y_sup + y_inf)
        self._temporal_misses = 0

        result.update(
            {
                "state": "VALID",
                "reason": "pareja de bordes opuestos seleccionada",
                "y_sup": y_sup,
                "y_inf": y_inf,
                "thickness": y_inf - y_sup,
            }
        )
        return result

    def _edge_line(
        self,
        row: float,
        center_x: float,
        x_start: int,
        x_end: int,
    ) -> LineSegment:
        y_start = row + self.slope * (x_start - center_x)
        y_end = row + self.slope * ((x_end - 1) - center_x)
        return LineSegment(
            x1=float(x_start),
            y1=float(y_start),
            x2=float(x_end - 1),
            y2=float(y_end),
        )

    def _fit_profile_edge(
        self,
        gx: Any,
        peak_x: int,
        *,
        x_offset: int,
        y_offset: int,
    ) -> dict[str, Any] | None:
        import torch  # noqa: PLC0415 - import opcional y perezoso

        radius = 3
        low = max(0, peak_x - radius)
        high = min(int(gx.shape[1]), peak_x + radius + 1)
        window = gx[:, low:high]
        magnitude = window.abs()
        values, offsets = magnitude.max(dim=1)
        valid = values >= self.profile_gradient_threshold
        if int(valid.sum().item()) < 3:
            return None

        support = float(valid.float().mean().item())
        rows = torch.where(valid)[0].to(torch.float32) + y_offset
        columns = offsets[valid].to(torch.float32) + low + x_offset
        centered_rows = rows - rows.mean()
        denominator = centered_rows.square().sum().clamp_min(1e-6)
        edge_slope = (centered_rows * (columns - columns.mean())).sum() / denominator
        edge_intercept = columns.mean() - edge_slope * rows.mean()
        sampled = window[torch.arange(window.shape[0], device=window.device), offsets][valid]
        polarity = "+" if float(sampled.mean().item()) >= 0.0 else "-"

        return {
            "a": float(edge_slope.item()),
            "b": float(edge_intercept.item()),
            "support": support,
            "polarity": polarity,
            "y_min": float(rows.min().item()),
            "y_max": float(rows.max().item()),
            "x_peak": float(peak_x + x_offset),
        }

    def _profile_axes(
        self,
        gx: Any,
        functional: Any,
        *,
        x_offset: int,
        y_offset: int,
    ) -> dict[str, Any]:
        import torch  # noqa: PLC0415 - import opcional y perezoso

        magnitude = gx.abs()
        response = magnitude.mean(dim=0)
        support = (magnitude >= self.profile_gradient_threshold).float().mean(dim=0)
        pooled = functional.max_pool1d(response[None, None], 7, stride=1, padding=3)[0, 0]
        indices = torch.where(
            (response >= pooled - 1e-9) & (support >= self.profile_min_support_fraction)
        )[0]
        if indices.numel():
            indices = indices[
                torch.argsort(response[indices], descending=True)[:DEFAULT_MAX_PROFILE_EDGES]
            ]

        edges: list[dict[str, Any]] = []
        for peak_x in sorted(indices.tolist()):
            fitted = self._fit_profile_edge(
                gx,
                peak_x,
                x_offset=x_offset,
                y_offset=y_offset,
            )
            if fitted is not None and fitted["support"] >= self.profile_min_support_fraction:
                edges.append(fitted)
        edges.sort(key=lambda edge: edge["x_peak"])

        groups: list[dict[str, Any]] = []
        rejections: list[dict[str, Any]] = []
        used: set[int] = set()
        y_eval = 0.5 * (2 * y_offset + int(gx.shape[0]) - 1)

        for index in range(len(edges) - 1):
            left, right = edges[index], edges[index + 1]
            gap = (right["a"] * y_eval + right["b"]) - (left["a"] * y_eval + left["b"])
            reasons: list[str] = []
            if index in used or index + 1 in used:
                reasons.append("arista ya asignada a una pareja adyacente más fuerte")
            if not 2.0 <= gap <= self.profile_pair_max_gap_px:
                reasons.append(
                    f"separación {gap:.2f}px fuera de [2, {self.profile_pair_max_gap_px}]"
                )
            if left["polarity"] == right["polarity"]:
                reasons.append("las polaridades no son opuestas")
            if abs(left["a"] - right["a"]) > self.profile_slope_tolerance:
                reasons.append("las pendientes son incompatibles")
            if reasons:
                rejections.append({"left": index, "right": index + 1, "reasons": reasons})
                continue

            used.update((index, index + 1))
            groups.append(
                {
                    "a": 0.5 * (left["a"] + right["a"]),
                    "b": 0.5 * (left["b"] + right["b"]),
                    "gap": gap,
                    "support": min(left["support"], right["support"]),
                    "y_min": max(left["y_min"], right["y_min"]),
                    "y_max": min(left["y_max"], right["y_max"]),
                }
            )

        return {"edges": edges, "groups": groups, "rejections": rejections}

    def _dark_block_axis(
        self,
        gray: Any,
        *,
        contact_y: float,
        strip_y_top: float,
        target_x: float,
        contact_x_bounds: tuple[float, float],
    ) -> dict[str, Any]:
        """Segmenta y ajusta uno o dos perfiles oscuros sobre el patín."""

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
                pair_rejections.append(
                    {"left": index, "right": index + 1, "reasons": reasons}
                )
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

        reference_x = self._previous_axis_x
        max_jump = max(24.0, 4.0 * self.temporal_max_jump_px)
        scored: list[dict[str, Any]] = []
        search_width = max(1.0, contact_x_bounds[1] - contact_x_bounds[0])
        for candidate in candidates:
            center_distance = abs(candidate["axis_x"] - target_x)
            center_score = max(0.0, 1.0 - center_distance / search_width)
            if reference_x is None:
                candidate["axis_distance"] = center_distance
                candidate["axis_score"] = candidate["geometry_score"] + 0.04 * center_score
            else:
                temporal_distance = abs(candidate["axis_x"] - reference_x)
                candidate["axis_distance"] = temporal_distance
                if temporal_distance > max_jump:
                    result["rejections"].append(
                        {
                            "x": candidate["axis_x"],
                            "width": candidate["width"],
                            "reasons": [
                                f"salto lateral {temporal_distance:.1f}px > {max_jump:.1f}px"
                            ],
                        }
                    )
                    continue
                temporal_score = max(0.0, 1.0 - temporal_distance / max_jump)
                candidate["axis_score"] = (
                    0.80 * candidate["geometry_score"] + 0.20 * temporal_score
                )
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

    def _select_axis(
        self,
        groups: list[dict[str, Any]],
        *,
        target_x: float,
        contact_y: float,
        contact_x_bounds: tuple[float, float],
    ) -> dict[str, Any] | None:
        if not groups:
            return None

        reference_x = self._previous_axis_x
        candidates: list[dict[str, Any]] = []
        for group in groups:
            axis_x = group["a"] * contact_y + group["b"]
            if not contact_x_bounds[0] <= axis_x <= contact_x_bounds[1]:
                continue
            distance = abs(axis_x - (reference_x if reference_x is not None else target_x))
            if reference_x is not None and distance > self.profile_axis_max_distance_px:
                continue
            group["axis_x"] = axis_x
            group["axis_distance"] = distance
            distance_weight = self.profile_axis_distance_weight if reference_x is not None else 0.05
            distance_scale = (
                self.profile_axis_max_distance_px
                if reference_x is not None
                else max(1.0, contact_x_bounds[1] - contact_x_bounds[0])
            )
            group["axis_score"] = group["support"] - distance_weight * (
                distance / distance_scale
            )
            group["source"] = "signed_edges"
            candidates.append(group)

        if not candidates:
            return None
        return max(candidates, key=lambda group: group["axis_score"])

    def _axis_line(self, axis: dict[str, Any]) -> LineSegment | None:
        y_start = axis["y_min"]
        y_end = axis["y_max"]
        if y_end <= y_start:
            return None
        return LineSegment(
            x1=float(axis["a"] * y_start + axis["b"]),
            y1=float(y_start),
            x2=float(axis["a"] * y_end + axis["b"]),
            y2=float(y_end),
        )

    def _intersect(
        self,
        center_row: float,
        center_x: float,
        axis: dict[str, Any],
        width: int,
        height: int,
    ) -> Point | None:
        denominator = 1.0 - self.slope * axis["a"]
        if abs(denominator) < self.parallel_epsilon:
            return None

        y = (center_row + self.slope * (axis["b"] - center_x)) / denominator
        x = axis["a"] * y + axis["b"]
        if not axis["y_min"] <= y <= axis["y_max"]:
            return None
        if not 0.0 <= x < width or not 0.0 <= y < height:
            return None
        return (float(x), float(y))

    def _confidence(self, pair_score: float, axis: dict[str, Any] | None) -> float:
        if axis is None:
            return max(0.0, min(1.0, pair_score * 0.5))
        score = pair_score * (0.5 + 0.5 * min(1.0, axis["support"]))
        return max(0.0, min(1.0, score))


__all__ = ["KorniaDoubleEdgeDetector"]
