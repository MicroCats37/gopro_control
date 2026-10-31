"""Tests de la telemetria GPMF de GoPro y del timeline por frame.

Runner: solo stdlib (unittest). No requiere instalar dependencias.

    python -m unittest discover -s tests -p "test_*.py" -v

Cobertura:

- parser KLV/GPMF: payload alineado a 4 bytes, big endian, SCAL, estructuras
- payloads GPMF invalidos o truncados
- asociacion GPS: fix directo, interpolacion lineal y frames fuera de rango
- interpolacion de acelerometro y giroscopio
- timeline real: 1762 frames, monotonicidad, sin perdida de frames
- API ``get_frame_telemetry`` sobre el JSONL generado
"""

import json
import math
import os
import struct
import tempfile
import unittest
from pathlib import Path

from services.telemetry.api import get_frame_telemetry, load_frames
from services.telemetry.gpmf import (
    GpmfError,
    parse_gpmf,
    parse_klv,
    payload_length,
)
from services.telemetry.pipeline import process_video
from services.telemetry.timeline import (
    DEFAULT_GPS_DIRECT_THRESHOLD_S,
    GpsSample,
    MotionSample,
    associate_motion,
    associate_position,
    build_timeline,
    write_frames_jsonl,
)

REAL_VIDEO = os.getenv(
    "GOPRO_TELEMETRY_TEST_VIDEO",
    "/home/jetson/gopro_media/cam2/GX010678.MP4",
)
EXPECTED_FRAMES = 1762


# ---------------------------------------------------------------------------
# Constructores de fixtures GPMF
# ---------------------------------------------------------------------------

def klv(key: str, type_byte: int, structure_size: int, repeat_count: int,
        payload: bytes) -> bytes:
    """Construye un KLV con el relleno a 4 bytes que usa GoPro."""
    header = (
        key.encode("ascii")
        + bytes([type_byte, structure_size])
        + struct.pack(">H", repeat_count)
    )
    padded = payload + b"\x00" * (payload_length(structure_size, repeat_count)
                                  - len(payload))
    return header + padded


def nested(key: str, payload: bytes) -> bytes:
    """KLV anidado: ``Structure Size`` 1 y ``Repeat Count`` = bytes del payload."""
    return klv(key, 0x00, 1, len(payload), payload)


def gps5_sample(lat_raw: int, lon_raw: int, alt_raw: int = 0,
                speed2d_raw: int = 0, speed3d_raw: int = 0) -> bytes:
    """Un sample GPS5 con los 5 campos int32 en big endian."""
    return struct.pack(">iiiii", lat_raw, lon_raw, alt_raw, speed2d_raw,
                       speed3d_raw)


def build_devc(streams: list[bytes], device_id: int = 1,
               device_name: str = "HERO10 Black") -> bytes:
    """Bloque DEVC completo con los streams indicados."""
    body = klv("DVID", 0x4C, 4, 1, struct.pack(">I", device_id))
    body += klv("DVNM", 0x63, len(device_name), 1, device_name.encode("ascii"))
    for stream in streams:
        body += nested("STRM", stream)
    return nested("DEVC", body)


def build_stream(name: str, data_key: str, samples: list[bytes],
                 stmp_us: int, tsmp: int, scales: list[float],
                 structure_size: int = 20,
                 extra: bytes = b"") -> bytes:
    """Stream STRM con STMP, TSMP, STNM, SCAL y la clave de datos."""
    body = klv("STMP", 0x4A, 8, 1, struct.pack(">q", stmp_us))
    body += klv("TSMP", 0x4C, 4, 1, struct.pack(">I", tsmp))
    body += klv("STNM", 0x63, len(name), 1, name.encode("ascii"))
    if scales:
        scale_payload = b"".join(struct.pack(">i", int(value)) for value in scales)
        body += klv("SCAL", 0x6C, 4, len(scales), scale_payload)
    body += extra
    body += klv(data_key, 0x6C, structure_size, len(samples), b"".join(samples))
    return body


# ---------------------------------------------------------------------------
# Parser GPMF
# ---------------------------------------------------------------------------

