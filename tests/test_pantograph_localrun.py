"""Tests del runner local: configuración, informe, cierre y conformidad.

Ni ffmpeg, ni torch, ni Kornia, ni hardware: la fuente, el procesador, el
tensorizador, el publicador y el reloj son costuras inyectables, así que el
runner se puede ejercitar entero con una fuente de mentira y un reloj
falso — y el informe sale byte a byte idéntico.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from services.pantograph_worker import localrun
from services.pantograph_worker.contracts import ProcessingResult, RawFrame
from services.pantograph_worker.localrun import (
    LOCAL_RUN_CSV_COLUMNS,
    LOCAL_RUN_SCHEMA_VERSION,
    LocalRunConfig,
    LocalRunError,
    build_parser,
    build_record,
    compare_with,
    main,
    read_records,
    run_local,
)
from services.pantograph_worker.processors.mask_first_v16_1 import load_provenance


class FakeSource:
    """Fuente de mentira: devuelve los fotogramas que se le pidan."""

    def __init__(self, frames=(), *, error: Exception | None = None) -> None:
        self._frames = list(frames)
        self._error = error
        self.closed = False

    def read(self):
        if self._error is not None:
            raise self._error
        if not self._frames:
            return None
        return self._frames.pop(0)

    def close(self) -> None:
        self.closed = True


class FakeClock:
    """Reloj de mentira: siempre el mismo paso."""

    def __init__(self, step: float = 0.001) -> None:
        self._now = 0.0
        self._step = step

    def __call__(self) -> float:
        self._now += self._step
        return self._now


class FakeTensorizer:
    """Tensorizador de mentira: devuelve un tensor sin tocar nada."""

    def __init__(self) -> None:
        self.frames = []
        self.context = type("Context", (), {"device": "cpu", "requested": "cpu"})()

    def to_tensor(self, frame):
        self.frames.append(frame)
        return "tensor"


class FakeProcessor:
    """Procesador de mentira: devuelve un resultado fijo."""

    def __init__(self, result: ProcessingResult | None = None, diagnostics=None) -> None:
        self._result = result or ProcessingResult(
            frame_timestamp_ns=0,
            confidence=0.5,
            angle_state="unvalidated",
            detector="fake",
            contact_point=(322.5, 180.0),
            centrality=0.25,
            centrality_state="unvalidated",
        )
        self.detector = type(
            "Detector",
            (),
            {"last_diagnostics": diagnostics if diagnostics is not None else {}},
        )()
        self.metadata = type(
            "Metadata",
            (),
            {
                "name": "fake",
                "validated": False,
                "algorithm_version": "fake-1",
                "conformant": False,
                "accuracy_validated": False,
            },
        )()
        self.search_roi = None
        self.calibration = None

    def process(self, image, *, timestamp_ns: int = 0):
        return self._result


def _frame(index: int) -> RawFrame:
    return RawFrame(
        data=b"\x00" * 12,
        width=4,
        height=3,
        channels=3,
        timestamp_ns=index * 1_000_000,
    )


def _diagnostics(index: int) -> dict:
    return {
        "line_state": "detected" if index < 2 else "predicted",
        "frame_state": "candidate_search",
        "tracking_state": "detected" if index < 2 else "predicted",
        "contact_y": 180.0,
        "line_length_px": 468.0,
        "outer_x_bounds": (100.0, 568.0),
        "proposed_outer_x_bounds": (100.0, 568.0),
        "score": 0.8 + index * 0.01,
    }


class CliConfigTests(unittest.TestCase):
    """La configuración de la línea de órdenes."""

    def test_the_local_device_is_cpu_by_default(self):
        args = build_parser().parse_args(["clip.mp4"])

        self.assertEqual(args.device, "cpu")
        self.assertEqual(localrun.DEFAULT_DEVICE, "cpu")

    def test_the_device_accepts_the_three_choices(self):
        for device in ("auto", "cpu", "cuda"):
            with self.subTest(device=device):
                args = build_parser().parse_args(["clip.mp4", "--device", device])
                self.assertEqual(args.device, device)

    def test_an_unknown_device_is_rejected_by_the_parser(self):
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["clip.mp4", "--device", "gpu"])

    def test_the_publication_is_off_by_default(self):
        args = build_parser().parse_args(["clip.mp4"])

        self.assertFalse(args.publish)

    def test_the_defaults_are_the_canonical_detector_and_a_local_folder(self):
        args = build_parser().parse_args(["clip.mp4"])

        self.assertEqual(args.detector, "kornia-mask-first-v16.1")
        self.assertEqual(args.output, "localruns")
        self.assertEqual(args.name, "localrun")

    def test_the_module_entry_point_has_no_runpy_warning(self):
        completed = subprocess.run(
            [
                sys.executable,
                "-W",
                "error::RuntimeWarning",
                "-m",
                "services.pantograph_worker.localrun",
                "--help",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("RuntimeWarning", completed.stderr)

    def test_the_package_keeps_localrun_exports_lazy(self):
        source = (
            "import sys\n"
            "import services.pantograph_worker as package\n"
            "assert 'services.pantograph_worker.localrun' not in sys.modules\n"
            "assert package.LocalRunConfig.__name__ == 'LocalRunConfig'\n"
            "assert 'services.pantograph_worker.localrun' in sys.modules\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", source],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_the_detector_can_be_chosen(self):
        args = build_parser().parse_args(["clip.mp4", "--detector", "kornia-mask-first"])

        self.assertEqual(args.detector, "kornia-mask-first")

    def test_an_invalid_configuration_is_refused_before_running(self):
        config = LocalRunConfig(video="clip.mp4", device="gpu")

        with self.assertRaises(LocalRunError):
            config.validate()

    def test_an_unknown_detector_is_refused(self):
        config = LocalRunConfig(video="clip.mp4", detector="legacy-detector")

        with self.assertRaises(LocalRunError):
            config.validate()


class ReportSchemaTests(unittest.TestCase):
    """El informe local: JSONL y CSV con el mismo esquema."""

    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.folder = Path(self._folder.name)
        self.config = LocalRunConfig(
            video="clip.mp4",
            output_dir=self.folder,
            name="run",
        )
        self.summary = run_local(
            self.config,
            source=FakeSource([_frame(0), _frame(1), _frame(2)]),
            processor=FakeProcessor(diagnostics=_diagnostics(0)),
            tensorizer=FakeTensorizer(),
            clock=FakeClock(),
        )

    def tearDown(self):
        self._folder.cleanup()

    def test_every_frame_gets_a_row(self):
        records = read_records(self.folder / "run.jsonl")

        self.assertEqual(len(records), 3)
        self.assertEqual(self.summary.frames, 3)

    def test_the_rows_carry_frame_timestamp_state_geometry_and_timings(self):
        record = read_records(self.folder / "run.jsonl")[0]

        self.assertEqual(record["schema_version"], LOCAL_RUN_SCHEMA_VERSION)
        self.assertEqual(record["frame"], 0)
        self.assertEqual(record["timestamp_ns"], 0)
        self.assertEqual(record["line_state"], "detected")
        self.assertEqual(record["tracking_state"], "detected")
        self.assertEqual(record["contact_x"], 322.5)
        self.assertEqual(record["contact_y"], 180.0)
        self.assertEqual(record["outer_x_bounds"], [100.0, 568.0])
        self.assertIn("inference_ms", record)
        self.assertIn("total_ms", record)
        self.assertIsNone(record["overlay_ms"])

    def test_the_flags_are_the_honest_ones(self):
        record = read_records(self.folder / "run.jsonl")[0]

        self.assertFalse(record["conformant"])
        self.assertFalse(record["accuracy_validated"])
        self.assertEqual(record["algorithm_version"], "fake-1")

    def test_the_csv_has_a_fixed_header_and_the_same_values(self):
        rows = (self.folder / "run.csv").read_text(encoding="utf-8").strip().splitlines()

        self.assertEqual(rows[0].split(","), list(LOCAL_RUN_CSV_COLUMNS))
        self.assertEqual(len(rows), 4)
        self.assertIn("322.5", rows[1])

    def test_the_meta_file_carries_the_provenance(self):
        meta = json.loads((self.folder / "run.meta.json").read_text(encoding="utf-8"))

        self.assertEqual(meta["schema_version"], LOCAL_RUN_SCHEMA_VERSION)
        self.assertEqual(meta["device"], "cpu")
        self.assertEqual(meta["frames"], 3)
        self.assertFalse(meta["conformant"])
        self.assertFalse(meta["accuracy_validated"])
        self.assertEqual(meta["tolerances"]["geometry_px"], 1.0)
        self.assertEqual(meta["tolerances"]["score"], 1e-4)

    def test_the_report_is_deterministic(self):
        first = (self.folder / "run.jsonl").read_text(encoding="utf-8")

        run_local(
            self.config,
            source=FakeSource([_frame(0), _frame(1), _frame(2)]),
            processor=FakeProcessor(diagnostics=_diagnostics(0)),
            tensorizer=FakeTensorizer(),
            clock=FakeClock(),
        )
        second = (self.folder / "run.jsonl").read_text(encoding="utf-8")

        self.assertEqual(first, second)


class SourceLifecycleTests(unittest.TestCase):
    """Fin de flujo, errores y limpieza."""

    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.folder = Path(self._folder.name)
        self.config = LocalRunConfig(video="clip.mp4", output_dir=self.folder, name="run")

    def tearDown(self):
        self._folder.cleanup()

    def test_the_end_of_the_stream_closes_the_source(self):
        source = FakeSource([_frame(0)])

        summary = run_local(
            self.config,
            source=source,
            processor=FakeProcessor(),
            tensorizer=FakeTensorizer(),
            clock=FakeClock(),
        )

        self.assertEqual(summary.frames, 1)
        self.assertTrue(source.closed)

    def test_a_source_error_closes_the_source_and_propagates(self):
        from services.pantograph_worker.contracts import FrameSourceError

        source = FakeSource(error=FrameSourceError("ffmpeg no está instalado"))

        with self.assertRaises(FrameSourceError):
            run_local(
                self.config,
                source=source,
                processor=FakeProcessor(),
                tensorizer=FakeTensorizer(),
                clock=FakeClock(),
            )

        self.assertTrue(source.closed)

    def test_the_maximum_of_frames_stops_the_run(self):
        source = FakeSource([_frame(index) for index in range(5)])
        config = LocalRunConfig(
            video="clip.mp4",
            output_dir=self.folder,
            name="run",
            max_frames=2,
        )

        summary = run_local(
            config,
            source=source,
            processor=FakeProcessor(),
            tensorizer=FakeTensorizer(),
            clock=FakeClock(),
        )

        self.assertEqual(summary.frames, 2)
        self.assertTrue(source.closed)

    def test_a_publication_failure_does_not_stop_the_run(self):
        class BrokenPublisher:
            def publish(self, tensor, result, **kwargs):
                from services.pantograph_worker.publication import PublicationError

                raise PublicationError("no hay codificador")

        config = LocalRunConfig(
            video="clip.mp4",
            output_dir=self.folder,
            name="run",
            publish=True,
        )

        summary = run_local(
            config,
            source=FakeSource([_frame(0)]),
            processor=FakeProcessor(),
            tensorizer=FakeTensorizer(),
            publisher=BrokenPublisher(),
            clock=FakeClock(),
        )

        self.assertEqual(summary.frames, 1)
        self.assertEqual(summary.publication_errors, 1)


class ConformanceIntegrationTests(unittest.TestCase):
    """El runner y el arnés de conformidad hablan el mismo idioma."""

    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.folder = Path(self._folder.name)
        self.config = LocalRunConfig(video="clip.mp4", output_dir=self.folder, name="run")

    def tearDown(self):
        self._folder.cleanup()

    def _processor_for(self, diagnostics_list):
        """Procesador de mentira con un diagnóstico por fotograma."""

        processor = FakeProcessor()

        class Diagnostics:
            def __init__(self):
                self.index = -1

            @property
            def last_diagnostics(self):
                self.index += 1
                return diagnostics_list[min(self.index, len(diagnostics_list) - 1)]

        processor.detector = Diagnostics()
        return processor

    def _run(self, name: str, diagnostics_list) -> Path:
        config = LocalRunConfig(video="clip.mp4", output_dir=self.folder, name=name)
        run_local(
            config,
            source=FakeSource([_frame(0), _frame(1)]),
            processor=self._processor_for(diagnostics_list),
            tensorizer=FakeTensorizer(),
            clock=FakeClock(),
        )
        return self.folder / f"{name}.jsonl"

    def test_two_identical_runs_pass_the_comparison(self):
        first = self._run("a", [_diagnostics(0), _diagnostics(1)])
        second = self._run("b", [_diagnostics(0), _diagnostics(1)])

        report = compare_with(first, second)

        self.assertTrue(report.conformant)
        self.assertEqual(report.frames_compared, 2)

    def test_a_geometry_difference_beyond_the_tolerance_fails(self):
        first = self._run("a", [_diagnostics(0), _diagnostics(1)])
        shifted = [_diagnostics(0), _diagnostics(1)]
        shifted[1] = dict(shifted[1])
        shifted[1]["score"] = shifted[1]["score"] + 0.01
        second = self._run("b", shifted)

        report = compare_with(first, second)

        self.assertFalse(report.conformant)
        self.assertEqual(report.mismatches[0].field, "score")
        self.assertEqual(report.mismatches[0].frame, 1)

    def test_a_state_difference_fails(self):
        first = self._run("a", [_diagnostics(0), _diagnostics(1)])
        changed = [_diagnostics(0), _diagnostics(1)]
        changed[0] = dict(changed[0])
        changed[0]["line_state"] = "predicted"
        second = self._run("b", changed)

        report = compare_with(first, second)

        self.assertFalse(report.conformant)
        self.assertEqual(report.mismatches[0].field, "line_state")

    def test_comparing_does_not_open_the_evidence_gate(self):
        first = self._run("a", [_diagnostics(0), _diagnostics(1)])
        second = self._run("b", [_diagnostics(0), _diagnostics(1)])

        compare_with(first, second)

        evidence = load_provenance()["evidence"]
        self.assertFalse(evidence["conformant"])
        self.assertIsNone(evidence["conformance_report"])
        self.assertFalse(evidence["accuracy_validated"])

    def test_the_cli_compare_mode_writes_the_report(self):
        first = self._run("a", [_diagnostics(0), _diagnostics(1)])
        second = self._run("b", [_diagnostics(0), _diagnostics(1)])

        def fake_run(config):
            return run_local(
                config,
                source=FakeSource([_frame(0), _frame(1)]),
                processor=self._processor_for([_diagnostics(0), _diagnostics(1)]),
                tensorizer=FakeTensorizer(),
                clock=FakeClock(),
            )

        code = main(
            [
                "clip.mp4",
                "--output",
                str(self.folder),
                "--name",
                "cli",
                "--compare",
                str(first),
            ],
            run=fake_run,
        )

        self.assertEqual(code, 0)
        report = json.loads(
            (self.folder / "cli.conformance.json").read_text(encoding="utf-8")
        )
        self.assertTrue(report["conformant"])

    def test_the_cli_reports_a_failed_comparison(self):
        first = self._run("a", [_diagnostics(0), _diagnostics(1)])
        changed = [_diagnostics(0), _diagnostics(1)]
        changed[0] = dict(changed[0])
        changed[0]["score"] = changed[0]["score"] + 0.5

        def fake_run(config):
            return run_local(
                config,
                source=FakeSource([_frame(0), _frame(1)]),
                processor=self._processor_for(changed),
                tensorizer=FakeTensorizer(),
                clock=FakeClock(),
            )

        code = main(
            [
                "clip.mp4",
                "--output",
                str(self.folder),
                "--name",
                "cli",
                "--compare",
                str(first),
            ],
            run=fake_run,
        )

        self.assertEqual(code, 3)
        report = json.loads(
            (self.folder / "cli.conformance.json").read_text(encoding="utf-8")
        )
        self.assertFalse(report["conformant"])
        self.assertGreaterEqual(report["mismatch_count"], 1)


class BuildRecordTests(unittest.TestCase):
    """El registro se construye con los nombres que usa el arnés."""

    def test_the_record_uses_the_harness_field_names(self):
        record = build_record(
            frame=3,
            timestamp_ns=99,
            result=ProcessingResult(frame_timestamp_ns=99, contact_point=(10.0, 20.0)),
            diagnostics=_diagnostics(0),
            inference_ms=1.0,
            total_ms=2.0,
        )

        for field in (
            "frame",
            "timestamp_ns",
            "line_state",
            "frame_state",
            "tracking_state",
            "contact_x",
            "contact_y",
            "line_length_px",
            "outer_x_bounds",
            "proposed_outer_x_bounds",
            "score",
        ):
            self.assertIn(field, record)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
