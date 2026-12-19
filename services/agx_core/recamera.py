import os
from typing import Any

import httpx


class ReCameraServiceClient:
    """Cliente del servicio reCamera (fuente de video externa).

    La base URL se configura con ``RECAMERA_SERVICE_BASE``: apunta al servicio
    en la AGX durante la fase temporal y al servicio en la NX en destino final.
    """

    def __init__(self) -> None:
        self.http_base = os.getenv(
            "RECAMERA_SERVICE_BASE",
            "http://127.0.0.1:8020",
        ).rstrip("/")

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 10.0,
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
