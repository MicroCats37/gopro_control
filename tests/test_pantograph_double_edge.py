"""Tests del detector de doble borde firmado.

El detector es una alternativa modular: estas pruebas comprueban que elige un
par de bordes opuestos con el espesor esperado, que rechaza parejas ambiguas y
que el punto de contacto cae donde debe. Se saltan si no están ``torch`` y
``kornia``.
"""

import unittest

from services.pantograph_worker.overlay import (
    LOWER_EDGE_COLOR,
    STRIP_COLOR,
    UPPER_PROFILE_COLOR,
    detection_line_color,
)
from services.pantograph_worker.processing import build_processor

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


def _competing_light_and_dark_bars(
    *,
    height: int = 240,
    width: int = 320,
    thickness: int = 37,
) -> "torch.Tensor":
    """Dos parejas equivalentes; la banda oscura es la geometría del patín real."""

    image = torch.full((1, 3, height, width), 128, dtype=torch.uint8)
    image[:, :, 40 : 40 + thickness, :] = 235
    image[:, :, 140 : 140 + thickness, :] = 20
    return image


def _dark_bar_frame(
    *,
    tops: tuple[int, ...],
    height: int = 240,
    width: int = 320,
    thickness: int = 37,
) -> "torch.Tensor":
    image = torch.full((1, 3, height, width), 220, dtype=torch.uint8)
    for top in tops:
        image[:, :, top : top + thickness, :] = 20
    return image


