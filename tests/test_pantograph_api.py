"""Tests de la fachada del worker del pantógrafo en el AGX Core.

El Core no procesa imagen: valida la cámara contra el catálogo permitido y
delega en el worker. Estos tests comprueban ese contrato, incluida la
rechazo de cualquier cámara que no esté en la allowlist.
"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import httpx

import services.agx_core.app as app_module
from services.agx_core.pantograph import PantographWorkerError

CATALOG_PAYLOAD = {
    "rtsp_base": "rtsp://127.0.0.1:8554",
    "cameras": {
        "cam1": {"mediamtx_path": "gopro_cam1", "enabled": True},
    },
}


class FakeWorkerClient:
    """Doble del cliente HTTP del worker."""

    def __init__(self, *, failing: bool = False, missing: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.start_requests: list[tuple[str, str | None, dict | None]] = []
        self.failing = failing
        self.missing = missing

    def _check(self):
        if self.missing:
            raise PantographWorkerError(
                "cámara no permitida: 'cam1'", status_code=404
            )
        if self.failing:
            raise PantographWorkerError(
                "el worker del pantógrafo no responde (ConnectError)"
            )

    async def status(self, camera_id: str) -> dict:
        self.calls.append(("status", camera_id))
        self._check()
        return {
            "ok": True,
            "camera_id": camera_id,
            "source_state": "streaming",
            "angle_state": "unavailable",
        }

    async def start(
        self,
        camera_id: str,
        *,
        source_file: str | None = None,
        calibration: dict | None = None,
    ) -> dict:
        self.calls.append(("start", camera_id))
        self.start_requests.append((camera_id, source_file, calibration))
        self._check()
        return {"ok": True, "camera_id": camera_id, "running": True}

    async def stop(self, camera_id: str) -> dict:
        self.calls.append(("stop", camera_id))
        self._check()
        return {"ok": True, "camera_id": camera_id, "running": False}

    async def stream_video_feed(self, camera_id: str):
        self.calls.append(("feed", camera_id))
        self._check()

        async def iterator():
            yield b"--pantographframe\r\nContent-Type: image/jpeg\r\n\r\nimagen\r\n"

        return iterator()


class PantographApiTests(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        catalog = Path(self._folder.name) / "pantograph.json"
        catalog.write_text(json.dumps(CATALOG_PAYLOAD), encoding="utf-8")

        self._previous_env = os.environ.get("PANTOGRAPH_CAMERAS_FILE")
        os.environ["PANTOGRAPH_CAMERAS_FILE"] = str(catalog)

        self._previous_db = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_CATALOG_DB"] = str(Path(self._folder.name) / "catalog.db")

        self._previous_factory = app_module._pantograph_worker_client
        self.worker = FakeWorkerClient()
        app_module._pantograph_worker_client = lambda: self.worker

    def tearDown(self):
        app_module._pantograph_worker_client = self._previous_factory

        if self._previous_env is None:
            os.environ.pop("PANTOGRAPH_CAMERAS_FILE", None)
        else:
            os.environ["PANTOGRAPH_CAMERAS_FILE"] = self._previous_env

        if self._previous_db is None:
            os.environ.pop("AGX_MEDIA_CATALOG_DB", None)
        else:
            os.environ["AGX_MEDIA_CATALOG_DB"] = self._previous_db

        self._folder.cleanup()

    def _client(self):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_module.app),
            base_url="http://agx",
        )

    def _get(self, path: str):
        async def run():
            async with self._client() as client:
                return await client.get(path)

        return asyncio.run(run())

    def _post(self, path: str, payload: dict | None = None):
        async def run():
            async with self._client() as client:
                return await client.post(path, json=payload)

        return asyncio.run(run())

    def _put(self, path: str, payload: dict):
        async def run():
            async with self._client() as client:
                return await client.put(path, json=payload)

        return asyncio.run(run())

    def test_allowed_camera_is_listed(self):
        response = self._get("/api/v1/pantograph/cameras")

        self.assertEqual(response.status_code, 200)
        cameras = response.json()["cameras"]
        self.assertEqual([camera["camera_id"] for camera in cameras], ["cam1"])

    def test_camera_outside_the_allowlist_is_rejected(self):
        response = self._get("/api/v1/pantograph/cam9/status")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.worker.calls, [])

    def test_start_outside_the_allowlist_is_rejected(self):
        response = self._post("/api/v1/pantograph/cam9/start")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.worker.calls, [])

    def test_status_is_proxied_to_the_worker(self):
        response = self._get("/api/v1/pantograph/cam1/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source_state"], "streaming")
        self.assertIn(("status", "cam1"), self.worker.calls)

    def test_start_and_stop_reach_the_worker(self):
        start = self._post("/api/v1/pantograph/cam1/start")
        stop = self._post("/api/v1/pantograph/cam1/stop")

        self.assertEqual(start.status_code, 200)
        self.assertEqual(stop.status_code, 200)
        self.assertIn(("start", "cam1"), self.worker.calls)
        self.assertIn(("stop", "cam1"), self.worker.calls)

    def test_video_feed_is_proxied_as_multipart(self):
        response = self._get("/api/v1/pantograph/cam1/video_feed")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.headers["content-type"].startswith("multipart/x-mixed-replace")
        )
        self.assertIn(b"imagen", response.content)

    def test_worker_failure_becomes_a_bad_gateway(self):
        self.worker.failing = True

        response = self._get("/api/v1/pantograph/cam1/status")

        self.assertEqual(response.status_code, 502)

    def test_camera_missing_in_the_worker_stays_a_not_found(self):
        self.worker.missing = True

        response = self._get("/api/v1/pantograph/cam1/status")

        self.assertEqual(response.status_code, 404)

    def test_start_without_a_body_stays_without_a_source(self):
        response = self._post("/api/v1/pantograph/cam1/start")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.worker.start_requests, [("cam1", None, None)])

    def test_start_forwards_the_source_file_to_the_worker(self):
        response = self._post(
            "/api/v1/pantograph/cam1/start",
            {"source_file": "/data/gopro/cam1/GX021085.MP4"},
        )

        self.assertEqual(response.status_code, 200)
        camera_id, source_file, _ = self.worker.start_requests[-1]
        self.assertEqual((camera_id, source_file), ("cam1", "/data/gopro/cam1/GX021085.MP4"))

    def test_calibration_starts_missing_and_is_stored(self):
        empty = self._get("/api/v1/pantograph/cam1/calibration")
        self.assertEqual(empty.status_code, 200)
        self.assertIsNone(empty.json()["calibration"])

        payload = {
            "schema_version": 1,
            "roi": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
            "work_axis": {
                "start": {"x": 0.2, "y": 0.5},
                "end": {"x": 0.8, "y": 0.5},
                "span_mm": 600,
            },
        }
        saved = self._put("/api/v1/pantograph/cam1/calibration", payload)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["calibration"]["camera_id"], "cam1")

        reloaded = self._get("/api/v1/pantograph/cam1/calibration")
        self.assertEqual(reloaded.json()["calibration"]["roi"]["x"], 0.1)

    def test_calibration_rejects_an_invalid_payload(self):
        bad = self._put(
            "/api/v1/pantograph/cam1/calibration",
            {"schema_version": 1, "roi": {"x": 5.0, "y": 0, "width": 1, "height": 1}},
        )

        self.assertEqual(bad.status_code, 422)


if __name__ == "__main__":
    unittest.main()
