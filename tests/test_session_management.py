"""Tests de sesiones, eventos, asociación de media y telemetría por sesión.

Runner (stdlib):

    python -m unittest discover -s tests -p "test_*.py" -v
"""

import asyncio
import csv
import io
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

import services.agx_core.app as app_module
from services.agx_core.catalog_schema import (
    initialize_catalog,
    integrity_check,
)
from services.agx_core.media_catalog import MediaCatalog
from services.agx_core.session_store import (
    EventStore,
    SessionConflict,
    SessionNotFound,
    SessionStore,
)
from services.agx_core.telemetry_store import (
    InfluxStore,
    _history_flux,
    _parse_session_summary_csv,
    build_points,
)


SOURCE_NS = 1_793_482_000_123_456_789


def make_sample():
    return {
        "sample_id": "rpi-session-test",
        "delivery_mode": "live",
        "timestamp": {
            "utc_ns": SOURCE_NS,
            "monotonic_ns": 123456789,
            "timestamp_source": "system",
        },
        "position": {
            "lat": -12.0794,
            "lon": -77.0724,
            "alt_m": 90.4,
            "speed_mps": 0.01,
            "heading_deg": 0.0,
            "source": "zed_f9r",
            "method": "direct",
            "quality": {
                "valid": True,
                "fix_type": 3,
                "num_sv": 19,
                "h_acc_m": 1.4,
                "hdop": 0.8,
            },
        },
        "icm20948": {
            "available": True,
            "temp_c": 31.5,
            "accel_mps2": {"x": 0.1, "y": -0.2, "z": 9.8},
            "accel_g": {"x": 0.01, "y": -0.02, "z": 1.0},
            "gyro_dps": {"x": 0.0, "y": 0.0, "z": 0.01},
            "window": {
                "accel_z_mean": 1.0,
                "accel_z_rms": 1.01,
                "accel_z_peak": 1.04,
                "accel_z_peak_to_peak": 0.08,
                "window_s": 2.0,
                "window_samples": 200,
            },
        },
    }


