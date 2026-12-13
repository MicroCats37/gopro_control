"""Contratos de datos del worker del pantógrafo.

``ProcessingResult`` es lo que devuelve el procesamiento de una imagen y
``WorkerStatus`` es lo que ve el operador. Ambos son serializables a JSON
para que el estado travele por HTTP sin formatos intermedios.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Sequence

from services.pantograph_worker.geometry import LineSegment, Point

AngleState = Literal["unavailable", "unvalidated", "ok"]
CentralityState = Literal["unavailable", "unvalidated", "ok"]
SourceState = Literal["stopped", "connecting", "streaming", "reconnecting", "error"]


@dataclass(frozen=True)
class ProcessingResult:
    """Resultado de procesar una imagen.

    ``angle_state`` distingue tres situations:

    - ``unavailable``: no hay geometría, el ángulo no existe.
    - ``unvalidated``: hay un valor, pero viene de un detector heurístico que
      todavía no se ha validado contra una cámara real.
    - ``ok``: el detector está validado y el valor es utilizable.

    La centralidad del contacto (``centrality_state``) sigue la misma
    gramática: la primera métrica que se publica es la posición del punto
    de contacto sobre el eje de trabajo, no el ángulo del pantógrafo.

    ``position_mm``, ``offset_mm`` y ``centrality`` son valores **crudos**:
    si el contacto cae fuera del eje, se marca con ``centrality_in_range``
    en ``False`` en vez de recortar el número en silencio. Cuando el estado
    es ``unavailable`` no se publica ningún valor y ``validity_reason``
    explica por qué.
    """

    frame_timestamp_ns: int
    angle_degrees: float | None = None
    confidence: float = 0.0
    angle_state: AngleState = "unavailable"
    latency_ms: float = 0.0
    lines: tuple[LineSegment, ...] = ()
    keypoints: tuple[Point, ...] = ()
    detector: str = "none"
    notes: str = ""
    # --- centralidad del contacto (schema de calibración v1) ---
    contact_point: Point | None = None
    projected_point: Point | None = None
    position_mm: float | None = None
    offset_mm: float | None = None
    centrality: float | None = None
    centrality_state: CentralityState = "unavailable"
    centrality_in_range: bool | None = None
    calibration_version: int | None = None
    validity_reason: str | None = None

    def to_dict(self) -> dict:
        return {
            "frame_timestamp_ns": self.frame_timestamp_ns,
            "angle_degrees": self.angle_degrees,
            "confidence": self.confidence,
            "angle_state": self.angle_state,
            "latency_ms": round(self.latency_ms, 3),
            "lines": [line.to_dict() for line in self.lines],
            "keypoints": [list(point) for point in self.keypoints],
            "detector": self.detector,
            "notes": self.notes,
            "contact_point": list(self.contact_point) if self.contact_point else None,
            "projected_point": list(self.projected_point) if self.projected_point else None,
            "position_mm": self.position_mm,
            "offset_mm": self.offset_mm,
            "centrality": self.centrality,
            "centrality_state": self.centrality_state,
            "centrality_in_range": self.centrality_in_range,
            "calibration_version": self.calibration_version,
            "validity_reason": self.validity_reason,
        }

@dataclass(frozen=True)
class WorkerStatus:
    """Estado del worker para una cámara."""

    camera_id: str
    source_state: SourceState = "stopped"
    processed_fps: float | None = None
    angle_degrees: float | None = None
    confidence: float = 0.0
    angle_state: AngleState = "unavailable"
    latency_ms: float | None = None
    frames_processed: int = 0
    last_error: str | None = None
    detector: str = "none"
    updated_at: str | None = None
    notes: str = ""
    # --- centralidad del contacto ---
    contact_point: Point | None = None
    projected_point: Point | None = None
    position_mm: float | None = None
    offset_mm: float | None = None
    centrality: float | None = None
    centrality_state: CentralityState = "unavailable"
    centrality_in_range: bool | None = None
    calibration_version: int | None = None
    validity_reason: str | None = None

    def to_dict(self) -> dict:
        return {
            "camera_id": self.camera_id,
            "source_state": self.source_state,
            "processed_fps": self.processed_fps,
            "angle_degrees": self.angle_degrees,
            "confidence": self.confidence,
            "angle_state": self.angle_state,
            "latency_ms": self.latency_ms,
            "frames_processed": self.frames_processed,
            "last_error": self.last_error,
            "detector": self.detector,
            "updated_at": self.updated_at,
            "notes": self.notes,
            "contact_point": list(self.contact_point) if self.contact_point else None,
            "projected_point": list(self.projected_point) if self.projected_point else None,
            "position_mm": self.position_mm,
            "offset_mm": self.offset_mm,
            "centrality": self.centrality,
            "centrality_state": self.centrality_state,
            "centrality_in_range": self.centrality_in_range,
            "calibration_version": self.calibration_version,
            "validity_reason": self.validity_reason,
        }
