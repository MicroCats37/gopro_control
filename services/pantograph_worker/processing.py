"""Procesamiento del fotograma con Kornia (y sólo Kornia para la imagen).

El contrato de salida es ``ProcessingResult``: instante del fotograma,
rectas y puntos detectados, ángulo, confianza y latencia.

Sobre el ángulo: el detector incluido es **heurístico** (orientaciones de
gradiente), no un modelo entrenado ni validado contra una cámara real. Por
eso su resultado se marca como ``unvalidated`` y el estado por defecto es
``unavailable``. No se afirma un ángulo real del pantógrafo hasta que haya
un detector validado.

La **primera métrica** de este módulo es la centralidad del punto de
contacto: con una calibración (ROI + eje de trabajo) el detector busca la
banda de contacto dentro del ROI y el punto se proyecta sobre el eje. El
mismo criterio de honestidad se aplica: el detector heurístico de contacto
publica ``unvalidated`` y ``NullDetector`` sigue siendo el valor por
defecto.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Protocol, Sequence

from services.pantograph_worker.calibration import (
    CentralityMeasurement,
    PantographCalibration,
)
from services.pantograph_worker.contracts import (
    AngleState,
    CentralityState,
    ProcessingResult,
)
from services.pantograph_worker.geometry import (
    LineSegment,
    Point,
    pantograph_angle_degrees,
    select_pantograph_arms,
)

DEFAULT_MIN_CONFIDENCE = 0.15


class ProcessingBackendUnavailableError(RuntimeError):
    """Kornia o PyTorch no están disponibles en este entorno."""


@dataclass(frozen=True)
class Detection:
    """Lo que un detector devuelve: rectas, puntos y confianza.

    ``contact_point`` es el punto de contacto candidato, en coordenadas de
    píxel **del recorte que se ha detectado** (el procesador lo traslada al
    fotograma completo).
    """

    lines: tuple[LineSegment, ...] = ()
    keypoints: tuple[Point, ...] = ()
    confidence: float = 0.0
    notes: str = ""
    contact_point: Point | None = None


class GeometryDetector(Protocol):
    """Contrato de un detector de geometría del pantógrafo."""

    name: str
    validated: bool

    def detect(self, image: Any) -> Detection:
        """Analiza un lote ``(B, 3, H, W)`` y devuelve la detección."""


class NullDetector:
    """Detector vacío: el ángulo siempre queda ``unavailable``."""

    name = "none"
    validated = False

    def detect(self, image: Any) -> Detection:
        return Detection(
            lines=(),
            keypoints=(),
            confidence=0.0,
            notes="ningún detector de geometría configurado",
        )


class KorniaGradientDetector:
    """Detector heurístico de los brazos del pantógrafo.

    Working:

    1. La imagen se pasa a gris, se suaviza y se calcula el gradiente con
       ``kornia.filters.sobel``.
    2. Los píxeles con gradiente fuerte forman la máscara de aristas.
    3. La orientación de la arista se histograma en ``[0, 180)`` y se buscan
       los picos: cada pico es la dirección de una recta.
    4. Los píxeles de cada pico se ajustan a una recta por PCA.

    No es un modelo validado: sirve para tener una señal medible, y por eso
    ``validated`` es ``False`` y el ángulo se publica como ``unvalidated``.
    """

    name = "kornia-gradient-orientation"
    validated = False

    def __init__(
        self,
        *,
        edge_percentile: float = 92.0,
        orientation_bins: int = 36,
        orientation_tolerance_degrees: float = 10.0,
        max_candidates: int = 4,
        min_edge_pixels: int = 200,
        vertical_tolerance_degrees: float = 35.0,
        min_line_length: float = 40.0,
    ) -> None:
        self.edge_percentile = edge_percentile
        self.orientation_bins = orientation_bins
        self.orientation_tolerance_degrees = orientation_tolerance_degrees
        self.max_candidates = max_candidates
        self.min_edge_pixels = min_edge_pixels
        self.vertical_tolerance_degrees = vertical_tolerance_degrees
        self.min_line_length = min_line_length

    def detect(self, image: Any) -> Detection:
        try:
            import kornia  # noqa: PLC0415 - import opcional y perezoso
            import torch  # noqa: PLC0415 - import opcional y perezoso
        except ImportError as exc:  # pragma: no cover - depende del entorno
            raise ProcessingBackendUnavailableError(
                "Kornia no está instalado: el procesamiento necesita kornia."
            ) from exc

        if image.dim() == 3:
            image = image.unsqueeze(0)

        gray = kornia.color.rgb_to_grayscale(image.float() / 255.0)
        blurred = kornia.filters.gaussian_blur2d(gray, (5, 5), (1.5, 1.5))
        grad_x, grad_y = kornia.filters.sobel(blurred, normalized=True)
        magnitude = torch.sqrt(grad_x * grad_x + grad_y * grad_y)

        threshold = torch.quantile(magnitude.flatten(), self.edge_percentile / 100.0)
        mask = magnitude[0, 0] >= threshold

        rows, columns = torch.nonzero(mask, as_tuple=True)
        if columns.numel() < self.min_edge_pixels:
            return Detection(
                confidence=0.0,
                notes="no hay aristas suficientes en el fotograma",
            )

        weights = magnitude[0, 0][rows, columns]
        gradient_angle = torch.atan2(grad_y[0, 0][rows, columns], grad_x[0, 0][rows, columns])
        line_angle = torch.rad2deg(gradient_angle + math.pi / 2.0) % 180.0

        histogram = torch.zeros(self.orientation_bins, dtype=torch.float32)
        bins = torch.clamp(
            (line_angle / 180.0 * self.orientation_bins).long(),
            0,
            self.orientation_bins - 1,
        )
        histogram.scatter_add_(0, bins, weights)

        total_weight = float(histogram.sum().item())
        if total_weight <= 0.0:
            return Detection(confidence=0.0, notes="histograma de aristas vacío")

        candidates = self._peaks(histogram)
        if not candidates:
            return Detection(confidence=0.0, notes="sin picos de orientación")

        lines: list[LineSegment] = []
        explained = 0.0

        for bin_index in candidates:
            center = (bin_index + 0.5) * 180.0 / self.orientation_bins
            delta = (line_angle - center + 90.0) % 180.0 - 90.0
            selected = delta.abs() <= self.orientation_tolerance_degrees

            if int(selected.sum().item()) < 2:
                continue

            segment = self._fit_line(
                rows[selected].to(torch.float32),
                columns[selected].to(torch.float32),
            )
            if segment is None:
                continue

            lines.append(segment)
            explained += float(histogram[bin_index].item())

        if not lines:
            return Detection(confidence=0.0, notes="no se pudo ajustar ninguna recta")

        density = min(1.0, columns.numel() / max(1.0, 0.02 * magnitude.shape[-1] * magnitude.shape[-2]))
        confidence = max(0.0, min(1.0, (explained / total_weight) * density))

        return Detection(
            lines=tuple(lines),
            keypoints=tuple(segment.midpoint for segment in lines),
            confidence=confidence,
            notes="detección heurística por orientación de gradiente",
        )

    def _peaks(self, histogram: Any) -> list[int]:
        """Índices de los picos locales del histograma, del más alto al más bajo."""

        values = histogram.tolist()
        candidates: list[int] = []

        for index, value in enumerate(values):
            previous = values[index - 1] if index > 0 else 0.0
            following = values[index + 1] if index + 1 < len(values) else 0.0
            if value >= previous and value >= following and value > 0.0:
                candidates.append(index)

        candidates.sort(key=lambda index: values[index], reverse=True)
        return candidates[: self.max_candidates]

    def _fit_line(self, rows: Any, columns: Any) -> LineSegment | None:
        """Ajusta una recta por PCA a los píxeles de arista seleccionados."""

        import torch  # noqa: PLC0415 - import opcional y perezoso

        points = torch.stack([columns, rows], dim=1)
        centroid = points.mean(dim=0)
        centered = points - centroid

        covariance = (centered.T @ centered) / max(1, centered.shape[0] - 1)
        try:
            _, eigenvectors = torch.linalg.eigh(covariance)
        except RuntimeError:  # pragma: no cover - defensivo
            return None

        direction = eigenvectors[:, -1]
        if float(direction.norm().item()) == 0.0:
            return None

        projection = centered @ direction
        low = float(projection.min().item())
        high = float(projection.max().item())

        start = centroid + direction * low
        end = centroid + direction * high

        segment = LineSegment(
            x1=float(start[0].item()),
            y1=float(start[1].item()),
            x2=float(end[0].item()),
            y2=float(end[1].item()),
        )

        if segment.length < self.min_line_length:
            return None

        return segment


class KorniaContactStripDetector:
    """Detector heurístico del **punto de contacto** del pantógrafo.

    Working (todo dentro del ROI que le pasa el procesador):

    1. La imagen se pasa a gris y se suaviza con una gaussiana.
    2. El **hilo** (catenaria) se busca como la fila con más aristas
       verticales continuas: una línea horizontal deja gradiente vertical
       fuerte a lo largo de casi toda la anchura.
    3. La **banda de contacto** (el strip) se busca como la banda contigua
       de filas más brillantes, la más cercana al hilo.
    4. El punto de contacto es el centroide de los píxeles brillantes de
       esa banda, situado en la fila del hilo.

    No es un modelo validado: ``validated`` es ``False`` y la centralidad
    se publica como ``unvalidated``. Los umbrales son heurísticos y no
    están validados contra una cámara real.
    """

    name = "kornia-contact-strip"
    validated = False

    def __init__(
        self,
        *,
        bright_percentile: float = 85.0,
        wire_percentile: float = 97.0,
        max_band_rows: int = 64,
    ) -> None:
        self.bright_percentile = bright_percentile
        self.wire_percentile = wire_percentile
        self.max_band_rows = max_band_rows

    def detect(self, image: Any) -> Detection:
        try:
            import kornia  # noqa: PLC0415 - import opcional y perezoso
            import torch  # noqa: PLC0415 - import opcional y perezoso
        except ImportError as exc:  # pragma: no cover - depende del entorno
            raise ProcessingBackendUnavailableError(
                "Kornia no está instalado: el procesamiento necesita kornia."
            ) from exc

        if image.dim() == 3:
            image = image.unsqueeze(0)

        gray = kornia.color.rgb_to_grayscale(image.float() / 255.0)
        blurred = kornia.filters.gaussian_blur2d(gray, (5, 5), (1.5, 1.5))
        gradients = kornia.filters.spatial_gradient(
            blurred,
            mode="sobel",
            order=1,
            normalized=True,
        )
        grad_y = gradients[:, :, 1]

        height, width = int(blurred.shape[-2]), int(blurred.shape[-1])
        if height < 3 or width < 3:
            return Detection(
                confidence=0.0,
                notes="el ROI es demasiado pequeño para buscar el contacto",
            )

        profile = blurred[0, 0].mean(dim=1)
        vertical = grad_y[0, 0].abs()

        wire_threshold = torch.quantile(vertical, self.wire_percentile / 100.0)
        continuity = (vertical >= wire_threshold).to(torch.float32).mean(dim=1)
        wire_row = int(torch.argmax(continuity).item())

        bright_threshold = torch.quantile(profile, self.bright_percentile / 100.0)
        band = self._band_near(profile >= bright_threshold, wire_row)

        if band is None:
            return Detection(
                confidence=0.0,
                notes="no se encontró una banda brillante de contacto",
            )

        top, bottom = band
        rows = blurred[0, 0, top : bottom + 1, :]
        band_level = profile[top : bottom + 1].mean()
        mask = (rows >= band_level).to(torch.float32)
        weights = rows * mask
        total = float(weights.sum().item())

        if total <= 0.0:
            return Detection(
                confidence=0.0,
                notes="la banda de contacto no tiene píxeles brillantes",
            )

        columns = torch.arange(width, dtype=torch.float32)
        contact_x = float((weights.sum(dim=0) * columns).sum().item()) / total
        contact_y = float(wire_row)

        confidence = self._confidence(
            continuity=float(continuity[wire_row].item()),
            contrast=self._contrast(profile, band_level),
            margin=self._margin(contact_x, width),
            proximity=self._proximity(top, bottom, wire_row),
        )

        return Detection(
            lines=(),
            keypoints=((contact_x, contact_y),),
            confidence=confidence,
            notes="detección heurística de la banda de contacto",
            contact_point=(contact_x, contact_y),
        )

    def _band_near(self, bright: Any, wire_row: int) -> tuple[int, int] | None:
        """Banda contigua de filas brillantes más cercana al hilo."""

        flags = [bool(value) for value in bright.tolist()]
        runs: list[tuple[int, int]] = []
        start: int | None = None

        for index, flag in enumerate(flags):
            if flag and start is None:
                start = index
            elif not flag and start is not None:
                runs.append((start, index - 1))
                start = None

        if start is not None:
            runs.append((start, len(flags) - 1))

        if not runs:
            return None

        best = min(
            runs,
            key=lambda run: min(abs(run[0] - wire_row), abs(run[1] - wire_row)),
        )

        if best[1] - best[0] + 1 > self.max_band_rows:
            top = max(best[0], wire_row - self.max_band_rows // 2)
            return (top, min(best[1], top + self.max_band_rows - 1))

        return best

    @staticmethod
    def _contrast(profile: Any, band_level: Any) -> float:
        """Contraste de la banda respecto al resto de la imagen."""

        spread = float(profile.max().item()) - float(profile.min().item())
        if spread <= 0.0:
            return 0.0

        contrast = (float(band_level) - float(profile.mean().item())) / spread
        return max(0.0, min(1.0, contrast))

    @staticmethod
    def _margin(contact_x: float, width: int) -> float:
        """Margen del contacto respecto a los bordes del ROI."""

        if width <= 1:
            return 0.0

        margin = min(contact_x, width - 1.0 - contact_x) / ((width - 1.0) / 2.0)
        return max(0.0, min(1.0, margin))

    def _proximity(self, top: int, bottom: int, wire_row: int) -> float:
        """Cercanía de la banda brillante al hilo detectado."""

        distance = abs((top + bottom) / 2.0 - wire_row)
        return max(0.0, min(1.0, 1.0 - distance / max(1.0, self.max_band_rows)))

    def _confidence(
        self,
        *,
        continuity: float,
        contrast: float,
        margin: float,
        proximity: float,
    ) -> float:
        """Confianza heurística: cuanto más cerca de una banda nítida, más."""

        score = (
            0.4 * max(0.0, min(1.0, continuity))
            + 0.3 * contrast
            + 0.2 * margin
            + 0.1 * proximity
        )
        return max(0.0, min(1.0, score))


def _translate_point(point: Point, origin: tuple[float, float]) -> Point:
    """Traslada un punto del recorte al fotograma completo."""

    return (point[0] + origin[0], point[1] + origin[1])


def _translate_segment(
    segment: LineSegment,
    origin: tuple[float, float],
) -> LineSegment:
    """Traslada un segmento del recorte al fotograma completo."""

    dx, dy = origin
    return LineSegment(
        x1=segment.x1 + dx,
        y1=segment.y1 + dy,
        x2=segment.x2 + dx,
        y2=segment.y2 + dy,
    )


class KorniaPantographProcessor:
    """Aplica el detector y devuelve el contrato de procesamiento.

    La latencia que se devuelve es la del procesamiento (detección); el
    worker mide además la latencia total de la imagen.

    Con una calibración el detector trabaja **dentro del ROI** y el
    resultado se devuelve en coordenadas del fotograma completo: el recorte
    es un detalle interno, ni el contrato ni el overlay dependen de él.
    """

    def __init__(
        self,
        detector: GeometryDetector | None = None,
        *,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        calibration: PantographCalibration | None = None,
    ) -> None:
        self._detector = detector or NullDetector()
        self._min_confidence = min_confidence
        self._calibration = calibration

    @property
    def detector(self) -> GeometryDetector:
        return self._detector

    @property
    def calibration(self) -> PantographCalibration | None:
        return self._calibration

    @calibration.setter
    def calibration(self, value: PantographCalibration | None) -> None:
        self._calibration = value

    def process(self, image: Any, *, timestamp_ns: int = 0) -> ProcessingResult:
        started = time.perf_counter()

        frame_size = self._frame_size(image)
        crop, origin = self._crop(image, frame_size)
        detection = self._detector.detect(crop)

        lines = tuple(_translate_segment(line, origin) for line in detection.lines)
        keypoints = tuple(_translate_point(point, origin) for point in detection.keypoints)
        contact = (
            _translate_point(detection.contact_point, origin)
            if detection.contact_point is not None
            else None
        )

        arms = select_pantograph_arms(
            lines,
            vertical_tolerance_degrees=getattr(
                self._detector, "vertical_tolerance_degrees", 35.0
            ),
        )
        angle = pantograph_angle_degrees(arms) if arms is not None else None

        if angle is None or detection.confidence < self._min_confidence:
            state: AngleState = "unavailable"
            angle = None
        elif getattr(self._detector, "validated", False):
            state = "ok"
        else:
            state = "unvalidated"

        measurement, centrality_state, validity_reason = self._centrality(
            detection,
            contact,
            frame_size,
        )

        latency_ms = (time.perf_counter() - started) * 1000.0

        return ProcessingResult(
            frame_timestamp_ns=timestamp_ns,
            angle_degrees=angle,
            confidence=detection.confidence,
            angle_state=state,
            latency_ms=latency_ms,
            lines=lines,
            keypoints=keypoints,
            detector=getattr(self._detector, "name", "none"),
            notes=detection.notes,
            contact_point=contact,
            projected_point=measurement.projected_point if measurement else None,
            position_mm=measurement.position_mm if measurement else None,
            offset_mm=measurement.offset_mm if measurement else None,
            centrality=measurement.centrality if measurement else None,
            centrality_state=centrality_state,
            centrality_in_range=measurement.in_range if measurement else None,
            calibration_version=self._calibration.schema_version if self._calibration else None,
            validity_reason=validity_reason,
        )

    def _centrality(
        self,
        detection: Detection,
        contact: Point | None,
        frame_size: tuple[int, int] | None,
    ) -> tuple[CentralityMeasurement | None, CentralityState, str | None]:
        """Mide la centralidad del contacto y explica su estado."""

        if self._calibration is None:
            return None, "unavailable", "no hay calibración cargada"

        if frame_size is None:
            return None, "unavailable", "no se pudo determinar el tamaño del fotograma"

        if contact is None:
            return (
                None,
                "unavailable",
                detection.notes or "no se detectó el punto de contacto",
            )

        if detection.confidence < self._min_confidence:
            return None, "unavailable", "confianza por debajo del mínimo"

        measurement = self._calibration.measure(contact, frame_size[0], frame_size[1])

        if getattr(self._detector, "validated", False):
            return measurement, "ok", None

        return measurement, "unvalidated", None

    @staticmethod
    def _frame_size(image: Any) -> tuple[int, int] | None:
        """Tamaño ``(ancho, alto)`` del fotograma, si la imagen lo expone."""

        shape = getattr(image, "shape", None)
        if shape is None:
            return None

        try:
            height = int(shape[-2])
            width = int(shape[-1])
        except (TypeError, IndexError, ValueError):
            return None

        if height <= 0 or width <= 0:
            return None

        return (width, height)

    def _crop(
        self,
        image: Any,
        frame_size: tuple[int, int] | None,
    ) -> tuple[Any, tuple[float, float]]:
        """Recorta al ROI y devuelve el origen del recorte en píxeles."""

        if self._calibration is None or frame_size is None:
            return image, (0.0, 0.0)

        width, height = frame_size
        x0, y0, x1, y1 = self._calibration.pixel_bounds(width, height)

        if x1 <= x0 or y1 <= y0:
            return image, (0.0, 0.0)

        try:
            crop = image[:, y0:y1, x0:x1]
        except (TypeError, IndexError):  # pragma: no cover - defensivo
            return image, (0.0, 0.0)

        if getattr(crop, "shape", (0, 0))[-2] < 3 or getattr(crop, "shape", (0, 0))[-1] < 3:
            return image, (0.0, 0.0)

        return crop, (float(x0), float(y0))


def build_processor(
    detector_name: str = "none",
    *,
    calibration: PantographCalibration | None = None,
    **kwargs: Any,
) -> KorniaPantographProcessor:
    """Construye el procesador a partir del nombre del detector.

    ``none`` es el valor por defecto y seguro: sin detector no hay centralidad
    ni ángulo. Los detectores heurísticos hay que pedirlos explícitamente.
    """

    if detector_name == "kornia-gradient-orientation":
        return KorniaPantographProcessor(
            KorniaGradientDetector(**kwargs),
            calibration=calibration,
        )

    if detector_name == "kornia-contact-strip":
        return KorniaPantographProcessor(
            KorniaContactStripDetector(**kwargs),
            calibration=calibration,
        )

    if detector_name == "cv2-contact":
        from services.pantograph_worker.detector_cv2 import (  # noqa: PLC0415
            Cv2ContactDetector,
        )

        return KorniaPantographProcessor(
            Cv2ContactDetector(**kwargs),
            calibration=calibration,
        )

    return KorniaPantographProcessor(NullDetector(), calibration=calibration)