class GpmfParserTests(unittest.TestCase):
    def test_payload_length_is_aligned_to_four_bytes(self):
        self.assertEqual(payload_length(13, 1), 16)
        self.assertEqual(payload_length(3, 1), 4)
        self.assertEqual(payload_length(12, 1), 12)
        self.assertEqual(payload_length(6, 201), 1208)

    def test_parses_nested_klv_with_children(self):
        payload = klv("ACCL", 0x73, 2, 2, struct.pack(">hh", 10, -20))
        nodes = parse_klv(nested("STRM", payload))

        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].key, "STRM")
        self.assertEqual(nodes[0].type_byte, 0x00)
        self.assertEqual(len(nodes[0].children), 1)
        self.assertEqual(nodes[0].children[0].key, "ACCL")
        self.assertEqual(nodes[0].children[0].values(), [10, -20])

    def test_decodes_big_endian_values(self):
        payload = klv("SCAL", 0x6C, 4, 2, struct.pack(">ii", 10000000, 1000))
        node = parse_klv(payload)[0]

        self.assertEqual(node.values(), [10000000, 1000])

    def test_decodes_string_and_strips_nulls(self):
        payload = klv("STNM", 0x63, 16, 1, b"Accelerometer\x00\x00\x00")
        node = parse_klv(payload)[0]

        self.assertEqual(node.values(), ["Accelerometer"])

    def test_applies_scale_as_divisor(self):
        stream = build_stream(
            "Accelerometer", "ACCL",
            [struct.pack(">hhh", 4096, 38, -21)],
            stmp_us=21290, tsmp=1, scales=[417], structure_size=6,
        )
        devices = parse_gpmf(build_devc([stream]))

        sample = devices[0].streams[0].samples[0]
        self.assertAlmostEqual(sample["x"], 4096 / 417, places=9)
        self.assertAlmostEqual(sample["y"], 38 / 417, places=9)
        self.assertAlmostEqual(sample["z"], -21 / 417, places=9)

    def test_gps5_fields_use_five_int32(self):
        stream = build_stream(
            "GPS", "GPS5",
            [gps5_sample(-120795000, -770724000, 95727, 85, 10)],
            stmp_us=54327, tsmp=10,
            scales=[1e7, 1e7, 1000, 1000, 100],
        )
        devices = parse_gpmf(build_devc([stream]))

        sample = devices[0].streams[0].samples[0]
        self.assertAlmostEqual(sample["lat"], -12.0795, places=7)
        self.assertAlmostEqual(sample["lon"], -77.0724, places=7)
        self.assertAlmostEqual(sample["alt"], 95.727, places=6)

    def test_reports_missing_keys_instead_of_inventing_them(self):
        stream = build_stream(
            "GPS", "GPS5",
            [gps5_sample(-120795000, -770724000)],
            stmp_us=1, tsmp=1, scales=[1e7, 1e7, 1000, 1000, 100],
        )
        devices = parse_gpmf(build_devc([stream]))
        metadata = devices[0].streams[0].metadata

        # GPSF (fix), GPSU (UTC) y GPSP (precision) no estan en el fixture.
        self.assertNotIn("GPSF", metadata)
        self.assertNotIn("GPSU", metadata)
        self.assertNotIn("GPSP", metadata)


class GpmfInvalidPayloadTests(unittest.TestCase):
    def test_empty_payload_raises(self):
        with self.assertRaises(GpmfError):
            parse_klv(b"")

    def test_truncated_header_raises(self):
        with self.assertRaises(GpmfError):
            parse_klv(b"ABC\x00\x01")

    def test_invalid_fourcc_raises(self):
        payload = b"\x00\x00\x00\x00\x73\x02\x00\x01\x00\x01"
        with self.assertRaises(GpmfError):
            parse_klv(payload)

    def test_truncated_payload_raises(self):
        payload = klv("ACCL", 0x73, 2, 4, struct.pack(">hhhh", 1, 2, 3, 4))
        with self.assertRaises(GpmfError):
            parse_klv(payload[:-2])

    def test_missing_gpmf_track_is_reported(self):
        from services.telemetry.extract import FfmpegError, find_gpmd_stream_index

        self.assertIsNone(find_gpmd_stream_index([{"index": 0,
                                                   "codec_tag_string": "hvc1"}]))
        self.assertEqual(find_gpmd_stream_index([{"index": 3,
                                                   "codec_tag_string": "gpmd"}]), 3)
        self.assertTrue(issubclass(FfmpegError, RuntimeError))


