"""Tests del detector de doble borde firmado.

El detector es una alternativa modular: estas pruebas comprueban que elige un
par de bordes opuestos con el espesor esperado, que rechaza parejas ambiguas y
que el punto de contacto cae donde debe. Se saltan si no están ``torch`` y
``kornia``.
"""

import unittest

from services.pantograph_worker.processing import build_processor
from services.pantograph_worker.overlay import (
    LOWER_EDGE_COLOR,
    STRIP_COLOR,
    UPPER_PROFILE_COLOR,
    detection_line_color,
)

try:  # pragma: no cover - depende del entorno
    import kornia  # noqa: F401
    import torch

    HAS_KORNIA = True
except ImportError:  # pragma: no cover - depende del entorno
    HAS_KORNIA = False


def _synthetic_frame(
    *,
    height: int = 200,
    width: int = 320,
    bar_top: int = 80,
    thickness: int = 37,
    profile_x: int = 160,
) -> "torch.Tensor":
    """Patín horizontal de espesor conocido con un perfil vertical que lo cruza."""

    image = torch.zeros((1, 3, height, width), dtype=torch.uint8)
    image[:, :, bar_top : bar_top + thickness, :] = 220
    image[:, :, : bar_top + thickness, profile_x : profile_x + 6] = 120
    return image


def _two_bar_frame(
    *,
    height: int = 200,
    width: int = 320,
    first_top: int = 40,
    second_top: int = 120,
    thickness: int = 37,
) -> "torch.Tensor":
    """Dos patines del mismo espesor: dos parejas válidas que compiten."""

    image = torch.zeros((1, 3, height, width), dtype=torch.uint8)
    image[:, :, first_top : first_top + thickness, :] = 220
    image[:, :, second_top : second_top + thickness, :] = 220
    return image


@unittest.skipUnless(HAS_KORNIA, "torch/kornia no están instalados en este entorno")
class DoubleEdgeDetectionTests(unittest.TestCase):
    def _detector(self, **kwargs):
        from services.pantograph_worker.double_edge import KorniaDoubleEdgeDetector

        return KorniaDoubleEdgeDetector(**kwargs)

    def test_selects_the_expected_opposite_pair(self):
        detector = self._detector(expected_thickness_px=37.0, thickness_tolerance_px=6.0)
        detection = detector.detect(_synthetic_frame())

        self.assertEqual(detector.last_diagnostics["state"], "VALID")
        self.assertGreaterEqual(len(detection.lines), 2)
        self.assertAlmostEqual(
            detector.last_diagnostics["thickness"],
            37.0,
            delta=3.0,
        )
        self.assertGreater(detection.confidence, 0.0)

    def test_contact_point_is_on_the_profile_axis(self):
        detector = self._detector()
        detection = detector.detect(_synthetic_frame(profile_x=160))

        self.assertIsNotNone(detection.contact_point)
        x, y = detection.contact_point
        self.assertTrue(150.0 <= x <= 175.0, f"x fuera del perfil: {x}")
        self.assertTrue(78.0 <= y <= 122.0, f"y fuera del patín: {y}")

    def test_wrong_expected_thickness_is_rejected(self):
        detector = self._detector(expected_thickness_px=10.0, thickness_tolerance_px=3.0)
        detection = detector.detect(_synthetic_frame())

        self.assertEqual(detector.last_diagnostics["state"], "INDETERMINATE")
        self.assertEqual(detection.confidence, 0.0)
        self.assertIn("pareja", detection.notes)

    def test_ambiguous_pairs_are_rejected(self):
        detector = self._detector(ambiguity_margin=0.9)
        detection = detector.detect(_two_bar_frame())

        self.assertEqual(detector.last_diagnostics["state"], "INDETERMINATE")
        self.assertIn("ambigüedad", detector.last_diagnostics["reason"])
        self.assertEqual(detection.confidence, 0.0)

    def test_invalid_parameters_are_rejected(self):
        with self.assertRaises(ValueError):
            self._detector(expected_thickness_px=0.0)
        with self.assertRaises(ValueError):
            self._detector(min_support_fraction=1.5)
        with self.assertRaises(ValueError):
            self._detector(closing_hw=(0, 9))

    def test_detector_is_not_validated(self):
        detector = self._detector()
        self.assertFalse(detector.validated)
        self.assertEqual(detector.name, "kornia-double-edge")


class WiringTests(unittest.TestCase):
    def test_build_processor_accepts_the_new_detector(self):
        processor = build_processor("kornia-double-edge")
        self.assertEqual(processor.detector.name, "kornia-double-edge")

    def test_default_detector_is_unchanged(self):
        self.assertEqual(build_processor().detector.name, "none")
        self.assertEqual(
            build_processor("kornia-contact-strip").detector.name,
            "kornia-contact-strip",
        )

    def test_unknown_detector_still_raises(self):
        with self.assertRaises(ValueError):
            build_processor("kornia-double-edge-v2")

    def test_overlay_colors_for_the_new_detector(self):
        self.assertEqual(
            detection_line_color("kornia-double-edge", 0, "unvalidated"),
            STRIP_COLOR,
        )
        self.assertEqual(
            detection_line_color("kornia-double-edge", 1, "unvalidated"),
            LOWER_EDGE_COLOR,
        )
        self.assertEqual(
            detection_line_color("kornia-double-edge", 2, "unvalidated"),
            UPPER_PROFILE_COLOR,
        )


if __name__ == "__main__":
    unittest.main()
