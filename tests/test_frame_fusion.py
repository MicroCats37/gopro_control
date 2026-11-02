"""Tests de la fusión temporal frame <-> GNSS / IMU / vibración / eventos.

Runner (stdlib):

    python -m unittest discover -s tests -p "test_*.py" -v

Cubre:

- frame -> UTC y UTC -> frame (sidecar y fallback fps)
- bounds 0, último y fuera de rango (416)
- interpolación GNSS, nearest, gap máximo y fix inválido (ZED INITIALIZING)
- IMU nearest + ventana y vibración nearest + ventana
- eventos exactos por frame y temporales por tolerancia
- session scoping y fallback temporal global
- ventanas pequeñas de Influx y calidad explícita
- vídeo real GX010672.MP4 y timeline 4K120 de GX010678.MP4
"""

import asyncio
import hashlib
import math
import os
import shutil
import sqlite3
import statistics
import tempfile
import time
import unittest
from pathlib import Path

import httpx

from services.agx_core.media_catalog import MediaCatalog
from services.agx_core.media_storage import catalog_path
from services.agx_core.session_store import EventStore, SessionStore
from services.telemetry.api import frames_path_for

try:
    import fastapi  # noqa: F401

    FASTAPI_AVAILABLE = True
except ImportError:  # pragma: no cover
    FASTAPI_AVAILABLE = False


BASE_UTC = 1_793_500_000_000_000_000
FPS = 10
FRAME_NS = 100_000_000

REAL_VIDEO_2997 = os.getenv(
    "GOPRO_TELEMETRY_TEST_VIDEO_2997",
    "/home/jetson/gopro_media/cam1/GX010672.MP4",
)
REAL_VIDEO_120 = os.getenv(
    "GOPRO_TELEMETRY_TEST_VIDEO_120",
    "/home/jetson/gopro_media/cam2/GX010678.MP4",
)


def _alignment(
    *,
    method="gpsu_gnss_anchor+gpmf_stmp_median",
    origin="gpsu_gnss_anchor",
    confidence="high",
    residual_p90_ms=10.0,
    drift_ppm=20.0,
    video_start_utc_ns=BASE_UTC,
):
    return {
        "method": method,
        "confidence": confidence,
        "gpmf_to_video_offset_ms": -36.01,
        "utc_offset_applied_s": 18000.0,
        "utc_offset_raw_s": 18000.7,
        "video_start_utc_ns": video_start_utc_ns,
        "time_origin_method": origin,
        "time_origin_confidence": confidence,
        "inferred_camera_timezone": "UTC-05:00",
        "timezone_confidence": "high",
        "clock_residual_s": 0.7,
        "gpsu_residual_p90_ms": residual_p90_ms,
        "gpsu_residual_spread_ms": (
            residual_p90_ms * 2 if residual_p90_ms is not None else None
        ),
        "gpsu_anchor_count": 10,
        "gpmf_to_video_drift_ppm": drift_ppm,
        "gpmf_to_video_offset_by_stream_ns": {
            "GPS5": -36010000,
            "ACCL": -20163000,
            "GYRO": -20163000,
        },
    }


def _frame(index, *, utc_ns, alignment=None):
    return {
        "frame_index": index,
        "pts": index * 1000,
        "pts_time_s": index / FPS,
        "dts_time_s": index / FPS,
        "duration_s": 1.0 / FPS,
        "utc_ns": utc_ns,
        "utc_iso": "2026-11-02T00:00:00.000000Z",
        "position": {
            "lat": -12.0,
            "lon": -77.0,
            "alt_m": 100.0,
            "source": "gopro_gps",
            "method": "interpolated",
            "quality": {"fix": 3},
        },
        "position_context": {},
        "accel": {"x": 9.8, "y": 0.0, "z": 0.0, "source": "gopro_gpmf"},
        "gyro": {"x": 0.0, "y": 0.0, "z": 0.0, "source": "gopro_gpmf"},
        "time_alignment": alignment if alignment is not None else _alignment(),
    }


def _gnss(
    utc_ns,
    *,
    lat,
    lon,
    session_id=None,
    source="zed_f9r",
    valid=True,
    fix_type=3,
    h_acc_m=1.2,
):
    tags = {
        "source": source,
        "method": "direct",
        "timestamp_source": "zed_gnss",
    }
    if session_id:
        tags["session_id"] = session_id
    return {
        "source_utc_ns": utc_ns,
        "measurement": "gnss",
        "tags": tags,
        "fields": {
            "lat": lat,
            "lon": lon,
            "alt_m": 100.0,
            "speed_mps": 1.0,
            "heading_deg": 90.0,
            "valid": 1 if valid else 0,
            "fix_type": fix_type,
            "num_sv": 20,
            "h_acc_m": h_acc_m,
            "v_acc_m": 2.0,
            "hdop": 0.8,
        },
    }


