"""Gateway de sensores de la Raspberry: API HTTP + WebSocket.

Endpoints
---------

``GET /health``
    Estado del servicio, de los sensores y del almacén SQLite.
``GET /gnss/status``
    Estado detallado de los receptores GNSS (ZED-F9R y NEO-M8P).
``GET /imu/status``
    Estado detallado del ICM-20948 (incluye estadísticas de vibración).
``GET /telemetry/latest``
    Última muestra de telemetría publicada.
``WS /ws/telemetry``
    Flujo de telemetría. Al conectar, el servidor reenvía las muestras
    pendientes (store-and-forward) y después sigue con las muestras en vivo.

Flujo de datos
--------------

::

    sensors (hilos) -> lazo de muestreo -> SQLite (WAL) -> WS -> NX -> AGX
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .config import (
    GatewayConfig,
    Icm20948Config,
    NeoM8PConfig,
    ZedF9RConfig,
    load_config,
)
from .sensors.icm20948 import Icm20948Sensor
from .sensors.neo_m8p import NeoM8PSensor
from .sensors.zed_f9r import ZedF9RSensor
from .storage.sqlite_store import SqliteStore
from .telemetry.position import build_position
from .telemetry.schema import SampleTiming, TimestampSource

__all__ = ["app", "create_app", "main"]

LOGGER = logging.getLogger("rpi_sensor_gateway")

#: Candidatos de puerto para el GNSS de respaldo.
NEO_M8P_CANDIDATE_PORTS = (
    "/dev/ttyS0",
    "/dev/serial1",
    "/dev/ttyUSB0",
    "/dev/ttyUSB1",
    "/dev/ttyACM0",
)

#: Candidatos de bus I2C para el ICM-20948.
ICM20948_CANDIDATE_BUSES = (2, 1, 0, 3, 4, 5, 6, 7)


class SensorGateway:
    """Estado compartido del servicio: sensores, almacén y suscriptores."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self.store = SqliteStore(config.sqlite_path, config.retention_seconds)

        self.zed = ZedF9RSensor(
            port=config.zed.port,
            baud=config.zed.baud,
            enable_ubx=config.zed.enable_ubx,
        )
        self.neo_m8p = NeoM8PSensor(
            port=config.neo_m8p.port,
            baud=config.neo_m8p.baud,
            candidate_ports=NEO_M8P_CANDIDATE_PORTS,
            exclude_ports=(config.zed.port,),
            auto_discover=config.neo_m8p.auto_discover,
        )
        self.icm20948 = Icm20948Sensor(
            bus=config.icm20948.bus,
            address=config.icm20948.address,
            candidate_buses=ICM20948_CANDIDATE_BUSES,
            read_rate_hz=config.icm20948.read_rate_hz,
            window_s=config.icm20948.window_s,
            auto_discover=config.icm20948.auto_discover,
        )

        self._subscribers: Set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

        self.started_at = time.time()
        self.published = 0
        self.store_errors = 0
        self.broadcast_errors = 0

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    async def start(self) -> None:
        self.store.open()
        self.zed.start()
        self.neo_m8p.start()
        self.icm20948.start()
        self._task = asyncio.create_task(self._sampling_loop())
        LOGGER.info(
            "gateway iniciado: zed=%s@%s sqlite=%s",
            self.config.zed.port,
            self.config.zed.baud,
            self.config.sqlite_path,
        )

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self.zed.stop()
        self.neo_m8p.stop()
        self.icm20948.stop()
        self.store.close()
        LOGGER.info("gateway detenido")

    # ------------------------------------------------------------------
    # Muestreo
    # ------------------------------------------------------------------

    def build_sample(self) -> Dict[str, Any]:
        """Construye una muestra de telemetría a partir del estado actual."""

        zed_fix = self.zed.fix()
        neo_fix = self.neo_m8p.fix()

        # Antigüedad de cada fix, para la regla de validez.
        now_mono = time.monotonic()
        for fix in (zed_fix, neo_fix):
            if fix is not None and "age_s" not in fix:
                received = fix.get("received_at")
                if received is not None:
                    fix["age_s"] = max(0.0, now_mono - received)

        position = build_position(zed_fix, neo_fix, now_mono)

        # Timestamp: se prefiere el UTC del ZED-F9R; si no, el del sistema.
        timing = self._build_timing(zed_fix)

        return {
            "timestamp": timing.to_dict(),
            "position": position,
            "zed_f9r": zed_fix if zed_fix is not None else {"available": False, "reason": "no_data"},
            "neo_m8p": neo_fix if neo_fix is not None else {"available": False, "reason": "no_data"},
            "icm20948": self._icm_payload(),
        }

    def _build_timing(self, zed_fix: Optional[Dict[str, Any]]) -> SampleTiming:
        monotonic_ns = time.monotonic_ns()
        source_timestamp = None

        if zed_fix is not None and zed_fix.get("utc_valid") and zed_fix.get("utc_ns"):
            utc_ns = int(zed_fix["utc_ns"])
            source = TimestampSource.GNSS
            source_timestamp = zed_fix.get("source_timestamp")
        else:
            utc_ns = time.time_ns()
            source = TimestampSource.SYSTEM
            source_timestamp = datetime.now(timezone.utc).isoformat()

        utc_iso = datetime.fromtimestamp(utc_ns / 1e9, tz=timezone.utc).isoformat()

        return SampleTiming(
            utc_ns=utc_ns,
            utc_iso=utc_iso,
            monotonic_ns=monotonic_ns,
            source_timestamp=source_timestamp,
            timestamp_source=source,
        )

    def _icm_payload(self) -> Dict[str, Any]:
        sample = self.icm20948.sample()
        if sample is None:
            return {"available": False, "reason": "no_data"}
        payload = dict(sample)
        payload["window"] = self.icm20948.stats()
        return payload

    async def _sampling_loop(self) -> None:
        period = 1.0 / self.config.sample_rate_hz if self.config.sample_rate_hz > 0 else 0.1
        last_purge = time.monotonic()

        while not self._stopping:
            started = time.monotonic()
            try:
                sample = self.build_sample()
                await self._publish(sample)
            except Exception:
                LOGGER.exception("fallo en el lazo de muestreo")
                self.store_errors += 1

            if time.monotonic() - last_purge > 60.0:
                last_purge = time.monotonic()
                try:
                    self.store.purge_expired()
                except Exception:
                    LOGGER.exception("fallo al purgar muestras antiguas")

            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.0, period - elapsed))

    async def _publish(self, sample: Dict[str, Any]) -> None:
        """Guarda la muestra y la reparte a los consumidores WS.

        La muestra se guarda **siempre** como pendiente (``delivered = 0``) y
        solo se marca como entregada cuando el broadcast a los consumidores
        WebSocket ha funcionado. Si no hay consumidor, la muestra queda en la
        cola de reenvío (store-and-forward).
        """

        timing = sample["timestamp"]
        source = "zed_f9r" if sample["position"]["source"] == "zed_f9r" else (
            "neo_m8p_backup" if sample["position"]["source"] == "neo_m8p_backup" else "none"
        )

        try:
            record_id = self.store.store(
                utc_ns=int(timing["utc_ns"]),
                monotonic_ns=int(timing["monotonic_ns"]),
                source=source,
                payload=sample,
                delivered=False,
            )
        except Exception:
            LOGGER.exception("no se pudo guardar la muestra")
            self.store_errors += 1
            self.published += 1
            return

        self.published += 1

        if not self._subscribers:
            return

        sent = await self._broadcast(sample)
        if sent:
            try:
                self.store.mark_delivered([record_id])
            except Exception:
                LOGGER.exception("no se pudo marcar la muestra como entregada")

    async def _broadcast(self, sample: Dict[str, Any]) -> bool:
        """Envía la muestra a todos los consumidores. True si salió alguno."""

        if not self._subscribers:
            return False
        message = json.dumps(sample, separators=(",", ":"), default=str)
        sent = False
        dead: List[WebSocket] = []
        for socket in list(self._subscribers):
            try:
                await socket.send_text(message)
                sent = True
            except Exception:
                dead.append(socket)
        for socket in dead:
            self._subscribers.discard(socket)
            self.broadcast_errors += 1
        return sent

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------

    async def subscribe(self, socket: WebSocket) -> None:
        self._subscribers.add(socket)

    def unsubscribe(self, socket: WebSocket) -> None:
        self._subscribers.discard(socket)

    async def replay_pending(self, socket: WebSocket) -> int:
        """Reenvía las muestras pendientes y las marca como entregadas."""

        pending = self.store.pending(self.config.replay_limit)
        if not pending:
            return 0
        for record in pending:
            try:
                await socket.send_text(
                    json.dumps(record.payload, separators=(",", ":"), default=str)
                )
            except Exception:
                return len(pending)
        self.store.mark_delivered([record.id for record in pending])
        return len(pending)

    # ------------------------------------------------------------------
    # Estado
    # ------------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "service": "rpi-sensor-gateway",
            "version": "0.1.0",
            "uptime_s": round(time.time() - self.started_at, 3),
            "sample_rate_hz": self.config.sample_rate_hz,
            "published": self.published,
            "store_errors": self.store_errors,
            "broadcast_errors": self.broadcast_errors,
            "subscribers": len(self._subscribers),
            "sensors": {
                "zed_f9r": self.zed.status(),
                "neo_m8p": self.neo_m8p.status(),
                "icm20948": self.icm20948.status(),
            },
            "store": self.store.stats(),
        }


