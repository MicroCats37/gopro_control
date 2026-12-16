"""Detector clásico del pantógrafo con OpenCV (cv2).

El worker procesa la imagen con Kornia/torch, pero la detección clásica
(Canny + HoughLinesP + máscara HSV de oscuros) usa OpenCV sobre numpy:
Hough y LSD no son operaciones diferenciables y kornia no las implementa.
El detector devuelve geometría pura (``LineSegment``/``Point``) y el overlay
la dibuja con operaciones de tensor, así que la GPU no participa aquí.

El detector trabaja dentro del recorte que le pasa el procesador (el ROI de
la calibración, o el fotograma completo si no hay calibración).
"""

from __future__ import annotations

from typing import Any

from services.pantograph_worker.geometry import LineSegment, Point
from services.pantograph_worker.processing import Detection


class Cv2UnavailableError(RuntimeError):
    """OpenCV (cv2) no está disponible en este entorno."""


def _to_rgb_numpy(image: Any):
    """Tensor ``(3,H,W)`` o ``(B,3,H,W)`` -> numpy ``(H,W,3)`` uint8."""

    import numpy as np  # noqa: PLC0415 - import opcional y perezoso

    if image.dim() == 4:
        image = image[0]

    array = image.detach().to("cpu").contiguous().permute(1, 2, 0).numpy()

    if array.dtype != np.uint8:
        array = (array.clip(0.0, 1.0) * 255.0).astype(np.uint8)

    return np.ascontiguousarray(array)


def _is_horizontal(segment: LineSegment, tolerance_degrees: float) -> bool:
    """True cuando la recta está dentro de la tolerancia de la horizontal.

    ``orientation_degrees`` vive en ``[0, 180)``; una horizontal es 0 y una
    recta apenas inclinada cae en 175+ o 5-. La distancia al 0 o al 180 es
    lo que se compara contra la tolerancia.
    """

    angle = segment.orientation_degrees
    distance = min(angle, 180.0 - angle)
    return distance <= tolerance_degrees


class Cv2ContactDetector:
    """Detector clásico del patín y del hilo de contacto.

    Working (dentro del recorte/ROI):

    1. Escala de grises + CLAHE para realzar el contraste local.
    2. Canny para los bordes.
    3. Máscara HSV de oscuros (saturación y valor bajos) para descartar el
       cielo y las estructuras claras del techo: el patín es metal oscuro.
    4. HoughLinesP sobre los bordes enmascarados.
    5. Se filtran las líneas casi horizontales y el patín es la más larga;
       el hilo es la siguiente línea horizontal por encima del patín.

    El punto de contacto es la posición lateral del hilo sobre la fila del
    patín. ``validated`` es ``False``: los umbrales son iniciales y no están
    validados contra una cámara real.
    """

    name = "cv2-contact"
    validated = False

    def __init__(
        self,
        *,
        clahe_clip: float = 2.0,
        canny_low: int = 50,
        canny_high: int = 150,
        hough_threshold: int = 80,
        min_line_length: int = 60,
        max_line_gap: int = 20,
        horizontal_tolerance_degrees: float = 15.0,
        dark_saturation_max: int = 65,
        dark_value_max: int = 120,
    ) -> None:
        self.clahe_clip = clahe_clip
        self.canny_low = canny_low
        self.canny_high = canny_high
        self.hough_threshold = hough_threshold
        self.min_line_length = min_line_length
        self.max_line_gap = max_line_gap
        self.horizontal_tolerance_degrees = horizontal_tolerance_degrees
        self.dark_saturation_max = dark_saturation_max
        self.dark_value_max = dark_value_max

    def detect(self, image: Any) -> Detection:
        try:
            import cv2  # noqa: PLC0415 - import opcional y perezoso
            import numpy as np  # noqa: PLC0415 - import opcional y perezoso
        except ImportError as exc:  # pragma: no cover - depende del entorno
            raise Cv2UnavailableError(
                "OpenCV no está instalado: el detector cv2 necesita cv2."
            ) from exc

        rgb = _to_rgb_numpy(image)
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

        clahe = cv2.createCLAHE(clipLimit=self.clahe_clip, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)

        edges = cv2.Canny(enhanced, self.canny_low, self.canny_high)

        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        dark = cv2.inRange(
            hsv,
            (0, 0, 0),
            (179, self.dark_saturation_max, self.dark_value_max),
        )
        edges = cv2.bitwise_and(edges, edges, mask=dark)

        raw = cv2.HoughLinesP(
            edges,
            1,
            np.pi / 180.0,
            threshold=self.hough_threshold,
            minLineLength=self.min_line_length,
            maxLineGap=self.max_line_gap,
        )

        if raw is None:
            return Detection(
                confidence=0.0,
                notes="HoughLinesP no encontró líneas en el ROI",
            )

        horizontal: list[LineSegment] = []
        for x1, y1, x2, y2 in raw[:, 0]:
            segment = LineSegment(float(x1), float(y1), float(x2), float(y2))
            if _is_horizontal(segment, self.horizontal_tolerance_degrees):
                horizontal.append(segment)

        if not horizontal:
            return Detection(
                confidence=0.0,
                notes="sin líneas horizontales en el ROI",
            )

        horizontal.sort(key=lambda segment: segment.length, reverse=True)
        patin = horizontal[0]
        wire = self._wire_above(horizontal, patin)

        lines = [patin] + ([wire] if wire is not None else [])

        patin_y = (patin.y1 + patin.y2) / 2.0
        if wire is not None:
            contact: Point = ((wire.x1 + wire.x2) / 2.0, patin_y)
        else:
            contact = patin.midpoint

        confidence = min(1.0, patin.length / max(1.0, float(edges.shape[1])))

        return Detection(
            lines=tuple(lines),
            keypoints=(patin.midpoint,),
            confidence=confidence,
            notes="detección clásica: patín + hilo (cv2 HoughLinesP)",
            contact_point=contact,
        )

    def _wire_above(
        self,
        horizontal: list[LineSegment],
        patin: LineSegment,
    ) -> LineSegment | None:
        """El hilo de contacto: la línea horizontal más cercana por encima."""

        patin_y = (patin.y1 + patin.y2) / 2.0
        candidates = [
            segment
            for segment in horizontal
            if segment is not patin
            and (segment.y1 + segment.y2) / 2.0 < patin_y - 4.0
        ]

        if not candidates:
            return None

        return min(
            candidates,
            key=lambda segment: abs((segment.y1 + segment.y2) / 2.0 - patin_y),
        )