def _imu(utc_ns, *, session_id=None, ax=0.0, ay=0.0, az=9.8, gz=1.0):
    tags = {"sensor": "icm20948"}
    if session_id:
        tags["session_id"] = session_id
    return {
        "source_utc_ns": utc_ns,
        "measurement": "imu",
        "tags": tags,
        "fields": {
            "accel_x": ax,
            "accel_y": ay,
            "accel_z": az,
            "gyro_x": 0.0,
            "gyro_y": 0.0,
            "gyro_z": gz,
            "temperature_c": 31.0,
        },
    }


def _vibration(utc_ns, *, session_id=None, rms=1.0, peak=1.5, p2p=0.4):
    tags = {"sensor": "icm20948", "axis": "z"}
    if session_id:
        tags["session_id"] = session_id
    return {
        "source_utc_ns": utc_ns,
        "measurement": "vibration",
        "tags": tags,
        "fields": {
            "accel_z_rms": rms,
            "accel_z_mean": 1.0,
            "accel_z_peak": peak,
            "accel_z_peak_to_peak": p2p,
            "window_samples": 200,
            "window_s": 2.0,
        },
    }


def _latency(utc_ns, *, session_id=None, source_to_agx_ns=20_000_000):
    tags = {}
    if session_id:
        tags["session_id"] = session_id
    return {
        "source_utc_ns": utc_ns,
        "measurement": "system_latency",
        "tags": tags,
        "fields": {
            "nx_received_utc_ns": utc_ns + 5_000_000,
            "agx_received_utc_ns": utc_ns + source_to_agx_ns,
            "source_to_nx_ns": 5_000_000,
            "nx_to_agx_ns": source_to_agx_ns - 5_000_000,
            "source_to_agx_ns": source_to_agx_ns,
        },
    }


class FakeInfluxStore:
    """Store en memoria con las mismas ventanas/filtros que InfluxStore."""

    enabled = True

    def __init__(self, data=None):
        self.data = data or {}
        self.calls = []

    async def history(
        self,
        measurement,
        *,
        from_ns=None,
        to_ns=None,
        limit=500,
        session_id=None,
    ):
        self.calls.append(
            {
                "measurement": measurement,
                "from_ns": from_ns,
                "to_ns": to_ns,
                "limit": limit,
                "session_id": session_id,
            }
        )
        items = []
        for item in self.data.get(measurement, []):
            utc_ns = item.get("source_utc_ns")
            if utc_ns is None:
                continue
            if from_ns is not None and utc_ns < from_ns:
                continue
            if to_ns is not None and utc_ns > to_ns:
                continue
            if session_id is not None:
                tags = item.get("tags") or {}
                if tags.get("session_id") != session_id:
                    continue
            items.append(item)
        items.sort(key=lambda item: item["source_utc_ns"])
        return items[: int(limit)]


