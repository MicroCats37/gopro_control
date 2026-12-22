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
"""

from __future__ import annotations

from typing import Any

from services.pantograph_worker.geometry import LineSegment, Point
from services.pantograph_worker.processing import (
    Detection,
    ProcessingBackendUnavailableError,
)

DEFAULT_EXPECTED_THICKNESS_PX = 37.0
DEFAULT_THICKNESS_TOLERANCE_PX = 6.0
DEFAULT_GRADIENT_THRESHOLD = 0.08
DEFAULT_MIN_SUPPORT_FRACTION = 0.20
DEFAULT_AMBIGUITY_MARGIN = 0.05
DEFAULT_MIN_PAIR_SCORE = 0.60
DEFAULT_CLOSING_HW = (1, 9)
DEFAULT_PROFILE_GRADIENT_THRESHOLD = 0.06
DEFAULT_PROFILE_MIN_SUPPORT_FRACTION = 0.25
DEFAULT_PROFILE_PAIR_MAX_GAP_PX = 18.0
DEFAULT_PROFILE_SLOPE_TOLERANCE = 0.10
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
        profile_gradient_threshold: float = DEFAULT_PROFILE_GRADIENT_THRESHOLD,
        profile_min_support_fraction: float = DEFAULT_PROFILE_MIN_SUPPORT_FRACTION,
        profile_pair_max_gap_px: float = DEFAULT_PROFILE_PAIR_MAX_GAP_PX,
        profile_slope_tolerance: float = DEFAULT_PROFILE_SLOPE_TOLERANCE,
        parallel_epsilon: float = DEFAULT_PARALLEL_EPSILON,
        slope: float = 0.0,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        min_row_gap: int = DEFAULT_MIN_ROW_GAP,
        strip_roi: tuple[int, int, int, int] | None = None,
        profiles_roi: tuple[int, int, int, int] | None = None,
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
        self.parallel_epsilon = max(1e-6, float(parallel_epsilon))
        self.slope = float(slope)
        self.max_candidates = max(1, int(max_candidates))
        self.min_row_gap = max(1, int(min_row_gap))
        self.strip_roi = strip_roi
        self.profiles_roi = profiles_roi
        self.last_diagnostics: dict[str, Any] = {}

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
            import torch  # noqa: PLC0415 - import opcional y perezoso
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
        profile_x1, profile_y1, profile_x2, profile_y2 = self._bounds(
            self.profiles_roi, width, height, "profiles_roi"
        )
        if strip_y2 - strip_y1 < MIN_CROP_SIZE or strip_x2 - strip_x1 < MIN_CROP_SIZE:
            return self._empty("strip_roi es demasiado pequeño")
        if profile_y2 - profile_y1 < MIN_CROP_SIZE or profile_x2 - profile_x1 < MIN_CROP_SIZE:
            return self._empty("profiles_roi es demasiado pequeño")

        signed = self._align_to_slope(gy[strip_y1:strip_y2, strip_x1:strip_x2], F)
        pair = self._select_pair(signed, F, y_offset=strip_y1)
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
            "profiles_roi": [profile_x1, profile_y1, profile_x2, profile_y2],
            "profiles": {},
        }

        if pair["state"] != "VALID":
            self.last_diagnostics = diagnostics
            return self._empty(pair["reason"])

        center_x = 0.5 * (strip_x1 + strip_x2 - 1)
        center_row = 0.5 * (pair["y_sup"] + pair["y_inf"])
        upper = self._edge_line(pair["y_sup"], center_x, strip_x1, strip_x2)
        lower = self._edge_line(pair["y_inf"], center_x, strip_x1, strip_x2)

        profiles = self._profile_axes(
            gx[profile_y1:profile_y2, profile_x1:profile_x2],
            F,
            x_offset=profile_x1,
            y_offset=profile_y1,
        )
        diagnostics["profiles"] = profiles

        axis = self._select_axis(profiles["groups"])
        lines: list[LineSegment] = [upper, lower]
        contact: Point | None = None
        notes = pair["reason"]

        if axis is None:
            notes = f"{pair['reason']}; sin eje de perfil medible"
        else:
            axis_line = self._axis_line(axis)
            if axis_line is not None:
                lines.append(axis_line)
            contact = self._intersect(
                center_row,
                center_x,
                axis,
                width,
                height,
            )
            if contact is None:
                notes = f"{pair['reason']}; la intersección con el perfil queda fuera del ROI"

        confidence = self._confidence(pair["score"], axis)
        diagnostics["contact"] = contact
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
    ) -> dict[str, Any]:
        width = int(signed.shape[1])
        split = max(1, width // 2)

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
                score = (
                    0.55 * max(0.0, 1.0 - error / tolerance)
                    + 0.45 * min(1.0, support_score / max(required, 1e-6))
                )
                item = {
                    "y_sup": upper["y"],
                    "y_inf": lower["y"],
                    "polarities": f"{upper['polarity']}{lower['polarity']}",
                    "thickness": observed,
                    "score": score,
                    "status": "ACCEPTED" if not reasons else "REJECTED",
                    "reasons": reasons,
                }
                pairs.append(item)
                if not reasons:
                    valid.append(item)

        valid.sort(key=lambda item: item["score"], reverse=True)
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
            return result

        best = valid[0]
        runner_up = valid[1]["score"] if len(valid) > 1 else None
        margin = float("inf") if runner_up is None else best["score"] - runner_up
        result["score"] = best["score"]
        result["runner_up"] = runner_up
        result["margin"] = margin

        if best["score"] < self.min_pair_score:
            result["reason"] = (
                f"mejor pareja {best['score']:.3f} por debajo de {self.min_pair_score:.3f}"
            )
            return result

        if margin < self.ambiguity_margin:
            result["reason"] = (
                f"margen de ambigüedad {margin:.3f} por debajo de {self.ambiguity_margin:.3f}"
            )
            return result

        upper_edge = next(
            edge for edge in edges if edge["y"] == best["y_sup"] and edge["polarity"] == best["polarities"][0]
        )
        lower_edge = next(
            edge for edge in edges if edge["y"] == best["y_inf"] and edge["polarity"] == best["polarities"][1]
        )
        y_sup = self._refine_row(upper_edge, signed) + y_offset
        y_inf = self._refine_row(lower_edge, signed) + y_offset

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

    @staticmethod
    def _select_axis(groups: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not groups:
            return None
        return max(groups, key=lambda group: (group["support"], -abs(group["b"])))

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
