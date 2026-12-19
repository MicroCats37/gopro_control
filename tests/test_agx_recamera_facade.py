"""Tests de la façade AGX -> servicio reCamera."""

import asyncio
import unittest
from unittest import mock

import httpx

import services.agx_core.app as app_module


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_module.app),
        base_url="http://agx",
    )


def _http_error(status_code, detail):
    request = httpx.Request("GET", "http://127.0.0.1:8020/api/v1/recamera")
    response = httpx.Response(status_code, json={"detail": detail}, request=request)
    return httpx.HTTPStatusError(
        "downstream error",
        request=request,
        response=response,
    )


class ReCameraFacadeTests(unittest.TestCase):
    def test_list_forwards_and_adds_webrtc_url(self):
        fake = mock.AsyncMock(
            return_value=[{"source_id": "recam1", "state": "stopped"}]
        )

        async def scenario():
            with mock.patch.object(app_module.recamera, "request", new=fake):
                async with _client() as client:
                    return await client.get("/api/v1/recamera")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body[0]["webrtc_url"], "/webrtc/recam1")
        fake.assert_awaited_once_with(
            "GET",
            "/api/v1/recamera",
            params=None,
            json_body=None,
            timeout=10.0,
        )

    def test_start_and_stop_forward_without_body(self):
        fake = mock.AsyncMock(
            return_value={"source_id": "recam1", "state": "streaming"}
        )

        async def scenario():
            with mock.patch.object(app_module.recamera, "request", new=fake):
                async with _client() as client:
                    return await asyncio.gather(
                        client.post("/api/v1/recamera/recam1/start"),
                        client.post("/api/v1/recamera/recam1/stop"),
                    )

        responses = asyncio.run(scenario())

        self.assertTrue(all(item.status_code == 200 for item in responses))
        calls = fake.await_args_list
        self.assertEqual(calls[0].args, ("POST", "/api/v1/recamera/recam1/start"))
        self.assertEqual(calls[0].kwargs["json_body"], None)
        self.assertEqual(calls[0].kwargs["timeout"], 30.0)
        self.assertEqual(calls[1].args, ("POST", "/api/v1/recamera/recam1/stop"))
        self.assertEqual(calls[1].kwargs["timeout"], 10.0)

    def test_downstream_status_and_detail_are_preserved(self):
        cases = [
            (404, "source desconocido: recam9"),
            (503, "deploy failed, flow restored"),
        ]

        for status_code, detail in cases:
            with self.subTest(status_code=status_code):

                async def scenario(status_code=status_code, detail=detail):
                    error = _http_error(status_code, detail)
                    with mock.patch.object(
                        app_module.recamera,
                        "request",
                        new=mock.AsyncMock(side_effect=error),
                    ):
                        async with _client() as client:
                            return await client.get(
                                "/api/v1/recamera/recam1/status"
                            )

                response = asyncio.run(scenario())

                self.assertEqual(response.status_code, status_code)
                self.assertEqual(response.json()["detail"], detail)

    def test_connection_error_is_sanitized(self):
        error = httpx.ConnectError("connection refused: http://127.0.0.1:8020")

        async def scenario():
            with mock.patch.object(
                app_module.recamera,
                "request",
                new=mock.AsyncMock(side_effect=error),
            ):
                async with _client() as client:
                    return await client.get("/api/v1/recamera/recam1/status")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 502)
        self.assertNotIn("127.0.0.1:8020", response.text)
        self.assertIn("<recamera-service>", response.json()["detail"])

    def test_invalid_source_id_is_rejected_before_proxying(self):
        fake = mock.AsyncMock(return_value={})

        async def scenario():
            with mock.patch.object(app_module.recamera, "request", new=fake):
                async with _client() as client:
                    return await client.get("/api/v1/recamera/recam%201/status")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 400)
        fake.assert_not_awaited()

    def test_cameras_route_does_not_touch_recamera(self):
        fake_recamera = mock.AsyncMock(return_value={})
        fake_nx = mock.AsyncMock(return_value=[])

        async def scenario():
            with mock.patch.object(
                app_module.recamera, "request", new=fake_recamera
            ), mock.patch.object(app_module.nx, "request", new=fake_nx):
                async with _client() as client:
                    return await client.get("/api/v1/cameras")

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])
        fake_recamera.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
