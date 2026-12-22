"""Tests del catálogo SQLite, receptor de media, playback y recovery."""

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httpx

import services.agx_core.app as app_module
from services.agx_core.media_catalog import MediaCatalog, video_id_for_sha
from services.agx_core.media_indexer import STREAM_SOURCE, StreamArchiveIndexer
from services.agx_core.media_recovery import recover_media
from services.agx_core.media_storage import catalog_path, resolve_media_path


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_module.app),
        base_url="http://agx",
    )


def _put(camera_id, filename, payload, headers=None):
    async def scenario():
        async with _client() as client:
            return await client.put(
                f"/api/v1/storage/media/{camera_id}/{filename}",
                content=payload,
                headers=headers,
            )

    return asyncio.run(scenario())


class MediaCatalogTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="agx-catalog-test-")
        self.previous_root = os.environ.get("AGX_MEDIA_ROOT")
        self.previous_db = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_ROOT"] = self.root
        os.environ["AGX_MEDIA_CATALOG_DB"] = os.path.join(self.root, "catalog.db")
        self.catalog = MediaCatalog(catalog_path())

    def tearDown(self):
        if self.previous_root is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous_root
        if self.previous_db is None:
            os.environ.pop("AGX_MEDIA_CATALOG_DB", None)
        else:
            os.environ["AGX_MEDIA_CATALOG_DB"] = self.previous_db
        shutil.rmtree(self.root, ignore_errors=True)

    def test_insert_and_duplicate_sha_reuses_video_id(self):
        first = self.catalog.upsert_video(
            camera_id="cam1",
            filename="GX010001.MP4",
            relative_path="cam1/GX010001.MP4",
            size_bytes=1024,
            sha256="a" * 64,
            metadata={"start_utc_ns": 1000, "duration_s": 5.0},
        )
        second = self.catalog.upsert_video(
            camera_id="cam2",
            filename="GX010002.MP4",
            relative_path="cam2/GX010002.MP4",
            size_bytes=1024,
            sha256="a" * 64,
            metadata={"start_utc_ns": 1000, "duration_s": 5.0},
        )

        self.assertTrue(first["created"])
        self.assertFalse(first["duplicate_sha"])
        self.assertFalse(second["created"])
        self.assertTrue(second["duplicate_sha"])
        self.assertEqual(
            first["video"]["video_id"],
            second["video"]["video_id"],
        )
        self.assertEqual(self.catalog.count(), 1)
        self.assertEqual(
            first["video"]["video_id"],
            video_id_for_sha("a" * 64),
        )

    def test_same_path_with_new_content_updates_the_row(self):
        first = self.catalog.upsert_video(
            camera_id="cam1",
            filename="GX010001.MP4",
            relative_path="cam1/GX010001.MP4",
            size_bytes=100,
            sha256="b" * 64,
        )
        second = self.catalog.upsert_video(
            camera_id="cam1",
            filename="GX010001.MP4",
            relative_path="cam1/GX010001.MP4",
            size_bytes=200,
            sha256="c" * 64,
        )

        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(self.catalog.count(), 1)
        stored = self.catalog.get_video(first["video"]["video_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["sha256"], "c" * 64)
        self.assertEqual(stored["size_bytes"], 200)

    def test_source_defaults_to_native_and_is_updated(self):
        native = self.catalog.upsert_video(
            camera_id="cam1",
            filename="GX010001.MP4",
            relative_path="cam1/GX010001.MP4",
            size_bytes=1,
            sha256="d" * 64,
        )
        stream = self.catalog.upsert_video(
            camera_id="cam1",
            filename="2026-12-03_17-48-10-301056.mp4",
            relative_path="cam1/stream/2026-12-03_17-48-10-301056.mp4",
            size_bytes=2,
            sha256="e" * 64,
            source=STREAM_SOURCE,
        )

        self.assertEqual(native["video"]["source"], "gopro_native")
        self.assertEqual(stream["video"]["source"], STREAM_SOURCE)

    def test_capture_label_matches_its_source_and_capture_window(self):
        self.catalog.begin_capture_label(
            camera_id="cam1",
            source="gopro_native",
            title="Pantograph inspection",
            started_at_utc_ns=1_000,
        )
        self.catalog.end_capture_label(
            camera_id="cam1",
            source="gopro_native",
            ended_at_utc_ns=2_000,
        )

        self.assertEqual(
            self.catalog.capture_title_for(
                camera_id="cam1",
                source="gopro_native",
                captured_at_utc_ns=1_500,
            ),
            "Pantograph inspection",
        )
        self.assertIsNone(
            self.catalog.capture_title_for(
                camera_id="cam1",
                source=STREAM_SOURCE,
                captured_at_utc_ns=1_500,
            )
        )

    def test_source_migration_keeps_native_rows(self):
        legacy_path = Path(self.root) / "legacy.db"
        connection = sqlite3.connect(legacy_path)
        connection.execute(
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
                session_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO videos (
                video_id, camera_id, filename, relative_path, size_bytes,
                sha256, telemetry_processed, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                "legacy-video-id",
                "cam1",
                "GX010001.MP4",
                "cam1/GX010001.MP4",
                10,
                "2" * 64,
                "2026-01-01T00:00:00.000000Z",
                "2026-01-01T00:00:00.000000Z",
            ),
        )
        connection.commit()
        connection.close()

        legacy_catalog = MediaCatalog(legacy_path)
        legacy_catalog.upsert_video(
            camera_id="cam2",
            filename="GX010002.MP4",
            relative_path="cam2/GX010002.MP4",
            size_bytes=20,
            sha256="3" * 64,
        )

        legacy = legacy_catalog.get_video("legacy-video-id")
        self.assertIsNotNone(legacy)
        self.assertEqual(legacy["source"], "gopro_native")
        self.assertEqual(legacy["relative_path"], "cam1/GX010001.MP4")
        self.assertEqual(legacy["size_bytes"], 10)
        self.assertEqual(legacy_catalog.count(), 2)

    def test_prune_missing_stream_paths_keeps_native_rows(self):
        self.catalog.upsert_video(
            camera_id="cam1",
            filename="GX010001.MP4",
            relative_path="cam1/GX010001.MP4",
            size_bytes=1,
            sha256="f" * 64,
        )
        self.catalog.upsert_video(
            camera_id="cam1",
            filename="segment.mp4",
            relative_path="cam1/stream/segment.mp4",
            size_bytes=1,
            sha256="1" * 64,
            source=STREAM_SOURCE,
        )

        pruned = self.catalog.prune_missing_paths(
            source=STREAM_SOURCE,
            existing_relative_paths=set(),
        )

        self.assertEqual(pruned, 1)
        self.assertEqual(self.catalog.count(), 1)

    def test_list_filters_and_orders_by_time(self):
        for camera_id, name, start in (
            ("cam1", "old.MP4", 1000),
            ("cam2", "mid.MP4", 2000),
            ("cam1", "new.MP4", 3000),
        ):
            self.catalog.upsert_video(
                camera_id=camera_id,
                filename=name,
                relative_path=f"{camera_id}/{name}",
                size_bytes=1,
                sha256=hashlib.sha256(name.encode()).hexdigest(),
                metadata={"start_utc_ns": start},
            )

        cam1 = self.catalog.list_videos(camera_id="cam1", limit=10)
        self.assertEqual([row["filename"] for row in cam1], ["new.MP4", "old.MP4"])

        limited = self.catalog.list_videos(camera_id="cam1", limit=1)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["filename"], "new.MP4")

        window = self.catalog.list_videos(from_ns=1500, to_ns=2500)
        self.assertEqual([row["filename"] for row in window], ["mid.MP4"])

    def test_health_reports_missing_database(self):
        health = self.catalog.health()
        self.assertTrue(health["ok"])
        self.assertFalse(health["exists"])
        self.assertEqual(health["videos"], 0)


class VideoApiTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agx-video-api-test-"))
        self.previous_root = os.environ.get("AGX_MEDIA_ROOT")
        self.previous_db = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_ROOT"] = str(self.root)
        os.environ["AGX_MEDIA_CATALOG_DB"] = str(self.root / "catalog.db")
        self.catalog = MediaCatalog(catalog_path())
        self.payload = bytes(range(256)) * 1024

    def tearDown(self):
        if self.previous_root is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous_root
        if self.previous_db is None:
            os.environ.pop("AGX_MEDIA_CATALOG_DB", None)
        else:
            os.environ["AGX_MEDIA_CATALOG_DB"] = self.previous_db
        shutil.rmtree(self.root, ignore_errors=True)

    def test_receiver_stores_atomically_and_registers_catalog(self):
        response = _put("cam1", "GX010001.MP4", self.payload)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        final = self.root / "cam1" / "GX010001.MP4"

        self.assertTrue(final.is_file())
        self.assertFalse((self.root / "cam1" / "GX010001.MP4.part").exists())
        self.assertEqual(final.read_bytes(), self.payload)
        self.assertEqual(body["sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(body["size_bytes"], len(self.payload))
        self.assertEqual(body["relative_path"], "cam1/GX010001.MP4")
        self.assertFalse(body["duplicate_sha"])
        self.assertIn("metadata", body)

        stored = self.catalog.get_video(body["video_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["relative_path"], "cam1/GX010001.MP4")
        self.assertEqual(stored["sha256"], body["sha256"])

    def test_receiver_does_not_duplicate_same_sha(self):
        first = _put("cam1", "GX010001.MP4", self.payload)
        second = _put("cam2", "copy.MP4", self.payload)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertFalse(first.json()["duplicate_sha"])
        self.assertTrue(second.json()["duplicate_sha"])
        self.assertEqual(
            first.json()["video_id"],
            second.json()["video_id"],
        )
        self.assertEqual(self.catalog.count(), 1)

    def test_receiver_assigns_capture_title_and_gopro_timestamp(self):
        captured_at = "2026-12-22T15:30:00Z"
        captured_at_ns = int(
            datetime(2026, 12, 22, 15, 30, tzinfo=timezone.utc).timestamp()
            * 1_000_000_000
        )
        self.catalog.begin_capture_label(
            camera_id="cam1",
            source="gopro_native",
            title="Pantograph inspection",
            started_at_utc_ns=captured_at_ns - 10_000_000_000,
        )
        self.catalog.end_capture_label(
            camera_id="cam1",
            source="gopro_native",
            ended_at_utc_ns=captured_at_ns + 10_000_000_000,
        )

        response = _put(
            "cam1",
            "GX010002.MP4",
            self.payload,
            headers={"X-GoPro-Created-At": captured_at},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["title"], "Pantograph inspection")
        self.assertEqual(body["metadata"]["start_utc_ns"], captured_at_ns)
        stored = self.catalog.get_video(body["video_id"])
        self.assertEqual(stored["title"], "Pantograph inspection")
        self.assertEqual(stored["start_utc_ns"], captured_at_ns)

    def test_video_list_detail_and_playback_url_are_relative(self):
        received = _put("cam1", "GX010001.MP4", self.payload).json()
        video_id = received["video_id"]

        async def scenario():
            async with _client() as client:
                listing = await client.get("/api/v1/videos")
                detail = await client.get(f"/api/v1/videos/{video_id}")
                stream = await client.get(f"/api/v1/videos/{video_id}/stream")
                return listing, detail, stream

        listing, detail, stream = asyncio.run(scenario())

        self.assertEqual(listing.status_code, 200)
        items = listing.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["video_id"], video_id)
        self.assertEqual(
            items[0]["playback_url"],
            f"/api/v1/videos/{video_id}/stream",
        )
        self.assertNotIn(str(self.root), json.dumps(listing.json()))

        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["video"]["video_id"], video_id)
        self.assertNotIn(str(self.root), json.dumps(detail.json()))

        self.assertEqual(stream.status_code, 200)
        self.assertEqual(stream.content, self.payload)
        self.assertEqual(stream.headers["accept-ranges"], "bytes")

    def test_stream_supports_byte_ranges(self):
        received = _put("cam1", "GX010001.MP4", self.payload).json()
        video_id = received["video_id"]
        url = f"/api/v1/videos/{video_id}/stream"

        async def scenario():
            async with _client() as client:
                ranged = await client.get(url, headers={"Range": "bytes=10-19"})
                suffix = await client.get(url, headers={"Range": "bytes=-10"})
                invalid = await client.get(
                    url,
                    headers={"Range": "bytes=999999999-"},
                )
                return ranged, suffix, invalid

        ranged, suffix, invalid = asyncio.run(scenario())

        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(ranged.content, self.payload[10:20])
        self.assertEqual(
            ranged.headers["content-range"],
            f"bytes 10-19/{len(self.payload)}",
        )
        self.assertEqual(suffix.status_code, 206)
        self.assertEqual(suffix.content, self.payload[-10:])
        self.assertEqual(invalid.status_code, 416)

    def test_invalid_video_id_returns_404(self):
        async def scenario():
            async with _client() as client:
                detail = await client.get("/api/v1/videos/not-a-video-id")
                stream = await client.get("/api/v1/videos/not-a-video-id/stream")
                return detail, stream

        detail, stream = asyncio.run(scenario())
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(stream.status_code, 404)

    def test_media_root_confinement_rejects_traversal_and_symlinks(self):
        with self.assertRaises(ValueError):
            resolve_media_path("../escape.MP4")
        with self.assertRaises(ValueError):
            resolve_media_path(str(self.root / "cam1" / "absolute.MP4"))

        outside = tempfile.NamedTemporaryFile(
            prefix="agx-outside-",
            suffix=".MP4",
            delete=False,
        )
        outside.write(self.payload)
        outside.close()
        self.addCleanup(lambda: os.unlink(outside.name))

        link_dir = self.root / "cam1"
        link_dir.mkdir(parents=True, exist_ok=True)
        link = link_dir / "link.MP4"
        try:
            os.symlink(outside.name, link)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege is unavailable")
            raise

        self.catalog.upsert_video(
            camera_id="cam1",
            filename="link.MP4",
            relative_path="cam1/link.MP4",
            size_bytes=len(self.payload),
            sha256=hashlib.sha256(self.payload).hexdigest(),
        )

        stored = self.catalog.list_videos(limit=1)[0]
        response = asyncio.run(scenario_with_id(stored["video_id"]))
        self.assertEqual(response.status_code, 404)

    def test_recovery_registers_existing_mp4_without_deleting(self):
        dated = self.root / "cam1" / "2026-10-31" / "GX010001.MP4"
        flat = self.root / "cam2" / "GX010002.MP4"
        dated.parent.mkdir(parents=True, exist_ok=True)
        flat.parent.mkdir(parents=True, exist_ok=True)
        dated.write_bytes(b"dated-video")
        flat.write_bytes(b"flat-video")
        (self.root / "cam1" / "notes.txt").write_text("no es video")

        recovery_catalog = MediaCatalog(self.root / "recovery.db")
        first = recover_media(self.root, recovery_catalog)
        second = recover_media(self.root, recovery_catalog)

        self.assertEqual(first["scanned"], 2)
        self.assertEqual(first["registered"], 2)
        self.assertEqual(second["registered"], 0)
        self.assertEqual(second["already_catalogued"], 2)
        self.assertEqual(recovery_catalog.count(), 2)
        self.assertTrue(dated.is_file())
        self.assertTrue(flat.is_file())

    def test_recovery_does_not_register_stream_segments(self):
        segment = self.root / "cam1" / "stream" / "2026-12-03_17-48-10-301056.mp4"
        native = self.root / "cam1" / "GX010001.MP4"
        segment.parent.mkdir(parents=True)
        segment.write_bytes(b"mediamtx-segment")
        native.write_bytes(b"native-video")

        recovery_catalog = MediaCatalog(self.root / "recovery.db")
        result = recover_media(self.root, recovery_catalog)

        self.assertEqual(result["scanned"], 1)
        self.assertEqual(result["registered"], 1)
        rows = recovery_catalog.list_videos(limit=10)
        self.assertEqual(
            [row["relative_path"] for row in rows],
            ["cam1/GX010001.MP4"],
        )
        self.assertEqual(rows[0]["source"], "gopro_native")

    def test_video_list_filters_and_validation(self):
        for camera_id, name, start in (
            ("cam1", "old.MP4", 1000),
            ("cam1", "new.MP4", 3000),
            ("cam2", "mid.MP4", 2000),
        ):
            self.catalog.upsert_video(
                camera_id=camera_id,
                filename=name,
                relative_path=f"{camera_id}/{name}",
                size_bytes=1,
                sha256=hashlib.sha256(name.encode()).hexdigest(),
                metadata={"start_utc_ns": start},
            )

        async def scenario():
            async with _client() as client:
                cam1 = await client.get(
                    "/api/v1/videos",
                    params={"camera_id": "cam1", "limit": 1},
                )
                window = await client.get(
                    "/api/v1/videos",
                    params={"from_ns": 1500, "to_ns": 2500},
                )
                bad_camera = await client.get(
                    "/api/v1/videos",
                    params={"camera_id": "cam 1"},
                )
                bad_range = await client.get(
                    "/api/v1/videos",
                    params={"from_ns": 3000, "to_ns": 1000},
                )
                return cam1, window, bad_camera, bad_range

        cam1, window, bad_camera, bad_range = asyncio.run(scenario())

        self.assertEqual(cam1.status_code, 200)
        self.assertEqual(cam1.json()["count"], 1)
        self.assertEqual(cam1.json()["items"][0]["filename"], "new.MP4")

        self.assertEqual(window.status_code, 200)
        self.assertEqual(window.json()["count"], 1)
        self.assertEqual(window.json()["items"][0]["filename"], "mid.MP4")

        self.assertEqual(bad_camera.status_code, 400)
        self.assertEqual(bad_range.status_code, 400)


class StreamArchiveIndexerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agx-stream-index-test-"))
        self.catalog = MediaCatalog(self.root / "catalog.db")
        self.segment = (
            self.root
            / "cam1"
            / "stream"
            / "2026-12-03_17-48-10-301056.mp4"
        )
        self.segment.parent.mkdir(parents=True)
        self.segment.write_bytes(b"stable-stream-segment")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _indexer(self):
        return StreamArchiveIndexer(
            self.catalog,
            root=self.root,
            prober=lambda _: {
                "duration_s": 48.6,
                "width": 1280,
                "height": 720,
                "fps": 30000 / 1001,
                "codec": "h264",
            },
        )

    def test_indexes_only_after_segment_is_stable(self):
        indexer = self._indexer()

        first = indexer.scan()
        second = indexer.scan()

        self.assertEqual(first["indexed"], 0)
        self.assertEqual(first["waiting_for_stability"], 1)
        self.assertEqual(second["indexed"], 1)
        row = self.catalog.list_videos(limit=1)[0]
        self.assertEqual(row["source"], STREAM_SOURCE)
        self.assertEqual(
            row["relative_path"],
            "cam1/stream/2026-12-03_17-48-10-301056.mp4",
        )
        self.assertIsNotNone(row["start_utc_ns"])
        self.assertGreater(row["end_utc_ns"], row["start_utc_ns"])

    def test_growing_segment_is_never_indexed(self):
        indexer = self._indexer()

        indexer.scan()
        self.segment.write_bytes(b"stable-stream-segment-and-more-bytes")
        growing = indexer.scan()

        self.assertEqual(growing["indexed"], 0)
        self.assertEqual(growing["waiting_for_stability"], 1)
        self.assertEqual(self.catalog.count(), 0)

        stable = indexer.scan()

        self.assertEqual(stable["indexed"], 1)
        self.assertEqual(self.catalog.count(), 1)

    def test_utc_metadata_comes_from_the_segment_filename(self):
        indexer = self._indexer()
        indexer.scan()
        indexer.scan()

        row = self.catalog.list_videos(limit=1)[0]
        expected_start = int(
            datetime(
                2026,
                12,
                3,
                17,
                48,
                10,
                301056,
                tzinfo=timezone.utc,
            ).timestamp()
            * 1_000_000_000
        )

        self.assertEqual(row["start_utc_ns"], expected_start)
        self.assertEqual(
            row["end_utc_ns"],
            expected_start + int(48.6 * 1_000_000_000),
        )
        self.assertEqual(row["duration_s"], 48.6)
        self.assertEqual(row["width"], 1280)
        self.assertEqual(row["height"], 720)
        self.assertEqual(row["codec"], "h264")
        self.assertEqual(row["telemetry_processed"], 0)
        self.assertEqual(row["size_bytes"], len(b"stable-stream-segment"))
        self.assertEqual(
            row["sha256"],
            hashlib.sha256(b"stable-stream-segment").hexdigest(),
        )

    def test_stream_segment_inherits_active_capture_title(self):
        expected_start = int(
            datetime(
                2026,
                12,
                3,
                17,
                48,
                10,
                301056,
                tzinfo=timezone.utc,
            ).timestamp()
            * 1_000_000_000
        )
        self.catalog.begin_capture_label(
            camera_id="cam1",
            source=STREAM_SOURCE,
            title="Live pantograph",
            started_at_utc_ns=expected_start - 1,
        )

        indexer = self._indexer()
        indexer.scan()
        indexer.scan()

        self.assertEqual(
            self.catalog.list_videos(limit=1)[0]["title"],
            "Live pantograph",
        )

    def test_prunes_catalog_row_after_segment_disappears(self):
        indexer = self._indexer()
        indexer.scan()
        indexer.scan()
        self.segment.unlink()

        result = indexer.scan()

        self.assertEqual(result["pruned"], 1)
        self.assertEqual(self.catalog.count(), 0)

    def test_prune_keeps_native_rows(self):
        self.catalog.upsert_video(
            camera_id="cam1",
            filename="GX010001.MP4",
            relative_path="cam1/GX010001.MP4",
            size_bytes=1,
            sha256="4" * 64,
        )
        indexer = self._indexer()
        indexer.scan()
        indexer.scan()

        result = indexer.scan()

        self.assertEqual(result["pruned"], 0)
        self.assertEqual(self.catalog.count(), 2)


class StreamVideoApiTests(unittest.TestCase):
    """El catálogo expone los segmentos de MediaMTX como videos de la API."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agx-stream-api-test-"))
        self.previous_root = os.environ.get("AGX_MEDIA_ROOT")
        self.previous_db = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_ROOT"] = str(self.root)
        os.environ["AGX_MEDIA_CATALOG_DB"] = str(self.root / "catalog.db")
        self.catalog = MediaCatalog(catalog_path())
        self.payload = bytes(range(256)) * 64
        self.segment = (
            self.root
            / "cam1"
            / "stream"
            / "2026-12-03_17-48-10-301056.mp4"
        )
        self.segment.parent.mkdir(parents=True)
        self.segment.write_bytes(self.payload)

        indexer = StreamArchiveIndexer(
            self.catalog,
            root=self.root,
            prober=lambda _: {
                "duration_s": 48.6,
                "width": 1280,
                "height": 720,
                "fps": 30000 / 1001,
                "codec": "h264",
            },
        )
        indexer.scan()
        indexer.scan()

    def tearDown(self):
        if self.previous_root is None:
            os.environ.pop("AGX_MEDIA_ROOT", None)
        else:
            os.environ["AGX_MEDIA_ROOT"] = self.previous_root
        if self.previous_db is None:
            os.environ.pop("AGX_MEDIA_CATALOG_DB", None)
        else:
            os.environ["AGX_MEDIA_CATALOG_DB"] = self.previous_db
        shutil.rmtree(self.root, ignore_errors=True)

    def test_stream_video_is_listed_with_source_and_supports_ranges(self):
        async def scenario():
            async with _client() as client:
                listing = await client.get("/api/v1/videos")
                detail = await client.get("/api/v1/videos")
                return listing, detail

        listing, _ = asyncio.run(scenario())

        self.assertEqual(listing.status_code, 200)
        items = listing.json()["items"]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["source"], STREAM_SOURCE)
        self.assertEqual(item["camera_id"], "cam1")
        self.assertEqual(
            item["relative_path"],
            "cam1/stream/2026-12-03_17-48-10-301056.mp4",
        )
        self.assertFalse(item["telemetry_processed"])
        self.assertEqual(
            item["playback_url"],
            f"/api/v1/videos/{item['video_id']}/stream",
        )
        self.assertNotIn(str(self.root), json.dumps(listing.json()))

    def test_stream_video_supports_byte_ranges(self):
        video_id = self.catalog.list_videos(limit=1)[0]["video_id"]
        url = f"/api/v1/videos/{video_id}/stream"

        async def scenario():
            async with _client() as client:
                full = await client.get(url)
                ranged = await client.get(url, headers={"Range": "bytes=10-19"})
                return full, ranged

        full, ranged = asyncio.run(scenario())

        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.content, self.payload)
        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(ranged.content, self.payload[10:20])
        self.assertEqual(
            ranged.headers["content-range"],
            f"bytes 10-19/{len(self.payload)}",
        )


def scenario_with_id(video_id):
    async def scenario():
        async with _client() as client:
            return await client.get(f"/api/v1/videos/{video_id}/stream")

    return scenario()


if __name__ == "__main__":
    unittest.main()
