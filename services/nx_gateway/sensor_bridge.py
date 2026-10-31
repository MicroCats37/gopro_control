import asyncio
import json
import os
import time
from typing import Any, AsyncIterator, Optional

import httpx
import websockets


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def enrich_sample(
    payload: Any,
    received_utc_ns: Optional[int] = None,
) -> Any:
    """Añade el sobre temporal de la NX sin tocar el timestamp de origen.

    ``source_utc_ns``/``utc_ns`` salen siempre del timestamp del sensor.
    ``nx_received_utc_ns`` documenta cuándo llegó el mensaje a la NX y nunca
    sustituye al instante de captura.
    """

    if not isinstance(payload, dict) or payload.get("bridge_error"):
        return payload

    timestamp = payload.get("timestamp")
    if not isinstance(timestamp, dict):
        timestamp = {}

    source_utc_ns = _as_int(timestamp.get("utc_ns"))
    if source_utc_ns is None:
        source_utc_ns = _as_int(payload.get("source_utc_ns"))
    if source_utc_ns is None or source_utc_ns <= 0:
        return payload

    enriched = dict(payload)
    enriched["source_utc_ns"] = source_utc_ns
    enriched["utc_ns"] = source_utc_ns
    enriched["nx_received_utc_ns"] = int(
        received_utc_ns if received_utc_ns is not None else time.time_ns()
    )

    monotonic_ns = _as_int(timestamp.get("monotonic_ns"))
    if monotonic_ns is None:
        monotonic_ns = _as_int(payload.get("monotonic_ns"))
    if monotonic_ns is not None:
        enriched["monotonic_ns"] = monotonic_ns

    timestamp_source = timestamp.get("timestamp_source") or payload.get(
        "timestamp_source"
    )
    if timestamp_source:
        enriched["timestamp_source"] = str(timestamp_source)

    return enriched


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
                        received_utc_ns = time.time_ns()
                        if isinstance(message, bytes):
                            message = message.decode("utf-8", errors="replace")
                        try:
                            payload = json.loads(message)
                        except json.JSONDecodeError:
                            payload = {"raw": message}
                        yield enrich_sample(payload, received_utc_ns)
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
