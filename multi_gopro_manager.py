import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from open_gopro import WiredGoPro
from open_gopro.models import constants, proto
from open_gopro.models.constants.statuses import StatusId

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config" / "cameras.json"


@dataclass
class CameraNode:
    name: str
    serial: str
    role: str = "record"
    full_serial: str | None = None
    gopro: WiredGoPro | None = None
    ip: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def connected(self) -> bool:
        return self.gopro is not None and self.gopro.is_open


class MultiGoProManager:
    """Controlador multi-cámara para varias GoPro por USB.

    Esta versión valida conexión, estado y grabación simultánea. Cada cámara
    mantiene su propia sesión WiredGoPro y su propio lock. Si un comando de
    shutter falla, reconstruimos únicamente la sesión de esa cámara y
    reintentamos una vez, igual que en el controlador de una sola GoPro.
    """

    def __init__(self, config_path: str | Path = DEFAULT_CONFIG):
        config_path = Path(config_path)
        raw = json.loads(config_path.read_text(encoding="utf-8"))

        self.cameras: dict[str, CameraNode] = {
            name: CameraNode(
                name=name,
                serial=str(cfg["serial"]),
                full_serial=cfg.get("full_serial"),
                role=cfg.get("role", "record"),
            )
            for name, cfg in raw.items()
        }

    def names(self) -> list[str]:
        return list(self.cameras.keys())

    def _camera(self, name: str) -> CameraNode:
        try:
            return self.cameras[name]
        except KeyError as exc:
            raise KeyError(
                f"Cámara desconocida: {name}. Disponibles: {', '.join(self.names())}"
            ) from exc

    async def connect(self, name: str) -> dict[str, Any]:
        camera = self._camera(name)
        async with camera.lock:
            if camera.connected:
                return {
                    "camera": name,
                    "serial": camera.serial,
                    "connected": True,
                    "ip": camera.ip,
                    "already_connected": True,
                }

            gopro = WiredGoPro(serial=camera.serial)
            try:
                await gopro.open()
            except Exception:
                try:
                    await gopro.close()
                except Exception:
                    pass
                raise

            camera.gopro = gopro
            camera.ip = str(gopro.ip_address)

            return {
                "camera": name,
                "serial": camera.serial,
                "connected": True,
                "ip": camera.ip,
                "already_connected": False,
            }

    async def connect_all(self) -> dict[str, Any]:
        results = await asyncio.gather(
            *(self.connect(name) for name in self.names()),
            return_exceptions=True,
        )
        return self._collect_results(results)

    async def _reconnect_unlocked(self, camera: CameraNode) -> None:
        """Reconstruye únicamente la sesión WiredGoPro de una cámara.

        Este método se llama con camera.lock ya adquirido, por lo que no debe
        volver a adquirir el lock ni llamar a connect().
        """
        if camera.gopro is not None:
            try:
                await camera.gopro.close()
            except Exception:
                pass

        camera.gopro = None
        camera.ip = None
        await asyncio.sleep(0.75)

        gopro = WiredGoPro(serial=camera.serial)
        await gopro.open()
        camera.gopro = gopro
        camera.ip = str(gopro.ip_address)
        await asyncio.sleep(0.5)

    async def disconnect(self, name: str) -> dict[str, Any]:
        camera = self._camera(name)
        async with camera.lock:
            if camera.gopro is not None:
                try:
                    await camera.gopro.close()
                finally:
                    camera.gopro = None
                    camera.ip = None

            return {"camera": name, "connected": False}

    async def disconnect_all(self) -> dict[str, Any]:
        results = await asyncio.gather(
            *(self.disconnect(name) for name in self.names()),
            return_exceptions=True,
        )
        return self._collect_results(results)

    async def _state_unlocked(self, camera: CameraNode) -> dict[str, Any]:
        self._require_connected(camera)
        response = await camera.gopro.http_command.get_camera_state()
        if not response.ok:
            raise RuntimeError(
                f"{camera.name}: no se pudo leer estado: {response.status}"
            )

        state = response.data or {}
        return {
            "camera": camera.name,
            "serial": camera.serial,
            "ip": camera.ip,
            "status": str(response.status),
            "recording": bool(state.get(StatusId.ENCODING, False)),
            "video_duration_s": state.get(StatusId.VIDEO_ENCODING_DURATION, 0),
        }

    async def get_state(self, name: str) -> dict[str, Any]:
        camera = self._camera(name)
        async with camera.lock:
            return await self._state_unlocked(camera)

    async def get_state_all(self) -> dict[str, Any]:
        results = await asyncio.gather(
            *(self.get_state(name) for name in self.names()),
            return_exceptions=True,
        )
        return self._collect_results(results)

    async def _attempt_start_unlocked(self, camera: CameraNode):
        preset = await camera.gopro.http_command.load_preset_group(
            group=proto.EnumPresetGroup.PRESET_GROUP_ID_VIDEO
        )
        if not preset.ok:
            raise RuntimeError(
                f"{camera.name}: no se pudo activar VIDEO: {preset.status}"
            )

        await asyncio.sleep(0.5)
        return await camera.gopro.http_command.set_shutter(
            shutter=constants.Toggle.ENABLE
        )

    async def start_recording(self, name: str) -> dict[str, Any]:
        camera = self._camera(name)
        async with camera.lock:
            self._require_connected(camera)

            # Evita reenviar ENABLE si la cámara ya está grabando realmente.
            state_before = await self._state_unlocked(camera)
            if state_before["recording"]:
                return {
                    "camera": name,
                    "serial": camera.serial,
                    "ip": camera.ip,
                    "recording": True,
                    "status": state_before["status"],
                    "already_recording": True,
                    "attempts": 0,
                    "recovered_session": False,
                }

            response = await self._attempt_start_unlocked(camera)
            attempts = 1
            recovered_session = False

            if not response.ok:
                await self._reconnect_unlocked(camera)
                response = await self._attempt_start_unlocked(camera)
                attempts = 2
                recovered_session = True

            if not response.ok:
                raise RuntimeError(
                    f"{name}: no se pudo iniciar grabación después de "
                    f"reconectar la sesión: {response.status}"
                )

            await asyncio.sleep(0.25)
            state_after = await self._state_unlocked(camera)
            if not state_after["recording"]:
                raise RuntimeError(
                    f"{name}: shutter respondió SUCCESS pero el estado no "
                    "confirma grabación"
                )

            return {
                "camera": name,
                "serial": camera.serial,
                "ip": camera.ip,
                "recording": True,
                "status": str(response.status),
                "already_recording": False,
                "attempts": attempts,
                "recovered_session": recovered_session,
            }

    async def start_recording_all(self) -> dict[str, Any]:
        results = await asyncio.gather(
            *(self.start_recording(name) for name in self.names()),
            return_exceptions=True,
        )
        return self._collect_results(results)

    async def _attempt_stop_unlocked(self, camera: CameraNode):
        return await camera.gopro.http_command.set_shutter(
            shutter=constants.Toggle.DISABLE
        )

    async def stop_recording(self, name: str) -> dict[str, Any]:
        camera = self._camera(name)
        async with camera.lock:
            self._require_connected(camera)

            # Si la cámara nunca empezó a grabar, STOP es un no-op exitoso.
            state_before = await self._state_unlocked(camera)
            if not state_before["recording"]:
                return {
                    "camera": name,
                    "serial": camera.serial,
                    "ip": camera.ip,
                    "recording": False,
                    "status": state_before["status"],
                    "already_stopped": True,
                    "attempts": 0,
                    "recovered_session": False,
                }

            response = await self._attempt_stop_unlocked(camera)
            attempts = 1
            recovered_session = False

            if not response.ok:
                await self._reconnect_unlocked(camera)
                response = await self._attempt_stop_unlocked(camera)
                attempts = 2
                recovered_session = True

            if not response.ok:
                raise RuntimeError(
                    f"{name}: no se pudo detener grabación después de "
                    f"reconectar la sesión: {response.status}"
                )

            await asyncio.sleep(0.25)
            state_after = await self._state_unlocked(camera)
            if state_after["recording"]:
                raise RuntimeError(
                    f"{name}: shutter respondió SUCCESS pero el estado aún "
                    "indica grabación"
                )

            return {
                "camera": name,
                "serial": camera.serial,
                "ip": camera.ip,
                "recording": False,
                "status": str(response.status),
                "already_stopped": False,
                "attempts": attempts,
                "recovered_session": recovered_session,
            }

    async def stop_recording_all(self) -> dict[str, Any]:
        results = await asyncio.gather(
            *(self.stop_recording(name) for name in self.names()),
            return_exceptions=True,
        )
        return self._collect_results(results)

    @staticmethod
    def _require_connected(camera: CameraNode) -> None:
        if not camera.connected:
            raise RuntimeError(f"{camera.name}: GoPro no conectada")

    def _collect_results(self, results: list[Any]) -> dict[str, Any]:
        output: dict[str, Any] = {}
        for name, result in zip(self.names(), results):
            if isinstance(result, Exception):
                output[name] = {
                    "ok": False,
                    "error": type(result).__name__,
                    "message": str(result),
                }
            else:
                output[name] = {"ok": True, **result}
        return output
