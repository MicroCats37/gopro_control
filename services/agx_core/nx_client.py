import json
import os
from typing import Any, AsyncIterator

import httpx
import websockets


class NXGatewayClient:
    """Cliente de la API Edge Gateway ejecutándose en la Orin NX."""

    def __init__(self) -> None:
        # Dirección validada del enlace privado AGX <-> NX.
        # Puede sobrescribirse por variables de entorno para otros despliegues.
        self.http_base = os.getenv(
            "NX_GATEWAY_HTTP_BASE",
            "http://10.42.0.133:8001",
        ).rstrip("/")
        self.ws_base = os.getenv(
            "NX_GATEWAY_WS_BASE",
            "ws://10.42.0.133:8001",
        ).rstrip("/")

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method,
                f"{self.http_base}{path}",
                params=params,
                json=json_body,
            )
            response.raise_for_status()
            if not response.content:
                return None
            return response.json()

    async def health(self):
        return await self.request("GET", "/health", timeout=3.0)

    async def websocket(self, path: str) -> AsyncIterator[Any]:
        url = f"{self.ws_base}{path}"
        async with websockets.connect(
            url,
            open_timeout=5,
            ping_interval=20,
            ping_timeout=20,
        ) as socket:
            async for message in socket:
                if isinstance(message, bytes):
                    message = message.decode("utf-8", errors="replace")
                try:
                    yield json.loads(message)
                except json.JSONDecodeError:
                    yield {"raw": message}
