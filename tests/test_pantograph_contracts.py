"""Tests del contrato estable del procesamiento y del registro central.

No hacen falta ``torch``, ``kornia`` ni hardware: el contrato se ejercita con
imágenes y detectores de mentira, y el registro con nombres y entornos de
mentira. Son los dos escenarios que el contrato nuevo debe cumplir:

- «Cropped inference result»: la geometría de un recorte sale en coordenadas
  del fotograma completo y el consumidor no la vuelve a trasladar.
- «Legacy detector configuration»: un nombre de detector y su configuración
  siguen eligiendo el mismo procesador que antes.
"""

import unittest

from services.pantograph_worker import registry
from services.pantograph_worker.config import PantographCamera
from services.pantograph_worker.contracts import (
    COORDINATE_SPACE_FULL_FRAME,
    ProcessingResult,
)
from services.pantograph_worker.geometry import LineSegment
from services.pantograph_worker.processing import (
    Detection,
    KorniaPantographProcessor,
    NullDetector,
    build_processor,
)
from services.pantograph_worker.worker import PantographWorker

DETECTOR_ENV = registry.DETECTOR_ENV


class FakeImage:
    """Tensor de mentira: sólo sabe su ``shape`` y recortar por índices."""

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


class CroppingDetector:
    """Detector que trabaja sobre un recorte y devuelve geometría local."""

    name = "fake-cropping"
    validated = False
    uses_full_frame = False

    def __init__(self, detection: Detection) -> None:
        self._detection = detection
        self.received_shape = None
        self.resets = 0

    def detect(self, image):
        self.received_shape = getattr(image, "shape", None)
        return self._detection

    def reset(self) -> None:
        self.resets += 1


class FullFrameDetector:
    """Detector que ya trabaja sobre el fotograma completo."""

    name = "fake-full-frame"
    validated = True
    uses_full_frame = True

    def __init__(self, detection: Detection) -> None:
        self._detection = detection

    def detect(self, image):
        return self._detection


