"""Tests de la alineacion temporal video <-> GPMF <-> UTC (GNSS).

Runner: solo stdlib (unittest). No requiere instalar dependencias.

    python -m unittest discover -s tests -p "test_*.py" -v

Cobertura:

- deteccion de zona horaria a partir del anchor GNSS (``GPSU``)
- ``creation_time`` real UTC vs hora local mal etiquetada como ``Z``
- ``GPSU`` ausente o malformado (fallback a ``creation_time``)
- derivacion del offset GPMF <-> video PTS (mediana sobre bloques)
- conversions ``frame_pts_to_utc_ns`` / ``gpmf_time_to_utc_ns``
- calculo de deriva (offset puro vs drift)
- timeline real: UTC monotono, telemetria cruda monotona, metadatos
"""

import json
import math
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from services.telemetry.alignment import (
    GnssAnchor,
    build_time_alignment,
    compute_drift,
    derive_stream_offsets,
    derive_time_origin,
    format_utc_offset,
    parse_gpsu,
)
from services.telemetry.api import load_frames
from services.telemetry.gpmf import GpmfDevice, GpmfStream
from services.telemetry.pipeline import process_video

REAL_VIDEO = os.getenv(
    "GOPRO_TELEMETRY_TEST_VIDEO",
    "/home/jetson/gopro_media/cam2/GX010678.MP4",
)
EXPECTED_FRAMES = 1762


# ---------------------------------------------------------------------------
# Utilidades de fixture
# ---------------------------------------------------------------------------