def _dark_profile_frame(
    *,
    profile_blocks: tuple[tuple[int, int, int], ...],
    height: int = 220,
    width: int = 320,
    bar_top: int = 130,
    thickness: int = 37,
) -> "torch.Tensor":
    """Patín oscuro y bloques verticales ``(x, ancho, intensidad)`` sobre cielo."""

    image = torch.full((1, 3, height, width), 220, dtype=torch.uint8)
    image[:, :, bar_top : bar_top + thickness, :] = 35
    for x, block_width, intensity in profile_blocks:
        image[:, :, 18 : bar_top + thickness // 2 + 1, x : x + block_width] = intensity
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

    def test_dark_interior_breaks_a_geometric_tie(self):
        detector = self._detector(ambiguity_margin=0.05)
        detection = detector.detect(_competing_light_and_dark_bars())

        self.assertEqual(detector.last_diagnostics["state"], "VALID")
        self.assertAlmostEqual(detector.last_diagnostics["y_sup"], 140.0, delta=3.0)
        dark_pair = next(
            pair
            for pair in detector.last_diagnostics["pairs"]
            if abs(pair["y_sup"] - 140.0) <= 3.0
        )
        self.assertGreater(dark_pair["dark_contrast"], 0.0)
        self.assertGreater(detection.confidence, 0.0)

    def test_temporal_continuity_resolves_an_ambiguous_next_frame(self):
        detector = self._detector(ambiguity_margin=0.05)

        detector.detect(_dark_bar_frame(tops=(140,)))
        detection = detector.detect(_dark_bar_frame(tops=(40, 142)))

        self.assertEqual(detector.last_diagnostics["state"], "VALID")
        self.assertAlmostEqual(detector.last_diagnostics["y_sup"], 142.0, delta=3.0)
        self.assertGreater(detection.confidence, 0.0)

        detector.reset()
        detection = detector.detect(_dark_bar_frame(tops=(40, 142)))
        self.assertEqual(detector.last_diagnostics["state"], "INDETERMINATE")
        self.assertEqual(detection.confidence, 0.0)

    def test_profile_axis_uses_image_center_only_as_a_weak_initial_prior(self):
        detector = self._detector()
        groups = [
            {"a": 0.0, "b": 787.0, "support": 0.63},
            {"a": 0.0, "b": 660.0, "support": 0.51},
        ]

        selected = detector._select_axis(
            groups,
            target_x=680.0,
            contact_y=210.0,
            contact_x_bounds=(420.0, 940.0),
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected["b"], 787.0)

    def test_dark_block_fallback_recovers_axis_without_profile_edges(self):
        detector = self._detector(profile_gradient_threshold=1.0)

        detection = detector.detect(
            _dark_profile_frame(profile_blocks=((157, 12, 45),))
        )

        self.assertIsNotNone(detection.contact_point)
        self.assertEqual(detector.last_diagnostics["axis_source"], "dark_block")
        self.assertEqual(
            detector.last_diagnostics["profiles"]["dark_block"]["state"],
            "VALID",
        )
        self.assertAlmostEqual(detection.contact_point[0], 162.5, delta=8.0)

    def test_dark_block_search_reaches_both_full_width_extremes(self):
        for profile_x in (24, 284):
            with self.subTest(profile_x=profile_x):
                detector = self._detector(
                    profile_gradient_threshold=1.0,
                    strip_roi=(20, 100, 300, 190),
                )

                detection = detector.detect(
                    _dark_profile_frame(profile_blocks=((profile_x, 8, 35),))
                )

                self.assertIsNotNone(detection.contact_point)
                self.assertAlmostEqual(
                    detection.contact_point[0],
                    profile_x + 3.5,
                    delta=8.0,
                )
                self.assertEqual(
                    detector.last_diagnostics["profile_search"][0::2],
                    [0, 320],
                )

    def test_adjacent_dark_strips_use_their_shared_centerline(self):
        detector = self._detector(profile_gradient_threshold=1.0)

        detection = detector.detect(
            _dark_profile_frame(
                profile_blocks=((120, 6, 35), (150, 6, 35)),
            )
        )

        self.assertIsNotNone(detection.contact_point)
        selected = detector.last_diagnostics["profiles"]["dark_block"]["selected"]
        self.assertEqual(selected["kind"], "pair")
        self.assertAlmostEqual(detection.contact_point[0], 137.5, delta=8.0)

    def test_lateral_beam_does_not_become_a_contact_axis(self):
        frame = _dark_profile_frame(profile_blocks=((10, 18, 25),))
        frame[:, :, 45:60, :95] = 20
        detector = self._detector(
            profile_gradient_threshold=1.0,
            strip_roi=(80, 100, 240, 190),
        )

        detection = detector.detect(frame)

        self.assertIsNone(detection.contact_point)
        rejections = detector.last_diagnostics["profiles"]["dark_block"]["rejections"]
        self.assertTrue(
            any("fuera del patín" in reason for item in rejections for reason in item["reasons"])
        )

    def test_dark_block_fallback_prefers_previous_trajectory_over_lateral_post(self):
        detector = self._detector(profile_gradient_threshold=1.0)
        detector.detect(_dark_profile_frame(profile_blocks=((157, 12, 55),)))

        detection = detector.detect(
            _dark_profile_frame(
                profile_blocks=((44, 22, 15), (161, 12, 55)),
            )
        )

        self.assertIsNotNone(detection.contact_point)
        self.assertAlmostEqual(detection.contact_point[0], 166.5, delta=8.0)
        rejections = detector.last_diagnostics["profiles"]["dark_block"]["rejections"]
        self.assertTrue(
            any("salto lateral" in reason for item in rejections for reason in item["reasons"])
        )

    def test_dark_block_fallback_stays_unavailable_without_vertical_support(self):
        detector = self._detector(profile_gradient_threshold=1.0)

        detection = detector.detect(_dark_profile_frame(profile_blocks=()))

        self.assertIsNone(detection.contact_point)
        self.assertIsNone(detector.last_diagnostics["axis_source"])
        self.assertEqual(
            detector.last_diagnostics["profiles"]["dark_block"]["state"],
            "UNAVAILABLE",
        )

    def test_reset_clears_dark_block_trajectory(self):
        detector = self._detector(profile_gradient_threshold=1.0)
        detector.detect(_dark_profile_frame(profile_blocks=((86, 12, 45),)))
        self.assertIsNotNone(detector._previous_axis_x)

        detector.reset()

        self.assertIsNone(detector._previous_axis_x)
        self.assertEqual(detector._profile_misses, 0)
        detection = detector.detect(
            _dark_profile_frame(profile_blocks=((86, 12, 45), (196, 12, 45)))
        )
        self.assertIsNotNone(detection.contact_point)
        self.assertGreater(detection.contact_point[0], 180.0)

    def test_invalid_parameters_are_rejected(self):
        with self.assertRaises(ValueError):
            self._detector(expected_thickness_px=0.0)
        with self.assertRaises(ValueError):
            self._detector(min_support_fraction=1.5)
        with self.assertRaises(ValueError):
            self._detector(closing_hw=(0, 9))
        with self.assertRaises(ValueError):
            self._detector(dark_contrast_reference=0.0)
        with self.assertRaises(ValueError):
            self._detector(temporal_weight=1.1)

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