class FullFrameCoordinateTests(unittest.TestCase):
    """Escenario «Cropped inference result»."""

    def test_the_processor_passes_a_chw_frame_to_the_detector(self):
        detector = CroppingDetector(Detection())
        processor = KorniaPantographProcessor(detector, search_roi=None)

        processor.process(FakeImage(360, 640))

        self.assertEqual(detector.received_shape, (3, 360, 640))

    def test_the_crop_geometry_is_translated_to_the_full_frame(self):
        processor = KorniaPantographProcessor(
            CroppingDetector(
                Detection(lines=(LineSegment(10.0, 10.0, 10.0, 200.0),))
            )
        )
        image = FakeImage(1000, 1000)

        result = processor.process(image)

        # La ROI predeterminada recorta a (150, 30, 850, 530).
        self.assertEqual(image.last_crop, (150, 30, 850, 530))
        self.assertEqual(result.lines[0].x1, 160.0)
        self.assertEqual(result.lines[0].y1, 40.0)
        self.assertEqual(result.lines[0].x2, 160.0)
        self.assertEqual(result.lines[0].y2, 230.0)

    def test_the_result_declares_the_frame_and_the_coordinate_space(self):
        processor = KorniaPantographProcessor(
            CroppingDetector(
                Detection(lines=(LineSegment(10.0, 10.0, 10.0, 200.0),))
            )
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.frame_width, 1000)
        self.assertEqual(result.frame_height, 1000)
        self.assertEqual(result.coordinate_space, COORDINATE_SPACE_FULL_FRAME)

    def test_the_translated_geometry_falls_inside_the_frame(self):
        processor = KorniaPantographProcessor(
            CroppingDetector(
                Detection(
                    lines=(LineSegment(10.0, 10.0, 10.0, 200.0),),
                    keypoints=((10.0, 10.0),),
                    contact_point=(10.0, 10.0),
                )
            )
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertEqual(result.outside_frame(), ())

    def test_geometry_outside_the_frame_is_reported(self):
        processor = KorniaPantographProcessor(
            FullFrameDetector(
                Detection(lines=(LineSegment(900.0, 900.0, 1200.0, 900.0),))
            )
        )

        result = processor.process(FakeImage(1000, 1000))

        self.assertIn("lines[0]", result.outside_frame())

    def test_without_a_known_frame_size_nothing_is_judged(self):
        result = ProcessingResult(frame_timestamp_ns=1)

        self.assertEqual(result.outside_frame(), ())


class ProcessorLifecycleTests(unittest.TestCase):
    """Ciclo de vida: un procesador se construye una vez y se reinicia."""

    def test_reset_clears_the_detector_state_and_is_idempotent(self):
        detector = CroppingDetector(Detection())
        processor = KorniaPantographProcessor(detector)

        processor.reset()
        processor.reset()

        self.assertEqual(detector.resets, 2)

    def test_reset_without_a_resettable_detector_does_nothing(self):
        processor = KorniaPantographProcessor(NullDetector())

        processor.reset()

    def test_the_metadata_of_the_processor_is_stable(self):
        processor = KorniaPantographProcessor(NullDetector())

        self.assertEqual(processor.metadata.name, "none")
        self.assertFalse(processor.metadata.validated)

    def test_the_worker_resets_the_processor_when_the_clock_goes_backwards(self):
        detector = CroppingDetector(Detection())
        worker = PantographWorker(
            PantographCamera(camera_id="cam1", rtsp_url="rtsp://127.0.0.1:8554/gopro_cam1"),
            processor=KorniaPantographProcessor(detector),
        )

        self.assertFalse(worker.note_frame_timestamp(100))
        self.assertFalse(worker.note_frame_timestamp(200))
        self.assertTrue(worker.note_frame_timestamp(150))

        self.assertEqual(detector.resets, 1)


class RegistryTests(unittest.TestCase):
    """Escenario «Legacy detector configuration»."""

    def test_the_default_processor_is_the_safe_one(self):
        self.assertEqual(registry.DEFAULT_DETECTOR_NAME, "none")
        self.assertEqual(build_processor().detector.name, "none")

    def test_the_legacy_detector_names_are_still_selectable(self):
        for name in (
            "none",
            "kornia-gradient-orientation",
            "kornia-contact-strip",
            "kornia-double-edge",
            "kornia-mask-first",
        ):
            with self.subTest(name=name):
                self.assertEqual(build_processor(name).detector.name, name)

    def test_the_registry_knows_exactly_these_names(self):
        self.assertEqual(
            registry.processor_names(),
            (
                "none",
                "kornia-gradient-orientation",
                "kornia-contact-strip",
                "kornia-double-edge",
                "kornia-mask-first",
                "kornia-mask-first-v16.1",
            ),
        )

    def test_the_deployed_contact_strip_alias_selects_the_double_edge(self):
        processor = registry.build_configured_processor(
            {DETECTOR_ENV: "kornia-contact-strip"}
        )

        self.assertEqual(processor.detector.name, "kornia-double-edge")

    def test_the_configured_name_is_resolved_through_the_alias(self):
        self.assertEqual(
            registry.configured_processor_name({DETECTOR_ENV: "kornia-contact-strip"}),
            "kornia-double-edge",
        )
        self.assertEqual(registry.configured_processor_name({}), "none")

    def test_the_alias_is_declared_and_not_hidden(self):
        self.assertEqual(
            registry.aliases(),
            {"kornia-contact-strip": "kornia-double-edge"},
        )

    def test_an_unknown_name_fails_explicitly(self):
        with self.assertRaisesRegex(registry.UnknownProcessorError, "no soportado"):
            build_processor("legacy-detector")

        with self.assertRaises(registry.UnknownProcessorError):
            registry.build_configured_processor({DETECTOR_ENV: "legacy-detector"})

    def test_the_deployed_defaults_belong_to_the_registry(self):
        detector = registry.build_configured_processor(
            {DETECTOR_ENV: "kornia-double-edge"}
        ).detector

        self.assertEqual(detector.expected_thickness_px, 37.0)
        self.assertEqual(detector.thickness_tolerance_px, 6.0)
        self.assertEqual(detector.gradient_threshold, 0.06)
        self.assertEqual(detector.min_support_fraction, 0.08)
        self.assertEqual(detector.ambiguity_margin, 0.05)
        self.assertEqual(detector.dark_contrast_reference, 0.04)
        self.assertEqual(detector.strip_roi, (420, 140, 940, 285))

    def test_the_environment_adjusts_the_deployed_defaults(self):
        detector = registry.build_configured_processor(
            {
                DETECTOR_ENV: "kornia-double-edge",
                "PANTOGRAPH_DOUBLE_EDGE_GRADIENT_THRESHOLD": "0.12",
                "PANTOGRAPH_DOUBLE_EDGE_STRIP_ROI": "10,20,30,40",
            }
        ).detector

        self.assertEqual(detector.gradient_threshold, 0.12)
        self.assertEqual(detector.strip_roi, (10, 20, 30, 40))

    def test_an_invalid_environment_value_fails_explicitly(self):
        with self.assertRaises(registry.ProcessorConfigError):
            registry.build_configured_processor(
                {
                    DETECTOR_ENV: "kornia-double-edge",
                    "PANTOGRAPH_DOUBLE_EDGE_GRADIENT_THRESHOLD": "alto",
                }
            )

        with self.assertRaises(registry.ProcessorConfigError):
            registry.build_configured_processor(
                {
                    DETECTOR_ENV: "kornia-double-edge",
                    "PANTOGRAPH_DOUBLE_EDGE_STRIP_ROI": "10,20",
                }
            )


if __name__ == "__main__":
    unittest.main()
