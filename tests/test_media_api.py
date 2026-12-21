"""Tests del API de media y configuración de las GoPro.

Runner: solo stdlib (unittest). No requiere instalar dependencias.

    python -m unittest discover -s tests -p "test_*.py" -v

Los tests cubren:

- validación de paths de media (traversal, absolutos, caracteres)
- normalización y validación de la configuración de video
- merge parcial de ajustes + relectura del estado real
- normalización del listado de media
- borrado de un archivo (nunca delete-all)
- transferencia en streaming GoPro -> NX -> AGX sin copia en la NX
- receptor de media de la AGX (streaming, sha256, renombrado atómico)
"""

import asyncio
import hashlib
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from open_gopro.models.constants.statuses import StatusId

from gopro_api.controller import CameraController
from gopro_manager import GoProManager, PresetRejectedError
import services.nx_gateway.app as nx_app_module


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

RAW_4K_120 = {
    "ok": True,
    "video": {
        "resolution": {"name": "NUM_4K", "value": 1},
        "fps": {"name": "NUM_120_0", "value": 1},
        "lens": {"name": "WIDE", "value": 0},
        "hypersmooth": {"name": "STANDARD", "value": 100},
        "gps": {"name": "ON", "value": 1},
        "aspect_ratio": {"name": "NUM_16_9", "value": 0},
    },
    "status": {"encoding": False},
}


class FakeGopro:
    """Sustituto de WiredGoPro para las cámaras simuladas."""

    is_open = True
    ip_address = "172.21.100.51"

    def __init__(self):
        class VideoPerformanceSetting:
            def __init__(self):
                self.values = []

            async def set(self, value):
                self.values.append(value)
                return type("Response", (), {
                    "ok": True,
                    "status": "ErrorCode.SUCCESS",
                    "data": {},
                })()

        self.http_setting = type("HttpSetting", (), {
            "video_performance_mode": VideoPerformanceSetting(),
        })()


class FakeVideoCamera(GoProManager):
    """Cámara simulada: solo ajustes de video, sin hardware."""

    def __init__(self, current=None):
        self.gopro = FakeGopro()
        self.camera_ip = "172.21.100.51"
        self.lock = asyncio.Lock()
        self.recording = False
        self.streaming = False
        self.video_config = None
        self.ffmpeg_process = None
        self.mediamtx_api_url = ""
        self.mediamtx_path = ""
        self.stream_udp_port = 8554
        self.stream_rtsp_url = ""
        self.local_ip = None
        self.camera_id = "cam2"
        self._current = current or RAW_4K_120
        self.configure_calls = []

    async def get_current_video_config(self):
        return self._current

    async def configure_video(
        self,
        resolution,
        fps,
        lens,
        hypersmooth,
        gps,
        only=None,
        write_order=None,
        preset_name=None,
    ):
        self.configure_calls.append(
            {
                "resolution": resolution,
                "fps": fps,
                "lens": lens,
                "hypersmooth": hypersmooth,
                "gps": gps,
                "only": set(only) if only is not None else None,
                "write_order": write_order,
                "preset_name": preset_name,
            }
        )

        video = dict(self._current["video"])
        video["resolution"] = {
            "name": f"NUM_{resolution.upper()}",
            "value": 1,
        }
        video["fps"] = {"name": f"NUM_{fps}_0", "value": 1}
        video["lens"] = {"name": lens.upper(), "value": 0}
        video["hypersmooth"] = {
            "name": hypersmooth.upper(),
            "value": 1,
        }
        video["gps"] = {"name": "ON" if gps else "OFF", "value": 1 if gps else 0}
        self._current = {"ok": True, "video": video, "status": {}}

        return {
            "ok": True,
            "message": "Configuración aplicada",
            "config": self._current["video"],
            "results": {
                "resolution": "ErrorCode.SUCCESS",
                "fps": "ErrorCode.SUCCESS",
                "lens": "ErrorCode.SUCCESS",
                "hypersmooth": "ErrorCode.SUCCESS",
                "gps": "ErrorCode.SUCCESS",
            },
        }

    async def get_runtime_camera_info(self):
        return {
            "model_name": "HERO10 Black",
            "model_number": 10,
            "firmware_version": "01.62",
            "serial_number": "035100",
        }


# ---------------------------------------------------------------------------
# Validación de paths
# ---------------------------------------------------------------------------

