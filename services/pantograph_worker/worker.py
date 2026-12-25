"""Orquestación del worker: GStreamer -> tensor -> Kornia -> overlay -> JPEG.

El bucle corre en un hilo aparte del servidor HTTP: ``appsink`` es un
``pull`` bloqueante y el endpoint MJPEG sólo lee la última imagen del
almacén.

El fotograma pasa por dos etapas bien separadas:

- **inferencia**: tensorizar y procesar. Siempre ocurre.
- **publicación**: overlay, JPEG y publicación en el almacén. Es opcional:
  sin publicación el worker sigue midiendo, publicando estado y escribiendo
  el informe.

Cada etapa lleva su tiempo, y ``latency_ms`` sigue siendo el total.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from services.pantograph_worker.calibration import PantographCalibration
from services.pantograph_worker.config import PantographCamera
from services.pantograph_worker.contracts import ProcessingResult, RawFrame
from services.pantograph_worker.frame_store import LatestFrameStore
from services.pantograph_worker.processors.legacy import (
    GeometryDetector,
    KorniaPantographProcessor,
    NullDetector,
)
from services.pantograph_worker.publication import (
    FramePublisher,
    PublicationError,
    PublicationTimings,
    Publisher,
)
from services.pantograph_worker.reports import CentralityReportWriter, CentralitySample
from services.pantograph_worker.sources.gstreamer import (
    BackoffPolicy,
    GstFrameReader,
    VideoFrame,
    build_file_pipeline,
    build_rtsp_pipeline,
)
from services.pantograph_worker.status import WorkerStatusTracker
from services.pantograph_worker.tensor import RawFrameTensorizer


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
        publisher: Publisher | None = None,
        publish: bool = True,
        tensorizer: RawFrameTensorizer | None = None,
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
        self._last_timestamp_ns: int | None = None
        # El dispositivo se resuelve una sola vez, al arrancar: el
        # tensorizador es el único que coloca los tensores.
        self._tensorizer = tensorizer or RawFrameTensorizer(device=device)
        # La publicación es opcional: sin publicador no se dibuja el
        # overlay, no se codifica el JPEG y no se publica el fotograma.
        if publisher is not None:
            self._publisher: Publisher | None = publisher
        elif publish:
            self._publisher = FramePublisher(self._store)
        else:
            self._publisher = None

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
        """Procesa un fotograma: inferencia y, si está, publicación.

        Se expone para poder ejercitar el camino completo con un fotograma
        sintético, sin GStreamer.
        """

        started = time.perf_counter()

        inference_started = time.perf_counter()
        with self._calibration_lock:
            self.note_frame_timestamp(frame.timestamp_ns)
            tensor = self._tensorizer.to_tensor(
                RawFrame(
                    data=frame.data,
                    width=frame.width,
                    height=frame.height,
                    channels=frame.channels,
                    timestamp_ns=frame.timestamp_ns,
                )
            )
            result = self._processor.process(tensor, timestamp_ns=frame.timestamp_ns)
            calibration = self._calibration
            search_roi = self._processor.search_roi
        inference_ms = (time.perf_counter() - inference_started) * 1000.0

        timings, publication_error = self._publish(
            tensor,
            result,
            calibration=calibration,
            search_roi=search_roi,
        )
        total_ms = (time.perf_counter() - started) * 1000.0

        self._status.record_frame(
            timestamp_ns=frame.timestamp_ns,
            latency_ms=total_ms,
            inference_ms=inference_ms,
            overlay_ms=timings.overlay_ms,
            encode_publish_ms=timings.encode_publish_ms,
            total_ms=total_ms,
            publication_enabled=self._publisher is not None,
            algorithm_version=self._processor.metadata.algorithm_version,
            conformant=self._processor.metadata.conformant,
            accuracy_validated=self._processor.metadata.accuracy_validated,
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

        if publication_error is not None:
            # La inferencia ya está: el fallo de publicación se acota aquí.
            self._status.record_error(publication_error)

        self._write_sample(result, timings, inference_ms, total_ms)

        return result

    def _publish(
        self,
        tensor: Any,
        result: ProcessingResult,
        *,
        calibration: PantographCalibration | None,
        search_roi: Any,
    ) -> tuple[PublicationTimings, str | None]:
        """Publica el fotograma si hay publicación.

        Devuelve los tiempos de la etapa y el error, si lo hubo. Un fallo de
        publicación **no** se lleva por delante la inferencia: el fotograma
        ya está medido y se sigue publicando el estado.
        """

        publisher = self._publisher
        if publisher is None:
            return PublicationTimings(), None

        try:
            return (
                publisher.publish(
                    tensor,
                    result,
                    calibration=calibration,
                    search_roi=search_roi,
                ),
                None,
            )
        except PublicationError as exc:
            return (
                PublicationTimings(
                    overlay_ms=exc.overlay_ms,
                    encode_publish_ms=exc.encode_publish_ms,
                ),
                str(exc),
            )

    def note_frame_timestamp(self, timestamp_ns: int) -> bool:
        """Registra el reloj del fotograma y reinicia si retrocede.

        Una regresión de tiempo significa que la fuente se reinició o que se
        encadenó otro clip: el estado temporal anterior ya no vale y hay que
        olvidarlo. ``reset()`` es idempotente y nunca se llama por fotograma.

        Devuelve ``True`` si hubo un reinicio.
        """

        previous = self._last_timestamp_ns
        self._last_timestamp_ns = timestamp_ns

        if previous is not None and timestamp_ns < previous:
            self._processor.reset()
            return True

        return False

    def _write_sample(
        self,
        result: ProcessingResult,
        timings: PublicationTimings,
        inference_ms: float,
        total_ms: float,
    ) -> None:
        """Guarda la muestra de centralidad, si hay informe configurado."""

        if self._report is None:
            return

        sample = CentralitySample.from_result(
            result,
            camera_id=self._camera.camera_id,
            source_kind=self._source.kind,
            source_ref=self._source_ref(),
            inference_ms=inference_ms,
            overlay_ms=timings.overlay_ms,
            encode_publish_ms=timings.encode_publish_ms,
            total_ms=total_ms,
            publication_enabled=self._publisher is not None,
            algorithm_version=self._processor.metadata.algorithm_version,
            conformant=self._processor.metadata.conformant,
            accuracy_validated=self._processor.metadata.accuracy_validated,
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
                # El procesador se construye una vez y se reutiliza: antes de
                # cada conexión se olvida su estado temporal (rastreadores,
                # cachés) para no arrastrar geometría de otra sesión.
                self._processor.reset()
                self._last_timestamp_ns = None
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
