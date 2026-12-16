"""Cliente del worker del pantógrafo desde el AGX Core.

El Core no habla RTSP ni procesa imagen: sólo le pide al worker el estado,
le da órdenes de arranque y parada, y le hace de proxy del feed MJPEG. La
cámara siempre se resuelve contra el catálogo permitido: el frontend nunca
envía una URL ni un comando.
"""

from __future__ import annotations

import os
from typing import AsyncIterator

import httpx

from services.pantograph_worker.config import (
    InvalidCameraConfigError,
    PantographCamera,
    PantographCameraCatalog,
    UnknownCameraError,
)
from services.pantograph_worker.mjpeg import DEFAULT_BOUNDARY, MIXED_CONTENT_TYPE

WORKER_BASE_ENV = "PANTOGRAPH_WORKER_BASE"
DEFAULT_WORKER_BASE = "http://127.0.0.1:8010"
CONTROL_TIMEOUT_S = 10.0


def worker_base_url() -> str:
    """Base del servicio del worker (siempre en local de la AGX)."""

    return (os.getenv(WORKER_BASE_ENV) or DEFAULT_WORKER_BASE).rstrip("/")


def pantograph_catalog() -> PantographCameraCatalog:
    """Catálogo de cámaras permitidas para el pantógrafo."""

    return PantographCameraCatalog.load()


def allowed_camera(camera_id: str) -> PantographCamera:
    """Devuelve la cámara permitida o lanza ``UnknownCameraError``."""

    return pantograph_catalog().get(camera_id)


class PantographWorkerError(RuntimeError):
    """El worker del pantógrafo no respondió o respondió con error."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class PantographWorkerClient:
    """Cliente HTTP del worker del pantógrafo."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = CONTROL_TIMEOUT_S,
    ) -> None:
        self._base_url = (base_url or worker_base_url()).rstrip("/")
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        return self._base_url

    def video_feed_url(self, camera_id: str) -> str:
        return (
            f"{self._base_url}/api/v1/pantograph/"
            f"{camera_id}/video_feed"
        )

    async def status(self, camera_id: str) -> dict:
        return await self._request("GET", f"/api/v1/pantograph/{camera_id}/status")

    async def start(
        self,
        camera_id: str,
        *,
        source_file: str | None = None,
        calibration: dict | None = None,
    ) -> dict:
        body: dict | None = None
        if source_file is not None or calibration is not None:
            body = {}
            if source_file is not None:
                body["source_file"] = source_file
            if calibration is not None:
                body["calibration"] = calibration

        return await self._request(
            "POST",
            f"/api/v1/pantograph/{camera_id}/start",
            json=body,
        )

    async def stop(self, camera_id: str) -> dict:
        return await self._request("POST", f"/api/v1/pantograph/{camera_id}/stop")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
    ) -> dict:
        url = f"{self._base_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(method, url, json=json)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise PantographWorkerError(
                f"el worker del pantógrafo respondió {exc.response.status_code}",
                status_code=exc.response.status_code,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - se traduce a error de gateway
            raise PantographWorkerError(
                f"el worker del pantógrafo no responde ({type(exc).__name__})"
            ) from exc

        if not isinstance(payload, dict):
            raise PantographWorkerError("el worker devolvió una respuesta inesperada")

        return payload

    async def stream_video_feed(
        self,
        camera_id: str,
    ) -> AsyncIterator[bytes]:
        """Itera los bytes del feed MJPEG del worker."""

        url = self.video_feed_url(camera_id)
        client = httpx.AsyncClient(timeout=None)
        try:
            request = client.build_request("GET", url)
            response = await client.send(request, stream=True)
        except Exception as exc:  # noqa: BLE001 - se traduce a error de gateway
            await client.aclose()
            raise PantographWorkerError(
                f"el worker del pantógrafo no responde ({type(exc).__name__})"
            ) from exc

        if response.status_code >= 400:
            await response.aclose()
            await client.aclose()
            raise PantographWorkerError(
                f"el worker del pantógrafo respondió {response.status_code}",
                status_code=response.status_code,
            )

        async def iterator() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        return iterator()


__all__ = [
    "DEFAULT_BOUNDARY",
    "MIXED_CONTENT_TYPE",
    "PantographCamera",
    "PantographCameraCatalog",
    "PantographWorkerClient",
    "PantographWorkerError",
    "UnknownCameraError",
    "InvalidCameraConfigError",
    "allowed_camera",
    "pantograph_catalog",
    "worker_base_url",
]
