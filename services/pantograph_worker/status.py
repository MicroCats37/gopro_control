"""Estado del worker: fuente, FPS procesado, ángulo y último error."""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

from services.pantograph_worker.contracts import (
    AngleState,
    CentralityState,
    SourceState,
    WorkerStatus,
)
from services.pantograph_worker.geometry import Point

FPS_WINDOW = 30


class WorkerStatusTracker:
    """Estado observable del worker para una cámara.

    Es seguro desde varios hilos: el bucle de GStreamer escribe y el
    endpoint HTTP lee.
    """

    def __init__(self, camera_id: str, *, fps_window: int = FPS_WINDOW) -> None:
        self._camera_id = camera_id
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque(maxlen=max(2, fps_window))
        self._source_state: SourceState = "stopped"
        self._angle_degrees: float | None = None
        self._confidence: float = 0.0
        self._angle_state: AngleState = "unavailable"
        self._latency_ms: float | None = None
        self._frames_processed = 0
        self._last_error: str | None = None
        self._detector = "none"
        self._notes = ""
        self._contact_point: Point | None = None
        self._projected_point: Point | None = None
        self._position_mm: float | None = None
        self._offset_mm: float | None = None
        self._centrality: float | None = None
        self._centrality_state: CentralityState = "unavailable"
        self._centrality_in_range: bool | None = None
        self._calibration_version: int | None = None
        self._validity_reason: str | None = None
        self._inference_ms: float | None = None
        self._overlay_ms: float | None = None
        self._encode_publish_ms: float | None = None
        self._total_ms: float | None = None
        self._publication_enabled: bool = True
        self._algorithm_version: str | None = None
        self._conformant: bool = False
        self._accuracy_validated: bool = False

    @property
    def camera_id(self) -> str:
        return self._camera_id

    def set_source_state(self, state: SourceState, error: str | None = None) -> None:
        with self._lock:
            self._source_state = state
            if error is not None:
                self._last_error = error

    def record_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message

    def clear_error(self) -> None:
        with self._lock:
            self._last_error = None

    def record_frame(
        self,
        *,
        timestamp_ns: int,
        latency_ms: float,
        angle_degrees: float | None,
        confidence: float,
        angle_state: AngleState,
        inference_ms: float | None = None,
        overlay_ms: float | None = None,
        encode_publish_ms: float | None = None,
        total_ms: float | None = None,
        publication_enabled: bool = True,
        algorithm_version: str | None = None,
        conformant: bool = False,
        accuracy_validated: bool = False,
        detector: str = "none",
        notes: str = "",
        contact_point: Point | None = None,
        projected_point: Point | None = None,
        position_mm: float | None = None,
        offset_mm: float | None = None,
        centrality: float | None = None,
        centrality_state: CentralityState = "unavailable",
        centrality_in_range: bool | None = None,
        calibration_version: int | None = None,
        validity_reason: str | None = None,
    ) -> None:
        """Registra una imagen procesada y recalcula el FPS.

        ``latency_ms`` conserva su significado de siempre —el tiempo total
        del fotograma— y los tiempos por etapa se guardan aparte.
        """

        now = time.monotonic()
        with self._lock:
            self._timestamps.append(now)
            self._frames_processed += 1
            self._angle_degrees = angle_degrees
            self._confidence = confidence
            self._angle_state = angle_state
            self._latency_ms = latency_ms
            self._inference_ms = inference_ms
            self._overlay_ms = overlay_ms
            self._encode_publish_ms = encode_publish_ms
            self._total_ms = total_ms if total_ms is not None else latency_ms
            self._publication_enabled = publication_enabled
            self._algorithm_version = algorithm_version
            self._conformant = conformant
            self._accuracy_validated = accuracy_validated
            self._detector = detector
            self._notes = notes
            self._contact_point = contact_point
            self._projected_point = projected_point
            self._position_mm = position_mm
            self._offset_mm = offset_mm
            self._centrality = centrality
            self._centrality_state = centrality_state
            self._centrality_in_range = centrality_in_range
            self._calibration_version = calibration_version
            self._validity_reason = validity_reason
            self._last_error = None

    def processed_fps(self) -> float | None:
        with self._lock:
            if len(self._timestamps) < 2:
                return None
            span = self._timestamps[-1] - self._timestamps[0]
            if span <= 0:
                return None
            return (len(self._timestamps) - 1) / span

    def snapshot(self) -> WorkerStatus:
        with self._lock:
            return WorkerStatus(
                camera_id=self._camera_id,
                source_state=self._source_state,
                processed_fps=None,
                angle_degrees=self._angle_degrees,
                confidence=self._confidence,
                angle_state=self._angle_state,
                latency_ms=self._latency_ms,
                frames_processed=self._frames_processed,
                last_error=self._last_error,
                detector=self._detector,
                updated_at=datetime.now(timezone.utc).isoformat(),
                notes=self._notes,
                contact_point=self._contact_point,
                projected_point=self._projected_point,
                position_mm=self._position_mm,
                offset_mm=self._offset_mm,
                centrality=self._centrality,
                centrality_state=self._centrality_state,
                centrality_in_range=self._centrality_in_range,
                calibration_version=self._calibration_version,
                validity_reason=self._validity_reason,
                inference_ms=self._inference_ms,
                overlay_ms=self._overlay_ms,
                encode_publish_ms=self._encode_publish_ms,
                total_ms=self._total_ms,
                publication_enabled=self._publication_enabled,
                algorithm_version=self._algorithm_version,
                conformant=self._conformant,
                accuracy_validated=self._accuracy_validated,
            )

    def status_dict(self) -> dict:
        """Estado como diccionario, con el FPS ya calculado."""

        with self._lock:
            fps = None
            if len(self._timestamps) >= 2:
                span = self._timestamps[-1] - self._timestamps[0]
                if span > 0:
                    fps = (len(self._timestamps) - 1) / span

            return WorkerStatus(
                camera_id=self._camera_id,
                source_state=self._source_state,
                processed_fps=round(fps, 2) if fps is not None else None,
                angle_degrees=self._angle_degrees,
                confidence=round(self._confidence, 4),
                angle_state=self._angle_state,
                latency_ms=round(self._latency_ms, 3) if self._latency_ms is not None else None,
                frames_processed=self._frames_processed,
                last_error=self._last_error,
                detector=self._detector,
                updated_at=datetime.now(timezone.utc).isoformat(),
                notes=self._notes,
                contact_point=self._contact_point,
                projected_point=self._projected_point,
                position_mm=self._position_mm,
                offset_mm=self._offset_mm,
                centrality=round(self._centrality, 6) if self._centrality is not None else None,
                centrality_state=self._centrality_state,
                centrality_in_range=self._centrality_in_range,
                calibration_version=self._calibration_version,
                validity_reason=self._validity_reason,
                inference_ms=(
                    round(self._inference_ms, 3) if self._inference_ms is not None else None
                ),
                overlay_ms=(
                    round(self._overlay_ms, 3) if self._overlay_ms is not None else None
                ),
                encode_publish_ms=(
                    round(self._encode_publish_ms, 3)
                    if self._encode_publish_ms is not None
                    else None
                ),
                total_ms=round(self._total_ms, 3) if self._total_ms is not None else None,
                publication_enabled=self._publication_enabled,
                algorithm_version=self._algorithm_version,
                conformant=self._conformant,
                accuracy_validated=self._accuracy_validated,
            ).to_dict()
