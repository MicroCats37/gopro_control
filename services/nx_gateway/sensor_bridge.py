import asyncio
import json
import os
from typing import Any, AsyncIterator

import httpx
import websockets


class RaspberrySensorBridge:
    """Cliente de la Raspberry conectada al segundo RJ45 de la NX.

    La Raspberry mantiene su propia API. Este bridge no interpreta ni fusiona
    la telemetría: únicamente comprueba salud y reenvía mensajes hacia la AGX.
    """

    def __init__(self) -> None:
        # La Raspberry vive en el enlace privado NX <-> Raspberry
        # (10.43.0.0/24: NX eth0 10.43.0.1, Raspberry 10.43.0.2).
        # Estos defaults coinciden con config/system.example.env; el entorno
        # manda por encima de ellos.
        self.http_base = os.getenv("RASPBERRY_HTTP_BASE", "http://10.43.0.2:9000").rstrip("/")
        self.ws_url = os.getenv("RASPBERRY_WS_URL", "ws://10.43.0.2:9000/ws/telemetry")

    async def health(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                response = await client.get(f"{self.http_base}/health")
                response.raise_for_status()
                payload = response.json()
            return {"ok": True, "raspberry": payload}
        except Exception as exc:
            return {
                "ok": False,
                "error": type(exc).__name__,
                "message": str(exc),
                "http_base": self.http_base,
            }

    async def stream(self) -> AsyncIterator[dict[str, Any]]:
        """Entrega mensajes JSON de la Raspberry con reconexión automática."""
        while True:
            try:
                async with websockets.connect(
                    self.ws_url,
                    open_timeout=4,
                    ping_interval=20,
                    ping_timeout=20,
                ) as socket:
                    async for message in socket:
                        if isinstance(message, bytes):
                            message = message.decode("utf-8", errors="replace")
                        try:
                            payload = json.loads(message)
                        except json.JSONDecodeError:
                            payload = {"raw": message}
                        yield payload
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                yield {
                    "bridge_error": True,
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "source": self.ws_url,
                }
                await asyncio.sleep(2.0)
