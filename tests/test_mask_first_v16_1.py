"""Tests del camino canónico v16.1: procedencia, identidad y conformidad.

No hace falta torch ni Kornia: la procedencia es un artefacto de datos, el
arnés compara secuencias de registros y el detector se puede construir sin
arrancar nada. El test que **sí** necesita Kornia queda marcado como
opcional: en este entorno no hay ni numpy ni kornia.

Lo que estos tests NO hacen es declarar conformidad: comprueban que el
arnés funciona y que la puerta de la evidencia sigue **cerrada**.
"""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from services.pantograph_worker import registry
from services.pantograph_worker.conformance import compare_runs
from services.pantograph_worker.contracts import Detection
from services.pantograph_worker.processors.mask_first_v16_1 import (
    ALGORITHM_VERSION,
    DEFAULT_BAND_BOUNDS,
    DEFAULT_HEIGHT_LIMIT,
    MaskFirstV16Detector,
    load_provenance,
)
from services.pantograph_worker.processors.mask_first_legacy import (
    KorniaMaskFirstDetector,
)

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "conformance_harness_example.json"
)
EXPERIMENT_SOURCE = Path(
    r"C:\Users\Usuario\AppData\Local\Temp\opencode\mask_first_catenary_experiment.py"
)


class ProvenanceTests(unittest.TestCase):
    """El artefacto de procedencia dice la verdad."""

    def test_the_provenance_declares_the_canonical_lineage(self):
        provenance = load_provenance()

        self.assertEqual(provenance["algorithm_version"], ALGORITHM_VERSION)
        self.assertIn("canonical_source", provenance)
        self.assertEqual(
            len(provenance["canonical_source"]["content_sha256"]),
            64,
            "la procedencia tiene que llevar el hash del experimento",
        )
        self.assertIn("implementation", provenance)
        self.assertIn("revision", provenance["implementation"])

    def test_the_evidence_gate_is_closed(self):
        evidence = load_provenance()["evidence"]

        self.assertFalse(evidence["conformant"])
        self.assertFalse(evidence["accuracy_validated"])
        self.assertIsNone(evidence["conformance_report"])
        self.assertEqual(evidence["ground_truth_labels_available"], 0)
        self.assertEqual(evidence["ground_truth_labels_required"], 194)

    def test_the_pending_evidence_is_declared_explicitly(self):
        """CPU local, CUDA y AGX: pendiente, y dicho con esas palabras."""

        evidence = load_provenance()["evidence"]

        self.assertEqual(evidence["local_cpu_conformance"], "pending")
        self.assertEqual(evidence["cuda_conformance"], "pending")
        self.assertEqual(evidence["agx_evidence"], "pending")

    def test_the_note_says_nothing_was_installed_or_faked(self):
        note = load_provenance()["evidence"]["note"].lower()

        self.assertIn("no se ha instalado nada", note)
        self.assertIn("pendiente", note)

    def test_the_tolerances_are_the_declared_ones(self):
        tolerances = load_provenance()["tolerances"]

        self.assertEqual(tolerances["geometry_px"], 1.0)
        self.assertEqual(tolerances["score"], 1e-4)
        self.assertEqual(tolerances["state_sequences"], "identical")

    def test_the_provenance_does_not_quote_performance_numbers(self):
        """Las cifras del experimento no se atribuyen a este puerto."""

        raw = json.dumps(load_provenance())

        for forbidden in ("fps", "frames_measured", "frames_total", "percent"):
            self.assertNotIn(forbidden, raw.lower())

    def test_the_source_hash_matches_the_experiment_when_it_is_available(self):
        if not EXPERIMENT_SOURCE.exists():
            self.skipTest("el experimento canónico no está en este equipo")

        digest = hashlib.sha256(EXPERIMENT_SOURCE.read_bytes()).hexdigest()

        self.assertEqual(digest, load_provenance()["canonical_source"]["content_sha256"])


