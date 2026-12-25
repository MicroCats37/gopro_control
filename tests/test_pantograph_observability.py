"""Tests de la separación inferencia/publicación y de la observabilidad.

Sin torch, sin Kornia y sin hardware: el tensorizador, el procesador y las
costuras del publicador son de mentira, así que se puede comprobar que la
publicación es opcional, que sus fallos no se llevan por delante la
inferencia y que el estado sigue siendo el de siempre.

Dos escenarios del contrato:

- «Publication disabled»: sin publicación se mide la inferencia y no se
  ejecutan las etapas de publicación.
- «Legacy status consumer»: los campos de siempre siguen ahí, con su
  significado, y los nuevos vienen con su versión de esquema.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from services.pantograph_worker.config import PantographCamera
from services.pantograph_worker.contracts import ProcessingResult, ProcessorMetadata
from services.pantograph_worker.frame_store import LatestFrameStore
from services.pantograph_worker.processors.legacy import KorniaPantographProcessor
from services.pantograph_worker.publication import (
    FramePublisher,
    PublicationError,
    PublicationTimings,
)
from services.pantograph_worker.reports import (
    CSV_COLUMNS,
    CentralityReportWriter,
    CentralitySample,
)
from services.pantograph_worker.sources.gstreamer import VideoFrame
from services.pantograph_worker.worker import PantographWorker

WIDTH = 4
HEIGHT = 3
LEGACY_CSV_COLUMNS = (
    "schema_version",
    "camera_id",
    "source_kind",
    "source_ref",
    "recorded_at",
    "frame_timestamp_ns",
    "position_mm",
    "offset_mm",
    "centrality",
    "in_range",
    "state",
    "confidence",
    "detector",
    "calibration_version",
    "validity_reason",
)


class FakeTensor:
    """Tensor de mentira: las operaciones devuelven el mismo objeto."""

    dtype = "uint8"
    shape = (3, HEIGHT, WIDTH)

    def float(self):
        return self

    def clamp(self, low, high):
        return self

    def __mul__(self, other):
        return self

    def __truediv__(self, other):
        return self

    def to(self, *args, **kwargs):
        return self


class FakeTensorizer:
    """Tensorizador de mentira: no toca numpy ni torch."""

    def __init__(self) -> None:
        self.frames = []

    def to_tensor(self, frame):
        self.frames.append(frame)
        return FakeTensor()


class FakeProcessor:
    """Procesador de mentira: devuelve un resultado fijo."""

    def __init__(self, result: ProcessingResult) -> None:
        self._result = result
        self.metadata = ProcessorMetadata(
            name="fake",
            validated=False,
            algorithm_version="fake-1",
        )
        self.search_roi = None
        self.calibration = None
        self.calls = 0
        self.received_shape = None

    def process(self, image, *, timestamp_ns: int = 0):
        self.calls += 1
        self.received_shape = getattr(image, "shape", None)
        return self._result


def _result() -> ProcessingResult:
    return ProcessingResult(
        frame_timestamp_ns=0,
        angle_degrees=12.0,
        confidence=0.5,
        angle_state="unvalidated",
        detector="fake",
        centrality=0.25,
        centrality_state="unvalidated",
    )


def _frame() -> VideoFrame:
    return VideoFrame(
        data=b"\x00" * (WIDTH * HEIGHT * 3),
        width=WIDTH,
        height=HEIGHT,
        timestamp_ns=7,
    )


def _camera() -> PantographCamera:
    return PantographCamera(
        camera_id="cam1",
        rtsp_url="rtsp://127.0.0.1:8554/gopro_cam1",
    )


def _worker(**kwargs) -> PantographWorker:
    """Worker con tensorizador y procesador de mentira."""

    kwargs.setdefault("processor", FakeProcessor(_result()))
    kwargs.setdefault("tensorizer", FakeTensorizer())
    return PantographWorker(_camera(), **kwargs)


def _publisher(store: LatestFrameStore, **kwargs) -> FramePublisher:
    """Publicador real con las costuras de mentira."""

    kwargs.setdefault("overlay", lambda image, **options: image)
    kwargs.setdefault("encoder", lambda array: b"jpeg-bytes")
    kwargs.setdefault("to_numpy", lambda tensor: tensor)
    return FramePublisher(store, **kwargs)


class PublicationDisabledTests(unittest.TestCase):
    """Escenario «Publication disabled»."""

    def test_the_worker_passes_chw_from_the_tensorizer_to_the_processor(self):
        processor = FakeProcessor(_result())
        worker = _worker(processor=processor, publish=False)

        worker.process_frame(_frame())

        self.assertEqual(processor.received_shape, (3, HEIGHT, WIDTH))

    def test_the_publication_stages_do_not_run(self):
        store = LatestFrameStore()
        worker = _worker(store=store, publish=False)

        worker.process_frame(_frame())

        self.assertIsNone(store.snapshot())
        status = worker.status_dict()
        self.assertFalse(status["publication_enabled"])
        self.assertIsNone(status["overlay_ms"])
        self.assertIsNone(status["encode_publish_ms"])

    def test_the_inference_is_still_measured_and_recorded(self):
        worker = _worker(publish=False)

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertIsNotNone(status["inference_ms"])
        self.assertGreaterEqual(status["inference_ms"], 0.0)
        self.assertEqual(status["frames_processed"], 1)
        self.assertEqual(status["angle_degrees"], 12.0)

    def test_the_report_is_still_written(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = CentralityReportWriter(
                folder,
                camera_id="cam1",
                source_kind="rtsp",
            )
            worker = _worker(publish=False, report_writer=writer)

            worker.process_frame(_frame())

            lines = writer.json_path.read_text(encoding="utf-8").strip().splitlines()
            payload = json.loads(lines[0])
            self.assertEqual(payload["schema_version"], 2)
            self.assertIsNotNone(payload["inference_ms"])
            self.assertIsNone(payload["overlay_ms"])
            self.assertIsNone(payload["encode_publish_ms"])
            self.assertFalse(payload["publication_enabled"])


class PublicationEnabledTests(unittest.TestCase):
    """La publicación por defecto: overlay -> JPEG -> almacén."""

    def test_the_photogram_reaches_the_store(self):
        store = LatestFrameStore()
        worker = _worker(store=store, publisher=_publisher(store))

        worker.process_frame(_frame())

        snapshot = store.snapshot()
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.payload, b"jpeg-bytes")
        self.assertEqual(snapshot.content_type, "image/jpeg")

    def test_every_stage_has_its_own_time(self):
        store = LatestFrameStore()
        worker = _worker(store=store, publisher=_publisher(store))

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertTrue(status["publication_enabled"])
        self.assertIsNotNone(status["overlay_ms"])
        self.assertIsNotNone(status["encode_publish_ms"])
        self.assertIsNotNone(status["inference_ms"])
        self.assertIsNotNone(status["total_ms"])

    def test_the_legacy_latency_is_the_total(self):
        store = LatestFrameStore()
        worker = _worker(store=store, publisher=_publisher(store))

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertEqual(status["latency_ms"], status["total_ms"])

    def test_the_publisher_reports_the_stage_times(self):
        store = LatestFrameStore()
        publisher = _publisher(store)

        timings = publisher.publish(FakeTensor(), _result())

        self.assertIsInstance(timings, PublicationTimings)
        self.assertIsNotNone(timings.overlay_ms)
        self.assertIsNotNone(timings.encode_publish_ms)


class PublicationFailureTests(unittest.TestCase):
    """Un fallo de publicación no se lleva por delante la inferencia."""

    def test_a_broken_encoder_does_not_stop_the_inference(self):
        store = LatestFrameStore()

        def broken_encoder(array):
            raise RuntimeError("no hay codificador")

        worker = _worker(store=store, publisher=_publisher(store, encoder=broken_encoder))

        result = worker.process_frame(_frame())

        self.assertIsNotNone(result)
        status = worker.status_dict()
        self.assertEqual(status["frames_processed"], 1)
        self.assertIsNotNone(status["inference_ms"])
        self.assertIn("no hay codificador", status["last_error"])

    def test_a_broken_overlay_is_reported(self):
        store = LatestFrameStore()

        def broken_overlay(image, **options):
            raise RuntimeError("no se puede dibujar")

        worker = _worker(store=store, publisher=_publisher(store, overlay=broken_overlay))

        worker.process_frame(_frame())

        self.assertIn("no se puede dibujar", worker.status_dict()["last_error"])

    def test_the_error_is_bounded_to_the_publication(self):
        store = LatestFrameStore()

        def broken_encoder(array):
            raise RuntimeError("boom")

        worker = _worker(store=store, publisher=_publisher(store, encoder=broken_encoder))

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertIsNone(status["encode_publish_ms"])
        self.assertIsNotNone(status["overlay_ms"])


class LegacyStatusConsumerTests(unittest.TestCase):
    """Escenario «Legacy status consumer»."""

    def test_the_legacy_fields_are_still_there(self):
        worker = _worker(publish=False)

        worker.process_frame(_frame())

        status = worker.status_dict()
        for field in (
            "camera_id",
            "source_state",
            "processed_fps",
            "angle_degrees",
            "confidence",
            "angle_state",
            "latency_ms",
            "frames_processed",
            "last_error",
            "detector",
            "updated_at",
            "notes",
            "contact_point",
            "projected_point",
            "position_mm",
            "offset_mm",
            "centrality",
            "centrality_state",
            "centrality_in_range",
            "calibration_version",
            "validity_reason",
        ):
            with self.subTest(field=field):
                self.assertIn(field, status)

    def test_the_new_fields_come_with_a_schema_version(self):
        worker = _worker(publish=False)

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertEqual(status["schema_version"], 2)
        self.assertIn("inference_ms", status)
        self.assertIn("overlay_ms", status)
        self.assertIn("encode_publish_ms", status)
        self.assertIn("total_ms", status)
        self.assertIn("publication_enabled", status)

    def test_the_latency_keeps_its_meaning(self):
        worker = _worker(publish=False)

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertIsNotNone(status["latency_ms"])
        self.assertEqual(status["latency_ms"], status["total_ms"])

    def test_the_algorithm_version_is_published(self):
        worker = _worker(publish=False)

        worker.process_frame(_frame())

        self.assertEqual(worker.status_dict()["algorithm_version"], "fake-1")

    def test_nothing_is_claimed_without_evidence(self):
        worker = _worker(publish=False)

        worker.process_frame(_frame())

        status = worker.status_dict()
        self.assertFalse(status["conformant"])
        self.assertFalse(status["accuracy_validated"])


class ReportSchemaTests(unittest.TestCase):
    """El informe pasa a la v2 sin mover las columnas de siempre."""

    def test_the_json_rows_carry_the_new_schema(self):
        sample = CentralitySample.from_result(
            _result(),
            camera_id="cam1",
            source_kind="rtsp",
            inference_ms=1.5,
            overlay_ms=None,
            encode_publish_ms=None,
            total_ms=2.0,
        )

        payload = sample.to_dict()

        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["inference_ms"], 1.5)
        self.assertIsNone(payload["overlay_ms"])
        self.assertEqual(payload["total_ms"], 2.0)
        self.assertEqual(payload["latency_ms"], 2.0)

    def test_the_csv_keeps_the_old_columns_and_appends_the_new_ones(self):
        self.assertEqual(CSV_COLUMNS[: len(LEGACY_CSV_COLUMNS)], LEGACY_CSV_COLUMNS)
        self.assertEqual(
            CSV_COLUMNS[len(LEGACY_CSV_COLUMNS) :],
            (
                "latency_ms",
                "inference_ms",
                "overlay_ms",
                "encode_publish_ms",
                "total_ms",
                "publication_enabled",
                "algorithm_version",
                "conformant",
                "accuracy_validated",
            ),
        )

    def test_the_writer_appends_the_new_columns_to_the_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = CentralityReportWriter(
                folder,
                camera_id="cam1",
                source_kind="rtsp",
            )

            writer.write(
                CentralitySample.from_result(
                    _result(),
                    camera_id="cam1",
                    source_kind="rtsp",
                    inference_ms=1.0,
                    total_ms=2.0,
                )
            )

            with writer.csv_path.open(encoding="utf-8", newline="") as stream:
                rows = [line.strip() for line in stream]

            self.assertEqual(rows[0].split(",")[: len(LEGACY_CSV_COLUMNS)], list(LEGACY_CSV_COLUMNS))


class WorkerCompatibilityTests(unittest.TestCase):
    """El worker sigue siendo el de siempre para quien lo usa."""

    def test_the_real_processor_still_works(self):
        worker = PantographWorker(
            _camera(),
            processor=KorniaPantographProcessor(),
            tensorizer=FakeTensorizer(),
            publish=False,
        )

        result = worker.process_frame(_frame())

        self.assertIsNotNone(result)
        self.assertEqual(worker.status_dict()["frames_processed"], 1)

    def test_the_publisher_is_optional_in_the_constructor(self):
        worker = PantographWorker(
            _camera(),
            processor=FakeProcessor(_result()),
            tensorizer=FakeTensorizer(),
            publisher=None,
            publish=False,
        )

        worker.process_frame(_frame())

        self.assertFalse(worker.status_dict()["publication_enabled"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
