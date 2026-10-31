"""Tests de los endpoints de telemetría del API de la AGX.

Runner: solo stdlib (unittest). No requiere instalar dependencias.

    python -m unittest discover -s tests -p "test_*.py" -v

Los endpoints works sobre ``AGX_MEDIA_ROOT`` y generan sidecars junto al MP4.
"""

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import httpx

from services.telemetry.api import frames_path_for, telemetry_path_for

try:  # El API de la AGX necesita fastapi; si no esta, los tests se omiten.
    import fastapi  # noqa: F401

    FASTAPI_AVAILABLE = True
except ImportError:  # pragma: no cover - depende del entorno
    FASTAPI_AVAILABLE = False

REAL_VIDEO = os.getenv(
    "GOPRO_TELEMETRY_TEST_VIDEO",
    "/home/jetson/gopro_media/cam2/GX010678.MP4",
)


@unittest.skipUnless(
    FASTAPI_AVAILABLE,
    "fastapi no esta instalado en este interprete",
)
class TelemetryApiTestCase(unittest.TestCase):
    """Base con una raiz de media temporal."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agx-telemetry-test-"))
        self.previous = os.environ.get("AGX_MEDIA_ROOT")
        os.environ["AGX_MEDIA_ROOT"] = str(self.root)
        (self.root / "cam2").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous
        shutil.rmtree(self.root, ignore_errors=True)

    def _client(self):
        from services.agx_core.app import app

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://agx",
        )

    def _request(self, method, url, **kwargs):
        async def scenario():
            async with self._client() as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(scenario())

    def _write_fake_sidecars(self, filename="GX010678.MP4", frames=3,
                             with_alignment=True):
        video = self.root / "cam2" / filename
        frames_path = frames_path_for(video)
        telemetry_path = telemetry_path_for(video)
        with frames_path.open("w", encoding="utf-8") as handle:
            for index in range(frames):
                frame = {
                    "frame_index": index,
                    "pts": index * 1001,
                    "pts_time_s": index / 120.0,
                    "position": {
                        "lat": -12.0795,
                        "lon": -77.0724,
                        "alt_m": 95.7,
                        "source": "gopro_gps",
                        "method": "direct",
                        "quality": {"fix": 3},
                    },
                    "position_context": {
                        "previous_timestamp": None,
                        "next_timestamp": None,
                        "delta_previous_ms": None,
                        "delta_next_ms": None,
                    },
                    "accel": {"x": 9.8, "y": 0.0, "z": 0.0, "source": "gopro_gpmf"},
                    "gyro": {"x": 0.0, "y": 0.0, "z": 0.0, "source": "gopro_gpmf"},
                }
                if with_alignment:
                    frame["utc_ns"] = 1793411741000000000 + index * 8333333
                    frame["utc_iso"] = "2026-10-31T01:55:41.000000Z"
                    frame["time_alignment"] = {
                        "method": "gpsu_gnss_anchor+gpmf_stmp_median",
                        "confidence": "high",
                        "gpmf_to_video_offset_ms": -36.01,
                        "utc_offset_applied_s": 18000.0,
                        "video_start_utc_ns": 1793411741000000000,
                        "time_origin_method": "gpsu_gnss_anchor",
                        "time_origin_confidence": "high",
                        "inferred_camera_timezone": "UTC-05:00",
                        "clock_residual_s": 0.69,
                        "gpmf_to_video_offset_by_stream_ns": {"GPS5": -36010000},
                    }
                handle.write(json.dumps(frame) + "\n")
        telemetry_path.write_text(
            json.dumps({
                "timestamp_s": 0.0,
                "sensor_time_s": 0.0,
                "video_time_s": -0.03601,
                "utc_ns": 1793411741000000000,
                "source": "gopro_gps",
                "kind": "gps",
                "camera_utc": "261031065541.700",
                "gps": {"lat": -12.0795, "lon": -77.0724, "alt_m": 95.7},
            }) + "\n",
            encoding="utf-8",
        )
        return video, frames_path, telemetry_path


class TelemetryStatusTests(TelemetryApiTestCase):
    def test_status_reports_missing_sidecars(self):
        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/telemetry/status"
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["frames"]["exists"])
        self.assertIsNone(body["frames"]["frame_count"])

    def test_status_reports_generated_sidecars(self):
        _, frames_path, telemetry_path = self._write_fake_sidecars()

        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/telemetry/status"
        )

        body = response.json()
        self.assertTrue(body["frames"]["exists"])
        self.assertEqual(body["frames"]["frame_count"], 3)
        self.assertTrue(body["telemetry"]["exists"])
        self.assertEqual(body["frames"]["path"], str(frames_path))
        self.assertEqual(body["telemetry"]["path"], str(telemetry_path))

    def test_status_rejects_invalid_camera_id(self):
        response = self._request(
            "GET", "/api/v1/media/cam%202/GX010678.MP4/telemetry/status"
        )

        self.assertEqual(response.status_code, 400)

    def test_status_rejects_traversal(self):
        response = self._request(
            "GET", "/api/v1/media/cam2/..%2Fescape.MP4/telemetry/status"
        )

        self.assertIn(response.status_code, (400, 404))


class TelemetryFrameTests(TelemetryApiTestCase):
    def test_returns_the_requested_frame(self):
        self._write_fake_sidecars()

        response = self._request(
            "GET",
            "/api/v1/media/cam2/GX010678.MP4/frames/1/telemetry",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["frame"]["frame_index"], 1)
        self.assertEqual(body["frame"]["position"]["source"], "gopro_gps")

    def test_rejects_out_of_range_frame(self):
        self._write_fake_sidecars()

        response = self._request(
            "GET",
            "/api/v1/media/cam2/GX010678.MP4/frames/99/telemetry",
        )

        self.assertEqual(response.status_code, 404)

    def test_reports_missing_timeline(self):
        response = self._request(
            "GET",
            "/api/v1/media/cam2/GX010678.MP4/frames/0/telemetry",
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn("process", response.json()["detail"])

    def test_rejects_invalid_camera_id(self):
        response = self._request(
            "GET",
            "/api/v1/media/cam%202/GX010678.MP4/frames/0/telemetry",
        )

        self.assertEqual(response.status_code, 400)


class TimeAlignmentEndpointTests(TelemetryApiTestCase):
    """El endpoint de alineacion temporal expone el modelo de la AGX."""

    def test_returns_the_alignment_model(self):
        self._write_fake_sidecars()

        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/time-alignment"
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        alignment = body["time_alignment"]
        self.assertEqual(alignment["method"], "gpsu_gnss_anchor+gpmf_stmp_median")
        self.assertEqual(alignment["inferred_camera_timezone"], "UTC-05:00")
        self.assertEqual(alignment["utc_offset_applied_s"], 18000.0)
        self.assertAlmostEqual(alignment["gpmf_to_video_offset_ms"], -36.01, places=3)

    def test_reports_the_gnss_drift(self):
        self._write_fake_sidecars()

        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/time-alignment"
        )

        drift = response.json()["gnss_drift"]
        self.assertEqual(drift["count"], 1)
        self.assertIsNotNone(drift["mean_error_ms"])

    def test_without_sidecars_there_is_no_alignment(self):
        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/time-alignment"
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsNone(body["time_alignment"])
        self.assertEqual(body["gnss_drift"]["count"], 0)

    def test_rejects_invalid_camera_id(self):
        response = self._request(
            "GET", "/api/v1/media/cam%202/GX010678.MP4/time-alignment"
        )

        self.assertEqual(response.status_code, 400)


class TelemetryAlignmentExposureTests(TelemetryApiTestCase):
    """El status y el frame exponen la alineacion temporal."""

    def test_status_exposes_the_alignment(self):
        self._write_fake_sidecars()

        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/telemetry/status"
        )

        body = response.json()
        self.assertIsNotNone(body["time_alignment"])
        self.assertEqual(
            body["time_alignment"]["inferred_camera_timezone"], "UTC-05:00"
        )
        self.assertIn("video_metadata", body)

    def test_status_without_alignment_is_null(self):
        self._write_fake_sidecars(with_alignment=False)

        response = self._request(
            "GET", "/api/v1/media/cam2/GX010678.MP4/telemetry/status"
        )

        self.assertIsNone(response.json()["time_alignment"])

    def test_frame_exposes_utc_and_alignment(self):
        self._write_fake_sidecars()

        response = self._request(
            "GET",
            "/api/v1/media/cam2/GX010678.MP4/frames/1/telemetry",
        )

        frame = response.json()["frame"]
        self.assertIsNotNone(frame["utc_ns"])
        self.assertTrue(frame["utc_iso"].endswith("Z"))
        self.assertEqual(
            frame["time_alignment"]["inferred_camera_timezone"], "UTC-05:00"
        )


class TelemetryProcessTests(TelemetryApiTestCase):
    def test_process_reports_missing_media(self):
        response = self._request(
            "POST",
            "/api/v1/media/cam2/GX010678.MP4/telemetry/process",
        )

        self.assertEqual(response.status_code, 404)

    def test_process_rejects_invalid_camera_id(self):
        response = self._request(
            "POST",
            "/api/v1/media/cam%202/GX010678.MP4/telemetry/process",
        )

        self.assertEqual(response.status_code, 400)

    @unittest.skipUnless(
        Path(REAL_VIDEO).exists(),
        f"no esta disponible el MP4 de referencia {REAL_VIDEO}",
    )
    def test_process_generates_the_sidecars(self):
        video = self.root / "cam2" / "GX010678.MP4"
        os.symlink(REAL_VIDEO, video)

        response = self._request(
            "POST",
            "/api/v1/media/cam2/GX010678.MP4/telemetry/process",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["stats"]["total_frames"], 1762)
        self.assertTrue(frames_path_for(video).exists())
        self.assertTrue(telemetry_path_for(video).exists())

        # El MP4 no se modifica.
        self.assertEqual(video.stat().st_size, Path(REAL_VIDEO).stat().st_size)


if __name__ == "__main__":
    unittest.main()
