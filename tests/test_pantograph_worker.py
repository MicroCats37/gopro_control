"""Tests del worker del pantógrafo.

Se prueban las partes que no dependen del hardware: geometría, estado,
framing MJPEG, catálogo permitido y construcción de pipelines. Ni ``torch``,
ni ``kornia`` ni ``gi`` hacen falta para pasar esta suite.
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from services.pantograph_worker.config import (
    InvalidCameraConfigError,
    PantographCameraCatalog,
    UnknownCameraError,
    build_rtsp_url,
)
from services.pantograph_worker.frame_store import LatestFrameStore
from services.pantograph_worker.geometry import (
    LineSegment,
    angle_between_lines,
    is_near_vertical,
    line_intersection,
    select_pantograph_arms,
)
from services.pantograph_worker.gstreamer_source import (
    SOFTWARE_DECODER,
    BackoffPolicy,
    GstFrameReader,
    GstPipelineError,
    build_file_pipeline,
    build_rtsp_pipeline,
    quote_pipeline_value,
)
from services.pantograph_worker.mjpeg import (
    DEFAULT_BOUNDARY,
    build_multipart_part,
    multipart_stream,
)
from services.pantograph_worker.overlay import (
    STRIP_COLOR,
    UPPER_PROFILE_COLOR,
    detection_line_color,
)
from services.pantograph_worker.processing import (
    Detection,
    KorniaPantographProcessor,
    NullDetector,
    build_processor,
)
from services.pantograph_worker.status import WorkerStatusTracker

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "services" / "pantograph_worker"


class GeometryTests(unittest.TestCase):
    def test_angle_between_two_arms_is_the_opening(self):
        left = LineSegment(x1=100, y1=0, x2=80, y2=200)
        right = LineSegment(x1=300, y1=0, x2=320, y2=200)

        angle = angle_between_lines(left, right)

        self.assertGreater(angle, 0.0)
        self.assertLessEqual(angle, 90.0)

    def test_parallel_lines_have_no_angle(self):
        first = LineSegment(x1=0, y1=0, x2=0, y2=100)
        second = LineSegment(x1=50, y1=0, x2=50, y2=100)

        self.assertAlmostEqual(angle_between_lines(first, second), 0.0, places=6)

    def test_line_intersection_returns_the_geometric_contact(self):
        strip = LineSegment(10.0, 80.0, 190.0, 80.0)
        profile = LineSegment(95.0, 10.0, 100.0, 120.0)

        contact = line_intersection(strip, profile)

        self.assertIsNotNone(contact)
        self.assertAlmostEqual(contact[0], 98.1818, places=3)
        self.assertAlmostEqual(contact[1], 80.0, places=3)

    def test_parallel_lines_have_no_intersection(self):
        first = LineSegment(0.0, 10.0, 100.0, 10.0)
        second = LineSegment(0.0, 20.0, 100.0, 20.0)

        self.assertIsNone(line_intersection(first, second))

    def test_near_vertical_detection(self):
        self.assertTrue(is_near_vertical(LineSegment(0, 0, 5, 100)))
        self.assertFalse(is_near_vertical(LineSegment(0, 0, 100, 5)))

    def test_arms_are_ignored_when_they_are_too_short(self):
        short = LineSegment(x1=100, y1=0, x2=99, y2=10)
        long_left = LineSegment(x1=100, y1=0, x2=80, y2=200)
        long_right = LineSegment(x1=300, y1=0, x2=320, y2=200)

        arms = select_pantograph_arms([short, long_left, long_right])

        self.assertIsNotNone(arms)
        self.assertNotIn(short, arms)

    def test_no_pair_without_two_candidates(self):
        self.assertIsNone(select_pantograph_arms([LineSegment(0, 0, 5, 100)]))

    def test_horizontal_lines_are_not_arms(self):
        horizontal_a = LineSegment(x1=0, y1=0, x2=200, y2=0)
        horizontal_b = LineSegment(x1=0, y1=50, x2=200, y2=50)

        self.assertIsNone(select_pantograph_arms([horizontal_a, horizontal_b]))


class FakeDetector:
    """Detector de mentira: no toca la imagen, sólo devuelve la detección."""

    def __init__(self, detection, *, validated=False, name="fake"):
        self._detection = detection
        self.validated = validated
        self.name = name

    def detect(self, image):
        return self._detection


class ProcessorTests(unittest.TestCase):
    def _processor(self, detection, *, validated=False):
        return KorniaPantographProcessor(
            FakeDetector(detection, validated=validated),
            min_confidence=0.15,
        )

    def test_angle_is_unavailable_without_geometry(self):
        processor = KorniaPantographProcessor(NullDetector())

        result = processor.process(object())

        self.assertIsNone(result.angle_degrees)
        self.assertEqual(result.angle_state, "unavailable")
        self.assertEqual(result.detector, "none")

    def test_contact_detector_can_be_selected_without_loading_the_backend(self):
        processor = build_processor("kornia-contact-strip")

        self.assertEqual(processor.detector.name, "kornia-contact-strip")

    def test_unknown_detector_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "no soportado"):
            build_processor("legacy-detector")

    def test_contact_detector_lines_have_distinct_semantic_colors(self):
        self.assertEqual(
            detection_line_color("kornia-contact-strip", 0, "unvalidated"),
            STRIP_COLOR,
        )
        self.assertEqual(
            detection_line_color("kornia-contact-strip", 1, "unvalidated"),
            UPPER_PROFILE_COLOR,
        )

    def test_heuristic_detection_is_published_as_unvalidated(self):
        processor = self._processor(
            Detection(
                lines=(
                    LineSegment(100, 0, 80, 200),
                    LineSegment(300, 0, 320, 200),
                ),
                confidence=0.8,
            )
        )

        result = processor.process(object())

        self.assertIsNotNone(result.angle_degrees)
        self.assertEqual(result.angle_state, "unvalidated")

    def test_validated_detector_is_published_as_ok(self):
        processor = self._processor(
            Detection(
                lines=(
                    LineSegment(100, 0, 80, 200),
                    LineSegment(300, 0, 320, 200),
                ),
                confidence=0.9,
            ),
            validated=True,
        )

        result = processor.process(object())

        self.assertEqual(result.angle_state, "ok")

    def test_low_confidence_keeps_the_angle_unavailable(self):
        processor = self._processor(
            Detection(
                lines=(
                    LineSegment(100, 0, 80, 200),
                    LineSegment(300, 0, 320, 200),
                ),
                confidence=0.05,
            ),
            validated=True,
        )

        result = processor.process(object())

        self.assertIsNone(result.angle_degrees)
        self.assertEqual(result.angle_state, "unavailable")

    def test_result_reports_the_latency(self):
        processor = KorniaPantographProcessor(NullDetector())

        result = processor.process(object(), timestamp_ns=123)

        self.assertEqual(result.frame_timestamp_ns, 123)
        self.assertGreaterEqual(result.latency_ms, 0.0)


class StatusTests(unittest.TestCase):
    def test_state_transitions_are_visible(self):
        tracker = WorkerStatusTracker("cam1")

        self.assertEqual(tracker.status_dict()["source_state"], "stopped")

        tracker.set_source_state("connecting")
        self.assertEqual(tracker.status_dict()["source_state"], "connecting")

        tracker.set_source_state("streaming")
        self.assertEqual(tracker.status_dict()["source_state"], "streaming")

    def test_frames_produce_fps_and_reset_the_error(self):
        tracker = WorkerStatusTracker("cam1")
        tracker.record_error("boom")

        tracker.record_frame(
            timestamp_ns=1,
            latency_ms=4.0,
            angle_degrees=12.0,
            confidence=0.5,
            angle_state="unvalidated",
            detector="fake",
        )
        # El FPS se calcula sobre el reloj monotónico: sin una separación
        # real entre fotogramas no hay ventana que medir.
        time.sleep(0.02)
        tracker.record_frame(
            timestamp_ns=2,
            latency_ms=5.0,
            angle_degrees=12.0,
            confidence=0.5,
            angle_state="unvalidated",
            detector="fake",
        )

        status = tracker.status_dict()

        self.assertEqual(status["frames_processed"], 2)
        self.assertIsNone(status["last_error"])
        self.assertIsNotNone(status["processed_fps"])
        self.assertEqual(status["angle_degrees"], 12.0)
        self.assertEqual(status["angle_state"], "unvalidated")
        self.assertEqual(status["detector"], "fake")

    def test_error_is_kept_until_the_next_frame(self):
        tracker = WorkerStatusTracker("cam1")

        tracker.record_error("RTSP no responde")

        self.assertEqual(tracker.status_dict()["last_error"], "RTSP no responde")


class FrameStoreTests(unittest.TestCase):
    def test_publish_keeps_only_the_last_frame(self):
        store = LatestFrameStore()

        first = store.publish(b"uno")
        second = store.publish(b"dos")

        self.assertEqual(store.snapshot().payload, b"dos")
        self.assertEqual(first.sequence, 1)
        self.assertEqual(second.sequence, 2)

    def test_empty_payload_is_rejected(self):
        store = LatestFrameStore()

        with self.assertRaises(ValueError):
            store.publish(b"")

    def test_clear_drops_the_frame(self):
        store = LatestFrameStore()
        store.publish(b"imagen")

        store.clear()

        self.assertIsNone(store.snapshot())


class MjpegTests(unittest.TestCase):
    def test_part_carries_the_headers_and_the_payload(self):
        part = build_multipart_part(b"\xff\xd8imagen")

        self.assertTrue(part.startswith(f"--{DEFAULT_BOUNDARY}\r\n".encode("ascii")))
        self.assertIn(b"Content-Type: image/jpeg", part)
        self.assertIn(b"Content-Length: 8", part)
        self.assertIn(b"\xff\xd8imagen", part)
        self.assertTrue(part.endswith(b"\r\n"))

    def test_empty_part_is_rejected(self):
        with self.assertRaises(ValueError):
            build_multipart_part(b"")

    def test_stream_emits_the_published_frames_once(self):
        store = LatestFrameStore()
        store.publish(b"primera")

        async def drain():
            return [
                chunk
                async for chunk in multipart_stream(
                    store, poll_interval=0.001, max_frames=1
                )
            ]

        chunks = asyncio.run(drain())

        self.assertEqual(len(chunks), 1)
        self.assertIn(b"primera", chunks[0])

    def test_stream_waits_for_a_new_frame(self):
        store = LatestFrameStore()

        async def publish_later():
            await asyncio.sleep(0.02)
            store.publish(b"tarde")

        async def drain():
            return [
                chunk
                async for chunk in multipart_stream(
                    store, poll_interval=0.005, max_frames=1
                )
            ]

        async def scenario():
            publisher = asyncio.create_task(publish_later())
            chunks = await drain()
            await publisher
            return chunks

        chunks = asyncio.run(scenario())

        self.assertEqual(len(chunks), 1)
        self.assertIn(b"tarde", chunks[0])

    def test_stream_repeats_the_last_frame_when_processing_has_finished(self):
        store = LatestFrameStore()
        store.publish(b"ultima")

        async def drain():
            return [
                chunk
                async for chunk in multipart_stream(
                    store,
                    poll_interval=0.001,
                    repeat_interval=0.005,
                    max_frames=2,
                )
            ]

        chunks = asyncio.run(drain())

        self.assertEqual(len(chunks), 2)
        self.assertTrue(all(b"ultima" in chunk for chunk in chunks))


class CatalogTests(unittest.TestCase):
    def _payload(self) -> dict:
        return {
            "rtsp_base": "rtsp://127.0.0.1:8554",
            "cameras": {
                "cam1": {"mediamtx_path": "gopro_cam1", "enabled": True},
                "cam3": {"mediamtx_path": "gopro_cam3", "enabled": False},
            },
        }

    def test_url_is_built_from_the_base_and_the_configured_path(self):
        camera = PantographCameraCatalog.from_mapping(self._payload()).get("cam1")

        self.assertEqual(camera.rtsp_url, "rtsp://127.0.0.1:8554/gopro_cam1")

    def test_unknown_camera_is_rejected(self):
        catalog = PantographCameraCatalog.from_mapping(self._payload())

        with self.assertRaises(UnknownCameraError):
            catalog.get("cam9")

    def test_disabled_camera_is_still_known_but_not_enabled(self):
        catalog = PantographCameraCatalog.from_mapping(self._payload())

        self.assertEqual([camera.camera_id for camera in catalog.enabled()], ["cam1"])

    def test_path_traversal_is_rejected(self):
        with self.assertRaises(InvalidCameraConfigError):
            build_rtsp_url("rtsp://127.0.0.1:8554", "../../etc/passwd")

    def test_non_rtsp_base_is_rejected(self):
        with self.assertRaises(InvalidCameraConfigError):
            build_rtsp_url("http://127.0.0.1:8554", "gopro_cam1")

    def test_invalid_camera_id_is_rejected(self):
        payload = self._payload()
        payload["cameras"]["CAM 1"] = {"mediamtx_path": "gopro_cam1"}

        with self.assertRaises(InvalidCameraConfigError):
            PantographCameraCatalog.from_mapping(payload)

    def test_catalog_loads_from_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pantograph.json"
            path.write_text(json.dumps(self._payload()), encoding="utf-8")

            catalog = PantographCameraCatalog.load(path)

            self.assertEqual(catalog.get("cam1").rtsp_url, "rtsp://127.0.0.1:8554/gopro_cam1")

    def test_missing_file_is_reported(self):
        with self.assertRaises(InvalidCameraConfigError):
            PantographCameraCatalog.load(Path("no-existe") / "pantograph.json")


class PipelineTests(unittest.TestCase):
    def _camera(self):
        return PantographCameraCatalog.from_mapping(
            {
                "rtsp_base": "rtsp://127.0.0.1:8554",
                "cameras": {"cam1": {"mediamtx_path": "gopro_cam1"}},
            }
        ).get("cam1")

    def test_rtsp_pipeline_ends_in_appsink(self):
        pipeline = build_rtsp_pipeline(self._camera())

        self.assertIn("rtspsrc location=", pipeline)
        self.assertIn("rtsp://127.0.0.1:8554/gopro_cam1", pipeline)
        self.assertIn("appsink name=sink", pipeline)
        self.assertIn("drop=true", pipeline)

    def test_file_pipeline_uses_the_software_decoder(self):
        pipeline = build_file_pipeline("/tmp/cam1.mp4", width=640, height=360)

        self.assertIn("filesrc location=", pipeline)
        self.assertIn(SOFTWARE_DECODER, pipeline)
        self.assertNotIn("nvv4l2decoder", pipeline)

    def test_locations_are_quoted(self):
        self.assertEqual(quote_pipeline_value('a"b'), 'a\\"b')


class BackoffTests(unittest.TestCase):
    def test_delay_grows_and_is_capped(self):
        policy = BackoffPolicy(base_delay_s=1.0, factor=2.0, max_delay_s=5.0)

        self.assertEqual(policy.delay_for(1), 1.0)
        self.assertEqual(policy.delay_for(2), 2.0)
        self.assertEqual(policy.delay_for(3), 4.0)
        self.assertEqual(policy.delay_for(4), 5.0)
        self.assertEqual(policy.delay_for(99), 5.0)


class ArchitectureTests(unittest.TestCase):
    """El worker no puede depender de Docker ni de OpenCV."""

    FORBIDDEN = ("cv2", "opencv", "import docker", "docker compose")

    def test_sources_do_not_import_docker_or_opencv(self):
        offenders = []

        for path in sorted(PACKAGE_ROOT.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for needle in self.FORBIDDEN:
                if needle in text:
                    offenders.append(f"{path.name}: {needle}")

        self.assertEqual(offenders, [])

    def test_no_dockerfile_in_the_worker(self):
        dockerfiles = list(PACKAGE_ROOT.rglob("Dockerfile*"))
        self.assertEqual(dockerfiles, [])


class WorkerApiTests(unittest.TestCase):
    """Prueba de humo de la API del worker, sin cámara y sin GPU."""

    def setUp(self):
        import services.pantograph_worker.app as worker_app

        self._folder = tempfile.TemporaryDirectory()
        catalog = Path(self._folder.name) / "pantograph.json"
        catalog.write_text(
            json.dumps(
                {
                    "rtsp_base": "rtsp://127.0.0.1:8554",
                    "cameras": {"cam1": {"mediamtx_path": "gopro_cam1"}},
                }
            ),
            encoding="utf-8",
        )

        self._previous_env = os.environ.get("PANTOGRAPH_CAMERAS_FILE")
        os.environ["PANTOGRAPH_CAMERAS_FILE"] = str(catalog)

        worker_app.reset_catalog()
        self._workers = worker_app._workers
        self._previous_workers = dict(self._workers)
        self._workers.clear()
        self.worker_app = worker_app

    def tearDown(self):
        self._workers.clear()
        self._workers.update(self._previous_workers)
        self.worker_app.reset_catalog()

        if self._previous_env is None:
            os.environ.pop("PANTOGRAPH_CAMERAS_FILE", None)
        else:
            os.environ["PANTOGRAPH_CAMERAS_FILE"] = self._previous_env

        self._folder.cleanup()

    def _client(self):
        import httpx

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.worker_app.app),
            base_url="http://worker",
        )

    def test_only_allowed_cameras_are_served(self):
        async def run():
            async with self._client() as client:
                allowed = await client.get("/api/v1/pantograph/cam1/status")
                denied = await client.get("/api/v1/pantograph/cam9/status")

            return allowed, denied

        allowed, denied = asyncio.run(run())

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["camera_id"], "cam1")
        self.assertEqual(denied.status_code, 404)

    def test_status_lookup_does_not_replace_an_existing_file_worker(self):
        class FileWorker:
            def __init__(self):
                from services.pantograph_worker.worker import WorkerSource

                self.source = WorkerSource.file("/clips/cam1.mp4")
                self.stopped = False

            def stop(self):
                self.stopped = True

        existing = FileWorker()
        self._workers["cam1"] = existing

        resolved = self.worker_app._worker("cam1")

        self.assertIs(resolved, existing)
        self.assertFalse(existing.stopped)

    def test_existing_worker_receives_a_new_calibration_without_restart(self):
        class FileWorker:
            def __init__(self):
                from services.pantograph_worker.worker import WorkerSource

                self.source = WorkerSource.file("/clips/cam1.mp4")
                self.stopped = False
                self.calibration = None

            def stop(self):
                self.stopped = True

            def set_calibration(self, calibration):
                self.calibration = calibration

        existing = FileWorker()
        calibration = object()
        self._workers["cam1"] = existing

        resolved = self.worker_app._worker(
            "cam1",
            source_file="/clips/cam1.mp4",
            calibration=calibration,
        )

        self.assertIs(resolved, existing)
        self.assertIs(existing.calibration, calibration)
        self.assertFalse(existing.stopped)

    def test_video_feed_streams_the_published_frame(self):
        store = LatestFrameStore()
        store.publish(b"imagen-jpeg")

        class FakeWorker:
            def __init__(self, frame_store):
                self.store = frame_store

            def status_dict(self):
                return {"camera_id": "cam1", "source_state": "streaming"}

        self._workers["cam1"] = FakeWorker(store)

        async def run():
            # El stream MJPEG es infinito: no se puede leer a través del
            # transporte ASGI (que acumula el cuerpo entero), así que se
            # consume el generador de la respuesta directamente.
            response = await self.worker_app.pantograph_video_feed("cam1")
            self.assertTrue(
                response.media_type.startswith("multipart/x-mixed-replace")
            )

            async for chunk in response.body_iterator:
                return chunk

            return b""

        body = asyncio.run(run())

        self.assertIn(b"imagen-jpeg", body)
        self.assertIn(DEFAULT_BOUNDARY.encode("ascii"), body)


class GstReaderTests(unittest.TestCase):
    """El lector GStreamer, con un Gst falso: errores del bus y stall."""

    def _patch_gst(self):
        from services.pantograph_worker.sources import gstreamer as mod

        class _Gst:
            class MessageType:
                ERROR = 1
                EOS = 2

        patcher = mock.patch.object(mod, "_import_gst", return_value=_Gst())
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _reader(**kwargs):
        return GstFrameReader("pipeline", **kwargs)

    def test_bus_error_is_raised(self):
        class _Sink:
            def emit(self, name, *args):
                return None

        class _Error:
            message = "RTSP no responde"

        class _Message:
            type = 1  # ERROR

            def parse_error(self):
                return _Error(), ""

        class _Bus:
            def timed_pop_filtered(self, timeout, types):
                return _Message()

        reader = self._reader()
        reader._sink = _Sink()
        reader._bus = _Bus()
        self._patch_gst()

        with self.assertRaises(GstPipelineError) as ctx:
            reader.read_frame()

        self.assertIn("RTSP no responde", str(ctx.exception))

    def test_eos_is_raised(self):
        class _Sink:
            def emit(self, name, *args):
                return None

        class _Message:
            type = 2  # EOS

        class _Bus:
            def timed_pop_filtered(self, timeout, types):
                return _Message()

        reader = self._reader()
        reader._sink = _Sink()
        reader._bus = _Bus()
        self._patch_gst()

        with self.assertRaises(GstPipelineError) as ctx:
            reader.read_frame()

        self.assertIn("fin del stream", str(ctx.exception))

    def test_stalled_detection(self):
        reader = self._reader(stall_timeout_s=5.0)
        reader._connected_at = 100.0

        self.assertFalse(reader._stalled(104.0))
        self.assertTrue(reader._stalled(106.0))

        reader._last_frame_at = 200.0
        self.assertFalse(reader._stalled(204.0))
        self.assertTrue(reader._stalled(206.0))

    def test_stall_raises_without_frames(self):
        class _Sink:
            def emit(self, name, *args):
                return None

        class _Bus:
            def timed_pop_filtered(self, timeout, types):
                return None

        reader = self._reader(stall_timeout_s=5.0)
        reader._sink = _Sink()
        reader._bus = _Bus()
        reader._connected_at = time.monotonic() - 100.0
        self._patch_gst()

        with self.assertRaises(GstPipelineError) as ctx:
            reader.read_frame()

        self.assertIn("sin fotogramas", str(ctx.exception))

    def test_probe_pipeline_reports_error(self):
        from services.pantograph_worker.sources import gstreamer as mod

        class _FakeReader:
            def __init__(self, pipeline, **kwargs):
                self.pipeline = pipeline

            def connect(self):
                pass

            def frames(self):
                raise GstPipelineError("RTSP no responde")
                yield  # pragma: no cover - hace de frames() un generador

            def disconnect(self):
                pass

        with mock.patch.object(mod, "GstFrameReader", _FakeReader):
            result = mod.probe_pipeline("pipeline", timeout_s=5.0)

        self.assertEqual(result["frames"], 0)
        self.assertIsNone(result["width"])
        self.assertIn("RTSP no responde", result["error"])

    def test_probe_pipeline_reports_frames(self):
        from services.pantograph_worker.sources import gstreamer as mod
        from services.pantograph_worker.gstreamer_source import VideoFrame

        class _FakeReader:
            def __init__(self, pipeline, **kwargs):
                self.pipeline = pipeline

            def connect(self):
                pass

            def frames(self):
                for _ in range(3):
                    yield VideoFrame(data=b"\x00" * 3, width=320, height=240, channels=3)

            def disconnect(self):
                pass

        with mock.patch.object(mod, "GstFrameReader", _FakeReader):
            result = mod.probe_pipeline("pipeline", max_frames=3)

        self.assertEqual(result["frames"], 3)
        self.assertEqual(result["width"], 320)
        self.assertEqual(result["height"], 240)
        self.assertIsNone(result["error"])


class WorkerStateTests(unittest.TestCase):
    """El worker pasa a 'streaming' sólo tras el primer fotograma."""

    def _worker(self, frames):
        from services.pantograph_worker.config import PantographCamera
        from services.pantograph_worker.worker import PantographWorker

        camera = PantographCamera(
            camera_id="cam1", rtsp_url="rtsp://127.0.0.1:8554/gopro_cam1"
        )
        status = WorkerStatusTracker("cam1")

        states = []
        original = status.set_source_state

        def tracking(state, error=None):
            states.append(state)
            original(state, error)

        status.set_source_state = tracking

        class FakeReader:
            def __init__(self, stop_event):
                self._stop_event = stop_event

            def connect(self):
                pass

            def frames(self):
                for _ in range(frames):
                    yield object()
                self._stop_event.set()

            def disconnect(self):
                pass

        worker = PantographWorker(camera, status=status)
        worker.process_frame = lambda frame: None
        worker._reader_factory = lambda cam: FakeReader(worker._stop_event)

        return worker, states

    def test_streaming_after_first_frame(self):
        worker, states = self._worker(frames=1)
        worker._run()
        self.assertIn("streaming", states)

    def test_no_streaming_without_frames(self):
        worker, states = self._worker(frames=0)
        worker._run()
        self.assertNotIn("streaming", states)


if __name__ == "__main__":
    unittest.main()