# ---------------------------------------------------------------------------
# Asociacion GPS
# ---------------------------------------------------------------------------

def make_gps(timestamp: float, lat: float, lon: float, alt: float = 100.0,
             fix: int = 3) -> GpsSample:
    return GpsSample(
        timestamp_s=timestamp,
        lat=lat,
        lon=lon,
        alt_m=alt,
        speed2d=0.0,
        speed3d=0.0,
        fix=fix,
        precision=115.0,
        precision_unit="degdegm",
    )


class PositionAssociationTests(unittest.TestCase):
    def setUp(self):
        self.samples = [
            make_gps(0.0, -12.0000, -77.0000, 100.0),
            make_gps(1.0, -12.0100, -77.0100, 110.0),
        ]

    def test_direct_fix_within_threshold(self):
        position, context = associate_position(
            self.samples, 0.010, DEFAULT_GPS_DIRECT_THRESHOLD_S
        )

        self.assertEqual(position["method"], "direct")
        self.assertEqual(position["source"], "gopro_gps")
        self.assertAlmostEqual(position["lat"], -12.0000)
        self.assertEqual(position["quality"]["fix"], 3)
        self.assertAlmostEqual(context["delta_previous_ms"], 10.0)

    def test_interpolates_between_two_fixes(self):
        position, context = associate_position(
            self.samples, 0.500, DEFAULT_GPS_DIRECT_THRESHOLD_S
        )

        self.assertEqual(position["method"], "interpolated")
        self.assertAlmostEqual(position["lat"], -12.0050)
        self.assertAlmostEqual(position["lon"], -77.0050)
        self.assertAlmostEqual(position["alt_m"], 105.0)
        self.assertAlmostEqual(context["delta_previous_ms"], 500.0)
        self.assertAlmostEqual(context["delta_next_ms"], 500.0)
        self.assertAlmostEqual(context["previous_timestamp"], 0.0)
        self.assertAlmostEqual(context["next_timestamp"], 1.0)

    def test_frame_before_first_fix_is_unavailable(self):
        position, context = associate_position(
            self.samples, -0.5, DEFAULT_GPS_DIRECT_THRESHOLD_S
        )

        self.assertEqual(position["method"], "unavailable")
        self.assertIsNone(position["lat"])
        self.assertIsNone(position["source"])
        self.assertIsNone(context["previous_timestamp"])

    def test_frame_after_last_fix_is_unavailable(self):
        position, _ = associate_position(
            self.samples, 5.0, DEFAULT_GPS_DIRECT_THRESHOLD_S
        )

        self.assertEqual(position["method"], "unavailable")
        self.assertIsNone(position["lon"])

    def test_without_samples_every_frame_is_unavailable(self):
        position, context = associate_position([], 1.0)

        self.assertEqual(position["method"], "unavailable")
        self.assertEqual(context, {
            "previous_timestamp": None,
            "next_timestamp": None,
            "delta_previous_ms": None,
            "delta_next_ms": None,
        })

    def test_interpolated_position_is_inside_the_two_fixes(self):
        position, _ = associate_position(
            self.samples, 0.25, DEFAULT_GPS_DIRECT_THRESHOLD_S
        )

        self.assertLess(position["lat"], self.samples[0].lat)
        self.assertGreater(position["lat"], self.samples[1].lat)


# ---------------------------------------------------------------------------
# Asociacion IMU
# ---------------------------------------------------------------------------

def make_motion(timestamp: float, x: float, y: float, z: float) -> MotionSample:
    return MotionSample(
        timestamp_s=timestamp,
        x=x,
        y=y,
        z=z,
        kind="accel",
    )