class IdentityTests(unittest.TestCase):
    """El canónico y el prototipo legacy son cosas distintas."""

    def test_the_canonical_detector_declares_its_version(self):
        detector = MaskFirstV16Detector()

        self.assertEqual(detector.name, "kornia-mask-first-v16.1")
        self.assertEqual(detector.algorithm_version, "16.1")
        self.assertFalse(detector.validated)
        self.assertFalse(detector.conformant)
        self.assertFalse(detector.accuracy_validated)

    def test_the_legacy_prototype_cannot_claim_the_canonical_identity(self):
        detector = KorniaMaskFirstDetector()

        self.assertEqual(detector.name, "kornia-mask-first")
        self.assertNotEqual(detector.algorithm_version, ALGORITHM_VERSION)
        self.assertNotIn(ALGORITHM_VERSION, detector.algorithm_version)

    def test_the_registry_keeps_both_names_apart(self):
        canonical = registry.build_processor("kornia-mask-first-v16.1")
        legacy = registry.build_processor("kornia-mask-first")

        self.assertEqual(canonical.detector.name, "kornia-mask-first-v16.1")
        self.assertEqual(legacy.detector.name, "kornia-mask-first")
        self.assertIsInstance(canonical.detector, MaskFirstV16Detector)
        self.assertIsInstance(legacy.detector, KorniaMaskFirstDetector)

    def test_the_canonical_name_is_opt_in_and_not_an_alias(self):
        self.assertEqual(registry.DEFAULT_DETECTOR_NAME, "none")
        self.assertNotIn("kornia-mask-first-v16.1", registry.aliases())
        self.assertIn("kornia-mask-first-v16.1", registry.processor_names())

    def test_the_metadata_of_the_canonical_processor_is_honest(self):
        processor = registry.build_processor("kornia-mask-first-v16.1")

        self.assertEqual(processor.metadata.algorithm_version, "16.1")
        self.assertFalse(processor.metadata.conformant)
        self.assertFalse(processor.metadata.accuracy_validated)
        self.assertFalse(processor.metadata.validated)


class AlgorithmShapeTests(unittest.TestCase):
    """El camino canónico conserva sus parámetros."""

    def test_the_canonical_detector_rejects_bchw_before_backend_imports(self):
        image = type("FakeImage", (), {"shape": (1, 3, 360, 640)})()

        with self.assertRaisesRegex(
            ValueError,
            r"expected CHW input with shape \(3, H, W\); got shape \(1, 3, 360, 640\)",
        ):
            MaskFirstV16Detector().detect(image)

    def test_the_canonical_detector_rejects_a_non_rgb_channel_count(self):
        image = type("FakeImage", (), {"shape": (1, 360, 640)})()

        with self.assertRaisesRegex(
            ValueError,
            r"expected CHW input with shape \(3, H, W\); got shape \(1, 360, 640\)",
        ):
            MaskFirstV16Detector().detect(image)

    def test_the_height_limit_and_the_band_are_the_canonical_ones(self):
        detector = MaskFirstV16Detector()

        self.assertEqual(DEFAULT_HEIGHT_LIMIT, 420)
        self.assertEqual(detector._height_limit, 420)
        self.assertEqual(DEFAULT_BAND_BOUNDS, (140, 285))
        self.assertEqual(detector._band_bounds, (140, 285))

    def test_the_slope_bank_is_the_canonical_one(self):
        config = MaskFirstV16Detector().config

        self.assertEqual(
            config.slopes,
            (-0.30, -0.20, -0.10, 0.0, 0.10, 0.20, 0.30),
        )
        self.assertEqual(config.corridor_half_width, 48)
        self.assertEqual(config.max_hypotheses, 5)

    def test_the_line_cache_and_the_contact_tracker_are_separate(self):
        detector = MaskFirstV16Detector()

        self.assertIsNot(detector._line_cache, detector._tracker)
        self.assertIsNotNone(detector._line_cache.edge_history)
        self.assertIsNone(detector._tracker.x)

    def test_reset_clears_both_trackers(self):
        detector = MaskFirstV16Detector()
        detector._line_cache.edge_history.append((1, 2))
        detector._tracker.x = 10.0

        detector.reset()

        self.assertEqual(detector._line_cache.edge_history, [])
        self.assertIsNone(detector._tracker.x)

    def test_reset_is_idempotent(self):
        detector = MaskFirstV16Detector()

        detector.reset()
        detector.reset()

        self.assertEqual(detector._line_cache.edge_history, [])


