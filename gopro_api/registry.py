import asyncio
import json
from pathlib import Path
from typing import Any

from .controller import CameraController

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = BASE_DIR / "config" / "cameras.json"


class CameraRegistry:
    """Registro central de cámaras y operaciones individuales/grupales."""

    def __init__(self, config_path: str | Path = DEFAULT_CONFIG):
        config_path = Path(config_path)
        raw = json.loads(config_path.read_text(encoding="utf-8"))

        self.controllers: dict[str, CameraController] = {
            camera_id: CameraController(camera_id, cfg)
            for camera_id, cfg in raw.items()
        }

    def camera_ids(self, enabled_only: bool = False) -> list[str]:
        ids = list(self.controllers.keys())
        if enabled_only:
            ids = [cid for cid in ids if self.controllers[cid].enabled]
        return ids

    def get(self, camera_id: str) -> CameraController:
        try:
            return self.controllers[camera_id]
        except KeyError as exc:
            raise KeyError(
                f"Cámara desconocida: {camera_id}. "
                f"Disponibles: {', '.join(self.camera_ids())}"
            ) from exc

    def list(self) -> list[dict[str, Any]]:
        return [controller.descriptor() for controller in self.controllers.values()]

    async def _run_group(self, method_name: str) -> dict[str, Any]:
        camera_ids = self.camera_ids(enabled_only=True)
        coroutines = [getattr(self.get(cid), method_name)() for cid in camera_ids]
        results = await asyncio.gather(*coroutines, return_exceptions=True)

        output: dict[str, Any] = {}
        for camera_id, result in zip(camera_ids, results):
            if isinstance(result, Exception):
                output[camera_id] = {
                    "ok": False,
                    "error": type(result).__name__,
                    "message": str(result),
                }
            else:
                output[camera_id] = {"ok": True, "result": result}
        return output

    async def connect_all(self):
        return await self._run_group("connect")

    async def disconnect_all(self):
        return await self._run_group("disconnect")

    async def get_state_all(self):
        return await self._run_group("get_state")

    async def get_battery_all(self):
        return await self._run_group("get_battery_state")

    async def start_recording_all(self):
        return await self._run_group("start_recording")

    async def stop_recording_all(self):
        return await self._run_group("stop_recording")

    async def stop_all_streams(self):
        return await self._run_group("stop_stream")

    async def shutdown(self):
        """Detiene streams y cierra sesiones sin impedir el apagado por un error."""
        for camera_id in self.camera_ids(enabled_only=True):
            controller = self.get(camera_id)
            try:
                if controller.streaming:
                    await controller.stop_stream()
            except Exception:
                pass

            try:
                if controller.gopro is not None and controller.gopro.is_open:
                    await controller.disconnect()
            except Exception:
                pass