class MediaPathValidationTests(unittest.TestCase):
    def test_accepts_relative_dcim_path(self):
        self.assertEqual(
            GoProManager.validate_media_path("100GOPRO/GX010673.MP4"),
            "100GOPRO/GX010673.MP4",
        )

    def test_rejects_absolute_path(self):
        with self.assertRaises(ValueError):
            GoProManager.validate_media_path("/100GOPRO/GX010673.MP4")

    def test_rejects_traversal(self):
        for candidate in (
            "../etc/passwd",
            "100GOPRO/../../etc/passwd",
            "..",
            "100GOPRO/..",
        ):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    GoProManager.validate_media_path(candidate)

    def test_rejects_unsafe_characters(self):
        for candidate in (
            "100GOPRO/GX 010673.MP4",
            "100GOPRO\\GX010673.MP4",
            "100GOPRO/GX010673.MP4;rm",
            "100GOPRO/GX010673.MP4\x00",
        ):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    GoProManager.validate_media_path(candidate)

    def test_rejects_empty_path(self):
        with self.assertRaises(ValueError):
            GoProManager.validate_media_path("   ")


# ---------------------------------------------------------------------------
# Configuración de video
# ---------------------------------------------------------------------------

class ConfigureSpyCamera(GoProManager):
    """Cámara simulada que registra qué ajustes se escriben."""

    def __init__(self):
        self.written = []
        self.gopro = self._build_gopro()
        self.camera_ip = "172.21.100.51"
        self.lock = asyncio.Lock()
        self.recording = False
        self.streaming = False
        self.video_config = None
        self.ffmpeg_process = None
        self.mediamtx_api_url = ""
        self.mediamtx_path = ""
        self.stream_udp_port = 8554
        self.stream_rtsp_url = ""
        self.local_ip = None
        self.camera_id = "cam2"

    def _check_connection(self):
        return None

    def _build_gopro(self):
        camera = self

        class Response:
            ok = True
            status = "ErrorCode.SUCCESS"

        class Setting:
            def __init__(self, name):
                self.name = name

            async def set(self, _value):
                camera.written.append(self.name)
                return Response()

        class HttpSetting:
            video_resolution = Setting("resolution")
            frames_per_second = Setting("fps")
            video_lens = Setting("lens")
            hypersmooth = Setting("hypersmooth")
            gps = Setting("gps")

        class HttpCommand:
            async def load_preset_group(self, group):
                return Response()

        class Gopro:
            is_open = True
            http_setting = HttpSetting()
            http_command = HttpCommand()

        return Gopro()


class VideoSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_settings_normalizes_raw_values(self):
        camera = FakeVideoCamera()

        result = await camera.get_video_settings()

        self.assertTrue(result["ok"])
        self.assertEqual(result["resolution"], "4K")
        self.assertEqual(result["fps"], 120)
        self.assertEqual(result["lens"], "wide")
        self.assertEqual(result["hypersmooth"], "standard")
        self.assertIs(result["gps"], True)
        self.assertEqual(result["setting_ids"]["resolution"], 2)
        self.assertEqual(result["setting_ids"]["fps"], 3)
        self.assertEqual(result["setting_ids"]["lens"], 121)
        self.assertEqual(result["setting_ids"]["hypersmooth"], 135)
        self.assertEqual(result["setting_ids"]["gps"], 83)

    async def test_put_merges_missing_fields_from_current(self):
        camera = FakeVideoCamera()

        result = await camera.apply_video_settings(
            {"resolution": "1080"}
        )

        self.assertEqual(len(camera.configure_calls), 1)
        call = camera.configure_calls[0]
        self.assertEqual(call["resolution"], "1080")
        self.assertEqual(call["fps"], 120)
        self.assertEqual(call["lens"], "wide")
        self.assertEqual(call["hypersmooth"], "standard")
        self.assertIs(call["gps"], True)
        self.assertEqual(call["only"], {"resolution"})

        self.assertEqual(result["changed"], ["resolution"])
        self.assertEqual(result["applied"]["resolution"], "1080")
        self.assertEqual(result["applied"]["fps"], 120)

    async def test_put_is_idempotent_and_does_not_write(self):
        camera = FakeVideoCamera()

        result = await camera.apply_video_settings(
            {"resolution": "4K", "fps": 120, "lens": "wide"}
        )

        self.assertEqual(camera.configure_calls, [])
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["applied"]["resolution"], "4K")

    async def test_put_returns_values_actually_applied(self):
        camera = FakeVideoCamera()

        result = await camera.apply_video_settings({"gps": False})

        self.assertIs(result["applied"]["gps"], False)
        self.assertEqual(result["mismatches"], {})

    async def test_put_echoes_only_requested_fields(self):
        camera = FakeVideoCamera()

        result = await camera.apply_video_settings(
            {"resolution": "4K", "fps": 120, "lens": "wide"}
        )

        self.assertEqual(
            sorted(result["requested"]),
            ["fps", "lens", "resolution"],
        )
        self.assertEqual(result["requested"]["resolution"], "4K")

    async def test_configure_video_without_only_writes_every_setting(self):
        """PRESERVE: sin `only` se escriben los cinco ajustes, como antes."""

        camera = ConfigureSpyCamera()

        async def no_sleep(_delay):
            return None

        with mock.patch("gopro_manager.asyncio.sleep", new=no_sleep):
            result = await camera.configure_video(
                resolution="4k",
                fps=120,
                lens="wide",
                hypersmooth="boost",
                gps=True,
            )

        self.assertEqual(
            camera.written,
            ["resolution", "fps", "lens", "hypersmooth", "gps"],
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["config"]["resolution"], "4k")
        self.assertEqual(result["config"]["hypersmooth"], "boost")

    async def test_configure_video_with_only_writes_selected_setting(self):
        camera = ConfigureSpyCamera()

        async def no_sleep(_delay):
            return None

        with mock.patch("gopro_manager.asyncio.sleep", new=no_sleep):
            await camera.configure_video(
                resolution="4k",
                fps=120,
                lens="wide",
                hypersmooth="boost",
                gps=True,
                only={"resolution"},
            )

        self.assertEqual(camera.written, ["resolution"])

    async def test_put_rejects_invalid_values(self):
        camera = FakeVideoCamera()

        for payload in (
            {"resolution": "8K"},
            {"fps": 999},
            {"lens": "tele"},
            {"hypersmooth": "turbo"},
            {"gps": "maybe"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    await camera.apply_video_settings(payload)

        self.assertEqual(camera.configure_calls, [])

    async def test_put_rejects_unknown_fields(self):
        camera = FakeVideoCamera()

        with self.assertRaises(ValueError):
            await camera.apply_video_settings({"iso": 400})

    async def test_put_fails_when_camera_does_not_confirm(self):
        camera = FakeVideoCamera()

        async def failing_configure(**kwargs):
            return {
                "ok": True,
                "results": {"resolution": "ErrorCode.UNKNOWN"},
            }

        camera.configure_video = failing_configure

        with self.assertRaises(RuntimeError):
            await camera.apply_video_settings({"resolution": "1080"})

    async def test_stream_preset_uses_fixed_values_and_preserves_hypersmooth(self):
        camera = FakeVideoCamera()

        result = await camera.apply_video_preset("stream")

        self.assertEqual(result["preset"], "stream")
        self.assertEqual(result["target"], {
            "resolution": "1080",
            "fps": 30,
            "lens": "wide",
        })
        self.assertEqual(result["requested"].get("hypersmooth"), None)
        self.assertEqual(camera.configure_calls[0]["hypersmooth"], "standard")
        self.assertEqual(
            camera.configure_calls[0]["write_order"],
            ("fps", "resolution", "lens", "hypersmooth", "gps"),
        )
        self.assertIn("720p", result["notes"][0])

    async def test_recording_preset_replaces_incompatible_hypersmooth(self):
        camera = FakeVideoCamera(current={
            "ok": True,
            "video": {
                "resolution": {"name": "NUM_2_7K", "value": 4},
                "fps": {"name": "NUM_60_0", "value": 5},
                "lens": {"name": "WIDE", "value": 0},
                "hypersmooth": {"name": "BOOST", "value": 3},
                "gps": {"name": "ON", "value": 1},
                "aspect_ratio": {"name": "NUM_16_9", "value": 0},
            },
            "status": {"encoding": False},
        })

        result = await camera.apply_video_preset("recording")

        self.assertEqual(result["applied"]["fps"], 120)
        self.assertEqual(result["applied"]["hypersmooth"], "high")
        self.assertEqual(result["target"]["hypersmooth"], "high")
        self.assertEqual(
            [
                int(value)
                for value in camera.gopro.http_setting.video_performance_mode.values
            ],
            [0],
        )
        self.assertEqual(
            camera.configure_calls[0]["write_order"],
            ("fps", "resolution", "lens", "hypersmooth", "gps"),
        )

    async def test_4k120_preset_uses_supported_hypersmooth(self):
        camera = FakeVideoCamera()

        result = await camera.apply_video_preset("recording/4k120")

        self.assertEqual(result["applied"]["resolution"], "4K")
        self.assertEqual(result["applied"]["fps"], 120)
        self.assertEqual(result["applied"]["hypersmooth"], "standard")
        self.assertEqual(result["target"]["hypersmooth"], "standard")

    async def test_preset_is_idempotent_after_camera_confirms_target(self):
        camera = FakeVideoCamera()

        await camera.apply_video_preset("stream")
        result = await camera.apply_video_preset("stream")

        self.assertEqual(len(camera.configure_calls), 1)
        self.assertEqual(result["changed"], [])

class NXPresetRouteTests(unittest.TestCase):
    def request(self, method, path, **kwargs):
        async def scenario():
            transport = httpx.ASGITransport(app=nx_app_module.app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://nx",
            ) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(scenario())

    def test_stream_route_applies_fixed_preset_without_body(self):
        class StreamPresetCamera(FakeVideoCamera):
            async def start_stream_with_preset(self):
                preset = await self.apply_video_preset("stream")
                return {"streaming": True, "preset": preset}

        camera = StreamPresetCamera()

        with mock.patch.object(nx_app_module, "_camera", return_value=camera):
            response = self.request(
                "POST", "/api/v1/cameras/cam2/presets/stream"
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["streaming"])
        self.assertEqual(response.json()["preset"]["preset"], "stream")
        self.assertEqual(camera.configure_calls[0]["resolution"], "1080")
        self.assertEqual(camera.configure_calls[0]["fps"], 30)

    def test_preset_routes_reject_raw_settings_body(self):
        camera = FakeVideoCamera()

        with mock.patch.object(nx_app_module, "_camera", return_value=camera):
            response = self.request(
                "POST",
                "/api/v1/cameras/cam2/presets/recording",
                json={"fps": 60},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(camera.configure_calls, [])

    def test_preset_route_exposes_camera_supported_options(self):
        class RejectedCamera:
            async def apply_video_preset(self, _preset):
                raise PresetRejectedError(
                    "recording/4k120",
                    "fps",
                    supported_options=[{"id": 8, "display_name": "NUM_30_0"}],
                )

        with mock.patch.object(nx_app_module, "_camera", return_value=RejectedCamera()):
            response = self.request(
                "POST", "/api/v1/cameras/cam2/presets/recording/4k120"
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["detail"]["supported_options"],
            [{"id": 8, "display_name": "NUM_30_0"}],
        )


class AutoConnectionTests(unittest.IsolatedAsyncioTestCase):
    def _camera(self):
        return CameraController(
            "cam2",
            {"enabled": True, "serial": "035100"},
        )

    async def test_disconnected_operations_connect_and_report_new_connection(self):
        cases = (
            ("start_recording", (), "start_recording"),
            ("start_stream", (), "start_stream"),
            ("apply_video_preset", ("stream",), "apply_video_preset"),
            ("apply_video_preset", ("recording",), "apply_video_preset"),
            (
                "apply_video_preset",
                ("recording/4k120",),
                "apply_video_preset",
            ),
        )

        for method_name, args, parent_method in cases:
            with self.subTest(operation=method_name):
                camera = self._camera()
                action = mock.AsyncMock(return_value={"ok": True})

                with mock.patch.object(
                    camera,
                    "connect",
                    new=mock.AsyncMock(return_value={"connected": True}),
                ) as connect, mock.patch.object(
                    GoProManager,
                    parent_method,
                    new=action,
                ):
                    result = await getattr(camera, method_name)(*args)

                connect.assert_awaited_once_with()
                action.assert_awaited_once()
                self.assertTrue(result["connection_established"])
                self.assertEqual(result["connection_attempts"], 1)

    async def test_connected_operations_do_not_connect_again(self):
        cases = (
            ("start_recording", (), "start_recording"),
            ("start_stream", (), "start_stream"),
            ("apply_video_preset", ("stream",), "apply_video_preset"),
            ("apply_video_preset", ("recording",), "apply_video_preset"),
            (
                "apply_video_preset",
                ("recording/4k120",),
                "apply_video_preset",
            ),
        )

        for method_name, args, parent_method in cases:
            with self.subTest(operation=method_name):
                camera = self._camera()
                camera.gopro = FakeGopro()
                action = mock.AsyncMock(return_value={"ok": True})

                with mock.patch.object(
                    camera,
                    "connect",
                    new=mock.AsyncMock(),
                ) as connect, mock.patch.object(
                    GoProManager,
                    parent_method,
                    new=action,
                ):
                    result = await getattr(camera, method_name)(*args)

                connect.assert_not_awaited()
                action.assert_awaited_once()
                self.assertFalse(result["connection_established"])
                self.assertEqual(result["connection_attempts"], 0)

    async def test_stop_recording_recovers_physical_state_after_restart(self):
        class StateResponse:
            ok = True
            status = "ErrorCode.SUCCESS"
            data = {StatusId.ENCODING: True}

        class HttpCommand:
            async def get_camera_state(self):
                return StateResponse()

        class RecordingGopro:
            is_open = True
            http_command = HttpCommand()

        camera = self._camera()

        async def connect():
            camera.gopro = RecordingGopro()
            return {"connected": True}

        stop = mock.AsyncMock(return_value={"ok": True, "recording": False})

        with mock.patch.object(camera, "connect", new=connect), mock.patch.object(
            GoProManager,
            "stop_recording",
            new=stop,
        ):
            result = await camera.stop_recording()

        stop.assert_awaited_once()
        self.assertTrue(result["connection_established"])
        self.assertEqual(result["connection_attempts"], 1)

    async def test_failed_connection_prevents_operational_actions(self):
        cases = (
            ("start_recording", (), "start_recording"),
            ("start_stream", (), "start_stream"),
            ("apply_video_preset", ("stream",), "apply_video_preset"),
            ("apply_video_preset", ("recording",), "apply_video_preset"),
            (
                "apply_video_preset",
                ("recording/4k120",),
                "apply_video_preset",
            ),
        )

        for method_name, args, parent_method in cases:
            with self.subTest(operation=f"{method_name}{args}"):
                camera = self._camera()
                action = mock.AsyncMock(return_value={"ok": True})

                with mock.patch.object(
                    camera,
                    "connect",
                    new=mock.AsyncMock(side_effect=RuntimeError("USB no disponible")),
                ) as connect, mock.patch.object(
                    GoProManager,
                    parent_method,
                    new=action,
                ), mock.patch(
                    "gopro_api.controller.asyncio.sleep",
                    new=mock.AsyncMock(),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "tras 3 intentos: USB no disponible",
                    ):
                        await getattr(camera, method_name)(*args)

                self.assertEqual(connect.await_count, 3)
                action.assert_not_awaited()

    async def test_connection_retries_until_a_later_attempt_succeeds(self):
        camera = self._camera()
        action = mock.AsyncMock(return_value={"ok": True})

        with mock.patch.object(
            camera,
            "connect",
            new=mock.AsyncMock(
                side_effect=[RuntimeError("reiniciando USB"), {"connected": True}]
            ),
        ) as connect, mock.patch.object(
            GoProManager,
            "start_stream",
            new=action,
        ), mock.patch(
            "gopro_api.controller.asyncio.sleep",
            new=mock.AsyncMock(),
        ) as sleep:
            result = await camera.start_stream()

        self.assertEqual(connect.await_count, 2)
        sleep.assert_awaited_once_with(0.75)
        self.assertTrue(result["connection_established"])
        self.assertEqual(result["connection_attempts"], 2)


# ---------------------------------------------------------------------------
# Recuperación del control USB tras un ciclo MEDIA
# ---------------------------------------------------------------------------

class UsbControlSpyCamera(CameraController):
    """Cámara simulada que registra el reset de control USB."""

    def __init__(self):
        self.gopro = FakeGopro()
        self.camera_id = "cam2"
        self.serial = "035100"
        self.full_serial = None
        self.firmware = None
        self.enabled = True
        self.model = "HERO10 Black"
        self.driver = "open_gopro"
        self.role = "record"
        self.notes = None
        self.lock = asyncio.Lock()
        self.camera_ip = "172.21.100.51"
        self.recording = False
        self.streaming = False
        self.video_config = None
        self.ffmpeg_process = None
        self.mediamtx_api_url = ""
        self.mediamtx_path = "gopro_cam2"
        self.stream_udp_port = 8554
        self.stream_rtsp_url = ""
        self.local_ip = None
        self.calls = []
        self.new_session = 0

    async def _new_wired_gopro(self):
        self.new_session += 1
        return self._install_spy(FakeGopro())

    def _install_spy(self, gopro):
        camera = self

        class Response:
            ok = True
            status = "ErrorCode.SUCCESS"

        class HttpCommand:
            async def wired_usb_control(self, control):
                camera.calls.append(f"wired_usb_control:{control.name}")

            async def set_third_party_client_info(self):
                camera.calls.append("set_third_party_client_info")

            async def get_camera_state(self):
                camera.calls.append("get_camera_state")
                return Response()

        gopro.http_command = HttpCommand()
        return gopro


class UsbControlRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_control_resets_usb_control(self):
        camera = UsbControlSpyCamera()

        async def no_sleep(_delay):
            return None

        with mock.patch("gopro_api.controller.asyncio.sleep", new=no_sleep):
            restored = await camera._restore_control_unlocked(True)

        self.assertTrue(restored)
        self.assertEqual(camera.new_session, 1)
        self.assertEqual(
            camera.calls,
            [
                "wired_usb_control:DISABLE",
                "wired_usb_control:ENABLE",
                "set_third_party_client_info",
                "get_camera_state",
            ],
        )

    async def test_restore_control_without_restore_does_nothing(self):
        camera = UsbControlSpyCamera()

        restored = await camera._restore_control_unlocked(False)

        self.assertFalse(restored)
        self.assertEqual(camera.calls, [])
        self.assertEqual(camera.new_session, 0)


# ---------------------------------------------------------------------------
# Media
# ---------------------------------------------------------------------------

class MediaNormalizationTests(unittest.TestCase):
    def test_normalizes_media_item_with_download_url(self):
        camera = FakeVideoCamera()
        camera.camera_ip = "172.21.100.51"

        item = camera._normalize_media_item(
            {
                "filename": "100GOPRO/GX010673.MP4",
                "directory": "100GOPRO",
                "name": "GX010673.MP4",
                "type": "video",
                "creation_timestamp": "1700000000",
                "modified_timestamp": "1700000100",
                "size_bytes": 2048,
            }
        )

        self.assertEqual(item["path"], "100GOPRO/GX010673.MP4")
        self.assertEqual(item["directory"], "100GOPRO")
        self.assertEqual(item["name"], "GX010673.MP4")
        self.assertEqual(item["size_bytes"], 2048)
        self.assertTrue(item["created_at"].startswith("2023-11-14"))
        self.assertTrue(item["modified_at"].startswith("2023-11-14"))
        self.assertEqual(
            item["download_url"],
            "http://172.21.100.51:8080/videos/DCIM/100GOPRO/GX010673.MP4",
        )


class CompletedMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_ignores_empty_video_markers_when_listing_and_selecting_latest(self):
        camera = FakeMediaCamera()
        camera.list_media = mock.AsyncMock(
            return_value={
                "camera_ip": camera.camera_ip,
                "files": [
                    {
                        "filename": "100GOPRO/GX010724.MP4",
                        "type": "video",
                        "creation_timestamp": "1700000200",
                        "size_bytes": 0,
                    },
                    {
                        "filename": "100GOPRO/GX010723.MP4",
                        "type": "video",
                        "creation_timestamp": "1700000100",
                        "size_bytes": 2048,
                    },
                ],
            }
        )

        listing = await camera.list_media_items(media_type="video")
        latest = await camera.get_latest_media_item()

        self.assertEqual([item["name"] for item in listing["items"]], ["GX010723.MP4"])
        self.assertEqual(latest["item"]["name"], "GX010723.MP4")


class FakeMediaCamera(GoProManager):
    """Cámara simulada con control de media."""

    def __init__(self):
        self.gopro = FakeGopro()
        self.camera_ip = "172.21.100.51"
        self.lock = asyncio.Lock()
        self.recording = False
        self.streaming = False
        self.video_config = None
        self.ffmpeg_process = None
        self.mediamtx_api_url = ""
        self.mediamtx_path = ""
        self.stream_udp_port = 8554
        self.stream_rtsp_url = ""
        self.local_ip = None
        self.camera_id = "cam2"
        self.files = {"100GOPRO/GX010673.MP4"}
        self.deleted = []
        self.delete_all_called = False

    async def _enter_media_mode_unlocked(self):
        return False

    async def _restore_control_unlocked(self, restore):
        return False

    async def _media_path_exists_unlocked(self, path):
        return path in self.files

    async def _list_media_http(self, media_type="all"):
        return {
            "ok": True,
            "files": [
                {"filename": name, "size_bytes": 10}
                for name in self.files
            ],
        }

    async def _delete_media_http(self, camera_file):
        self.deleted.append(camera_file)
        self.files.discard(camera_file)
        return {"ok": True, "status": "Success"}


class MediaDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_removes_only_requested_file(self):
        camera = FakeMediaCamera()
        camera.files = {
            "100GOPRO/GX010673.MP4",
            "100GOPRO/GX010674.MP4",
        }

        result = await camera.delete_media_file("100GOPRO/GX010673.MP4")

        self.assertTrue(result["ok"])
        self.assertTrue(result["deleted"])
        self.assertEqual(camera.deleted, ["100GOPRO/GX010673.MP4"])
        self.assertEqual(
            camera.files,
            {"100GOPRO/GX010674.MP4"},
        )
        self.assertFalse(camera.delete_all_called)

    async def test_media_access_is_rejected_while_streaming(self):
        camera = FakeMediaCamera()
        camera.streaming = True

        for coroutine in (
            camera.list_media_items(),
            camera.get_latest_media_item(),
            camera.get_media_info("100GOPRO/GX010673.MP4"),
            camera.delete_media_file("100GOPRO/GX010673.MP4"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                await coroutine

            self.assertIn("STREAM", str(ctx.exception))

        self.assertEqual(camera.deleted, [])
        self.assertEqual(camera.files, {"100GOPRO/GX010673.MP4"})

    async def test_delete_rejects_traversal(self):
        camera = FakeMediaCamera()

        with self.assertRaises(ValueError):
            await camera.delete_media_file("../../etc/passwd")

        self.assertEqual(camera.deleted, [])

    async def test_delete_never_calls_delete_all(self):
        camera = FakeMediaCamera()
        delete_all_calls = []

        async def forbidden_delete_all(*args, **kwargs):
            delete_all_calls.append(True)
            raise AssertionError("delete-all no debe usarse")

        class NotOkResponse:
            ok = False
            status = "ErrorCode.ERROR"

        class HttpCommand:
            async def delete_file(self, path):
                return NotOkResponse()

            delete_all_media = staticmethod(forbidden_delete_all)

        class Gopro:
            is_open = True
            http_command = HttpCommand()

        camera.gopro = Gopro()

        result = await camera.delete_media_file("100GOPRO/GX010673.MP4")

        self.assertEqual(delete_all_calls, [])
        self.assertFalse(camera.delete_all_called)
        self.assertTrue(result["ok"])
        self.assertEqual(camera.deleted, ["100GOPRO/GX010673.MP4"])

        # El comando Open GoPro no confirmó, así que se usó el fallback.
        self.assertEqual(
            result["attempts"][0]["method"],
            "open_gopro.delete_file",
        )
        self.assertEqual(
            result["attempts"][1]["method"],
            "http_media_api",
        )


# ---------------------------------------------------------------------------
# Transferencia en streaming
# ---------------------------------------------------------------------------

class _RangeHandler(BaseHTTPRequestHandler):
    payload = b""
    received = bytearray()

    def log_message(self, *args):  # silence
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def do_PUT(self):
        if (
            self.headers.get("Transfer-Encoding", "").lower() == "chunked"
        ):
            body = bytearray()
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(size)
                self.rfile.read(2)
        else:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)

        type(self).received = bytearray(body)

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        body_out = (
            b'{"ok": true, "size_bytes": %d, "sha256": "%s"}'
            % (
                len(body),
                hashlib.sha256(body).hexdigest().encode(),
            )
        )
        self.send_header("Content-Length", str(len(body_out)))
        self.end_headers()
        self.wfile.write(body_out)


class TransferStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_transfer_streams_without_copying_to_nx(self):
        payload = os.urandom(300 * 1024)

        _RangeHandler.payload = payload
        _RangeHandler.received = bytearray()

        source = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        destination = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)

        for server in (source, destination):
            thread = threading.Thread(
                target=server.serve_forever,
                daemon=True,
            )
            thread.start()

        try:
            source_host, source_port = source.server_address
            dest_host, dest_port = destination.server_address

            class FakeTransferCamera(GoProManager):
                def __init__(self):
                    self.gopro = FakeGopro()
                    self.camera_ip = f"{source_host}:{source_port}"
                    self.lock = asyncio.Lock()
                    self.recording = False
                    self.streaming = False
                    self.video_config = None
                    self.ffmpeg_process = None
                    self.mediamtx_api_url = ""
                    self.mediamtx_path = ""
                    self.stream_udp_port = 8554
                    self.stream_rtsp_url = ""
                    self.local_ip = None
                    self.camera_id = "cam2"

                def _camera_base_url(self):
                    return f"http://{self.camera_ip}"

                async def _enter_media_mode_unlocked(self):
                    return False

                async def _restore_control_unlocked(self, restore):
                    return False

            camera = FakeTransferCamera()

            media_dir = Path(__file__).resolve().parents[1] / "data" / "media"
            # ``data/media`` está en .gitignore: puede no existir en un clone
            # limpio. Lo creamos para poder comprobar que la NX no deja copia.
            created_media_dir = not media_dir.exists()
            media_dir.mkdir(parents=True, exist_ok=True)
            before = sorted(p.name for p in media_dir.iterdir())

            result = await camera.transfer_media_to_agx(
                camera_id="cam2",
                camera_file="100GOPRO/GX010673.MP4",
                agx_base=f"http://{dest_host}:{dest_port}",
            )

            after = sorted(p.name for p in media_dir.iterdir())

            self.assertTrue(result["ok"])
            self.assertEqual(result["source_size_bytes"], len(payload))
            self.assertEqual(
                result["source_sha256"],
                hashlib.sha256(payload).hexdigest(),
            )
            self.assertEqual(bytes(_RangeHandler.received), payload)
            self.assertEqual(
                result["agx"]["sha256"],
                hashlib.sha256(payload).hexdigest(),
            )
            self.assertEqual(
                result["agx"]["size_bytes"],
                len(payload),
            )
            # La NX no guarda copia completa del MP4.
            self.assertEqual(before, after)

            if created_media_dir and not after:
                media_dir.rmdir()

        finally:
            source.shutdown()
            source.server_close()
            destination.shutdown()
            destination.server_close()


# ---------------------------------------------------------------------------
# Receptor de media de la AGX
# ---------------------------------------------------------------------------

class AGXMediaReceiverTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="agx-media-test-"))
        self.previous = os.environ.get("AGX_MEDIA_ROOT")
        os.environ["AGX_MEDIA_ROOT"] = str(self.root)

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

    def test_receiver_streams_and_renames_atomically(self):
        payload = os.urandom(200 * 1024)

        async def scenario():
            async with self._client() as client:
                response = await client.put(
                    "/api/v1/storage/media/cam2/GX010673.MP4",
                    content=payload,
                )
                return response

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 200)
        body = response.json()

        self.assertTrue(body["ok"])
        self.assertEqual(body["size_bytes"], len(payload))
        self.assertEqual(
            body["sha256"],
            hashlib.sha256(payload).hexdigest(),
        )

        final = self.root / "cam2" / "GX010673.MP4"
        self.assertTrue(final.exists())
        self.assertEqual(final.stat().st_size, len(payload))
        self.assertFalse(
            (self.root / "cam2" / "GX010673.MP4.part").exists()
        )

    def test_receiver_rejects_traversal(self):
        # Ningún intento de traversal puede escribir fuera de la raíz.
        for filename in ("..", ".", "..%2Fescape.mp4", "bad name.mp4"):
            with self.subTest(filename=filename):

                async def scenario():
                    async with self._client() as client:
                        return await client.put(
                            f"/api/v1/storage/media/cam2/{filename}",
                            content=b"x",
                        )

                response = asyncio.run(scenario())

                self.assertIn(
                    response.status_code,
                    (400, 404),
                    f"traversal no rechazado: {filename}",
                )

        self.assertFalse(
            (self.root.parent / "escape.mp4").exists()
        )
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()),
            [],
        )

    def test_receiver_rejects_invalid_camera_id(self):
        async def scenario():
            async with self._client() as client:
                return await client.put(
                    "/api/v1/storage/media/cam%202/file.mp4",
                    content=b"x",
                )

        response = asyncio.run(scenario())

        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
