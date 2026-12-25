"""Tests de la calibración del pantógrafo y de la centralidad del contacto.

Ninguna de estas pruebas necesita ``torch``, ``kornia`` ni ``gi``: la
calibración, la geometría y el contrato son Python puro. Las pruebas del
detector y del overlay se saltan si no están instalados ``torch`` y ``kornia``.
"""

import csv
import json
import tempfile
import unittest
from pathlib import Path

from services.pantograph_worker.calibration import (
    SCHEMA_VERSION,
    CalibrationError,
    NormalizedPoint,
    NormalizedRect,
    PantographCalibration,
    WorkAxis,
)
from services.pantograph_worker.contracts import ProcessingResult, WorkerStatus
from services.pantograph_worker.geometry import (
    LineSegment,
    Point,
    project_point_on_axis,
)
from services.pantograph_worker.processing import (
    DEFAULT_SEARCH_ROI,
    Detection,
    KorniaContactStripDetector,
    KorniaPantographProcessor,
    NullDetector,
)
from services.pantograph_worker.reports import (
    CSV_COLUMNS,
    CentralityReportWriter,
    CentralitySample,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "services" / "pantograph_worker"

try:  # pragma: no cover - depende del entorno
    import kornia  # noqa: F401
    import torch  # noqa: F401

    HAS_KORNIA = True
except ImportError:  # pragma: no cover - depende del entorno
    HAS_KORNIA = False


def _payload(**overrides) -> dict:
    payload = {
        "schema_version": 1,
        "camera_id": "cam1",
        "roi": {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5},
        "work_axis": {
            "start": {"x": 0.25, "y": 0.5},
            "end": {"x": 0.75, "y": 0.5},
            "span_mm": 600,
        },
    }
    payload.update(overrides)
    return payload


class FakeImage:
    """Tensor de mentira: sólo sabe su ``shape`` y recortar por índices.

    Sirve para ejercitar el recorte al ROI sin depender de ``torch``.
    """

    def __init__(self, height: int, width: int, channels: int = 3) -> None:
        self.shape = (channels, height, width)
        self.last_crop: tuple[int, int, int, int] | None = None

    def dim(self) -> int:
        return len(self.shape)

    def __getitem__(self, key):
        if not isinstance(key, tuple) or len(key) != 3:
            raise TypeError("sólo se admite indexado por tuplas")

        _, rows, columns = key
        x0, x1 = columns.start, columns.stop
        y0, y1 = rows.start, rows.stop
        self.last_crop = (x0, y0, x1, y1)

        return FakeImage(y1 - y0, x1 - x0, self.shape[0])


class FakeDetector:
    """Detector de mentira: no toca la imagen, sólo devuelve la detección."""

    def __init__(self, detection, *, validated=False, name="fake"):
        self._detection = detection
        self.validated = validated
        self.name = name
        self.received_shape = None

    def detect(self, image):
        self.received_shape = getattr(image, "shape", None)
        return self._detection


class CalibrationSchemaTests(unittest.TestCase):
    def test_valid_calibration_round_trips(self):
        calibration = PantographCalibration.from_dict(_payload())

        self.assertEqual(calibration.schema_version, SCHEMA_VERSION)
        self.assertEqual(calibration.camera_id, "cam1")
        self.assertEqual(calibration.work_axis.span_mm, 600.0)

        again = PantographCalibration.from_dict(calibration.to_dict())

        self.assertEqual(again.to_dict(), calibration.to_dict())

    def test_wrong_schema_version_is_rejected(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(_payload(schema_version=2))

    def test_missing_schema_version_is_rejected(self):
        payload = _payload()
        del payload["schema_version"]

        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(payload)

    def test_roi_outside_the_frame_is_rejected(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(
                _payload(roi={"x": 0.8, "y": 0.1, "width": 0.5, "height": 0.5})
            )

    def test_roi_with_no_size_is_rejected(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(
                _payload(roi={"x": 0.1, "y": 0.1, "width": 0.0, "height": 0.5})
            )

    def test_normalized_values_outside_zero_one_are_rejected(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(
                _payload(roi={"x": -0.1, "y": 0.1, "width": 0.5, "height": 0.5})
            )

    def test_axis_points_must_differ(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(
                _payload(
                    work_axis={
                        "start": {"x": 0.2, "y": 0.5},
                        "end": {"x": 0.2, "y": 0.5},
                    }
                )
            )

    def test_invalid_camera_id_is_rejected(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(_payload(camera_id="CAM 1"))

    def test_missing_sections_are_rejected(self):
        payload = _payload()
        del payload["work_axis"]

        with self.assertRaises(CalibrationError):
            PantographCalibration.from_dict(payload)

    def test_invalid_json_is_rejected(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_json("{no es json")

    def test_file_round_trip(self):
        calibration = PantographCalibration.from_dict(_payload())

        with tempfile.TemporaryDirectory() as folder:
            path = calibration.to_file(Path(folder) / "cam1.json")

            self.assertTrue(path.exists())
            self.assertEqual(PantographCalibration.from_file(path).to_dict(), calibration.to_dict())

    def test_missing_file_is_reported(self):
        with self.assertRaises(CalibrationError):
            PantographCalibration.from_file(Path("no-existe") / "cam1.json")


class ProjectionTests(unittest.TestCase):
    """Proyección ortogonal sobre el eje de trabajo."""

    def _calibration(self) -> PantographCalibration:
        return PantographCalibration.from_dict(_payload())

    def test_midpoint_has_no_offset(self):
        measurement = self._calibration().measure((500.0, 500.0), 1000, 1000)

        self.assertAlmostEqual(measurement.position_mm, 300.0, places=6)
        self.assertAlmostEqual(measurement.offset_mm, 0.0, places=6)
        self.assertAlmostEqual(measurement.centrality, 0.0, places=6)
        self.assertTrue(measurement.in_range)

    def test_start_of_the_axis(self):
        measurement = self._calibration().measure((250.0, 500.0), 1000, 1000)

        self.assertAlmostEqual(measurement.position_mm, 0.0, places=6)
        self.assertAlmostEqual(measurement.offset_mm, -300.0, places=6)
        self.assertAlmostEqual(measurement.centrality, -1.0, places=6)
        self.assertTrue(measurement.in_range)

    def test_end_of_the_axis(self):
        measurement = self._calibration().measure((750.0, 500.0), 1000, 1000)

        self.assertAlmostEqual(measurement.position_mm, 600.0, places=6)
        self.assertAlmostEqual(measurement.offset_mm, 300.0, places=6)
        self.assertAlmostEqual(measurement.centrality, 1.0, places=6)
        self.assertTrue(measurement.in_range)

    def test_rotated_axis(self):
        calibration = PantographCalibration.from_dict(
            _payload(
                roi={"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0},
                work_axis={
                    "start": {"x": 0.5, "y": 0.2},
                    "end": {"x": 0.5, "y": 0.8},
                },
            )
        )

        measurement = calibration.measure((500.0, 500.0), 1000, 1000)

        self.assertAlmostEqual(measurement.position_mm, 300.0, places=6)
        self.assertAlmostEqual(measurement.offset_mm, 0.0, places=6)

    def test_out_of_range_is_explicit_and_not_clamped(self):
        measurement = self._calibration().measure((900.0, 500.0), 1000, 1000)

        self.assertFalse(measurement.in_range)
        self.assertAlmostEqual(measurement.position_mm, 780.0, places=6)
        self.assertAlmostEqual(measurement.offset_mm, 480.0, places=6)
        self.assertAlmostEqual(measurement.centrality, 1.6, places=6)

    def test_perpendicular_distance_is_signed(self):
        above = self._calibration().measure((500.0, 450.0), 1000, 1000)
        below = self._calibration().measure((500.0, 550.0), 1000, 1000)

        self.assertAlmostEqual(above.perpendicular_mm, -60.0, places=6)
        self.assertAlmostEqual(below.perpendicular_mm, 60.0, places=6)

    def test_projection_helper_rejects_a_degenerate_axis(self):
        with self.assertRaises(ValueError):
            project_point_on_axis((0.0, 0.0), (1.0, 1.0), (1.0, 1.0))

    def test_projection_helper_returns_the_foot_of_the_perpendicular(self):
        projection = project_point_on_axis((3.0, 4.0), (0.0, 0.0), (10.0, 0.0))

        self.assertEqual(projection.point, (3.0, 0.0))
        self.assertAlmostEqual(projection.parameter, 0.3, places=6)
        self.assertAlmostEqual(projection.perpendicular, 4.0, places=6)


class RoiConversionTests(unittest.TestCase):
    def test_pixel_bounds_follow_the_frame_size(self):
        roi = NormalizedRect(x=0.25, y=0.5, width=0.5, height=0.25)

        self.assertEqual(roi.pixel_bounds(1000, 800), (250, 400, 750, 600))

    def test_bounds_are_clamped_to_the_frame(self):
        roi = NormalizedRect(x=0.9, y=0.9, width=0.5, height=0.5)

        x0, y0, x1, y1 = roi.pixel_bounds(100, 100)

        self.assertEqual((x0, y0, x1, y1), (90, 90, 100, 100))

    def test_degenerate_roi_falls_back_to_the_whole_frame(self):
        roi = NormalizedRect(x=0.5, y=0.5, width=0.001, height=0.001)

        self.assertEqual(roi.pixel_bounds(100, 100), (0, 0, 100, 100))

    def test_normalized_coordinates_are_resolution_independent(self):
        calibration = PantographCalibration.from_dict(_payload())

        small = calibration.roi.to_pixels(640, 360)
        large = calibration.roi.to_pixels(1920, 1080)

        self.assertAlmostEqual(small[0] / 640, large[0] / 1920, places=6)
        self.assertAlmostEqual(small[1] / 360, large[1] / 1080, places=6)

    def test_axis_pixels_follow_the_frame_size(self):
        calibration = PantographCalibration.from_dict(_payload())

        start, end = calibration.axis_pixels(1000, 1000)

        self.assertEqual(start, (250.0, 500.0))
        self.assertEqual(end, (750.0, 500.0))

    def test_work_axis_midpoint(self):
        axis = WorkAxis(
            start=NormalizedPoint(0.2, 0.5),
            end=NormalizedPoint(0.8, 0.5),
            span_mm=600,
        )

        self.assertAlmostEqual(axis.midpoint.x, 0.5, places=6)


class ProcessorCentralityTests(unittest.TestCase):
    def _calibration(self) -> PantographCalibration:
        return PantographCalibration.from_dict(_payload())

    def test_without_calibration_the_centrality_is_unavailable(self):
        processor = KorniaPantographProcessor(
            FakeDetector(
                Detection(confidence=0.9, contact_point=(10.0, 10.0)),
            )
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.centrality_state, "unavailable")
        self.assertIsNone(result.position_mm)
        self.assertIsNone(result.offset_mm)
        self.assertIsNone(result.centrality)
        self.assertEqual(result.validity_reason, "no hay calibración cargada")
        self.assertIsNone(result.calibration_version)

    def test_without_calibration_the_detector_uses_the_default_search_roi(self):
        detector = FakeDetector(
            Detection(confidence=0.9, contact_point=(100.0, 200.0))
        )
        processor = KorniaPantographProcessor(detector)

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(detector.received_shape, (3, 500, 700))
        self.assertEqual(result.contact_point, (250.0, 230.0))
        self.assertEqual(result.centrality_state, "unavailable")

    def test_the_detector_works_inside_the_roi(self):
        detector = FakeDetector(Detection(confidence=0.9, contact_point=(100.0, 200.0)))
        processor = KorniaPantographProcessor(
            detector,
            calibration=self._calibration(),
        )

        processor.process(FakeImage(1000, 1000))

        # El ROI va de 250 a 750 en ambos ejes: el detector recibe 500x500.
        self.assertEqual(detector.received_shape, (3, 500, 500))

    def test_each_frame_uses_one_calibration_snapshot(self):
        original = self._calibration()
        replacement = PantographCalibration.from_dict(
            _payload(
                work_axis={
                    "start": {"x": 0.5, "y": 0.25},
                    "end": {"x": 0.5, "y": 0.75},
                    "span_mm": 600,
                }
            )
        )

        class SwitchingDetector:
            name = "switching"
            validated = False
            processor = None

            def detect(self, image):
                self.processor.calibration = replacement
                return Detection(confidence=0.9, contact_point=(100.0, 250.0))

        detector = SwitchingDetector()
        processor = KorniaPantographProcessor(detector, calibration=original)
        detector.processor = processor

        result = processor.process(FakeImage(1000, 1000))

        self.assertAlmostEqual(result.position_mm, 120.0, places=6)

    def test_the_contact_is_translated_to_full_frame_coordinates(self):
        processor = KorniaPantographProcessor(
            FakeDetector(Detection(confidence=0.9, contact_point=(100.0, 200.0))),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.contact_point, (350.0, 450.0))
        self.assertAlmostEqual(result.position_mm, 120.0, places=6)
        self.assertAlmostEqual(result.offset_mm, -180.0, places=6)
        self.assertAlmostEqual(result.centrality, -0.6, places=6)
        self.assertTrue(result.centrality_in_range)
        self.assertEqual(result.calibration_version, SCHEMA_VERSION)

    def test_a_heuristic_detector_publishes_unvalidated(self):
        processor = KorniaPantographProcessor(
            FakeDetector(Detection(confidence=0.9, contact_point=(100.0, 200.0))),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.centrality_state, "unvalidated")

    def test_a_validated_detector_publishes_ok(self):
        processor = KorniaPantographProcessor(
            FakeDetector(
                Detection(confidence=0.9, contact_point=(100.0, 200.0)),
                validated=True,
            ),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.centrality_state, "ok")

    def test_low_confidence_keeps_the_centrality_unavailable(self):
        processor = KorniaPantographProcessor(
            FakeDetector(Detection(confidence=0.05, contact_point=(100.0, 200.0))),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.centrality_state, "unavailable")
        self.assertIsNone(result.position_mm)
        self.assertEqual(result.validity_reason, "confianza por debajo del mínimo")

    def test_without_contact_the_reason_explains_why(self):
        processor = KorniaPantographProcessor(
            FakeDetector(Detection(confidence=0.9, notes="no se vio la banda")),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.centrality_state, "unavailable")
        self.assertEqual(result.validity_reason, "no se vio la banda")

    def test_the_null_detector_keeps_the_centrality_unavailable(self):
        processor = KorniaPantographProcessor(
            NullDetector(),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.centrality_state, "unavailable")
        self.assertIsNone(result.contact_point)
        self.assertIsNotNone(result.validity_reason)

    def test_the_lines_are_translated_to_full_frame_coordinates(self):
        processor = KorniaPantographProcessor(
            FakeDetector(
                Detection(
                    confidence=0.9,
                    lines=(LineSegment(10.0, 10.0, 10.0, 200.0),),
                )
            ),
            calibration=self._calibration(),
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.lines[0].x1, 260.0)
        self.assertEqual(result.lines[0].y1, 260.0)


class ContractSerializationTests(unittest.TestCase):
    def test_processing_result_serializes_the_centrality(self):
        result = ProcessingResult(
            frame_timestamp_ns=7,
            contact_point=(350.0, 450.0),
            projected_point=(350.0, 500.0),
            position_mm=120.0,
            offset_mm=-180.0,
            centrality=-0.6,
            centrality_state="unvalidated",
            centrality_in_range=True,
            calibration_version=1,
        )

        payload = result.to_dict()

        self.assertEqual(payload["contact_point"], [350.0, 450.0])
        self.assertEqual(payload["projected_point"], [350.0, 500.0])
        self.assertEqual(payload["position_mm"], 120.0)
        self.assertEqual(payload["offset_mm"], -180.0)
        self.assertEqual(payload["centrality"], -0.6)
        self.assertEqual(payload["centrality_state"], "unvalidated")
        self.assertTrue(payload["centrality_in_range"])
        self.assertEqual(payload["calibration_version"], 1)

    def test_unavailable_states_are_preserved_in_the_payload(self):
        payload = ProcessingResult(frame_timestamp_ns=1).to_dict()

        self.assertEqual(payload["centrality_state"], "unavailable")
        self.assertIsNone(payload["position_mm"])
        self.assertIsNone(payload["centrality"])
        self.assertIsNone(payload["contact_point"])

    def test_worker_status_serializes_the_centrality(self):
        status = WorkerStatus(
            camera_id="cam1",
            position_mm=120.0,
            offset_mm=-180.0,
            centrality=-0.6,
            centrality_state="unvalidated",
            centrality_in_range=True,
            calibration_version=1,
            validity_reason=None,
        )

        payload = status.to_dict()

        self.assertEqual(payload["centrality_state"], "unvalidated")
        self.assertEqual(payload["position_mm"], 120.0)
        self.assertEqual(payload["calibration_version"], 1)


class ReportTests(unittest.TestCase):
    def _result(self) -> ProcessingResult:
        return ProcessingResult(
            frame_timestamp_ns=42,
            confidence=0.8,
            detector="kornia-contact-strip",
            contact_point=(350.0, 450.0),
            projected_point=(350.0, 500.0),
            position_mm=120.0,
            offset_mm=-180.0,
            centrality=-0.6,
            centrality_state="unvalidated",
            centrality_in_range=True,
            calibration_version=1,
        )

    def test_sample_serializes_json_and_csv(self):
        sample = CentralitySample.from_result(
            self._result(),
            camera_id="cam1",
            source_kind="rtsp",
            source_ref="rtsp://127.0.0.1:8554/gopro_cam1",
            recorded_at="2026-01-01T00:00:00+00:00",
        )

        payload = sample.to_dict()

        # Schema v2: los tiempos por etapa se suman a los campos de siempre.
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["camera_id"], "cam1")
        self.assertEqual(payload["source_kind"], "rtsp")
        self.assertEqual(payload["position_mm"], 120.0)
        self.assertEqual(payload["state"], "unvalidated")
        self.assertEqual(len(sample.to_csv_row()), len(CSV_COLUMNS))

    def test_the_writer_appends_json_and_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = CentralityReportWriter(
                folder,
                camera_id="cam1",
                source_kind="file",
                source_ref="/tmp/clip.mp4",
            )

            writer.write(
                CentralitySample.from_result(
                    self._result(),
                    camera_id="cam1",
                    source_kind="file",
                    source_ref="/tmp/clip.mp4",
                )
            )
            writer.write(
                CentralitySample.from_result(
                    self._result(),
                    camera_id="cam1",
                    source_kind="file",
                    source_ref="/tmp/clip.mp4",
                )
            )

            lines = writer.json_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["schema_version"], 2)

            with writer.csv_path.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.reader(stream))

            self.assertEqual(rows[0], list(CSV_COLUMNS))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1][CSV_COLUMNS.index("camera_id")], "cam1")

    def test_unavailable_samples_are_written_too(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = CentralityReportWriter(folder, camera_id="cam1", source_kind="rtsp")

            writer.write(
                CentralitySample.from_result(
                    ProcessingResult(frame_timestamp_ns=1),
                    camera_id="cam1",
                    source_kind="rtsp",
                )
            )

            payload = json.loads(writer.json_path.read_text(encoding="utf-8").strip())

            self.assertEqual(payload["state"], "unavailable")
            self.assertIsNone(payload["position_mm"])


class WorkerCalibrationLoadingTests(unittest.TestCase):
    """Cómo carga el worker la calibración de una cámara."""

    def _camera(self, calibration_file=None):
        from services.pantograph_worker.config import PantographCamera

        return PantographCamera(
            camera_id="cam1",
            rtsp_url="rtsp://127.0.0.1:8554/gopro_cam1",
            calibration_file=calibration_file,
        )

    def test_a_camera_without_calibration_file_has_no_calibration(self):
        import services.pantograph_worker.app as worker_app

        self.assertIsNone(worker_app._calibration(self._camera()))

    def test_a_missing_calibration_file_is_not_an_error(self):
        import services.pantograph_worker.app as worker_app

        calibration = worker_app._calibration(
            self._camera(str(Path("no-existe") / "cam1.json"))
        )

        self.assertIsNone(calibration)

    def test_an_invalid_calibration_file_is_reported(self):
        import services.pantograph_worker.app as worker_app
        from fastapi import HTTPException

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cam1.json"
            path.write_text("{ esto no es json", encoding="utf-8")

            with self.assertRaises(HTTPException) as caught:
                worker_app._calibration(self._camera(str(path)))

        self.assertEqual(caught.exception.status_code, 500)

    def test_a_valid_calibration_file_is_loaded(self):
        import services.pantograph_worker.app as worker_app

        calibration = PantographCalibration.from_dict(_payload())

        with tempfile.TemporaryDirectory() as folder:
            path = calibration.to_file(Path(folder) / "cam1.json")

            loaded = worker_app._calibration(self._camera(str(path)))

        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.camera_id, "cam1")

    def test_the_camera_catalog_resolves_the_calibration_file(self):
        from services.pantograph_worker.config import PantographCameraCatalog

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            catalog_file = base / "pantograph.json"
            catalog_file.write_text(
                json.dumps(
                    {
                        "rtsp_base": "rtsp://127.0.0.1:8554",
                        "cameras": {
                            "cam1": {
                                "mediamtx_path": "gopro_cam1",
                                "calibration_file": "cam1.json",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            camera = PantographCameraCatalog.load(catalog_file).get("cam1")

            self.assertEqual(camera.calibration_file, str((base / "cam1.json").resolve()))


class ArchitectureTests(unittest.TestCase):
    """Los módulos nuevos no pueden depender de OpenCV ni de Docker."""

    FORBIDDEN = ("cv2", "opencv", "import docker", "docker compose")

    NEW_MODULES = ("calibration.py", "reports.py", "processing.py", "overlay.py")

    def test_new_modules_do_not_import_docker_or_opencv(self):
        offenders = []

        for name in self.NEW_MODULES:
            path = PACKAGE_ROOT / name
            text = path.read_text(encoding="utf-8")
            for needle in self.FORBIDDEN:
                if needle in text:
                    offenders.append(f"{name}: {needle}")

        self.assertEqual(offenders, [])


@unittest.skipUnless(HAS_KORNIA, "torch/kornia no están instalados en este entorno")
class KorniaContactDetectorTests(unittest.TestCase):
    def test_detector_intersects_strip_and_upper_profile(self):
        import torch

        image = torch.zeros((3, 128, 192), dtype=torch.float32)
        image[:, 78:82, 20:172] = 1.0
        image[:, 10:82, 94:98] = 1.0
        detector = KorniaContactStripDetector(
            edge_percentile=85.0,
            strip_band_rows=8,
            profile_band_columns=32,
            min_edge_pixels=10,
            min_line_length=20.0,
        )

        detection = detector.detect(image)

        self.assertIsNotNone(detection.contact_point)
        self.assertEqual(len(detection.lines), 2)
        self.assertAlmostEqual(detection.contact_point[0], 95.5, delta=5.0)
        self.assertAlmostEqual(detection.contact_point[1], 79.5, delta=5.0)
        self.assertGreater(detection.confidence, 0.15)


@unittest.skipUnless(HAS_KORNIA, "torch/kornia no están instalados en este entorno")
class OverlayTests(unittest.TestCase):
    """El overlay dibuja ROI, eje y contacto sin OpenCV."""

    def test_the_overlay_marks_the_roi_and_the_axis(self):
        import torch

        from services.pantograph_worker.overlay import draw_overlay

        calibration = PantographCalibration.from_dict(_payload())
        image = torch.zeros((3, 1000, 1000))

        rendered = draw_overlay(
            image,
            angle_state="unavailable",
            calibration=calibration,
            contact_point=(350.0, 450.0),
            projected_point=(350.0, 500.0),
        )

        # El borde superior lo pinta la banda de estado; el resto, el ROI.
        self.assertGreater(float(rendered[:, 300, 250].max()), 0.5)
        self.assertGreater(float(rendered[:, 500, 500].max()), 0.5)

    def test_default_roi_and_contact_are_visible_without_calibration(self):
        import torch

        from services.pantograph_worker.overlay import draw_overlay

        image = torch.zeros((3, 1000, 1000))
        rendered = draw_overlay(
            image,
            angle_state="unavailable",
            search_roi=DEFAULT_SEARCH_ROI,
            contact_point=(500.0, 250.0),
            centrality_state="unvalidated",
        )

        self.assertGreater(float(rendered[:, 30, 150].max()), 0.5)
        self.assertGreater(float(rendered[:, 250, 500].max()), 0.5)


if __name__ == "__main__":
    unittest.main()