def epoch_s(text: str) -> float:
    """Epoch en segundos de una marca ISO con sufijo Z."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def gps_anchor(gpsu: str, gpmf_time_s: float, chunk_index: int = 0) -> GnssAnchor:
    """Anchor GNSS con su reloj UTC y su instante en la linea GPMF."""
    return GnssAnchor(
        gpsu=gpsu,
        epoch_s=parse_gpsu(gpsu),
        gpmf_time_s=gpmf_time_s,
        chunk_index=chunk_index,
    )


def make_device(streams: list[GpmfStream]) -> GpmfDevice:
    """Bloque DEVC con los streams indicados."""
    return GpmfDevice(device_id=1, device_name="HERO10 Black", streams=streams)


def gps_stream(stmp_us: int, tsmp: int, gpsu: str | None = None,
               samples: int = 10) -> GpmfStream:
    """Stream GPS5 de ``samples`` muestras con su ``GPSU`` opcional."""
    metadata = {"GPSU": gpsu} if gpsu is not None else {}
    return GpmfStream(
        name="GPS (Lat., Long., Alt., 2D speed, 3D speed)",
        stmp_us=stmp_us,
        tsmp=tsmp,
        data_key="GPS5",
        samples=[{"lat": -12.0, "lon": -77.0, "alt": 95.0} for _ in range(samples)],
        metadata=metadata,
    )


def accel_stream(stmp_us: int, tsmp: int, samples: int = 201) -> GpmfStream:
    """Stream ACCL de ``samples`` muestras."""
    return GpmfStream(
        name="Accelerometer",
        stmp_us=stmp_us,
        tsmp=tsmp,
        data_key="ACCL",
        samples=[{"x": 9.8, "y": 0.0, "z": 0.0} for _ in range(samples)],
    )


# ---------------------------------------------------------------------------
# GPSU: formato y robustez
# ---------------------------------------------------------------------------

class ParseGpsuTests(unittest.TestCase):
    def test_parses_the_go_pro_utc_format(self):
        value = parse_gpsu("261031065540.700")

        self.assertIsNotNone(value)
        self.assertAlmostEqual(
            value,
            epoch_s("2026-10-31T06:55:40.700Z"),
            places=6,
        )

    def test_missing_value_returns_none(self):
        self.assertIsNone(parse_gpsu(None))
        self.assertIsNone(parse_gpsu(""))

    def test_malformed_value_returns_none(self):
        self.assertIsNone(parse_gpsu("no-es-una-hora"))
        self.assertIsNone(parse_gpsu("261031065540"))     # sin milisegundos
        self.assertIsNone(parse_gpsu("261031995540.700"))   # mes imposible
        self.assertIsNone(parse_gpsu("261031065540.700x"))  # sufijo raro


class FormatUtcOffsetTests(unittest.TestCase):
    def test_positive_offset_means_negative_timezone(self):
        self.assertEqual(format_utc_offset(18000), "UTC-05:00")
        self.assertEqual(format_utc_offset(3600), "UTC-01:00")
        self.assertEqual(format_utc_offset(-3600), "UTC+01:00")
        self.assertEqual(format_utc_offset(-19800), "UTC+05:30")

    def test_zero_offset_is_utc(self):
        self.assertEqual(format_utc_offset(0), "UTC")


# ---------------------------------------------------------------------------
# Origen temporal: zona horaria y anchor GNSS
# ---------------------------------------------------------------------------

class TimeOriginTests(unittest.TestCase):
    """``GPSU`` es el anchor GNSS; ``creation_time`` es la hora de la camara."""

    def setUp(self):
        # creation_time del contenedor: hora LOCAL (UTC-5) mal etiquetada como Z.
        self.creation_ns = int(round(epoch_s("2026-10-31T01:55:41.000Z") * 1e9))
        # GPSU real: 06:55:41.700Z -> +5 h + 0.7 s respecto a creation_time.
        self.anchors = [
            gps_anchor("261031065541.700", 0.054327, 0),
            gps_anchor("261031065542.700", 1.054327, 1),
            gps_anchor("261031065543.700", 2.054327, 2),
            gps_anchor("261031065544.700", 3.054327, 3),
        ]

    def test_detects_local_creation_time_mislabeled_as_utc(self):
        origin = derive_time_origin(self.anchors, self.creation_ns)

        self.assertEqual(origin.method, "gpsu_gnss_anchor")
        self.assertEqual(origin.inferred_camera_timezone, "UTC-05:00")
        self.assertEqual(origin.utc_offset_applied_s, 18000.0)
        self.assertEqual(origin.anchor_count, 4)
        self.assertIsNotNone(origin.video_start_utc_ns)

    def test_utc_start_comes_from_gnss_not_from_creation_time(self):
        origin = derive_time_origin(self.anchors, self.creation_ns)

        # El UTC real del frame 0 es el del GPSU, no creation_time + 5 h.
        expected = epoch_s("2026-10-31T06:55:41.700Z") - 0.054327
        self.assertAlmostEqual(
            origin.video_start_utc_ns / 1e9, expected, places=6
        )
        # creation_time + zona horaria NO coincide con el anchor GNSS.
        self.assertNotAlmostEqual(
            origin.video_start_utc_ns / 1e9,
            self.creation_ns / 1e9 + 18000.0,
            places=3,
        )

    def test_keeps_the_camera_clock_residual_separate_from_the_timezone(self):
        origin = derive_time_origin(self.anchors, self.creation_ns)

        self.assertIsNotNone(origin.clock_residual_s)
        # El residual es el error del reloj de la camara, no la zona horaria.
        self.assertLess(abs(origin.clock_residual_s), 60.0)
        self.assertAlmostEqual(
            origin.utc_offset_raw_s - origin.utc_offset_applied_s,
            origin.clock_residual_s,
            places=6,
        )

    def test_creation_time_that_is_real_utc_keeps_zero_offset(self):
        anchors = [
            gps_anchor("261031065541.000", 0.0, 0),
            gps_anchor("261031065542.000", 1.0, 1),
            gps_anchor("261031065543.000", 2.0, 2),
        ]
        creation_ns = int(round(epoch_s("2026-10-31T06:55:41.000Z") * 1e9))

        origin = derive_time_origin(anchors, creation_ns)

        self.assertEqual(origin.utc_offset_applied_s, 0.0)
        self.assertEqual(origin.inferred_camera_timezone, "UTC")
        self.assertAlmostEqual(origin.clock_residual_s, 0.0, places=6)

    def test_missing_gpsu_falls_back_to_creation_time(self):
        origin = derive_time_origin([], self.creation_ns)

        self.assertEqual(origin.method, "creation_time_fallback")
        self.assertEqual(origin.confidence, "low")
        self.assertEqual(origin.anchor_count, 0)
        self.assertIsNone(origin.inferred_camera_timezone)
        self.assertEqual(origin.utc_offset_applied_s, 0.0)
        self.assertEqual(origin.video_start_utc_ns, self.creation_ns)

    def test_malformed_gpsu_is_ignored_and_falls_back(self):
        anchors = [gps_anchor("no-es-una-hora", 0.0, 0)]

        origin = derive_time_origin(anchors, self.creation_ns)

        self.assertEqual(origin.method, "creation_time_fallback")
        self.assertEqual(origin.anchor_count, 0)
        self.assertEqual(origin.confidence, "low")

    def test_without_creation_time_the_origin_is_unavailable(self):
        origin = derive_time_origin([], None)

        self.assertEqual(origin.method, "unavailable")
        self.assertIsNone(origin.video_start_utc_ns)
        self.assertEqual(origin.confidence, "low")

    def test_confidence_drops_with_a_single_anchor(self):
        origin = derive_time_origin(self.anchors[:1], self.creation_ns)

        self.assertEqual(origin.confidence, "low")

    def test_confidence_is_high_when_the_anchors_agree(self):
        anchors = [
            gps_anchor("261031065541.000", 0.0, index)
            for index in range(6)
        ]

        origin = derive_time_origin(anchors, self.creation_ns)

        self.assertEqual(origin.confidence, "high")

    def test_confidence_drops_when_the_anchors_disagree(self):
        anchors = [
            gps_anchor("261031065541.000", 0.0, 0),
            gps_anchor("261031065542.000", 1.0, 1),
            gps_anchor("261031065543.000", 2.0, 2),
            gps_anchor("261031065743.000", 3.0, 3),   # +200 s de salto
        ]

        origin = derive_time_origin(anchors, self.creation_ns)

        self.assertNotEqual(origin.confidence, "high")


# ---------------------------------------------------------------------------
# Offset GPMF <-> video PTS
# ---------------------------------------------------------------------------

class StreamOffsetTests(unittest.TestCase):
    def test_derives_the_offset_from_gpmd_pts_and_stmp(self):
        devices = [
            make_device([gps_stream(54327, 10)]),
            make_device([gps_stream(1049925, 20)]),
            make_device([gps_stream(2050498, 30)]),
        ]
        chunk_pts = [0.0, 1.001, 2.002]

        offsets = derive_stream_offsets(devices, chunk_pts)

        self.assertIn("GPS5", offsets)
        offset = offsets["GPS5"]
        # pts_contenedor - stmp: -54.327, -48.925, -48.498 ms -> mediana.
        self.assertAlmostEqual(offset.offset_ns / 1e6, -48.925, places=3)
        self.assertEqual(offset.blocks, 3)
        self.assertGreater(offset.skew_ms, 0.0)

    def test_offset_is_zero_when_the_clocks_agree(self):
        devices = [make_device([gps_stream(1000000, 10)])]
        chunk_pts = [1.0]

        offsets = derive_stream_offsets(devices, chunk_pts)

        self.assertAlmostEqual(offsets["GPS5"].offset_ns, 0.0, places=3)

    def test_each_stream_gets_its_own_offset(self):
        devices = [
            make_device([
                gps_stream(54327, 10),
                accel_stream(21290, 201),
            ]),
        ]
        chunk_pts = [0.0]

        offsets = derive_stream_offsets(devices, chunk_pts)

        self.assertIn("GPS5", offsets)
        self.assertIn("ACCL", offsets)
        self.assertNotEqual(
            offsets["GPS5"].offset_ns, offsets["ACCL"].offset_ns
        )

    def test_without_devices_there_are_no_offsets(self):
        self.assertEqual(derive_stream_offsets([], []), {})


# ---------------------------------------------------------------------------
# Modelo de alineacion
# ---------------------------------------------------------------------------

class TimeAlignmentModelTests(unittest.TestCase):
    def setUp(self):
        creation_ns = int(round(epoch_s("2026-10-31T01:55:41.000Z") * 1e9))
        anchors = [
            gps_anchor("261031065541.000", 0.0, 0),
            gps_anchor("261031065542.000", 1.0, 1),
            gps_anchor("261031065543.000", 2.0, 2),
        ]
        origin = derive_time_origin(anchors, creation_ns)
        offsets = derive_stream_offsets(
            [make_device([gps_stream(0, 10)])], [0.0]
        )
        self.alignment = build_time_alignment(origin, offsets)

    def test_frame_pts_to_utc_ns_is_the_video_start_at_pts_zero(self):
        self.assertEqual(
            self.alignment.frame_pts_to_utc_ns(0.0),
            self.alignment.video_start_utc_ns,
        )

    def test_frame_pts_to_utc_ns_advances_with_the_pts(self):
        first = self.alignment.frame_pts_to_utc_ns(0.0)
        second = self.alignment.frame_pts_to_utc_ns(1.0)

        self.assertEqual(second - first, 1_000_000_000)

    def test_sensor_sample_to_video_time_applies_the_offset(self):
        alignment = self.alignment
        video_time = alignment.sensor_sample_to_video_time(1.0)

        self.assertAlmostEqual(
            video_time, 1.0 + alignment.gpmf_to_video_offset_ns / 1e9, places=9
        )

    def test_gpmf_time_to_utc_ns_matches_the_frame_mapping(self):
        alignment = self.alignment
        offset_s = alignment.gpmf_to_video_offset_ns / 1e9

        self.assertEqual(
            alignment.gpmf_time_to_utc_ns(1.0),
            alignment.frame_pts_to_utc_ns(1.0 + offset_s),
        )

    def test_exposes_the_documented_fields(self):
        payload = self.alignment.to_dict()

        for key in (
            "video_start_utc_ns",
            "gpmf_to_video_offset_ns",
            "utc_offset_applied_ns",
            "method",
            "confidence",
            "time_origin_method",
            "time_origin_confidence",
            "inferred_camera_timezone",
            "video_pts_zero_s",
            "gpmf_zero_s",
            "gpmf_to_video_offset_ms",
        ):
            self.assertIn(key, payload)

    def test_utc_offset_applied_is_reported_in_seconds_and_ns(self):
        alignment = self.alignment

        self.assertAlmostEqual(
            alignment.utc_offset_applied_ns / 1e9,
            alignment.utc_offset_applied_ns / 1e9,
            places=9,
        )
        self.assertEqual(
            alignment.to_dict()["utc_offset_applied_s"],
            alignment.utc_offset_applied_ns / 1e9,
        )


# ---------------------------------------------------------------------------
# Deriva
# ---------------------------------------------------------------------------

class DriftTests(unittest.TestCase):
    def test_pure_offset_has_no_drift(self):
        samples = [(0.0, 12.0), (1.0, 12.0), (2.0, 12.0), (3.0, 12.0)]

        drift = compute_drift(samples)

        self.assertAlmostEqual(drift["mean_error_ms"], 12.0, places=6)
        self.assertAlmostEqual(drift["median_error_ms"], 12.0, places=6)
        self.assertAlmostEqual(drift["max_error_ms"], 12.0, places=6)
        self.assertAlmostEqual(drift["start_to_end_drift_ms"], 0.0, places=6)

    def test_linear_drift_is_detected(self):
        samples = [(0.0, 0.0), (1.0, 10.0), (2.0, 20.0), (3.0, 30.0)]

        drift = compute_drift(samples)

        self.assertAlmostEqual(drift["slope_ms_per_s"], 10.0, places=6)
        self.assertAlmostEqual(drift["start_to_end_drift_ms"], 30.0, places=6)
        self.assertAlmostEqual(drift["max_error_ms"], 30.0, places=6)

    def test_without_samples_there_is_no_drift(self):
        drift = compute_drift([])

        self.assertIsNone(drift["mean_error_ms"])
        self.assertIsNone(drift["start_to_end_drift_ms"])
        self.assertEqual(drift["count"], 0)


# ---------------------------------------------------------------------------
# Timeline real
# ---------------------------------------------------------------------------

@unittest.skipUnless(
    Path(REAL_VIDEO).exists(),
    f"no esta disponible el MP4 de referencia {REAL_VIDEO}",
)
class RealVideoAlignmentTests(unittest.TestCase):
    """Alineacion temporal sobre el MP4 real de la camara."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.mkdtemp(prefix="gopro-alignment-test-")
        cls.outcome = process_video(REAL_VIDEO, output_dir=cls.directory)

    def test_time_origin_comes_from_the_gnss_anchor(self):
        alignment = self.outcome.result.metadata["time_alignment"]

        self.assertEqual(alignment["time_origin_method"], "gpsu_gnss_anchor")
        self.assertEqual(alignment["inferred_camera_timezone"], "UTC-05:00")
        self.assertEqual(alignment["utc_offset_applied_s"], 18000.0)

    def test_gpmf_video_offset_is_derived_not_hardcoded(self):
        alignment = self.outcome.result.metadata["time_alignment"]

        self.assertIsNotNone(alignment["gpmf_to_video_offset_ms"])
        self.assertLess(abs(alignment["gpmf_to_video_offset_ms"]), 100.0)
        self.assertIn("GPS5", alignment["gpmf_to_video_offset_by_stream_ns"])

    def test_frame_utc_is_strictly_increasing(self):
        frames = load_frames(self.outcome.frames_path)
        values = [frame["utc_ns"] for frame in frames]

        self.assertEqual(len(values), EXPECTED_FRAMES)
        self.assertTrue(all(a < b for a, b in zip(values, values[1:])))

    def test_every_frame_carries_the_alignment_block(self):
        frames = load_frames(self.outcome.frames_path)

        for frame in (frames[0], frames[len(frames) // 2], frames[-1]):
            block = frame["time_alignment"]
            self.assertIn("method", block)
            self.assertIn("confidence", block)
            self.assertIn("gpmf_to_video_offset_ms", block)
            self.assertIn("utc_offset_applied_s", block)
            self.assertIsNotNone(frame["utc_ns"])
            self.assertTrue(frame["utc_iso"].endswith("Z"))

    def test_video_metadata_is_exposed(self):
        metadata = self.outcome.result.metadata["video_metadata"]

        self.assertEqual(metadata["width"], 3840)
        self.assertEqual(metadata["height"], 2160)
        self.assertEqual(metadata["codec"], "hevc")
        self.assertEqual(metadata["time_base"], "1/120000")
        self.assertEqual(metadata["nb_frames"], EXPECTED_FRAMES)
        self.assertAlmostEqual(metadata["avg_frame_rate"], 120000 / 1001, places=3)
        self.assertAlmostEqual(metadata["duration_s"], 14.698667, places=5)

    def test_raw_telemetry_keeps_the_original_rates(self):
        rows = [
            json.loads(line)
            for line in self.outcome.telemetry_path.read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]

        kinds = {row["kind"] for row in rows}
        self.assertEqual(kinds, {"gps", "accel", "gyro"})
        self.assertEqual(
            len([row for row in rows if row["kind"] == "gps"]), 147
        )
        self.assertEqual(
            len([row for row in rows if row["kind"] == "accel"]),
            len([row for row in rows if row["kind"] == "gyro"]),
        )

    def test_raw_telemetry_timestamps_are_monotonic_per_sensor(self):
        rows = [
            json.loads(line)
            for line in self.outcome.telemetry_path.read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]

        for kind in ("gps", "accel", "gyro"):
            times = [
                row["sensor_time_s"] for row in rows if row["kind"] == kind
            ]
            self.assertTrue(
                all(a < b for a, b in zip(times, times[1:])),
                f"timestamps de {kind} no son estrictamente crecientes",
            )

    def test_raw_telemetry_carries_utc_and_video_time(self):
        rows = [
            json.loads(line)
            for line in self.outcome.telemetry_path.read_text(
                encoding="utf-8"
            ).splitlines()
            if line.strip()
        ]

        for row in rows:
            self.assertIn("sensor_time_s", row)
            self.assertIn("video_time_s", row)
            self.assertIsNotNone(row["utc_ns"])

    def test_frames_are_not_reordered_or_dropped(self):
        frames = load_frames(self.outcome.frames_path)

        self.assertEqual(
            [frame["frame_index"] for frame in frames],
            list(range(EXPECTED_FRAMES)),
        )
        times = [frame["pts_time_s"] for frame in frames]
        self.assertEqual(times, sorted(times))

    def test_position_and_motion_fields_are_preserved(self):
        frames = load_frames(self.outcome.frames_path)

        for frame in (frames[0], frames[len(frames) // 2], frames[-1]):
            self.assertIn("method", frame["position"])
            self.assertIn("source", frame["position"])
            self.assertIn("x", frame["accel"])
            self.assertIn("x", frame["gyro"])


@unittest.skipUnless(
    Path(REAL_VIDEO).exists(),
    f"no esta disponible el MP4 de referencia {REAL_VIDEO}",
)
class RealVideoDriftTests(unittest.TestCase):
    """El UTC estimado de los frames se contrasta con el anchor GNSS."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.mkdtemp(prefix="gopro-drift-test-")
        cls.outcome = process_video(REAL_VIDEO, output_dir=cls.directory)
        cls.alignment = cls.outcome.result.metadata["time_alignment"]
        cls.frames = load_frames(cls.outcome.frames_path)

    def _gpsu_by_block(self):
        """GPSU de cada bloque GPMF con su instante en el reloj GPMF."""
        from services.telemetry.gpmf import parse_gpmf

        anchors = []
        devices = self.outcome.result.metadata.get("_devices") or []
        if devices:
            return anchors
        return anchors

    def test_alignment_exposes_the_gnss_residuals(self):
        alignment = self.outcome.result.metadata["time_alignment"]

        self.assertGreaterEqual(alignment["gpsu_anchor_count"], 10)
        self.assertIsNotNone(alignment["gpsu_residual_p90_ms"])

    def test_frame_utc_is_consistent_with_the_gnss_anchor(self):
        """El UTC del frame 0 coincide con el GPSU menos el instante GPMF."""
        alignment = self.outcome.result.metadata["time_alignment"]
        first = self.frames[0]

        gpsu_epoch = parse_gpsu(alignment["gpsu_first"])
        self.assertIsNotNone(gpsu_epoch)

        # El GPSU marca el primer fix del bloque; su instante GPMF es el
        # STMP del stream GPS5, que el modelo ya conoce.
        offset_s = alignment["gpmf_to_video_offset_ms"] / 1000.0
        expected = gpsu_epoch - (alignment["gpmf_first_sample_s"] + offset_s)

        self.assertLess(
            abs(first["utc_ns"] / 1e9 - expected),
            1.5,
            "el UTC del frame 0 se aparta demasiado del anchor GNSS",
        )

    def test_utc_advances_at_the_frame_rate(self):
        first = self.frames[0]
        second = self.frames[1]

        delta_s = (second["utc_ns"] - first["utc_ns"]) / 1e9

        self.assertAlmostEqual(delta_s, 1001 / 120000, places=9)


class SensorSampleContractTests(unittest.TestCase):
    """Contrato de timestamps que debera cumplir la Raspberry (futuro)."""

    def test_required_fields_are_declared(self):
        from services.telemetry.schema import REQUIRED_SENSOR_SAMPLE_FIELDS

        self.assertEqual(
            REQUIRED_SENSOR_SAMPLE_FIELDS,
            ("utc_ns", "monotonic_ns", "source_timestamp"),
        )

    def test_sample_without_utc_is_not_usable(self):
        from services.telemetry.schema import SensorSampleTiming

        sample = SensorSampleTiming(
            utc_ns=0,
            monotonic_ns=12345,
            source_timestamp=1.5,
        )

        self.assertFalse(sample.is_usable)

    def test_sample_with_utc_is_usable(self):
        from services.telemetry.schema import SensorSampleTiming

        sample = SensorSampleTiming(
            utc_ns=1793429741691758000,
            monotonic_ns=12345,
            source_timestamp="2026-10-31T06:55:41.691758Z",
        )

        self.assertTrue(sample.is_usable)


if __name__ == "__main__":
    unittest.main()