class FakeTelemetryStore:
    enabled = True

    def __init__(self):
        self.history_calls = []
        self.summary_session_ids = []

    async def history(
        self,
        measurement,
        *,
        from_ns=None,
        to_ns=None,
        limit=500,
        session_id=None,
    ):
        self.history_calls.append(
            {
                "measurement": measurement,
                "from_ns": from_ns,
                "to_ns": to_ns,
                "limit": limit,
                "session_id": session_id,
            }
        )
        tags = {"session_id": session_id} if session_id else {}
        return [
            {
                "source_utc_ns": SOURCE_NS,
                "measurement": measurement,
                "tags": tags,
                "fields": {"lat": -12.0794},
            }
        ]

    async def session_summary(self, session_id):
        self.summary_session_ids.append(session_id)
        return {
            measurement: {
                "count": 2,
                "first_utc_ns": 1000,
                "last_utc_ns": 2000,
            }
            for measurement in (
                "gnss",
                "imu",
                "vibration",
                "system_latency",
            )
        }

    async def health(self):
        return {"enabled": True, "health": {"status": "pass"}}

    async def bucket_info(self):
        return {"name": "train_telemetry"}

    async def counts(self):
        return {"gnss": 1}


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="agx-session-test-")
        self.previous_root = os.environ.get("AGX_MEDIA_ROOT")
        self.previous_db = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_ROOT"] = self.root
        self.db = Path(self.root) / "catalog.db"
        os.environ["AGX_MEDIA_CATALOG_DB"] = str(self.db)
        self.store = SessionStore(self.db)
        self.events = EventStore(self.db)
        self.fake = FakeTelemetryStore()
        self.previous_store = app_module.app.state.telemetry_store
        app_module.app.state.telemetry_store = self.fake

    def tearDown(self):
        app_module.app.state.telemetry_store = self.previous_store
        if self.previous_root is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous_root
        if self.previous_db is None:
            os.environ.pop("AGX_MEDIA_CATALOG_DB", None)
        else:
            os.environ["AGX_MEDIA_CATALOG_DB"] = self.previous_db
        shutil.rmtree(self.root, ignore_errors=True)

    def request(self, method, url, **kwargs):
        async def scenario():
            transport = httpx.ASGITransport(app=app_module.app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://agx",
            ) as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(scenario())

    def create_session(self, name="Session A", **kwargs):
        response = self.request(
            "POST",
            "/api/v1/sessions",
            json={"name": name, **kwargs},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["session"]

    def start_session(self, session_id):
        response = self.request(
            "POST",
            f"/api/v1/sessions/{session_id}/start",
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["session"]


class SessionLifecycleTests(SessionTestCase):
    def test_create_start_stop_completed(self):
        session = self.create_session(
            description="prueba",
            display_name="Prueba A",
            metadata={"line": "L1"},
        )
        self.assertEqual(session["status"], "created")
        self.assertIsNone(session["started_at_utc_ns"])
        self.assertEqual(session["metadata"], {"line": "L1"})
        self.assertEqual(session["display_name"], "Prueba A")

        started = self.start_session(session["session_id"])
        self.assertEqual(started["status"], "active")
        self.assertIsNotNone(started["started_at_utc_ns"])

        response = self.request(
            "POST",
            f"/api/v1/sessions/{session['session_id']}/stop",
        )
        self.assertEqual(response.status_code, 200, response.text)
        stopped = response.json()["session"]
        self.assertEqual(stopped["status"], "completed")
        self.assertIsNotNone(stopped["ended_at_utc_ns"])
        self.assertGreaterEqual(
            stopped["ended_at_utc_ns"],
            stopped["started_at_utc_ns"],
        )

    def test_stop_accepts_stopped_status(self):
        session = self.create_session()
        self.start_session(session["session_id"])
        response = self.request(
            "POST",
            f"/api/v1/sessions/{session['session_id']}/stop",
            json={"status": "stopped"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["session"]["status"], "stopped")

    def test_abort_from_created_and_active(self):
        created = self.create_session("Created")
        response = self.request(
            "POST",
            f"/api/v1/sessions/{created['session_id']}/abort",
        )
        self.assertEqual(response.status_code, 200, response.text)
        aborted = response.json()["session"]
        self.assertEqual(aborted["status"], "aborted")
        self.assertIsNotNone(aborted["ended_at_utc_ns"])

        active = self.create_session("Active")
        self.start_session(active["session_id"])
        response = self.request(
            "POST",
            f"/api/v1/sessions/{active['session_id']}/abort",
            json={"reason": "fallo de prueba"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["session"]["status"], "aborted")
        events = self.events.list_events(
            session_id=active["session_id"],
            event_type="system",
        )
        self.assertTrue(
            any(
                event["metadata"].get("event") == "session_aborted"
                for event in events
            )
        )

    def test_only_one_active_session(self):
        first = self.create_session("First")
        second = self.create_session("Second")
        self.start_session(first["session_id"])

        response = self.request(
            "POST",
            f"/api/v1/sessions/{second['session_id']}/start",
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("activa", response.json()["detail"])

        response = self.request(
            "POST",
            f"/api/v1/sessions/{first['session_id']}/start",
        )
        self.assertEqual(response.status_code, 409)

    def test_invalid_transitions(self):
        session = self.create_session()
        response = self.request(
            "POST",
            f"/api/v1/sessions/{session['session_id']}/stop",
        )
        self.assertEqual(response.status_code, 409)

        self.start_session(session["session_id"])
        response = self.request(
            "POST",
            f"/api/v1/sessions/{session['session_id']}/abort",
        )
        self.assertEqual(response.status_code, 200)
        response = self.request(
            "POST",
            f"/api/v1/sessions/{session['session_id']}/stop",
        )
        self.assertEqual(response.status_code, 409)

    def test_active_and_list_endpoints(self):
        response = self.request("GET", "/api/v1/sessions/active")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["active_session_id"])

        session = self.create_session()
        self.start_session(session["session_id"])

        response = self.request("GET", "/api/v1/sessions/active")
        self.assertEqual(
            response.json()["active_session_id"],
            session["session_id"],
        )

        response = self.request(
            "GET",
            "/api/v1/sessions",
            params={"status": "active"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(
            response.json()["items"][0]["session_id"],
            session["session_id"],
        )

    def test_unknown_and_malformed_ids(self):
        response = self.request(
            "GET",
            "/api/v1/sessions/00000000-0000-4000-8000-000000000000",
        )
        self.assertEqual(response.status_code, 404)

        response = self.request("GET", "/api/v1/sessions/not-a-uuid")
        self.assertEqual(response.status_code, 400)

        response = self.request(
            "POST",
            "/api/v1/sessions/not-a-uuid/start",
        )
        self.assertEqual(response.status_code, 400)

    def test_create_validation(self):
        response = self.request("POST", "/api/v1/sessions", json={})
        self.assertEqual(response.status_code, 400)

        response = self.request(
            "POST",
            "/api/v1/sessions",
            json={"name": "x", "metadata": "no-es-objeto"},
        )
        self.assertEqual(response.status_code, 400)

        response = self.request(
            "POST",
            "/api/v1/sessions",
            json={"name": "x", "description": 42},
        )
        self.assertEqual(response.status_code, 400)


class VideoAssociationTests(SessionTestCase):
    def put_video(self, camera_id, filename, payload):
        return self.request(
            "PUT",
            f"/api/v1/storage/media/{camera_id}/{filename}",
            content=payload,
        )

    def test_video_without_session_is_null(self):
        response = self.put_video("cam1", "NOSESSION.MP4", b"video-a")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIsNone(body["session_id"])

        video = self.request(
            "GET",
            f"/api/v1/videos/{body['video_id']}",
        ).json()["video"]
        self.assertIsNone(video["session_id"])

    def test_video_is_associated_to_active_session(self):
        session = self.create_session()
        self.start_session(session["session_id"])

        response = self.put_video("cam2", "SESSION.MP4", b"video-b")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["session_id"], session["session_id"])

        listing = self.request(
            "GET",
            "/api/v1/videos",
            params={"session_id": session["session_id"]},
        )
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["count"], 1)
        self.assertEqual(
            listing.json()["items"][0]["video_id"],
            body["video_id"],
        )

    def test_duplicate_sha_associates_existing_null_video(self):
        first = self.put_video("cam1", "FIRST.MP4", b"same-content").json()
        self.assertIsNone(first["session_id"])

        session = self.create_session()
        self.start_session(session["session_id"])
        second = self.put_video("cam2", "SECOND.MP4", b"same-content").json()

        self.assertTrue(second["duplicate_sha"])
        self.assertEqual(second["video_id"], first["video_id"])
        self.assertEqual(second["session_id"], session["session_id"])

    def test_invalid_session_filter_is_rejected(self):
        response = self.request(
            "GET",
            "/api/v1/videos",
            params={"session_id": "not-a-uuid"},
        )
        self.assertEqual(response.status_code, 400)


class TelemetryAssociationTests(SessionTestCase):
    def test_points_get_session_tag_only_when_provided(self):
        without = build_points(make_sample())
        self.assertTrue(without)
        for point in without:
            self.assertNotIn("session_id", point.tags)

        session_id = "11111111-1111-4111-8111-111111111111"
        with_session = build_points(
            make_sample(),
            session_id=session_id,
        )
        self.assertTrue(with_session)
        for point in with_session:
            self.assertEqual(point.tags["session_id"], session_id)

    def test_dedupe_key_distinguishes_sessions(self):
        store = InfluxStore()
        first = store.prepare(make_sample(), session_id="session-a")
        self.assertTrue(first)
        store.commit(first)
        duplicate = store.prepare(make_sample(), session_id="session-a")
        self.assertEqual(duplicate, [])
        other = store.prepare(make_sample(), session_id="session-b")
        self.assertEqual(len(other), len(first))

    def test_history_flux_filters_by_session_server_side(self):
        session_id = "22222222-2222-4222-8222-222222222222"
        flux = _history_flux(
            "train_telemetry",
            "gnss",
            from_ns=1,
            to_ns=2,
            limit=10,
            session_id=session_id,
        )
        self.assertIn('r.session_id == "%s"' % session_id, flux)

        without = _history_flux(
            "train_telemetry",
            "gnss",
            from_ns=1,
            to_ns=2,
            limit=10,
        )
        self.assertNotIn("r.session_id", without)

    def test_history_api_forwards_session_filter(self):
        session_id = "33333333-3333-4333-8333-333333333333"
        response = self.request(
            "GET",
            "/api/v1/history/gnss",
            params={"session_id": session_id, "limit": 10},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["session_id"], session_id)
        self.assertEqual(
            self.fake.history_calls[-1]["session_id"],
            session_id,
        )

        response = self.request("GET", "/api/v1/history/gnss")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.fake.history_calls[-1]["session_id"])

    def test_history_rejects_malformed_session(self):
        response = self.request(
            "GET",
            "/api/v1/history/gnss",
            params={"session_id": "nope"},
        )
        self.assertEqual(response.status_code, 400)

    def test_session_summary_csv_parser(self):
        text = (
            ",result,table,count,first,last\n"
            ",_result,0,12,2026-11-02T01:00:00.000000001Z,"
            "2026-11-02T01:00:02.000000009Z\n"
        )
        parsed = _parse_session_summary_csv(text)
        self.assertEqual(parsed["count"], 12)
        self.assertEqual(parsed["first_utc_ns"], 1_793_581_200_000_000_001)
        self.assertEqual(parsed["last_utc_ns"], 1_793_581_202_000_000_009)


class EventTests(SessionTestCase):
    def test_manual_event_auto_associates_active_session(self):
        session = self.create_session()
        self.start_session(session["session_id"])

        response = self.request(
            "POST",
            "/api/v1/events",
            json={
                "event_type": "manual",
                "severity": "info",
                "latitude": -12.0794,
                "longitude": -77.0724,
                "metadata": {"note": "inicio de recorrido"},
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        event = response.json()["event"]
        self.assertEqual(event["session_id"], session["session_id"])
        self.assertEqual(event["event_type"], "manual")
        self.assertEqual(event["metadata"]["note"], "inicio de recorrido")

        fetched = self.request(
            "GET",
            f"/api/v1/events/{event['event_id']}",
        )
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json()["event"]["event_id"], event["event_id"])

    def test_event_filters(self):
        session = self.create_session()
        self.start_session(session["session_id"])
        base = 1_793_600_000_000_000_000
        for index, event_type in enumerate(("manual", "camera", "manual")):
            response = self.request(
                "POST",
                "/api/v1/events",
                json={
                    "session_id": session["session_id"],
                    "event_type": event_type,
                    "camera_id": "cam1" if index == 1 else "cam2",
                    "utc_ns": base + index * 10,
                },
            )
            self.assertEqual(response.status_code, 201, response.text)

        response = self.request(
            "GET",
            "/api/v1/events",
            params={
                "session_id": session["session_id"],
                "event_type": "manual",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 2)

        response = self.request(
            "GET",
            "/api/v1/events",
            params={"camera_id": "cam1"},
        )
        self.assertEqual(response.json()["count"], 1)

        response = self.request(
            "GET",
            "/api/v1/events",
            params={
                "from_ns": base + 5,
                "to_ns": base + 25,
                "limit": 10,
            },
        )
        self.assertEqual(response.json()["count"], 2)

    def test_event_validation(self):
        session = self.create_session()
        for payload in (
            {"event_type": "desconocido"},
            {"event_type": "manual", "session_id": "not-a-uuid"},
            {
                "event_type": "manual",
                "session_id": "00000000-0000-4000-8000-000000000000",
            },
            {"event_type": "manual", "video_id": "unknown"},
            {"event_type": "manual", "confidence": 2},
            {"event_type": "manual", "latitude": 100},
        ):
            with self.subTest(payload=payload):
                response = self.request(
                    "POST",
                    "/api/v1/events",
                    json=payload,
                )
                self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(session["status"], "created")

    def test_event_unknown_id(self):
        response = self.request(
            "GET",
            "/api/v1/events/00000000-0000-4000-8000-000000000000",
        )
        self.assertEqual(response.status_code, 404)
        response = self.request("GET", "/api/v1/events/nope")
        self.assertEqual(response.status_code, 400)


class SummaryTimelineTests(SessionTestCase):
    def test_summary_and_timeline_reconstruct_session(self):
        session = self.create_session("Run 1")
        session = self.start_session(session["session_id"])
        base = int(session["started_at_utc_ns"])

        catalog = MediaCatalog(self.db)
        video = catalog.upsert_video(
            camera_id="cam1",
            filename="RUN1.MP4",
            relative_path="cam1/RUN1.MP4",
            size_bytes=100,
            sha256="e" * 64,
            metadata={
                "start_utc_ns": base + 1_000,
                "end_utc_ns": base + 3_000,
                "duration_s": 2.0,
            },
            session_id=session["session_id"],
        )["video"]

        event = self.events.create(
            session_id=session["session_id"],
            event_type="manual",
            utc_ns=base + 2_000,
            camera_id="cam1",
            video_id=video["video_id"],
            severity="info",
        )

        summary_response = self.request(
            "GET",
            f"/api/v1/sessions/{session['session_id']}/summary",
        )
        self.assertEqual(summary_response.status_code, 200, summary_response.text)
        summary = summary_response.json()
        self.assertEqual(summary["session"]["session_id"], session["session_id"])
        self.assertEqual(summary["videos"]["count"], 1)
        self.assertEqual(summary["events"]["count"], 1)
        self.assertEqual(summary["events"]["by_type"]["manual"], 1)
        self.assertEqual(summary["telemetry"]["gnss"]["count"], 2)
        self.assertIn("imu", summary["telemetry"])
        self.assertIn("vibration", summary["telemetry"])
        self.assertEqual(
            self.fake.summary_session_ids[-1],
            session["session_id"],
        )
        self.assertLessEqual(summary["first_utc_ns"], base + 1_000)
        self.assertGreaterEqual(summary["last_utc_ns"], base + 3_000)

        self.request(
            "POST",
            f"/api/v1/sessions/{session['session_id']}/stop",
        )

        timeline_response = self.request(
            "GET",
            f"/api/v1/sessions/{session['session_id']}/timeline",
        )
        self.assertEqual(timeline_response.status_code, 200)
        timeline = timeline_response.json()
        kinds = [item["kind"] for item in timeline["items"]]
        self.assertEqual(
            kinds,
            [
                "session_start",
                "video_start",
                "event",
                "video_end",
                "session_stop",
            ],
        )
        event_item = next(
            item for item in timeline["items"] if item["kind"] == "event"
        )
        self.assertEqual(event_item["event_id"], event["event_id"])
        self.assertEqual(event_item["video_id"], video["video_id"])
        self.assertNotIn("telemetry", timeline)
        self.assertNotIn("samples", timeline)

    def test_summary_unknown_session(self):
        response = self.request(
            "GET",
            "/api/v1/sessions/00000000-0000-4000-8000-000000000000/summary",
        )
        self.assertEqual(response.status_code, 404)


class RestartRecoveryTests(SessionTestCase):
    def test_active_session_survives_recovery_without_duplication(self):
        session = self.create_session("Persistente")
        self.start_session(session["session_id"])

        recovered = self.store.recover_active_session()
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered["session_id"], session["session_id"])
        self.assertEqual(recovered["status"], "active")

        system_events = self.events.list_events(
            session_id=session["session_id"],
            event_type="system",
        )
        restarts = [
            event
            for event in system_events
            if event["metadata"].get("event") == "agx_restart"
        ]
        self.assertEqual(len(restarts), 1)
        self.assertFalse(restarts[0]["metadata"]["clean_shutdown"])

        second = self.create_session("Otra")
        with self.assertRaises(SessionConflict):
            self.store.start(second["session_id"])

        self.store.record_shutdown_event()
        recovered = self.store.recover_active_session()
        self.assertEqual(recovered["session_id"], session["session_id"])
        system_events = self.events.list_events(
            session_id=session["session_id"],
            event_type="system",
        )
        latest_restart = next(
            event
            for event in system_events
            if event["metadata"].get("event") == "agx_restart"
        )
        self.assertTrue(latest_restart["metadata"]["clean_shutdown"])

        active = self.store.list_sessions(status="active")
        self.assertEqual(len(active), 1)

    def test_no_active_session_recovery_is_noop(self):
        self.assertIsNone(self.store.recover_active_session())
        self.assertEqual(self.events.list_events(), [])


class MigrationTests(SessionTestCase):
    def test_legacy_catalog_is_migrated_without_losing_videos(self):
        legacy = Path(self.root) / "legacy.db"
        connection = sqlite3.connect(legacy)
        connection.executescript(
            """
            CREATE TABLE videos (
                video_id TEXT PRIMARY KEY,
                camera_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                relative_path TEXT NOT NULL UNIQUE,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL,
                start_utc_ns INTEGER,
                end_utc_ns INTEGER,
                duration_s REAL,
                width INTEGER,
                height INTEGER,
                fps REAL,
                codec TEXT,
                telemetry_processed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX idx_videos_sha256 ON videos(sha256);
            """
        )
        connection.execute(
            """
            INSERT INTO videos (
                video_id, camera_id, filename, relative_path, size_bytes,
                sha256, start_utc_ns, end_utc_ns, duration_s, created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-video-id",
                "cam1",
                "LEGACY.MP4",
                "cam1/LEGACY.MP4",
                123,
                "f" * 64,
                1000,
                2000,
                1.0,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
            ),
        )
        connection.commit()
        connection.close()

        migration_connection = sqlite3.connect(legacy)
        initialize_catalog(migration_connection)
        migration_connection.close()
        connection = sqlite3.connect(legacy)
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(videos)")
        }
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        row = connection.execute(
            "SELECT * FROM videos WHERE video_id = 'legacy-video-id'"
        ).fetchone()
        connection.close()

        self.assertIn("session_id", columns)
        self.assertIn("sessions", tables)
        self.assertIn("events", tables)
        self.assertIsNotNone(row)
        self.assertEqual(row[4], 123)
        self.assertEqual(row[5], "f" * 64)
        self.assertIsNone(row[16])
        self.assertEqual(integrity_check(str(legacy)), "ok")

    def test_fresh_catalog_has_expected_tables(self):
        initialize_catalog(sqlite3.connect(self.db))
        connection = sqlite3.connect(self.db)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        connection.close()
        self.assertTrue({"videos", "sessions", "events"} <= tables)
        self.assertEqual(integrity_check(str(self.db)), "ok")


class HealthTests(SessionTestCase):
    def test_health_reports_active_session_without_changing_ok(self):
        session = self.create_session()
        self.start_session(session["session_id"])

        with mock.patch.object(
            app_module.nx,
            "health",
            new=mock.AsyncMock(return_value={"ok": True}),
        ), mock.patch.object(
            app_module,
            "_mediamtx_health",
            new=mock.AsyncMock(return_value={"ok": True}),
        ):
            response = self.request("GET", "/health")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(
            payload["active_session_id"],
            session["session_id"],
        )
        self.assertEqual(payload["active_session_status"], "active")
        self.assertEqual(
            payload["session"]["active_session_id"],
            session["session_id"],
        )

    def test_health_ok_without_active_session(self):
        with mock.patch.object(
            app_module.nx,
            "health",
            new=mock.AsyncMock(return_value={"ok": True}),
        ), mock.patch.object(
            app_module,
            "_mediamtx_health",
            new=mock.AsyncMock(return_value={"ok": True}),
        ):
            response = self.request("GET", "/health")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["active_session_id"])


if __name__ == "__main__":
    unittest.main()
