"""Contratos de datos del worker del pantógrafo.

``ProcessingResult`` es lo que devuelve el procesamiento de una imagen y
``WorkerStatus`` es lo que ve el operador. Ambos son serializables a JSON
para que el estado travele por HTTP sin formatos intermedios.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from services.pantograph_worker.geometry import LineSegment, Point

AngleState = Literal["unavailable", "unvalidated", "ok"]
CentralityState = Literal["unavailable", "unvalidated", "ok"]
SourceState = Literal["stopped", "connecting", "streaming", "reconnecting", "error"]

#: Espacio de coordenadas de toda la geometría publicada: píxeles del
#: fotograma completo, con el origen arriba a la izquierda, ``x`` a la
#: derecha e ``y`` abajo. Un recorte es un detalle interno del procesador:
#: quien consume el resultado **no** vuelve a trasladarlo.
COORDINATE_SPACE_FULL_FRAME = "full-frame-pixels"

#: Versión del esquema del estado y del informe. La v1 sigue viva: los
#: campos nuevos se **suman**, y ``latency_ms`` conserva su significado.
STATUS_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class StageTimings:
    """Tiempos por etapa de un fotograma.

    ``inference_ms`` cubre la tensorización y el procesamiento. Los tiempos
    de publicación valen ``None`` cuando no se publicó: esas etapas no se
    ejecutaron, no tardaron cero. ``total_ms`` abarca todo el fotograma,
    con o sin publicación.
    """

    inference_ms: float = 0.0
    overlay_ms: float | None = None
    encode_publish_ms: float | None = None
    total_ms: float = 0.0
    publication_enabled: bool = True

    def to_dict(self) -> dict:
        return {
            "inference_ms": round(self.inference_ms, 3),
            "overlay_ms": None if self.overlay_ms is None else round(self.overlay_ms, 3),
            "encode_publish_ms": (
                None
                if self.encode_publish_ms is None
                else round(self.encode_publish_ms, 3)
            ),
            "total_ms": round(self.total_ms, 3),
            "publication_enabled": self.publication_enabled,
        }


class ProcessingBackendUnavailableError(RuntimeError):
    """Kornia o PyTorch no están disponibles en este entorno."""


class FrameSourceError(RuntimeError):
    """La fuente de fotogramas falló (sonda, arranque, lectura o cierre)."""


@dataclass(frozen=True)
class RawFrame:
    """Un fotograma RGB plano, tal como lo entrega la fuente.

    Es el contrato común de todas las fuentes: los mismos metadatos (tamaño,
    canales e instante) dan el RTSP por GStreamer que un MP4 por ffmpeg.
    """

    data: bytes
    width: int
    height: int
    channels: int = 3
    timestamp_ns: int = 0

    @property
    def frame_bytes(self) -> int:
        """Bytes que ocupa un fotograma completo en este formato."""

        return self.width * self.height * self.channels


class FrameSource(Protocol):
    """Origen de fotogramas.

    El contrato es mínimo a propósito: ``read()`` entrega el siguiente
    fotograma (o ``None`` cuando se acabó el flujo) y ``close()`` libera lo
    que quede, de forma idempotente. Los metadatos son los mismos para
    todas las fuentes, así que un fotograma de ffmpeg es intercambiable con
    uno de GStreamer.
    """

    def read(self) -> RawFrame | None:
        """Siguiente fotograma, o ``None`` si el flujo se ha terminado."""

    def close(self) -> None:
        """Cierra la fuente. Idempotente."""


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
    work_axis: LineSegment | None = None
    work_axis_span_mm: float | None = None


class GeometryDetector(Protocol):
    """Contrato de un detector de geometría del pantógrafo."""

    name: str
    validated: bool

    def detect(self, image: Any) -> Detection:
        """Analiza un fotograma CHW ``(3, H, W)`` y devuelve la detección."""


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

    Toda la geometría viene en coordenadas del **fotograma completo**
    (``coordinate_space``), junto con el tamaño del fotograma. El recorte
    que usa el detector por dentro es un detalle suyo: el procesador lo
    traslada una sola vez y el consumidor no lo vuelve a hacer.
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
    # --- fotograma completo (contrato estable) ---
    frame_width: int | None = None
    frame_height: int | None = None
    coordinate_space: str = COORDINATE_SPACE_FULL_FRAME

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
            "frame_width": self.frame_width,
            "frame_height": self.frame_height,
            "coordinate_space": self.coordinate_space,
        }

    def outside_frame(self) -> tuple[str, ...]:
        """Campos de geometría que se salen del fotograma.

        Es la comprobación de que la traducción al fotograma completo fue
        correcta: si algo se sale, el recorte o el traslado están mal. Sin
        tamaño de fotograma conocido no se puede juzgar nada.
        """

        if self.frame_width is None or self.frame_height is None:
            return ()

        width = float(self.frame_width)
        height = float(self.frame_height)
        outside: list[str] = []

        def check(label: str, x: float, y: float) -> None:
            if not (0.0 <= x <= width and 0.0 <= y <= height):
                outside.append(label)

        for index, line in enumerate(self.lines):
            check(f"lines[{index}]", line.x1, line.y1)
            check(f"lines[{index}]", line.x2, line.y2)

        for index, point in enumerate(self.keypoints):
            check(f"keypoints[{index}]", point[0], point[1])

        if self.contact_point is not None:
            check("contact_point", self.contact_point[0], self.contact_point[1])

        if self.projected_point is not None:
            check("projected_point", self.projected_point[0], self.projected_point[1])

        return tuple(outside)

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
    # --- schema v2: tiempos por etapa y procedencia (aditivos) ---
    schema_version: int = STATUS_SCHEMA_VERSION
    inference_ms: float | None = None
    overlay_ms: float | None = None
    encode_publish_ms: float | None = None
    total_ms: float | None = None
    publication_enabled: bool = True
    algorithm_version: str | None = None
    conformant: bool = False
    accuracy_validated: bool = False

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
            "schema_version": self.schema_version,
            "inference_ms": self.inference_ms,
            "overlay_ms": self.overlay_ms,
            "encode_publish_ms": self.encode_publish_ms,
            "total_ms": self.total_ms,
            "publication_enabled": self.publication_enabled,
            "algorithm_version": self.algorithm_version,
            "conformant": self.conformant,
            "accuracy_validated": self.accuracy_validated,
        }


@dataclass(frozen=True)
class ProcessorMetadata:
    """Identidad estable de un procesador.

    ``validated`` sigue la misma gramática que el ángulo: ``True`` sólo si el
    detector está validado contra una cámara real. ``algorithm_version``
    identifica la versión del algoritmo cuando el procesador la declara (por
    ejemplo, la versión canónica v16.1); si no la declara, es ``None`` y no
    se puede afirmar ninguna conformidad.

    ``conformant`` y ``accuracy_validated`` son las dos puertas de la
    evidencia: por defecto están en ``False`` y sólo se abren con un informe
    de conformidad aprobado y con las etiquetas de referencia.
    """

    name: str
    validated: bool = False
    algorithm_version: str | None = None
    description: str = ""
    conformant: bool = False
    accuracy_validated: bool = False


class Processor(Protocol):
    """Contrato estable del procesamiento de un fotograma.

    El procesador se construye **una vez** por worker y se reutiliza para
    todos los fotogramas. ``reset()`` es idempotente y limpia el estado
    temporal (rastreadores, cachés) antes del primer fotograma, tras una
    reconexión o un cambio de fuente, y cuando el reloj del fotograma
    retrocede. Nunca se llama por fotograma: eso borraría el seguimiento.
    """

    def process(self, image: Any, *, timestamp_ns: int = 0) -> ProcessingResult:
        """Procesa un fotograma y devuelve el resultado en coordenadas
        del fotograma completo."""

    def reset(self) -> None:
        """Olvida el estado temporal. Idempotente."""
