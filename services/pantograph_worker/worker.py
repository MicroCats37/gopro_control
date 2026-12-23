"""Orquestación del worker: GStreamer -> tensor -> Kornia -> overlay -> JPEG.

El bucle corre en un hilo aparte del servidor HTTP: ``appsink`` es un
``pull`` bloqueante y el endpoint MJPEG sólo lee la última imagen del
almacén.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from services.pantograph_worker.calibration import PantographCalibration
from services.pantograph_worker.config import PantographCamera
from services.pantograph_worker.contracts import ProcessingResult
from services.pantograph_worker.frame_store import LatestFrameStore
from services.pantograph_worker.gstreamer_source import (
    BackoffPolicy,
    GstFrameReader,
    VideoFrame,
    build_file_pipeline,
    build_rtsp_pipeline,
)
from services.pantograph_worker.jpeg import encode_jpeg
from services.pantograph_worker.overlay import draw_overlay
from services.pantograph_worker.processing import (
    GeometryDetector,
    KorniaPantographProcessor,
    NullDetector,
)
from services.pantograph_worker.reports import CentralityReportWriter, CentralitySample
from services.pantograph_worker.status import WorkerStatusTracker
from services.pantograph_worker.tensor import buffer_to_tensor, tensor_to_numpy


@dataclass(frozen=True)
class WorkerSource:
    """De dónde saca el worker los fotogramas."""

    kind: str = "rtsp"
    path: str | None = None

    @classmethod
    def rtsp(cls) -> "WorkerSource":
        return cls(kind="rtsp")

    @classmethod
    def file(cls, path: str) -> "WorkerSource":
        return cls(kind="file", path=path)


class PantographWorker:
    """Procesa la imagen de una cámara y publica el resultado renderizado."""

    def __init__(
        self,
        camera: PantographCamera,
        *,
        source: WorkerSource | None = None,
        processor: KorniaPantographProcessor | None = None,
        detector: GeometryDetector | None = None,
        store: LatestFrameStore | None = None,
        status: WorkerStatusTracker | None = None,
        reader_factory: Callable[[PantographCamera], GstFrameReader] | None = None,
        backoff: BackoffPolicy | None = None,
        device: str | None = None,
        calibration: PantographCalibration | None = None,
        report_writer: CentralityReportWriter | None = None,
    ) -> None:
        self._camera = camera
        self._source = source or WorkerSource.rtsp()
        self._calibration = calibration
        self._report = report_writer

        if processor is not None:
            if calibration is not None and hasattr(processor, "calibration"):
                processor.calibration = calibration
            self._processor = processor
        else:
            self._processor = KorniaPantographProcessor(
                detector or NullDetector(),
                calibration=calibration,
            )

        self._store = store or LatestFrameStore()
        self._status = status or WorkerStatusTracker(camera.camera_id)
        self._reader_factory = reader_factory or self._default_reader
        self._backoff = backoff or BackoffPolicy()
        self._device = device
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._calibration_lock = threading.Lock()

    @property
    def camera(self) -> PantographCamera:
        return self._camera

    @property
    def calibration(self) -> PantographCalibration | None:
        return self._calibration

    @property
    def source(self) -> WorkerSource:
        return self._source

    def set_calibration(self, calibration: PantographCalibration | None) -> None:
        """Aplica una calibración nueva sin reconstruir el worker.

        El detector busca dentro del ROI y la centralidad se proyecta sobre
        el eje; al guardar una calibración desde el frontend no hace falta
        reiniciar nada.
        """

        with self._calibration_lock:
            self._calibration = calibration
            if hasattr(self._processor, "calibration"):
                self._processor.calibration = calibration

    @property
    def store(self) -> LatestFrameStore:
        return self._store

    @property
    def status(self) -> WorkerStatusTracker:
        return self._status

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Arranca el hilo de captura (idempotente)."""

        if self.running:
            return

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"pantograph-{self._camera.camera_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Pide al hilo que pare y espera a que termine."""

        self._stop_event.set()
        thread = self._thread
        self._thread = None

        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

        self._status.set_source_state("stopped")

    def process_frame(self, frame: VideoFrame) -> ProcessingResult:
        """Procesa un fotograma y publica el resultado.

        Se expone para poder ejercitar el camino completo con un fotograma
        sintético, sin GStreamer.
        """

        started = time.perf_counter()

        tensor = buffer_to_tensor(
            frame.data,
            frame.width,
            frame.height,
            channels=frame.channels,
            device=self._device,
        )

        with self._calibration_lock:
            result = self._processor.process(tensor, timestamp_ns=frame.timestamp_ns)
            calibration = self._calibration
            search_roi = self._processor.search_roi

        rendered = draw_overlay(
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
        pixels = (rendered.clamp(0.0, 1.0) * 255.0).to(dtype=tensor.dtype).to("cpu")
        payload = encode_jpeg(tensor_to_numpy(pixels))

        self._store.publish(payload, content_type="image/jpeg")

        latency_ms = (time.perf_counter() - started) * 1000.0
        self._status.record_frame(
            timestamp_ns=frame.timestamp_ns,
            latency_ms=latency_ms,
            angle_degrees=result.angle_degrees,
            confidence=result.confidence,
            angle_state=result.angle_state,
            detector=result.detector,
            notes=result.notes,
            contact_point=result.contact_point,
            projected_point=result.projected_point,
            position_mm=result.position_mm,
            offset_mm=result.offset_mm,
            centrality=result.centrality,
            centrality_state=result.centrality_state,
            centrality_in_range=result.centrality_in_range,
            calibration_version=result.calibration_version,
            validity_reason=result.validity_reason,
        )

        self._write_sample(result)

        return result

    def _write_sample(self, result: ProcessingResult) -> None:
        """Guarda la muestra de centralidad, si hay informe configurado."""

        if self._report is None:
            return

        sample = CentralitySample.from_result(
            result,
            camera_id=self._camera.camera_id,
            source_kind=self._source.kind,
            source_ref=self._source_ref(),
        )

        try:
            self._report.write(sample)
        except OSError:  # pragma: no cover - el informe nunca rompe el bucle
            pass

    def _source_ref(self) -> str:
        """De dónde vienen los fotogramas: URL RTSP o ruta del fichero."""

        if self._source.kind == "file":
            return self._source.path or ""

        return self._camera.rtsp_url

    def status_dict(self) -> dict:
        return self._status.status_dict()

    def _default_reader(self, camera: PantographCamera) -> GstFrameReader:
        if self._source.kind == "file":
            if not self._source.path:
                raise ValueError("el modo fichero necesita una ruta")
            pipeline = build_file_pipeline(
                self._source.path,
                width=camera.width,
                height=camera.height,
            )
        else:
            pipeline = build_rtsp_pipeline(camera)

        return GstFrameReader(pipeline, on_state=self._status.set_source_state)

    def _run(self) -> None:
        attempt = 0

        while not self._stop_event.is_set():
            reader: GstFrameReader | None = None
            try:
                reset_detector = getattr(self._processor.detector, "reset", None)
                if callable(reset_detector):
                    reset_detector()
                reader = self._reader_factory(self._camera)
                self._status.set_source_state("connecting")
                reader.connect()
                attempt = 0
                first_frame = True

                for frame in reader.frames():
                    if self._stop_event.is_set():
                        break
                    if first_frame:
                        self._status.set_source_state("streaming")
                        first_frame = False
                    try:
                        self.process_frame(frame)
                    except Exception as exc:  # noqa: BLE001 - el bucle no muere
                        self._status.record_error(
                            f"{type(exc).__name__}: {exc}"
                        )
            except Exception as exc:  # noqa: BLE001 - reconexión con backoff
                self._status.record_error(f"{type(exc).__name__}: {exc}")
                self._status.set_source_state("reconnecting")
                attempt += 1
                delay = self._backoff.delay_for(attempt)
                self._stop_event.wait(delay)
            finally:
                if reader is not None:
                    try:
                        reader.disconnect()
                    except Exception:  # noqa: BLE001 - cierre best effort
                        pass
