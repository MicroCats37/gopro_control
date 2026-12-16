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
``GET /telemetry/history``
    Historial local paginado por rango UTC y fuente.
``GET /storage/status``
    Estado del almacén SQLite local.
``GET /storage/pending``
    Muestras pendientes de entrega (solo lectura).
``WS /ws/telemetry``
    Flujo de telemetría. Al conectar, el servidor reenvía las muestras
    pendientes (store-and-forward) y después sigue con las muestras en vivo.
    Cada mensaje incluye ``delivery_mode`` (``replay`` o ``live``).

Flujo de datos
--------------

::

    sensors (hilos) -> lazo de muestreo -> SQLite (WAL) -> WS -> NX -> AGX
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .config import (
    GatewayConfig,
    Icm20948Config,
    ICM20948_CANDIDATE_BUSES,
    NeoM8PConfig,
    NEO_M8P_CANDIDATE_PORTS,
    ZedF9RConfig,
    load_config,
)
from .sensors.icm20948 import Icm20948Sensor
from .sensors.neo_m8p import NeoM8PSensor
from .sensors.zed_f9r import ZedF9RSensor
from .storage.sqlite_store import SqliteStore, StorageWriteBlocked
from .telemetry.clock import ClockSyncMonitor
from .telemetry.position import MAX_FIX_AGE_S, build_position
from .telemetry.schema import (
    SampleTiming,
    TimestampSource,
    make_sample_id,
    normalize_sample,
)

__all__ = ["app", "create_app", "main"]

LOGGER = logging.getLogger("rpi_sensor_gateway")

#: Separación mínima entre avisos de "escritura bloqueada" mientras el disco
#: sigue crítico: el lazo publica a 10 Hz y un aviso por muestra sería spam.
_WRITE_BLOCK_LOG_INTERVAL_S = 60.0

# Los candidatos de puerto del GNSS de respaldo y de bus I2C del ICM-20948
# viven en ``config`` para que la Raspberry y la AGX usen las mismas listas.



