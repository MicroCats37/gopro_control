"""Focused tests for the production mask-first pantograph detector."""

from __future__ import annotations

import unittest

from services.pantograph_worker.geometry import LineSegment
from services.pantograph_worker.processing import (
    Detection,
    KorniaPantographProcessor,
    build_processor,
)

try:  # pragma: no cover - optional local dependency
    import kornia  # noqa: F401
    import torch

    HAS_KORNIA = True
except ImportError:  # pragma: no cover
    HAS_KORNIA = False


def _mask_first_frame(
    *,
    left_outer: int = 100,
    right_outer: int = 540,
    contact_x: int = 316,
) -> torch.Tensor:
    image = torch.full((1, 3, 360, 640), 225, dtype=torch.uint8)
    image[:, :, 170:190, left_outer:right_outer] = 25
    image[:, :, 170:235, left_outer : left_outer + 42] = 25
    image[:, :, 170:235, right_outer - 42 : right_outer] = 25
    image[:, :, 30:190, contact_x : contact_x + 14] = 25
    return image


@unittest.skipUnless(HAS_KORNIA, "torch/kornia no están instalados en este entorno")
class MaskFirstDetectorTests(unittest.TestCase):
    def test_detects_rigid_axis_and_contact_after_tentative_frame(self):
        detector = build_processor("kornia-mask-first").detector
        frame = _mask_first_frame()

        self.assertIsNone(detector.detect(frame).contact_point)
        detection = detector.detect(frame)

        self.assertIsNotNone(detection.contact_point)
        self.assertIsNotNone(detection.work_axis)
        self.assertEqual(detection.work_axis_span_mm, 1200.0)
        self.assertAlmostEqual(detection.contact_point[0], 322.5, delta=10.0)
        self.assertAlmostEqual(detection.work_axis.x1, 100.0, delta=8.0)
        self.assertAlmostEqual(detection.work_axis.x2, 539.0, delta=8.0)

    def test_rejects_persistent_outer_edge_jump_without_corrupting_scale(self):
        detector = build_processor("kornia-mask-first").detector
        stable = _mask_first_frame()
        detector.detect(stable)
        detector.detect(stable)
        original_bounds = detector.last_diagnostics["stable_outer_x_bounds"]

        occluded = _mask_first_frame(left_outer=35)
        for _ in range(4):
            detector.detect(occluded)

        self.assertEqual(
            detector.last_diagnostics["stable_outer_x_bounds"],
            original_bounds,
        )
        self.assertIn(
            detector.last_diagnostics["line_state"],
            {"predicted", "unavailable"},
        )

    def test_reset_requires_contact_reacquisition(self):
        detector = build_processor("kornia-mask-first").detector
        frame = _mask_first_frame()
        detector.detect(frame)
        self.assertIsNotNone(detector.detect(frame).contact_point)

        detector.reset()

        self.assertIsNone(detector.detect(frame).contact_point)


class DynamicAxisCentralityTests(unittest.TestCase):
    def test_processor_uses_detected_axis_without_static_calibration(self):
        class Detector:
            name = "dynamic-axis"
            validated = False
            uses_full_frame = True

            def detect(self, image):
                axis = LineSegment(100.0, 50.0, 500.0, 50.0)
                return Detection(
                    confidence=0.9,
                    contact_point=(350.0, 50.0),
                    work_axis=axis,
                    work_axis_span_mm=1200.0,
                )

        class Image:
            shape = (3, 360, 640)

        result = KorniaPantographProcessor(Detector()).process(Image())

        self.assertEqual(result.centrality_state, "unvalidated")
        self.assertAlmostEqual(result.position_mm, 750.0)
        self.assertAlmostEqual(result.offset_mm, 150.0)
        self.assertAlmostEqual(result.centrality, 0.25)


class MaskFirstWiringTests(unittest.TestCase):
    def test_build_processor_accepts_mask_first_detector(self):
        processor = build_processor("kornia-mask-first")
        self.assertEqual(processor.detector.name, "kornia-mask-first")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