@unittest.skipUnless(
    FASTAPI_AVAILABLE,
    "fastapi no esta instalado en este interprete",
)
class FusionTestBase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agx-fusion-test-"))
        self.previous_root = os.environ.get("AGX_MEDIA_ROOT")
        self.previous_catalog = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_ROOT"] = str(self.root)
        os.environ["AGX_MEDIA_CATALOG_DB"] = str(self.root / "catalog.db")

        import services.agx_core.app as app_module

        self.app_module = app_module
        self.previous_store = app_module.app.state.telemetry_store
        self.store = FakeInfluxStore()
        app_module.app.state.telemetry_store = self.store

    def tearDown(self):
        self.app_module.app.state.telemetry_store = self.previous_store
        if self.previous_root is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous_root
        if self.previous_catalog is None:
            os.environ.pop("AGX_MEDIA_CATALOG_DB", None)
        else:
            os.environ["AGX_MEDIA_CATALOG_DB"] = self.previous_catalog
        shutil.rmtree(self.root, ignore_errors=True)

    # -- utilidades -----------------------------------------------------
    def _catalog(self):
        return MediaCatalog(catalog_path())

    def _client(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app_module.app),
            base_url="http://agx",
        )

    def _request(self, method, url, **kwargs):
        async def scenario():
            async with self._client() as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(scenario())

    def _create_session(self, name="session-fusion"):
        return SessionStore(catalog_path()).create(name=name)

    def _create_video(
        self,
        filename="GX010672.MP4",
        *,
        camera_id="cam1",
        session_id=None,
        frame_count=5,
        fps=FPS,
        start_utc_ns=BASE_UTC,
        sidecar=True,
        alignment=None,
        duration_s=None,
        sha_suffix="",
    ):
        relative_path = f"{camera_id}/{filename}"
        video_path = self.root / relative_path
        video_path.parent.mkdir(parents=True, exist_ok=True)
        video_path.write_bytes(b"fake-mp4-" + filename.encode())
        sha = hashlib.sha256((filename + sha_suffix).encode()).hexdigest()
        result = self._catalog().upsert_video(
            camera_id=camera_id,
            filename=filename,
            relative_path=relative_path,
            size_bytes=video_path.stat().st_size,
            sha256=sha,
            metadata={
                "start_utc_ns": start_utc_ns,
                "duration_s": (
                    duration_s
                    if duration_s is not None
                    else frame_count / fps
                ),
                "fps": fps,
                "width": 3840,
                "height": 2160,
                "codec": "hevc",
            },
            session_id=session_id,
        )
        video = result["video"]
        if sidecar:
            frames = []
            for index in range(frame_count):
                frames.append(
                    _frame(
                        index,
                        utc_ns=start_utc_ns + index * int(1e9 / fps),
                        alignment=alignment or _alignment(
                            video_start_utc_ns=start_utc_ns
                        ),
                    )
                )
            with frames_path_for(video_path).open("w", encoding="utf-8") as handle:
                for frame in frames:
                    handle.write(__import__("json").dumps(frame) + "\n")
        return video

    def _context(self, video, frame_index=1, **params):
        return self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/{frame_index}/context",
            params=params,
        )