class SensorGateway:
    """Estado compartido del servicio: sensores, almacén y suscriptores."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self.store = SqliteStore(
            config.sqlite_path,
            config.retention_seconds,
            max_db_mb=config.max_db_mb,
            min_free_disk_percent=config.min_free_disk_percent,
            critical_free_disk_percent=config.critical_free_disk_percent,
            batch_size=config.retention_batch_size,
        )
        self.clock = ClockSyncMonitor()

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
        #: Serializa "guardar + emitir" frente a "replay + suscribir", para que
        #: el replay siempre preceda al flujo vivo y no haya duplicados.
        self._delivery_lock = asyncio.Lock()
        #: Contador monótono para el ``sample_id`` determinista del proceso.
        self._sequence = itertools.count(1)
        self._task: Optional[asyncio.Task] = None
        self._cleanup_task: Optional[asyncio.Task] = None
        self._stopping = False

        self.started_at = time.time()
        self.published = 0
        self.store_errors = 0
        self.broadcast_errors = 0
        self.replay_samples = 0
        self.replay_batches = 0
        #: Último UTC emitido. Evita que una actualización de NAV-PVT con
        #: latencia variable haga retroceder el instante de una muestra.
        self._last_utc_ns: Optional[int] = None
        #: Instante (monotónico) del último aviso de escritura bloqueada.
        self._write_block_logged_at: Optional[float] = None

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    async def start(self) -> None:
        self.store.open()
        self.zed.start()
        self.neo_m8p.start()
        self.icm20948.start()
        self._task = asyncio.create_task(self._sampling_loop())
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        LOGGER.info(
            "gateway iniciado: zed=%s@%s sqlite=%s retencion=%ss max_db=%sMB lote=%s",
            self.config.zed.port,
            self.config.zed.baud,
            self.config.sqlite_path,
            self.config.retention_seconds,
            self.config.max_db_mb,
            self.config.retention_batch_size,
        )

    async def stop(self) -> None:
        self._stopping = True
        for task in (self._task, self._cleanup_task):
            if task is not None:
                task.cancel()
                try:
                    await task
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

        # Jerarquía temporal: ZED -> NEO -> reloj sincronizado -> holdover.
        timing = self._build_timing(zed_fix, neo_fix)
        sequence = next(self._sequence)

        return {
            "sample_id": make_sample_id(timing.utc_ns, sequence),
            "timestamp": timing.to_dict(),
            "position": position,
            "zed_f9r": zed_fix if zed_fix is not None else {"available": False, "reason": "no_data"},
            "neo_m8p": neo_fix if neo_fix is not None else {"available": False, "reason": "no_data"},
            "icm20948": self._icm_payload(),
        }

    def _build_timing(
        self,
        zed_fix: Optional[Dict[str, Any]],
        neo_fix: Optional[Dict[str, Any]],
    ) -> SampleTiming:
        monotonic_ns = time.monotonic_ns()

        for fix, source in (
            (zed_fix, TimestampSource.ZED_GNSS),
            (neo_fix, TimestampSource.NEO_GNSS),
        ):
            if fix is None or not fix.get("utc_valid") or not fix.get("utc_ns"):
                continue
            age_s = fix.get("age_s")
            try:
                age = float(age_s) if age_s is not None else None
            except (TypeError, ValueError):
                age = None
            if age is not None and age > MAX_FIX_AGE_S:
                continue

            anchor_ns = int(fix["utc_ns"])
            # El GNSS entrega UTC a 1 Hz y el lazo publica a 10 Hz. Se conserva
            # el ancla UTC del receptor y se avanza con el reloj monotónico
            # local: no se usa la hora de recepción de la NX/AGX y cada
            # muestra conserva un instante distinto para la fusión.
            elapsed_ns = int(max(0.0, age or 0.0) * 1_000_000_000)
            utc_ns = anchor_ns + elapsed_ns
            if self._last_utc_ns is not None and utc_ns <= self._last_utc_ns:
                utc_ns = self._last_utc_ns + 1
            self._last_utc_ns = utc_ns
            utc_iso = datetime.fromtimestamp(
                utc_ns / 1e9, tz=timezone.utc
            ).isoformat()
            return SampleTiming(
                utc_ns=utc_ns,
                utc_iso=utc_iso,
                monotonic_ns=monotonic_ns,
                source_timestamp=fix.get("source_timestamp"),
                timestamp_source=source,
                source_utc_ns=utc_ns,
                utc_anchor_ns=anchor_ns,
                monotonic_elapsed_ns=elapsed_ns,
            )

        clock = self.clock.status()
        utc_ns = time.time_ns()
        if self._last_utc_ns is not None and utc_ns <= self._last_utc_ns:
            utc_ns = self._last_utc_ns + 1
        self._last_utc_ns = utc_ns
        utc_iso = datetime.fromtimestamp(utc_ns / 1e9, tz=timezone.utc).isoformat()
        try:
            source = TimestampSource(clock.timestamp_source)
        except ValueError:
            source = TimestampSource.SYSTEM

        return SampleTiming(
            utc_ns=utc_ns,
            utc_iso=utc_iso,
            monotonic_ns=monotonic_ns,
            source_timestamp=utc_iso,
            timestamp_source=source,
            source_utc_ns=utc_ns,
            clock_sync=clock.to_dict(),
        )

    def _icm_payload(self) -> Dict[str, Any]:
        sample = self.icm20948.sample()
        if sample is None:
            return {"available": False, "reason": "no_data"}
        payload = dict(sample)
        payload["window"] = self.icm20948.stats()
        return payload

    async def _sampling_loop(self) -> None:
        """Adquisición y publicación. Nunca ejecuta la limpieza aquí."""

        period = 1.0 / self.config.sample_rate_hz if self.config.sample_rate_hz > 0 else 0.1

        while not self._stopping:
            started = time.monotonic()
            try:
                sample = self.build_sample()
                await self._publish(sample)
            except Exception:
                LOGGER.exception("fallo en el lazo de muestreo")
                self.store_errors += 1

            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.0, period - elapsed))

    async def _cleanup_loop(self) -> None:
        """Worker periódico de retención, fuera del hot path de adquisición.

        ``run_cleanup`` se ejecuta en un hilo aparte y suelta el cerrojo de
        SQLite entre lotes, de modo que los ``INSERT`` del lazo de muestreo
        pueden intercalarse. Un error de limpieza se registra y el worker
        continúa; nunca detiene la adquisición.
        """

        interval = max(1.0, float(self.config.retention_check_interval_seconds))
        while not self._stopping:
            try:
                result = await asyncio.to_thread(self.store.run_cleanup)
                if result.get("error"):
                    LOGGER.error("retención: %s", result["error"])
                elif result.get("deleted_rows"):
                    LOGGER.info(
                        "retención: %s filas borradas (edad=%s tamaño=%s disco=%s), "
                        "estado=%s disco_libre=%s%%",
                        result["deleted_rows"],
                        result["deleted_by_age"],
                        result["deleted_by_size"],
                        result["deleted_by_disk"],
                        result["storage_state"],
                        result["disk_free_percent"],
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("fallo en el worker de retención")
            await asyncio.sleep(interval)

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

        async with self._delivery_lock:
            try:
                record_id = self.store.store(
                    utc_ns=int(timing["utc_ns"]),
                    monotonic_ns=int(timing["monotonic_ns"]),
                    source=source,
                    payload=sample,
                    delivered=False,
                )
            except StorageWriteBlocked as exc:
                # Rechazo esperado por disco crítico: sin traceback por
                # muestra, se cuenta el error y el lazo sigue vivo.
                self._log_write_blocked(exc)
                self.store_errors += 1
                self.published += 1
                return
            except Exception:
                LOGGER.exception("no se pudo guardar la muestra")
                self.store_errors += 1
                self.published += 1
                return

            self._write_block_logged_at = None
            self.published += 1

            if not self._subscribers:
                return

            sent = await self._broadcast(sample)
            if sent:
                try:
                    self.store.mark_delivered([record_id])
                except Exception:
                    LOGGER.exception("no se pudo marcar la muestra como entregada")

    def _log_write_blocked(self, exc: Exception) -> None:
        """Avisa del bloqueo de escritura sin volcar un traceback por muestra."""

        now = time.monotonic()
        last = self._write_block_logged_at
        if last is None or (now - last) >= _WRITE_BLOCK_LOG_INTERVAL_S:
            self._write_block_logged_at = now
            LOGGER.warning("escritura bloqueada por disco crítico: %s", exc)

    async def _broadcast(
        self, sample: Dict[str, Any], delivery_mode: str = "live"
    ) -> bool:
        """Envía la muestra a todos los consumidores. True si salió alguno."""

        if not self._subscribers:
            return False
        payload = normalize_sample(sample)
        payload["delivery_mode"] = delivery_mode
        message = json.dumps(payload, separators=(",", ":"), default=str)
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

    async def attach(self, socket: WebSocket) -> int:
        """Drena todo el backlog en lotes y después suscribe el flujo vivo.

        El replay se repite en lotes de ``REPLAY_LIMIT`` (500 por defecto)
        hasta que no quedan pendientes. Así una sola conexión vacía un backlog
        mayor que un lote sin exigir reconexiones manuales. El cerrojo se
        mantiene durante el drenaje para que el replay preceda siempre al
        flujo vivo y no haya duplicados; las muestras nuevas esperan en el
        lazo de muestreo y se emiten como ``live`` al terminar.
        """

        total = 0
        batches = 0
        async with self._delivery_lock:
            while True:
                replayed = await self.replay_pending(socket)
                batches += 1
                total += replayed
                if replayed <= 0:
                    break
                if replayed < self.config.replay_limit:
                    break
            self._subscribers.add(socket)
        self.replay_samples += total
        self.replay_batches += batches
        return total

    async def replay_pending(self, socket: WebSocket) -> int:
        """Reenvía las pendientes en orden de inserción y las marca entregadas.

        Solo marca las que se enviaron con éxito, de modo que un corte a mitad
        de replay no pierde muestras: las no enviadas siguen pendientes.
        """

        pending = self.store.pending(self.config.replay_limit)
        if not pending:
            return 0

        sent_ids: List[int] = []
        for record in pending:
            payload = normalize_sample(record.payload, fallback_sequence=record.id)
            payload["delivery_mode"] = "replay"
            try:
                await socket.send_text(
                    json.dumps(payload, separators=(",", ":"), default=str)
                )
            except Exception:
                break
            sent_ids.append(record.id)

        if sent_ids:
            self.store.mark_delivered(sent_ids)
        return len(sent_ids)

    # ------------------------------------------------------------------
    # Estado
    # ------------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        store = self.store.stats()
        storage_state = store["storage_state"]
        # Una limpieza normal (cleanup_active=true) no vuelve unhealthy al
        # servicio; solo el estado crítico de almacenamiento lo hace.
        healthy = storage_state != "critical"
        return {
            "ok": healthy,
            "status": storage_state,
            "storage_state": storage_state,
            "disk_free_percent": store["disk_free_percent"],
            "disk_full_risk": store["disk_full_risk"],
            "cleanup_active": store["cleanup_active"],
            "writes_blocked": store["writes_blocked"],
            "pending_records": store["pending"],
            "service": "rpi-sensor-gateway",
            "version": "0.1.0",
            "uptime_s": round(time.time() - self.started_at, 3),
            "sample_rate_hz": self.config.sample_rate_hz,
            "published": self.published,
            "store_errors": self.store_errors,
            "broadcast_errors": self.broadcast_errors,
            "subscribers": len(self._subscribers),
            "replay_samples": self.replay_samples,
            "replay_batches": self.replay_batches,
            "clock": self.clock.status().to_dict(),
            "sensors": {
                "zed_f9r": self.zed.status(),
                "neo_m8p": self.neo_m8p.status(),
                "icm20948": self.icm20948.status(),
            },
            "store": store,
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
        record = gateway.store.latest()
        if record is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "no_samples", "message": "todavía no hay muestras"},
            )
        return normalize_sample(record.payload, fallback_sequence=record.id)

    @application.get("/telemetry/history")
    async def telemetry_history(
        from_ns: Optional[int] = Query(None, ge=0),
        to_ns: Optional[int] = Query(None, ge=0),
        limit: int = Query(500, ge=1, le=5000),
        source: Optional[str] = None,
    ):
        if from_ns is not None and to_ns is not None and from_ns > to_ns:
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "error": "invalid_range",
                    "message": "from_ns no puede ser mayor que to_ns",
                },
            )
        records = gateway.store.history(
            from_ns=from_ns,
            to_ns=to_ns,
            limit=limit,
            source=source,
        )
        items = [
            normalize_sample(record.payload, fallback_sequence=record.id)
            for record in records
        ]
        return {
            "count": len(items),
            "from_ns": from_ns,
            "to_ns": to_ns,
            "limit": limit,
            "source": source,
            "items": items,
        }

    @application.get("/storage/status")
    async def storage_status():
        return gateway.store.storage_status()

    @application.get("/storage/pending")
    async def storage_pending(limit: int = Query(500, ge=1, le=5000)):
        records = gateway.store.pending(limit)
        items = []
        for record in records:
            payload = normalize_sample(record.payload, fallback_sequence=record.id)
            items.append(
                {
                    "id": record.id,
                    "sample_id": payload.get("sample_id"),
                    "utc_ns": record.utc_ns,
                    "monotonic_ns": record.monotonic_ns,
                    "source": record.source,
                    "delivered": record.delivered,
                    "created_at": record.created_at,
                    "payload": payload,
                }
            )
        return {"count": len(items), "limit": limit, "items": items}

    @application.websocket("/ws/telemetry")
    async def ws_telemetry(websocket: WebSocket):
        await websocket.accept()
        try:
            replayed = await gateway.attach(websocket)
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
