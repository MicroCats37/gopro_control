"""Tests de la façade de cámaras AGX -> NX y del health enriquecido."""

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import httpx

import services.agx_core.app as app_module

DESCRIPTOR_CAM1 = {
    "camera_id": "cam1",
    "enabled": True,
    "model": "HERO10 Black",
    "serial": "678504",
    "connected": True,
    "recording": False,
    "streaming": True,
    "stream": {"mediamtx_path": "gopro_cam1"},
}

DESCRIPTOR_CAM2 = {
    "camera_id": "cam2",
    "enabled": True,
    "model": "HERO10 Black",
    "serial": "035100",
    "connected": True,
    "recording": True,
    "streaming": False,
    "stream": {"mediamtx_path": "gopro_cam2"},
}


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_module.app),
        base_url="http://agx",
    )


def _http_error(status_code, detail):
    request = httpx.Request("GET", "http://10.42.0.133:8001/api/v1/cameras")
    response = httpx.Response(
        status_code,
        json={"detail": detail},
        request=request,
    )
    return httpx.HTTPStatusError(
        "downstream error",
        request=request,
        response=response,
    )


class FacadeProxyTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="agx-facade-test-")
        self.previous_root = os.environ.get("AGX_MEDIA_ROOT")
        self.previous_db = os.environ.get("AGX_MEDIA_CATALOG_DB")
        os.environ["AGX_MEDIA_ROOT"] = self.root
        os.environ["AGX_MEDIA_CATALOG_DB"] = os.path.join(self.root, "catalog.db")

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

    def test_nx_unavailable_maps_to_502_without_leaking_address(self):
        error = httpx.ConnectError("connection refused: http://10.42.0.133:8001")

        async def scenario():
            with mock.patch.object(
                app_module.nx,
                "request",
                new=mock.AsyncMock(side_effect=error),
            ):
                async with _client() as client:
                    return await client.get("/api/v1/cameras")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 502)
        self.assertNotIn("10.42.0.133", response.text)
        self.assertIn("<nx-gateway>", response.json()["detail"])

    def test_downstream_status_and_detail_are_preserved(self):
        cases = [
            (400, "configuración inválida"),
            (404, "Cámara desconocida: cam9"),
            (409, "No se puede cambiar settings mientras graba"),
            (503, "MediaMTX no disponible"),
        ]

        async def scenario(status_code, detail):
            error = _http_error(status_code, detail)
            with mock.patch.object(
                app_module.nx,
                "request",
                new=mock.AsyncMock(side_effect=error),
            ):
                async with _client() as client:
                    return await client.get("/api/v1/cameras/cam1/state")

        for status_code, detail in cases:
            with self.subTest(status_code=status_code):
                response = asyncio.run(scenario(status_code, detail))
                self.assertEqual(response.status_code, status_code)
                self.assertEqual(response.json()["detail"], detail)

    def test_settings_put_forwards_body(self):
        fake = mock.AsyncMock(return_value={"ok": True, "config": {}})

        async def scenario():
            async with _client() as client:
                return await client.put(
                    "/api/v1/cameras/cam1/settings/video",
                    json={"fps": 60},
                )

        with mock.patch.object(app_module.nx, "request", new=fake):
            response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 200)
        fake.assert_awaited_once_with(
            "PUT",
            "/api/v1/cameras/cam1/settings/video",
            params=None,
            json_body={"fps": 60},
            timeout=15.0,
        )

    def test_presets_forward_without_body_and_reject_config_body(self):
        fake = mock.AsyncMock(return_value={"ok": True, "preset": "stream"})

        async def scenario():
            async with _client() as client:
                success = await client.post("/api/v1/cameras/cam1/presets/stream")
                rejected = await client.post(
                    "/api/v1/cameras/cam1/presets/recording",
                    json={"fps": 60},
                )
                return success, rejected

        with mock.patch.object(app_module.nx, "request", new=fake):
            success, rejected = asyncio.run(scenario())

        self.assertEqual(success.status_code, 200)
        self.assertEqual(rejected.status_code, 400)
        fake.assert_awaited_once_with(
            "POST",
            "/api/v1/cameras/cam1/presets/stream",
            params=None,
            json_body=None,
            timeout=45.0,
        )

    def test_start_and_preset_routes_use_long_timeout_only(self):
        fake = mock.AsyncMock(return_value={"ok": True})

        async def scenario():
            async with _client() as client:
                return await asyncio.gather(
                    client.post("/api/v1/cameras/record/start"),
                    client.post("/api/v1/cameras/cam1/record/start"),
                    client.post("/api/v1/cameras/cam1/stream/start"),
                    client.post("/api/v1/cameras/cam1/presets/recording"),
                    client.post("/api/v1/cameras/cam1/presets/recording/4k120"),
                    client.get("/api/v1/cameras/cam1/state"),
                    client.post("/api/v1/cameras/cam1/stream/stop"),
                )

        with mock.patch.object(app_module.nx, "request", new=fake):
            responses = asyncio.run(scenario())

        self.assertTrue(all(response.status_code == 200 for response in responses))
        timeouts = [call.kwargs["timeout"] for call in fake.await_args_list]
        self.assertEqual(timeouts[:5], [45.0] * 5)
        self.assertEqual(timeouts[5:], [15.0, 15.0])

    def test_preset_proxy_preserves_camera_rejection_details(self):
        detail = {
            "error": "preset_rejected",
            "preset": "recording/4k120",
            "setting": "fps",
            "supported_options": [{"id": 8, "display_name": "NUM_30_0"}],
        }

        async def scenario():
            with mock.patch.object(
                app_module.nx,
                "request",
                new=mock.AsyncMock(side_effect=_http_error(409, detail)),
            ):
                async with _client() as client:
                    return await client.post(
                        "/api/v1/cameras/cam1/presets/recording/4k120"
                    )

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], detail)

    def test_media_query_and_transfer_are_forwarded(self):
        fake = mock.AsyncMock(return_value={"ok": True})

        async def scenario():
            async with _client() as client:
                listing = await client.get(
                    "/api/v1/cameras/cam1/media",
                    params={"type": "video"},
                )
                info = await client.get(
                    "/api/v1/cameras/cam1/media/info",
                    params={"path": "100GOPRO/GX010673.MP4"},
                )
                transfer = await client.post(
                    "/api/v1/cameras/cam1/media/transfer",
                    json={"path": "100GOPRO/GX010673.MP4"},
                )
                return listing, info, transfer

        with mock.patch.object(app_module.nx, "request", new=fake):
            listing, info, transfer = asyncio.run(scenario())

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(info.status_code, 200)
        self.assertEqual(transfer.status_code, 200)
        calls = fake.await_args_list
        self.assertEqual(calls[0].args[0], "GET")
        self.assertEqual(calls[0].kwargs["params"], {"type": "video"})
        self.assertEqual(
            calls[1].kwargs["params"],
            {"path": "100GOPRO/GX010673.MP4"},
        )
        self.assertEqual(calls[2].args[0], "POST")
        self.assertEqual(
            calls[2].kwargs["json_body"],
            {"path": "100GOPRO/GX010673.MP4"},
        )

    def test_invalid_camera_id_is_rejected_before_proxying(self):
        fake = mock.AsyncMock(return_value={"ok": True})

        async def scenario():
            async with _client() as client:
                return await client.get("/api/v1/cameras/cam%201/media")

        with mock.patch.object(app_module.nx, "request", new=fake):
            response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 400)
        fake.assert_not_awaited()

    def test_enriched_cameras_uses_real_queries_and_nulls_failures(self):
        async def fake_request(method, path, **kwargs):
            if path == "/api/v1/cameras":
                return [DESCRIPTOR_CAM1, DESCRIPTOR_CAM2]
            if path == "/api/v1/cameras/cam1/state":
                return {"connected": True, "recording": True}
            if path == "/api/v1/cameras/cam1/battery":
                return {"battery_percent": 87, "charging": False}
            if path == "/api/v1/cameras/cam1/stream/status":
                return {"streaming": True}
            if path == "/api/v1/cameras/cam2/state":
                return {"connected": True, "recording": False}
            if path == "/api/v1/cameras/cam2/battery":
                raise httpx.ConnectError("battery failed via http://10.42.0.133:8001")
            if path == "/api/v1/cameras/cam2/stream/status":
                return {"streaming": False}
            raise AssertionError(f"ruta inesperada: {path}")

        async def scenario():
            with mock.patch.object(
                app_module.nx,
                "request",
                new=fake_request,
            ):
                async with _client() as client:
                    return await client.get("/api/v1/cameras")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("10.42.0.133", response.text)
        items = response.json()
        self.assertEqual([item["camera_id"] for item in items], ["cam1", "cam2"])

        cam1 = items[0]
        self.assertEqual(cam1["connected"], True)
        self.assertEqual(cam1["recording"], True)
        self.assertEqual(cam1["streaming"], True)
        self.assertEqual(cam1["battery_percent"], 87)
        self.assertTrue(cam1["nx_online"])
        self.assertEqual(cam1["webrtc_url"], "/webrtc/gopro_cam1")
        self.assertNotIn("errors", cam1)

        cam2 = items[1]
        self.assertIsNone(cam2["battery"])
        self.assertIsNone(cam2["battery_percent"])
        self.assertIn("battery", cam2["errors"])
        self.assertEqual(cam2["webrtc_url"], "/webrtc/gopro_cam2")

    def test_health_reports_dependencies_even_if_nx_is_down(self):
        async def scenario():
            with mock.patch.object(
                app_module.nx,
                "health",
                new=mock.AsyncMock(
                    side_effect=httpx.ConnectError("down http://10.42.0.133:8001")
                ),
            ), mock.patch.object(
                app_module.telemetry_store,
                "health",
                new=mock.AsyncMock(return_value={"ok": True}),
            ), mock.patch.object(
                app_module,
                "_mediamtx_health",
                new=mock.AsyncMock(return_value={"ok": True}),
            ):
                async with _client() as client:
                    return await client.get("/health")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["nx_gateway"]["ok"])
        self.assertFalse(body["edge_gateway_reachable"])
        self.assertTrue(body["media_catalog"]["ok"])
        self.assertTrue(body["media_root"]["exists"])
        self.assertTrue(body["media_root"]["writable"])
        self.assertIn("influx", body)
        self.assertIn("mediamtx", body)
        self.assertNotIn("10.42.0.133", json.dumps(body))


if __name__ == "__main__":
    unittest.main()