class FrameFusionTestCase(FusionTestBase):
    # -- frame timing ---------------------------------------------------
    def test_frame_time_returns_utc_and_quality(self):
        video = self._create_video()

        response = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/2/time",
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["frame_index"], 2)
        self.assertEqual(body["utc_ns"], BASE_UTC + 2 * FRAME_NS)
        self.assertEqual(body["time_s"], 0.2)
        self.assertEqual(body["timestamp_source"], "gpmf_gpsu_anchor")
        self.assertEqual(body["confidence"], "high")
        self.assertEqual(body["frame_count"], 5)

    def test_frame_time_rejects_out_of_range_with_416(self):
        video = self._create_video()

        for frame_index in (-1, 5, 99):
            response = self._request(
                "GET",
                f"/api/v1/videos/{video['video_id']}/frames/{frame_index}/time",
            )
            self.assertEqual(response.status_code, 416)
            body = response.json()
            self.assertEqual(body["detail"]["frame_count"], 5)
            self.assertEqual(body["detail"]["frame_index"], frame_index)

    def test_frame_time_accepts_frame_zero_and_last(self):
        video = self._create_video()

        first = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/0/time",
        )
        last = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/4/time",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(last.status_code, 200)
        self.assertEqual(last.json()["utc_ns"], BASE_UTC + 4 * FRAME_NS)

    def test_frame_at_utc_returns_nearest_frame(self):
        video = self._create_video()

        response = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frame-at",
            params={"utc_ns": BASE_UTC + 2 * FRAME_NS + 30_000_000},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["frame_index"], 2)
        self.assertEqual(body["delta_ns"], 30_000_000)
        self.assertEqual(body["confidence"], "high")
        self.assertTrue(body["within_video"])

    def test_utc_outside_video_returns_nearest_with_negative_delta(self):
        video = self._create_video()

        response = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frame-at",
            params={"utc_ns": BASE_UTC - 500_000_000},
        )

        body = response.json()
        self.assertEqual(body["frame_index"], 0)
        self.assertEqual(body["delta_ns"], -500_000_000)
        self.assertFalse(body["within_video"])

    def test_fps_fallback_without_sidecar(self):
        video = self._create_video(
            filename="NO_GPMF.MP4",
            sidecar=False,
            frame_count=60,
            fps=30,
            duration_s=2.0,
        )

        frame_time = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/30/time",
        )
        frame_at = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frame-at",
            params={"utc_ns": BASE_UTC + 1_000_000_000},
        )

        self.assertEqual(frame_time.status_code, 200)
        body = frame_time.json()
        self.assertEqual(body["timestamp_source"], "fps_fallback")
        self.assertEqual(body["confidence"], "low")
        self.assertEqual(body["utc_ns"], BASE_UTC + 1_000_000_000)
        self.assertEqual(frame_at.json()["frame_index"], 30)

    def test_creation_time_fallback_has_low_confidence(self):
        video = self._create_video(
            filename="CREATION_TIME.MP4",
            alignment=_alignment(
                method="creation_time_fallback",
                origin="creation_time_fallback",
                confidence="low",
                residual_p90_ms=None,
                drift_ppm=None,
            ),
        )

        response = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/0/time",
        )

        body = response.json()
        self.assertEqual(body["timestamp_source"], "creation_time_fallback")
        self.assertEqual(body["confidence"], "low")

    def test_incomplete_frame_utc_is_derived_from_alignment(self):
        video = self._create_video(filename="INCOMPLETE.MP4", frame_count=1)
        frames_path = frames_path_for(self.root / "cam1" / "INCOMPLETE.MP4")
        frames_path.write_text(
            __import__("json").dumps(
                {
                    "frame_index": 0,
                    "pts": 0,
                    "pts_time_s": 0.25,
                    "utc_ns": None,
                    "time_alignment": _alignment(video_start_utc_ns=BASE_UTC),
                }
            )
            + "\n",
            encoding="utf-8",
        )

        response = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/0/time",
        )

        body = response.json()
        self.assertEqual(body["utc_ns"], BASE_UTC + 250_000_000)
        self.assertEqual(body["confidence"], "high")

    def test_high_fps_timeline_supports_120_fps(self):
        video = self._create_video(
            filename="HIGH_FPS.MP4",
            frame_count=240,
            fps=119.88,
            duration_s=240 / 119.88,
        )

        mid = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/119/time",
        )
        last = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frames/239/time",
        )
        frame_at = self._request(
            "GET",
            f"/api/v1/videos/{video['video_id']}/frame-at",
            params={"utc_ns": BASE_UTC + int(round(119 * 1e9 / 119.88))},
        )

        self.assertEqual(mid.status_code, 200)
        self.assertEqual(last.status_code, 200)
        self.assertEqual(mid.json()["frame_index"], 119)
        self.assertEqual(last.json()["frame_index"], 239)
        self.assertLessEqual(abs(frame_at.json()["delta_ns"]), int(1e9 / 119.88))

    # -- GNSS -----------------------------------------------------------
    def test_gnss_interpolates_between_before_and_after(self):
        video = self._create_video()
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC + 50_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 150_000_000, lat=10.2, lon=-77.2),
            ]
        }

        response = self._context(video, 1)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        gnss = body["gnss"]
        self.assertTrue(gnss["available"])
        self.assertEqual(gnss["method"], "interpolated")
        self.assertAlmostEqual(gnss["lat"], 10.1, places=6)
        self.assertAlmostEqual(gnss["lon"], -77.1, places=6)
        self.assertAlmostEqual(gnss["interpolation_fraction"], 0.5, places=6)
        self.assertEqual(gnss["before_utc_ns"], BASE_UTC + 50_000_000)
        self.assertEqual(gnss["after_utc_ns"], BASE_UTC + 150_000_000)
        self.assertAlmostEqual(gnss["age_before_ms"], 50.0, places=3)
        self.assertAlmostEqual(gnss["age_after_ms"], 50.0, places=3)
        self.assertEqual(gnss["source"], "zed_f9r_gnss")
        self.assertEqual(gnss["quality"]["level"], "good")
        self.assertTrue(gnss["quality"]["gnss_fix_ok"])
        self.assertEqual(gnss["quality"]["fix_type"], 3)

    def test_gnss_does_not_interpolate_across_a_gap_larger_than_max(self):
        video = self._create_video()
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC - 1_500_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 1_500_000_000, lat=10.2, lon=-77.2),
            ]
        }

        body = self._context(video, 1).json()

        self.assertTrue(body["gnss"]["available"])
        self.assertEqual(body["gnss"]["method"], "nearest")
        self.assertIsNone(body["gnss"]["interpolation_fraction"])
        self.assertIn(body["gnss"]["lat"], (10.0, 10.2))
        self.assertIsNotNone(body["frame"])

    def test_gnss_uses_nearest_when_only_one_side_is_close(self):
        video = self._create_video()
        self.store.data = {
            "gnss": [_gnss(BASE_UTC - 1_000_000_000, lat=10.0, lon=-77.0)]
        }

        body = self._context(video, 1).json()

        self.assertTrue(body["gnss"]["available"])
        self.assertEqual(body["gnss"]["method"], "nearest")
        self.assertAlmostEqual(body["gnss"]["lat"], 10.0, places=6)
        self.assertAlmostEqual(body["gnss"]["delta_ms"], 1100.0, places=3)

    def test_invalid_zed_fix_is_not_dead_reckoning(self):
        video = self._create_video()
        self.store.data = {
            "gnss": [
                _gnss(
                    BASE_UTC + 100_000_000,
                    lat=10.0,
                    lon=-77.0,
                    source="zed_f9r",
                    valid=False,
                    fix_type=0,
                )
            ]
        }

        body = self._context(video, 1).json()

        self.assertFalse(body["gnss"]["available"])
        self.assertEqual(body["gnss"]["source"], "zed_f9r_gnss")
        self.assertEqual(body["gnss"]["quality"]["level"], "invalid")
        self.assertFalse(body["gnss"]["quality"]["gnss_fix_ok"])
        self.assertNotEqual(body["gnss"]["source"], "dead_reckoning")
        self.assertIsNotNone(body["frame"])

    def test_gnss_unavailable_does_not_drop_the_frame(self):
        video = self._create_video()
        self.store.data = {}

        body = self._context(video, 1).json()

        self.assertFalse(body["gnss"]["available"])
        self.assertEqual(body["gnss"]["quality"]["level"], "unavailable")
        self.assertEqual(body["frame"]["frame_index"], 1)
        self.assertEqual(body["frame"]["frame_utc_ns"], BASE_UTC + FRAME_NS)

    # -- IMU / vibración ------------------------------------------------
    def test_imu_nearest_and_window(self):
        video = self._create_video()
        self.store.data = {
            "imu": [
                _imu(BASE_UTC + 90_000_000, az=9.8),
                _imu(BASE_UTC + 110_000_000, az=9.8),
            ]
        }

        body = self._context(video, 1, imu_window_ms=20).json()

        imu = body["imu"]
        self.assertTrue(imu["available"])
        self.assertEqual(imu["count"], 2)
        self.assertAlmostEqual(imu["delta_ms"], 10.0, places=3)
        self.assertAlmostEqual(imu["accel_rms"], 9.8, places=6)
        self.assertAlmostEqual(imu["gyro_rms"], 1.0, places=6)
        self.assertEqual(len(imu["samples"]), 2)
        self.assertEqual(imu["nearest_sample"]["utc_ns"], BASE_UTC + 90_000_000)

    def test_vibration_nearest_and_window(self):
        video = self._create_video()
        self.store.data = {
            "vibration": [
                _vibration(BASE_UTC + 100_000_000, rms=1.0, peak=1.5, p2p=0.4),
                _vibration(BASE_UTC + 200_000_000, rms=3.0, peak=2.5, p2p=0.8),
            ]
        }

        body = self._context(video, 1, vibration_window_ms=200).json()

        vibration = body["vibration"]
        self.assertTrue(vibration["available"])
        self.assertEqual(vibration["count"], 2)
        self.assertAlmostEqual(vibration["rms"], math.sqrt(5.0), places=6)
        self.assertAlmostEqual(vibration["peak"], 2.5, places=6)
        self.assertAlmostEqual(vibration["peak_to_peak"], 0.8, places=6)
        self.assertEqual(vibration["delta_ms"], 0.0)
        self.assertEqual(
            vibration["window_start_utc_ns"], BASE_UTC + 100_000_000
        )
        self.assertEqual(
            vibration["window_end_utc_ns"], BASE_UTC + 200_000_000
        )

    def test_latency_is_diagnostic_only(self):
        video = self._create_video()
        self.store.data = {
            "system_latency": [_latency(BASE_UTC + 95_000_000)]
        }

        body = self._context(video, 1).json()

        latency = body["latency"]
        self.assertTrue(latency["available"])
        self.assertTrue(latency["diagnostic_only"])
        self.assertAlmostEqual(latency["source_to_agx_ms"], 20.0, places=3)
        self.assertIsNotNone(latency["agx_received_utc_ns"])

    # -- eventos --------------------------------------------------------
    def test_events_exact_and_temporal_match(self):
        session = self._create_session()
        video = self._create_video(session_id=session["session_id"])
        events = EventStore(catalog_path())
        exact = events.create(
            event_type="manual",
            session_id=session["session_id"],
            utc_ns=BASE_UTC + FRAME_NS,
            camera_id="cam1",
            video_id=video["video_id"],
            frame_index=1,
            severity="warning",
        )
        temporal = events.create(
            event_type="manual",
            session_id=session["session_id"],
            utc_ns=BASE_UTC + FRAME_NS + 30_000_000,
            camera_id="cam1",
            severity="info",
        )

        body = self._context(video, 1).json()

        event_block = body["events"]
        self.assertEqual(event_block["exact_count"], 1)
        self.assertEqual(event_block["temporal_count"], 1)
        self.assertEqual(event_block["items"][0]["event_id"], exact["event_id"])
        self.assertEqual(
            event_block["items"][0]["match_type"], "exact_frame_match"
        )
        self.assertEqual(
            event_block["items"][1]["event_id"], temporal["event_id"]
        )
        self.assertEqual(
            event_block["items"][1]["match_type"], "temporal_match"
        )
        self.assertAlmostEqual(event_block["items"][1]["delta_ms"], 30.0, places=3)

    def test_session_scoping_filters_telemetry_and_events(self):
        session_a = self._create_session("A")
        session_b = self._create_session("B")
        video = self._create_video(session_id=session_a["session_id"])
        self.store.data = {
            "gnss": [
                _gnss(
                    BASE_UTC + 50_000_000,
                    lat=10.0,
                    lon=-77.0,
                    session_id=session_a["session_id"],
                ),
                _gnss(
                    BASE_UTC + 150_000_000,
                    lat=10.2,
                    lon=-77.2,
                    session_id=session_a["session_id"],
                ),
                _gnss(
                    BASE_UTC + 100_000_000,
                    lat=99.0,
                    lon=99.0,
                    session_id=session_b["session_id"],
                ),
            ]
        }
        events = EventStore(catalog_path())
        events.create(
            event_type="manual",
            session_id=session_b["session_id"],
            utc_ns=BASE_UTC + FRAME_NS,
            video_id=video["video_id"],
            frame_index=1,
        )

        body = self._context(video, 1).json()

        self.assertTrue(body["fusion"]["session_scoped"])
        self.assertEqual(body["session_id"], session_a["session_id"])
        self.assertEqual(body["gnss"]["lat"], 10.1)
        self.assertEqual(body["events"]["count"], 0)
        for call in self.store.calls:
            self.assertEqual(call["session_id"], session_a["session_id"])

    def test_no_session_uses_global_temporal_fallback(self):
        video = self._create_video(session_id=None)
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC + 50_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 150_000_000, lat=10.2, lon=-77.2),
            ]
        }
        EventStore(catalog_path()).create(
            event_type="manual",
            session_id=None,
            utc_ns=BASE_UTC + FRAME_NS + 10_000_000,
            camera_id="cam1",
        )

        body = self._context(video, 1).json()

        self.assertFalse(body["fusion"]["session_scoped"])
        self.assertEqual(body["fusion"]["session_scope"], "global_temporal")
        self.assertTrue(body["gnss"]["available"])
        self.assertEqual(body["events"]["temporal_count"], 1)
        for call in self.store.calls:
            self.assertIsNone(call["session_id"])

    def test_influx_uses_small_server_side_windows(self):
        video = self._create_video()

        self._context(video, 1)

        windows = {
            call["measurement"]: (
                call["from_ns"],
                call["to_ns"],
            )
            for call in self.store.calls
        }
        frame_utc = BASE_UTC + FRAME_NS
        self.assertEqual(
            windows["gnss"], (frame_utc - 2_000_000_000, frame_utc + 2_000_000_000)
        )
        self.assertEqual(
            windows["imu"], (frame_utc - 50_000_000, frame_utc + 50_000_000)
        )
        self.assertEqual(
            windows["vibration"],
            (frame_utc - 500_000_000, frame_utc + 500_000_000),
        )
        self.assertEqual(
            windows["system_latency"],
            (frame_utc - 50_000_000, frame_utc + 50_000_000),
        )

    def test_fusion_metadata_exposes_deltas_and_quality_rule(self):
        video = self._create_video()
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC + 50_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 150_000_000, lat=10.2, lon=-77.2),
            ],
            "imu": [_imu(BASE_UTC + 100_000_000)],
            "vibration": [_vibration(BASE_UTC + 100_000_000)],
        }

        body = self._context(video, 1).json()
        fusion = body["fusion"]

        self.assertEqual(fusion["frame_to_gnss_delta_ms"], 0.0)
        self.assertEqual(fusion["frame_to_imu_delta_ms"], 0.0)
        self.assertEqual(fusion["frame_to_vibration_delta_ms"], 0.0)
        self.assertIn("quality", fusion)
        self.assertIn("rule", fusion["quality"])
        self.assertEqual(fusion["quality"]["components"]["frame"], "high")
        self.assertEqual(fusion["quality"]["components"]["gnss"], "good")
        self.assertEqual(fusion["quality"]["level"], "high")

    def test_frames_before_and_after_session_bounds_still_work(self):
        session = self._create_session()
        video = self._create_video(session_id=session["session_id"])
        with sqlite3.connect(catalog_path()) as connection:
            connection.execute(
                "UPDATE sessions SET started_at_utc_ns = ?, "
                "ended_at_utc_ns = ? WHERE session_id = ?",
                (
                    BASE_UTC + 150_000_000,
                    BASE_UTC + 250_000_000,
                    session["session_id"],
                ),
            )
        self.store.data = {
            "gnss": [
                _gnss(
                    BASE_UTC,
                    lat=10.0,
                    lon=-77.0,
                    session_id=session["session_id"],
                )
            ]
        }

        before = self._context(video, 0).json()
        after = self._context(video, 4).json()

        self.assertEqual(before["frame"]["frame_index"], 0)
        self.assertEqual(after["frame"]["frame_index"], 4)
        self.assertTrue(before["fusion"]["session_scoped"])
        self.assertTrue(after["fusion"]["session_scoped"])
        self.assertTrue(before["gnss"]["available"])
        self.assertTrue(after["gnss"]["available"])

    def test_fusion_context_by_utc_with_video_filter(self):
        video = self._create_video()
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC + 50_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 150_000_000, lat=10.2, lon=-77.2),
            ]
        }

        response = self._request(
            "GET",
            "/api/v1/fusion/context",
            params={
                "utc_ns": BASE_UTC + FRAME_NS,
                "video_id": video["video_id"],
            },
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["video_id"], video["video_id"])
        self.assertEqual(body["frame_index"], 1)
        self.assertEqual(body["frame_at"]["delta_ns"], 0)
        self.assertTrue(body["gnss"]["available"])

    def test_fusion_context_without_video_is_telemetry_only(self):
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC + 50_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 150_000_000, lat=10.2, lon=-77.2),
            ]
        }

        response = self._request(
            "GET",
            "/api/v1/fusion/context",
            params={"utc_ns": BASE_UTC + 100_000_000, "camera_id": "cam1"},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsNone(body["video_id"])
        self.assertIsNone(body["frame"])
        self.assertTrue(body["gnss"]["available"])

    def test_performance_p50_p95_under_budget(self):
        video = self._create_video(frame_count=200, fps=120, duration_s=200 / 120)
        self.store.data = {
            "gnss": [
                _gnss(BASE_UTC + 500_000_000, lat=10.0, lon=-77.0),
                _gnss(BASE_UTC + 600_000_000, lat=10.2, lon=-77.2),
            ],
            "imu": [_imu(BASE_UTC + 550_000_000)],
            "vibration": [_vibration(BASE_UTC + 550_000_000)],
        }
        url = f"/api/v1/videos/{video['video_id']}/frames/60/context"
        # Calienta la cache del timeline antes de medir.
        self._request("GET", url)

        durations = []
        for _ in range(50):
            start = time.perf_counter()
            response = self._request("GET", url)
            durations.append((time.perf_counter() - start) * 1000.0)
            self.assertEqual(response.status_code, 200)

        p50 = statistics.median(durations)
        p95 = sorted(durations)[int(len(durations) * 0.95) - 1]
        self.assertLess(p50, 250.0)
        self.assertLess(p95, 250.0)


class RealVideoFusionTests(FusionTestBase):
    """El timeline real conserva PTS y UTC; el fixture aporta telemetría."""

    @unittest.skipUnless(
        Path(REAL_VIDEO_2997).exists(),
        f"no esta disponible el MP4 {REAL_VIDEO_2997}",
    )
    def test_real_gx010672_frames_and_context(self):
        real_path = Path(REAL_VIDEO_2997)
        if not frames_path_for(real_path).is_file():
            self.skipTest("falta el sidecar del vídeo real GX010672")
        previous_root = os.environ.get("AGX_MEDIA_ROOT")
        os.environ["AGX_MEDIA_ROOT"] = str(real_path.parent.parent)
        try:
            video = self._catalog().upsert_video(
                camera_id="cam1",
                filename=real_path.name,
                relative_path=f"cam1/{real_path.name}",
                size_bytes=real_path.stat().st_size,
                sha256=hashlib.sha256(b"real-gx010672").hexdigest(),
                metadata={
                    "start_utc_ns": 1_793_476_310_000_000_000,
                    "duration_s": 15.2152,
                    "fps": 29.97002997002997,
                    "width": 5312,
                    "height": 2988,
                    "codec": "hevc",
                },
            )["video"]
            first = self._request(
                "GET",
                f"/api/v1/videos/{video['video_id']}/frames/0/time",
            ).json()
            middle = self._request(
                "GET",
                f"/api/v1/videos/{video['video_id']}/frames/228/time",
            ).json()
            last = self._request(
                "GET",
                f"/api/v1/videos/{video['video_id']}/frames/455/time",
            ).json()
            self.assertEqual(first["frame_index"], 0)
            self.assertEqual(middle["frame_index"], 228)
            self.assertEqual(last["frame_index"], 455)
            self.assertEqual(middle["frame_count"], 456)
            self.assertGreater(first["utc_ns"], 0)
            self.assertLess(first["utc_ns"], middle["utc_ns"])
            self.assertLess(middle["utc_ns"], last["utc_ns"])
            self.assertIn(first["confidence"], ("high", "medium"))

            frame_utc = middle["utc_ns"]
            self.store.data = {
                "gnss": [
                    _gnss(frame_utc - 50_000_000, lat=-12.14, lon=-77.14),
                    _gnss(frame_utc + 50_000_000, lat=-12.15, lon=-77.15),
                ],
                "imu": [_imu(frame_utc)],
                "vibration": [_vibration(frame_utc)],
            }
            events = EventStore(catalog_path())
            events.create(
                event_type="manual",
                utc_ns=middle["utc_ns"],
                camera_id="cam1",
                video_id=video["video_id"],
                frame_index=228,
            )
            events.create(
                event_type="manual",
                utc_ns=middle["utc_ns"] + 20_000_000,
                camera_id="cam1",
            )
            body = self._context(video, 228).json()
            self.assertEqual(body["frame"]["frame_index"], 228)
            self.assertTrue(body["gnss"]["available"])
            self.assertTrue(body["imu"]["available"])
            self.assertTrue(body["vibration"]["available"])
            self.assertIsNotNone(body["frame"]["gopro_gpmf"]["position"])
            self.assertEqual(body["events"]["exact_count"], 1)
            self.assertEqual(body["events"]["temporal_count"], 1)
        finally:
            if previous_root is None:
                os.environ.pop("AGX_MEDIA_ROOT", None)
            else:
                os.environ["AGX_MEDIA_ROOT"] = previous_root

    @unittest.skipUnless(
        Path(REAL_VIDEO_120).exists(),
        f"no esta disponible el MP4 {REAL_VIDEO_120}",
    )
    def test_real_4k120_timeline(self):
        real_path = Path(REAL_VIDEO_120)
        if not frames_path_for(real_path).is_file():
            self.skipTest("falta el sidecar del vídeo real 4K120")
        previous_root = os.environ.get("AGX_MEDIA_ROOT")
        os.environ["AGX_MEDIA_ROOT"] = str(real_path.parent.parent)
        try:
            video = self._catalog().upsert_video(
                camera_id="cam2",
                filename=real_path.name,
                relative_path=f"cam2/{real_path.name}",
                size_bytes=real_path.stat().st_size,
                sha256=hashlib.sha256(b"real-gx010678").hexdigest(),
                metadata={
                    "start_utc_ns": 1_793_411_741_000_000_000,
                    "duration_s": 14.698667,
                    "fps": 119.88011988011988,
                    "width": 3840,
                    "height": 2160,
                    "codec": "hevc",
                },
            )["video"]

            middle = self._request(
                "GET",
                f"/api/v1/videos/{video['video_id']}/frames/881/time",
            ).json()
            last = self._request(
                "GET",
                f"/api/v1/videos/{video['video_id']}/frames/1761/time",
            ).json()
            self.assertEqual(middle["frame_index"], 881)
            self.assertEqual(last["frame_index"], 1761)
            self.assertEqual(middle["frame_count"], 1762)
            self.assertIn(middle["confidence"], ("high", "medium", "low"))
            self.assertLess(middle["utc_ns"], last["utc_ns"])
        finally:
            if previous_root is None:
                os.environ.pop("AGX_MEDIA_ROOT", None)
            else:
                os.environ["AGX_MEDIA_ROOT"] = previous_root


if __name__ == "__main__":
    unittest.main()