class MotionAssociationTests(unittest.TestCase):
    def setUp(self):
        self.samples = [
            make_motion(0.0, 0.0, 0.0, 0.0),
            make_motion(0.1, 10.0, 20.0, 30.0),
        ]

    def test_interpolates_accel(self):
        accel = associate_motion(self.samples, 0.05, "gopro_gpmf")

        self.assertEqual(accel["method"], "interpolated")
        self.assertAlmostEqual(accel["x"], 5.0)
        self.assertAlmostEqual(accel["y"], 10.0)
        self.assertAlmostEqual(accel["z"], 15.0)
        self.assertEqual(accel["source"], "gopro_gpmf")
        self.assertEqual(len(accel["sample_timestamps_s"]), 2)

    def test_interpolates_gyro(self):
        gyro = associate_motion(self.samples, 0.025, "gopro_gpmf")

        self.assertAlmostEqual(gyro["x"], 2.5)
        self.assertAlmostEqual(gyro["z"], 7.5)

    def test_uses_nearest_before_the_first_sample(self):
        accel = associate_motion(self.samples, -0.05, "gopro_gpmf")

        self.assertEqual(accel["method"], "nearest")
        self.assertEqual(accel["x"], 0.0)
        self.assertEqual(accel["sample_timestamps_s"], [0.0])

    def test_uses_nearest_after_the_last_sample(self):
        accel = associate_motion(self.samples, 0.5, "gopro_gpmf")

        self.assertEqual(accel["method"], "nearest")
        self.assertEqual(accel["x"], 10.0)

    def test_without_samples_motion_is_unavailable(self):
        accel = associate_motion([], 0.5, "gopro_gpmf")

        self.assertEqual(accel["method"], "unavailable")
        self.assertIsNone(accel["x"])


# ---------------------------------------------------------------------------
# Timeline real
# ---------------------------------------------------------------------------

@unittest.skipUnless(
    Path(REAL_VIDEO).exists(),
    f"no esta disponible el MP4 de referencia {REAL_VIDEO}",
)
class RealVideoTimelineTests(unittest.TestCase):
    """Procesa el MP4 real de la camara (se omite si no esta montado)."""

    @classmethod
    def setUpClass(cls):
        cls.result = build_timeline(REAL_VIDEO)

    def test_keeps_every_frame_of_the_container(self):
        self.assertEqual(len(self.result.frames), EXPECTED_FRAMES)
        self.assertEqual(
            [frame.frame_index for frame in self.result.frames],
            list(range(EXPECTED_FRAMES)),
        )

    def test_frame_timestamps_are_monotonic(self):
        times = [frame.pts_time_s for frame in self.result.frames]
        self.assertEqual(times, sorted(times))
        for index in range(len(times) - 1):
            self.assertLess(times[index], times[index + 1])

    def test_frames_use_container_pts(self):
        first = self.result.frames[0]
        self.assertEqual(first.pts, 0)
        self.assertAlmostEqual(first.pts_time_s, 0.0)
        self.assertAlmostEqual(self.result.frames[-1].pts_time_s, 14.689675, places=5)

    def test_gps_samples_have_ten_hertz_cadence(self):
        samples = self.result.gps_samples
        self.assertGreater(len(samples), 100)
        gaps = [
            samples[index + 1].timestamp_s - samples[index].timestamp_s
            for index in range(len(samples) - 1)
        ]
        self.assertLess(max(gaps), 0.2)
        self.assertGreater(min(gaps), 0.0)

    def test_gps_positions_are_in_the_recorded_area(self):
        for sample in self.result.gps_samples:
            self.assertAlmostEqual(sample.lat, -12.08, delta=0.01)
            self.assertAlmostEqual(sample.lon, -77.07, delta=0.01)
            self.assertGreater(sample.alt_m, 0.0)

    def test_accel_and_gyro_keep_their_original_rate(self):
        self.assertEqual(
            len(self.result.accel_samples), len(self.result.gyro_samples)
        )
        self.assertGreater(len(self.result.accel_samples), 2000)

    def test_every_frame_has_a_position_entry(self):
        for frame in self.result.frames:
            self.assertIn(frame.position["method"],
                          ("direct", "interpolated", "unavailable"))
            self.assertIn("previous_timestamp", frame.position_context)
            self.assertIn("delta_next_ms", frame.position_context)

    def test_no_frame_is_dropped_for_lacking_gps(self):
        without_gps = [
            frame for frame in self.result.frames
            if frame.position["method"] == "unavailable"
        ]
        self.assertGreaterEqual(len(without_gps), 1)
        for frame in without_gps:
            self.assertIsNone(frame.position["lat"])
            self.assertIsNotNone(frame.accel["x"])

    def test_accel_magnitude_matches_gravity(self):
        sample = self.result.accel_samples[0]
        magnitude = math.sqrt(sample.x ** 2 + sample.y ** 2 + sample.z ** 2)
        self.assertGreater(magnitude, 8.0)
        self.assertLess(magnitude, 12.0)