def create_app(config: Optional[GatewayConfig] = None) -> FastAPI:
    """Construye la aplicación FastAPI."""

    settings = config or load_config()
    gateway = SensorGateway(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await gateway.start()
        try:
            yield
        finally:
            await gateway.stop()

    application = FastAPI(
        title="Raspberry Sensor Gateway",
        version="0.1.0",
        description=(
            "Gateway de sensores de la Raspberry (ZED-F9R, NEO-M8P, ICM-20948). "
            "Publica telemetría por WebSocket para la NX y la AGX."
        ),
        lifespan=lifespan,
    )

    application.state.gateway = gateway

    @application.get("/health")
    async def health():
        return gateway.health()

    @application.get("/gnss/status")
    async def gnss_status():
        return {
            "ok": True,
            "zed_f9r": gateway.zed.status(),
            "neo_m8p": gateway.neo_m8p.status(),
        }

    @application.get("/imu/status")
    async def imu_status():
        zed_status = gateway.zed.status()
        return {
            "ok": True,
            "icm20948": gateway.icm20948.status(),
            "zed_f9r_internal_imu": zed_status.get("esf_ins"),
            "zed_f9r_esf_alg": zed_status.get("esf_alg"),
        }

    @application.get("/telemetry/latest")
    async def telemetry_latest():
        payload = gateway.store.latest_payload()
        if payload is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "no_samples", "message": "todavía no hay muestras"},
            )
        return payload

    @application.websocket("/ws/telemetry")
    async def ws_telemetry(websocket: WebSocket):
        await websocket.accept()
        await gateway.subscribe(websocket)
        try:
            replayed = await gateway.replay_pending(websocket)
            if replayed:
                LOGGER.info("reenviadas %d muestras pendientes", replayed)
            while True:
                # El flujo vivo se emite por _broadcast(); este await mantiene
                # el socket abierto y detecta la desconexión del cliente.
                await websocket.receive_text()
        except WebSocketDisconnect:
            return
        except Exception:
            return
        finally:
            gateway.unsubscribe(websocket)

    return application


app = create_app()


def main() -> None:  # pragma: no cover - punto de entrada
    import uvicorn

    settings = load_config()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Se reutiliza la instancia ya creada: pasar la cadena de importación
    # volvería a ejecutar el módulo y crearía un segundo gateway.
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
