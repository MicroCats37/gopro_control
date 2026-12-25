"""Publicación opcional del fotograma: overlay -> JPEG -> almacén.

La publicación es una etapa **opcional**: sin ella el worker sigue
calculando la inferencia, el estado y el informe; simplemente no dibuja el
overlay, no codifica el JPEG y no publica el fotograma.

Es también el **único** sitio que llama al overlay, al tensor-a-CPU, al
codificador JPEG y al almacén de fotogramas. Así que desactivar la
publicación es desactivar una pieza, no desenchufar media docena de
llamadas repartidas por el worker.

Los tiempos se miden por etapa: ``overlay_ms`` para el dibujo y
``encode_publish_ms`` para la preparación, la codificación JPEG y la
publicación en el almacén. Si la publicación falla, el error sale con los
tiempos ya medidos: la inferencia no se cae con ella.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from services.pantograph_worker.calibration import NormalizedRect, PantographCalibration
from services.pantograph_worker.contracts import ProcessingResult
from services.pantograph_worker.frame_store import LatestFrameStore
from services.pantograph_worker.jpeg import encode_jpeg
from services.pantograph_worker.overlay import draw_overlay
from services.pantograph_worker.tensor import tensor_to_numpy


@dataclass(frozen=True)
class PublicationTimings:
    """Tiempos de las etapas de publicación.

    ``None`` significa que la etapa no se ejecutó.
    """

    overlay_ms: float | None = None
    encode_publish_ms: float | None = None

    def to_dict(self) -> dict:
        return {
            "overlay_ms": None if self.overlay_ms is None else round(self.overlay_ms, 3),
            "encode_publish_ms": (
                None
                if self.encode_publish_ms is None
                else round(self.encode_publish_ms, 3)
            ),
        }


class PublicationError(RuntimeError):
    """La publicación falló.

    La inferencia sigue viva: el worker registra el error y sigue
    midiendo y publicando el estado. Los tiempos ya medidos se conservan.
    """

    def __init__(
        self,
        message: str,
        *,
        overlay_ms: float | None = None,
        encode_publish_ms: float | None = None,
    ) -> None:
        super().__init__(message)
        self.overlay_ms = overlay_ms
        self.encode_publish_ms = encode_publish_ms


class Publisher(Protocol):
    """Publica el fotograma ya procesado."""

    def publish(
        self,
        tensor: Any,
        result: ProcessingResult,
        *,
        calibration: PantographCalibration | None = None,
        search_roi: NormalizedRect | None = None,
    ) -> PublicationTimings:
        """Dibuja el overlay, codifica el JPEG y publica el fotograma."""


class FramePublisher:
    """La publicación de producción: overlay -> JPEG -> almacén."""

    def __init__(
        self,
        store: LatestFrameStore,
        *,
        overlay: Callable[..., Any] = draw_overlay,
        encoder: Callable[..., bytes] = encode_jpeg,
        to_numpy: Callable[[Any], Any] = tensor_to_numpy,
    ) -> None:
        self._store = store
        self._overlay = overlay
        self._encoder = encoder
        self._to_numpy = to_numpy

    @property
    def store(self) -> LatestFrameStore:
        return self._store

    def publish(
        self,
        tensor: Any,
        result: ProcessingResult,
        *,
        calibration: PantographCalibration | None = None,
        search_roi: NormalizedRect | None = None,
    ) -> PublicationTimings:
        """Publica el fotograma y devuelve los tiempos de cada etapa."""

        overlay_started = time.perf_counter()
        try:
            rendered = self._overlay(
                tensor.float() / 255.0,
                lines=result.lines,
                angle_state=result.angle_state,
                calibration=calibration,
                search_roi=search_roi,
                detector=result.detector,
                contact_point=result.contact_point,
                projected_point=result.projected_point,
                centrality_state=result.centrality_state,
            )
        except Exception as exc:  # noqa: BLE001 - el fallo se acota aquí
            raise PublicationError(
                f"falló el overlay: {type(exc).__name__}: {exc}"
            ) from exc
        overlay_ms = (time.perf_counter() - overlay_started) * 1000.0

        encode_started = time.perf_counter()
        try:
            pixels = (rendered.clamp(0.0, 1.0) * 255.0).to(dtype=tensor.dtype).to("cpu")
            payload = self._encoder(self._to_numpy(pixels))
            self._store.publish(payload, content_type="image/jpeg")
        except Exception as exc:  # noqa: BLE001 - el fallo se acota aquí
            raise PublicationError(
                f"falló la codificación o la publicación: {type(exc).__name__}: {exc}",
                overlay_ms=overlay_ms,
            ) from exc
        encode_publish_ms = (time.perf_counter() - encode_started) * 1000.0

        return PublicationTimings(
            overlay_ms=overlay_ms,
            encode_publish_ms=encode_publish_ms,
        )


__all__ = [
    "FramePublisher",
    "PublicationError",
    "PublicationTimings",
    "Publisher",
]