@unittest.skipUnless(
    Path(REAL_VIDEO).exists(),
    f"no esta disponible el MP4 de referencia {REAL_VIDEO}",
)
class RealVideoOutputTests(unittest.TestCase):
    """Sidecars generados y consulta reutilizable del frame."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.mkdtemp(prefix="gopro-telemetry-test-")
        cls.outcome = process_video(
            REAL_VIDEO, output_dir=cls.directory
        )

    def test_writes_both_sidecars(self):
        self.assertTrue(self.outcome.frames_path.exists())
        self.assertTrue(self.outcome.telemetry_path.exists())

    def test_frames_jsonl_has_one_line_per_frame(self):
        frames = load_frames(self.outcome.frames_path)
        self.assertEqual(len(frames), EXPECTED_FRAMES)

        with self.outcome.frames_path.open("r", encoding="utf-8") as handle:
            lines = [line for line in handle if line.strip()]
        self.assertEqual(len(lines), EXPECTED_FRAMES)

    def test_telemetry_jsonl_keeps_the_original_samples(self):
        with self.outcome.telemetry_path.open("r", encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]

        kinds = {row["kind"] for row in rows}
        self.assertEqual(kinds, {"gps", "accel", "gyro"})
        gps_rows = [row for row in rows if row["kind"] == "gps"]
        self.assertEqual(len(gps_rows), len(self.outcome.result.gps_samples))
        for row in gps_rows:
            self.assertEqual(row["source"], "gopro_gps")
            self.assertIsNotNone(row["quality"])

    def test_frame_timestamps_are_monotonic_in_the_output(self):
        frames = load_frames(self.outcome.frames_path)
        times = [frame["pts_time_s"] for frame in frames]
        self.assertEqual(times, sorted(times))

    def test_get_frame_telemetry_returns_the_requested_frame(self):
        frame = get_frame_telemetry(
            42, frames_path=self.outcome.frames_path
        )

        self.assertEqual(frame["frame_index"], 42)
        self.assertIn("position", frame)
        self.assertIn("position_context", frame)
        self.assertIn("accel", frame)
        self.assertIn("gyro", frame)

    def test_get_frame_telemetry_rejects_out_of_range(self):
        with self.assertRaises(IndexError):
            get_frame_telemetry(EXPECTED_FRAMES, frames_path=self.outcome.frames_path)

    def test_get_frame_telemetry_without_sidecar_raises(self):
        with self.assertRaises(FileNotFoundError):
            get_frame_telemetry(0, frames_path="/tmp/no-existe.frames.jsonl")


# ---------------------------------------------------------------------------
# Escritura de JSONL
# ---------------------------------------------------------------------------

class FramesJsonlTests(unittest.TestCase):
    def test_writes_one_json_per_frame(self):
        from services.telemetry.timeline import FrameTelemetry

        frames = [
            FrameTelemetry(
                frame_index=index,
                pts=index * 1001,
                pts_time_s=index / 120.0,
                position={"lat": 1.0, "method": "direct"},
            )
            for index in range(3)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frames.jsonl"
            write_frames_jsonl(path, frames)

            rows = [json.loads(line) for line in
                    path.read_text(encoding="utf-8").splitlines() if line]

        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["frame_index"], 0)
        self.assertEqual(rows[2]["pts"], 2002)


if __name__ == "__main__":
    unittest.main()