class ConformanceHarnessTests(unittest.TestCase):
    """El arnés compara por tolerancia y señala los fallos."""

    def setUp(self):
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.expected = self.fixture["expected"]
        self.actual = self.fixture["actual"]

    def test_matching_runs_pass(self):
        report = compare_runs(self.expected, self.actual)

        self.assertTrue(report.conformant)
        self.assertEqual(report.mismatches, ())
        self.assertEqual(report.frames_compared, 3)

    def test_a_geometry_difference_within_the_tolerance_passes(self):
        actual = json.loads(json.dumps(self.actual))
        actual[0]["contact_x"] = self.expected[0]["contact_x"] + 0.9

        report = compare_runs(self.expected, actual)

        self.assertTrue(report.conformant)

    def test_a_geometry_difference_beyond_the_tolerance_fails(self):
        actual = json.loads(json.dumps(self.actual))
        actual[0]["contact_x"] = self.expected[0]["contact_x"] + 1.5

        report = compare_runs(self.expected, actual)

        self.assertFalse(report.conformant)
        self.assertEqual(report.mismatches[0].frame, 0)
        self.assertEqual(report.mismatches[0].field, "contact_x")
        self.assertAlmostEqual(report.mismatches[0].delta, 1.5)

    def test_a_score_difference_beyond_the_tolerance_fails(self):
        actual = json.loads(json.dumps(self.actual))
        actual[1]["score"] = self.expected[1]["score"] + 0.001

        report = compare_runs(self.expected, actual)

        self.assertFalse(report.conformant)
        self.assertEqual(report.mismatches[0].field, "score")

    def test_a_state_mismatch_fails(self):
        actual = json.loads(json.dumps(self.actual))
        actual[2]["tracking_state"] = "detected"

        report = compare_runs(self.expected, actual)

        self.assertFalse(report.conformant)
        self.assertEqual(report.mismatches[0].field, "tracking_state")

    def test_a_different_frame_count_fails(self):
        report = compare_runs(self.expected, self.actual[:2])

        self.assertFalse(report.conformant)
        self.assertEqual(report.mismatches[0].field, "frame_count")

    def test_the_report_says_which_frames_and_fields_failed(self):
        actual = json.loads(json.dumps(self.actual))
        actual[1]["contact_y"] = self.expected[1]["contact_y"] + 4.0

        report = compare_runs(self.expected, actual)
        payload = report.to_dict()

        self.assertFalse(payload["conformant"])
        self.assertEqual(payload["mismatch_count"], 1)
        self.assertEqual(payload["mismatches"][0]["frame"], 1)
        self.assertEqual(payload["mismatches"][0]["field"], "contact_y")

    def test_the_tolerances_are_the_ones_of_the_specification(self):
        report = compare_runs(self.expected, self.actual)

        self.assertEqual(report.tolerances.geometry_px, 1.0)
        self.assertEqual(report.tolerances.score, 1e-4)

    def test_running_the_harness_does_not_open_the_evidence_gate(self):
        compare_runs(self.expected, self.actual)

        evidence = load_provenance()["evidence"]
        self.assertFalse(evidence["conformant"])
        self.assertIsNone(evidence["conformance_report"])
        self.assertFalse(MaskFirstV16Detector().conformant)

    def test_the_fixture_is_not_evidence(self):
        """El ejemplo del arnés lo dice en voz alta."""

        self.assertIn("NO es evidencia", self.fixture["note"])


class OptionalRuntimeTests(unittest.TestCase):
    """Lo que necesita el motor de verdad, si está."""

    def setUp(self):
        try:
            import kornia  # noqa: F401
            import torch
        except ImportError:  # pragma: no cover - depende del entorno
            self.skipTest("torch/kornia no están instalados en este entorno")
        self.torch = torch

    def test_the_canonical_detector_runs_on_a_frame(self):
        detector = MaskFirstV16Detector()
        frame = self.torch.full((3, 360, 640), 225, dtype=self.torch.uint8)
        frame[:, 170:190, 100:540] = 25

        detection = detector.detect(frame)

        self.assertIsInstance(detection, Detection)
        self.assertEqual(detector.name, "kornia-mask-first-v16.1")
        self.assertEqual(detector.algorithm_version, "16.1")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
