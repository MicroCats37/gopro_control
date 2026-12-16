"""Almacén SQLite de muestras de telemetría (WAL + store-and-forward).

Esquema
-------

``sensor_samples``
    ``id``            autoincremental, clave primaria.
    ``utc_ns``        instante UTC de la muestra (ns desde epoch).
    ``monotonic_ns``  reloj monotónico del emisor (ns).
    ``source``        receptor/sensor que originó la muestra.
    ``payload_json``  muestra completa serializada.
    ``delivered``     0 = pendiente de entregar a un consumidor WS.
    ``created_at``    instante de escritura (ns desde epoch).

Índices: ``utc_ns`` (fusión temporal) y ``delivered`` (cola de reenvío).

La base se abre en modo **WAL** (write-ahead log) para que las lecturas
(coalesce de ``/telemetry/latest``) no bloqueen a las escrituras del lazo de
muestreo.

Store-and-forward
-----------------

Cada muestra se guarda siempre. ``delivered`` vale ``0`` mientras no haya
un consumidor WebSocket que la haya recibido. Cuando un consumidor se
conecta, el servicio le reenvía las muestras pendientes en orden y marca
``delivered = 1``. **No** se borra nada al entregar: el borrado solo ocurre
por retención, para poder auditar lo entregado.

Retención y seguridad de disco
------------------------------

La limpieza es **siempre** sobre ``delivered = 1``. Las muestras pendientes
(``delivered = 0``) son intocables: si no caben, el estado pasa a ``critical``
y se reporta, pero no se pierden.

Orden de borrado:

1. por edad: ``utc_ns < now - retention_seconds``;
2. por tamaño: las entregadas más antiguas hasta que el tamaño efectivo
   (páginas vivas + WAL) baje del límite con margen;
3. por disco: si el filesystem baja del mínimo, se acelera el borrado de
   entregadas para liberar WAL y reutilizar páginas.

Cada ``DELETE`` va en lotes cortos y con ``commit`` por lote. Así el lazo de
adquisición puede intercalar sus ``INSERT`` entre lotes. No se hace ``VACUUM``
completo: las páginas liberadas se reutilizan y el WAL se controla con
``wal_checkpoint(PASSIVE/TRUNCATE)``.

Recuperación de espacio físico
------------------------------

Las bases **nuevas** se crean con ``PRAGMA auto_vacuum=INCREMENTAL``. Tras un
borrado significativo de entregadas se ejecuta ``incremental_vacuum(N)`` con
``N`` **acotado** para devolver al disco parte de las páginas libres, sin
bloquear la adquisición ni pagar un ``VACUUM`` completo. En bases antiguas
(``auto_vacuum=NONE``) el pragma es un no-op y el espacio sigue reutilizándose
desde la freelist.

Bloqueo de escritura por disco crítico
--------------------------------------

Si el filesystem baja de ``critical_free_disk_percent``, ``store()`` rechaza
las escrituras nuevas con :class:`StorageWriteBlocked` **antes** de tocar
SQLite, y el bloqueo solo se levanta cuando el espacio libre vuelve a estar
por encima de ``min_free_disk_percent`` (histéresis). Nunca se borran filas
pendientes (``delivered = 0``) para recuperar espacio: se prefiere dejar de
escribir antes que perder datos aún no entregados.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

__all__ = ["SampleRecord", "SqliteStore", "StorageWriteBlocked"]

LOGGER = logging.getLogger("rpi_sensor_gateway.sqlite_store")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sensor_samples (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    utc_ns        INTEGER NOT NULL,
    monotonic_ns  INTEGER NOT NULL,
    source        TEXT    NOT NULL,
    payload_json  TEXT    NOT NULL,
    delivered     INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sensor_samples_utc_ns ON sensor_samples (utc_ns);
CREATE INDEX IF NOT EXISTS idx_sensor_samples_delivered ON sensor_samples (delivered);
"""

_BYTES_PER_MB = 1024 * 1024
#: Objetivo de tamaño efectivo al limpiar por tamaño: 90 % del máximo.
_SAFE_DB_MARGIN = 0.90
#: Topes por ejecución para no convertir una limpieza en un borrado masivo.
_MAX_SIZE_BATCHES_PER_RUN = 100
_MAX_DISK_BATCHES_PER_RUN = 10
#: WAL por encima de este tamaño (o del 10 % del máximo) se trunca.
_MIN_WAL_TRUNCATE_BYTES = 64 * _BYTES_PER_MB
#: Tope de páginas libres devueltas al disco por ciclo de limpieza.
#: Con páginas de 4 KiB son ~16 MiB por ejecución: espacio devuelto de forma
#: acotada, sin convertir la limpieza en un ``VACUUM`` completo.
_MAX_INCREMENTAL_VACUUM_PAGES = 4096
#: Tope de llamadas al pragma por ciclo (cada llamada devuelve al menos una
#: página; el bucle solo se repite si el driver no agota la sentencia).
_MAX_INCREMENTAL_VACUUM_CALLS = 8
#: Valor de ``PRAGMA auto_vacuum`` para ``INCREMENTAL``.
_AUTO_VACUUM_INCREMENTAL = 2


class StorageWriteBlocked(RuntimeError):
    """``store()`` rechazó la escritura por disco crítico.

    Se lanza **antes** de tocar SQLite: no hay ``INSERT``, no hay transacción
    y no se borra nada. Las filas pendientes (``delivered = 0``) siguen
    intactas; el bloqueo se levanta cuando el espacio libre vuelve a estar
    por encima de ``min_free_disk_percent``.
    """


class SampleRecord:
    """Una fila de ``sensor_samples``."""

    __slots__ = ("id", "utc_ns", "monotonic_ns", "source", "payload", "delivered", "created_at")

    def __init__(
        self,
        id: int,
        utc_ns: int,
        monotonic_ns: int,
        source: str,
        payload: Dict[str, Any],
        delivered: bool,
        created_at: int,
    ) -> None:
        self.id = id
        self.utc_ns = utc_ns
        self.monotonic_ns = monotonic_ns
        self.source = source
        self.payload = payload
        self.delivered = delivered
        self.created_at = created_at

    def __repr__(self) -> str:  # pragma: no cover - ayuda de depuración
        return "SampleRecord(id=%s, utc_ns=%s, delivered=%s)" % (
            self.id,
            self.utc_ns,
            self.delivered,
        )


class SqliteStore:
    """Almacén thread-safe de muestras de telemetría."""

    def __init__(
        self,
        path: str,
        retention_seconds: float = 3600.0,
        max_db_mb: float = 2048.0,
        min_free_disk_percent: float = 20.0,
        critical_free_disk_percent: float = 10.0,
        batch_size: int = 2000,
    ) -> None:
        self.path = path
        self.retention_seconds = float(retention_seconds)
        self.max_db_mb = float(max_db_mb)
        self.min_free_disk_percent = float(min_free_disk_percent)
        self.critical_free_disk_percent = min(
            float(critical_free_disk_percent), self.min_free_disk_percent
        )
        self.batch_size = max(1, int(batch_size))

        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._writes = 0
        self._write_errors = 0
        #: Tope de páginas libres a devolver al disco por ciclo (acotado).
        self.max_incremental_vacuum_pages = _MAX_INCREMENTAL_VACUUM_PAGES
        #: Bloqueo de escritura por disco crítico (histéresis).
        self._writes_blocked = False

        # Estado del worker de retención, expuesto en /storage/status y /health.
        self.cleanup_active = False
        self.cleanup_last_run: Optional[float] = None
        self.cleanup_last_deleted_rows = 0
        self.cleanup_total_deleted_rows = 0
        self.cleanup_last_deleted_by_age = 0
        self.cleanup_last_deleted_by_size = 0
        self.cleanup_last_deleted_by_disk = 0
        self.cleanup_last_batches = 0
        self.cleanup_runs = 0
        self.cleanup_last_duration_s = 0.0
        self.cleanup_last_checkpoint: Optional[Dict[str, Any]] = None
        self.cleanup_last_error: Optional[str] = None
        self.cleanup_last_vacuum: Optional[Dict[str, Any]] = None
        self.cleanup_total_vacuum_pages = 0

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    def open(self) -> None:
        """Abre la base, aplica el esquema y activa WAL."""

        directory = os.path.dirname(os.path.abspath(self.path))
        if directory:
            os.makedirs(directory, exist_ok=True)

        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        # ``auto_vacuum`` solo se puede fijar con la base vacía: en una base ya
        # creada exigiría un ``VACUUM`` completo (lento y arriesgado con el
        # disco lleno), así que solo se activa en bases nuevas.
        if self._is_new_database(conn):
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.commit()
        self._conn = conn

    @staticmethod
    def _is_new_database(conn: sqlite3.Connection) -> bool:
        """True si la base todavía no tiene ninguna página escrita."""

        try:
            row = conn.execute("PRAGMA page_count").fetchone()
        except sqlite3.Error:
            return False
        return bool(row) and int(row[0]) == 0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    # Checkpoint pasivo al cerrar: deja el WAL listo para reutilizar
                    # sin truncarlo (un reinicio no debe pagar un TRUNCATE largo).
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                except sqlite3.Error:
                    pass
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @property
    def journal_mode(self) -> str:
        """Modo de journal actual de la base (``wal`` esperado)."""

        with self._lock:
            if self._conn is None:
                return "unknown"
            try:
                row = self._conn.execute("PRAGMA journal_mode").fetchone()
            except sqlite3.Error:
                return "unknown"
        return str(row[0]) if row else "unknown"

    # ------------------------------------------------------------------
    # Escritura
    # ------------------------------------------------------------------

    def store(
        self,
        utc_ns: int,
        monotonic_ns: int,
        source: str,
        payload: Dict[str, Any],
        delivered: bool = False,
    ) -> int:
        """Guarda una muestra y devuelve su ``id``.

        Si el disco está por debajo de ``critical_free_disk_percent`` se
        levanta :class:`StorageWriteBlocked` **sin** tocar SQLite: no se
        inserta, no se borra nada y las pendientes siguen intactas.
        """

        if self._conn is None:
            raise RuntimeError("SqliteStore no está abierto")
        if self._apply_write_block(self._safe_free_disk_percent()):
            self._write_errors += 1
            raise StorageWriteBlocked(
                "escritura bloqueada: disco libre por debajo de %s%% "
                "(se reanuda a partir de %s%%)"
                % (self.critical_free_disk_percent, self.min_free_disk_percent)
            )

        created_at = time.time_ns()
        blob = json.dumps(payload, separators=(",", ":"), default=str)
        with self._lock:
            if self._conn is None:
                raise RuntimeError("SqliteStore no está abierto")
            try:
                cur = self._conn.execute(
                    "INSERT INTO sensor_samples "
                    "(utc_ns, monotonic_ns, source, payload_json, delivered, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (utc_ns, monotonic_ns, source, blob, 1 if delivered else 0, created_at),
                )
                self._conn.commit()
            except sqlite3.Error:
                self._write_errors += 1
                raise
            self._writes += 1
            if cur.lastrowid is None:
                raise RuntimeError("SQLite no devolvió lastrowid")
            return int(cur.lastrowid)

    # ------------------------------------------------------------------
    # Lectura
    # ------------------------------------------------------------------

    def pending(self, limit: int = 500) -> List[SampleRecord]:
        """Muestras aún no entregadas, de la más antigua a la más reciente."""

        with self._lock:
            if self._conn is None:
                return []
            rows = self._conn.execute(
                "SELECT id, utc_ns, monotonic_ns, source, payload_json, delivered, created_at "
                "FROM sensor_samples WHERE delivered = 0 ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._to_record(row) for row in rows]

    def latest(self) -> Optional[SampleRecord]:
        """Muestra más reciente almacenada, sea entregada o no."""

        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute(
                "SELECT id, utc_ns, monotonic_ns, source, payload_json, delivered, created_at "
                "FROM sensor_samples ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._to_record(row) if row else None

    def latest_payload(self) -> Optional[Dict[str, Any]]:
        """Payload JSON de la muestra más reciente."""

        record = self.latest()
        return record.payload if record else None

    def history(
        self,
        from_ns: Optional[int] = None,
        to_ns: Optional[int] = None,
        limit: int = 500,
        source: Optional[str] = None,
    ) -> List[SampleRecord]:
        """Muestras históricas en orden ``utc_ns`` ascendente.

        El filtro y el límite se aplican en SQL: nunca se carga la tabla
        completa en memoria. ``ORDER BY utc_ns, id`` hace determinista el
        resultado cuando varias muestras comparten instante UTC.
        """

        clauses: List[str] = []
        params: List[Any] = []
        if from_ns is not None:
            clauses.append("utc_ns >= ?")
            params.append(int(from_ns))
        if to_ns is not None:
            clauses.append("utc_ns <= ?")
            params.append(int(to_ns))
        if source:
            clauses.append("source = ?")
            params.append(str(source))

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(int(limit))

        with self._lock:
            if self._conn is None:
                return []
            rows = self._conn.execute(
                "SELECT id, utc_ns, monotonic_ns, source, payload_json, delivered, created_at "
                "FROM sensor_samples" + where +
                " ORDER BY utc_ns ASC, id ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._to_record(row) for row in rows]

    def storage_status(self) -> Dict[str, Any]:
        """Foto del almacén para ``/storage/status``.

        Se resuelve con agregados SQL (``COUNT``/``MIN``/``MAX``), sin traer
        las filas a memoria. Incluye métricas separadas de tamaño lógico,
        físico, WAL y freelist para no confundir un ``DELETE`` con una
        reducción inmediata del fichero ``.db``.
        """

        disk = self._disk_snapshot()
        sqlite = self._sqlite_snapshot()

        with self._lock:
            if self._conn is None:
                row = None
                indexes: List[str] = []
            else:
                try:
                    row = self._conn.execute(
                        "SELECT COUNT(*), MIN(utc_ns), MAX(utc_ns), "
                        "COALESCE(SUM(CASE WHEN delivered = 1 THEN 1 ELSE 0 END), 0) "
                        "FROM sensor_samples"
                    ).fetchone()
                    indexes = [
                        str(index_row[1])
                        for index_row in self._conn.execute("PRAGMA index_list(sensor_samples)")
                    ]
                except sqlite3.Error:
                    row = None
                    indexes = []

        total = int(row[0]) if row else 0
        delivered = int(row[3]) if row else 0
        pending = total - delivered
        oldest = int(row[1]) if row and row[1] is not None else None
        newest = int(row[2]) if row and row[2] is not None else None

        state, disk_full_risk = self._evaluate_state(disk, sqlite, delivered)
        writes_blocked = self._apply_write_block(disk["disk_free_percent"])

        bytes_per_record: Optional[float] = None
        if total > 0:
            bytes_per_record = round(sqlite["sqlite_live_bytes"] / float(total), 2)

        growth_bytes_per_hour: Optional[float] = None
        if bytes_per_record is not None and oldest is not None and newest is not None:
            span_ns = newest - oldest
            if span_ns > 0 and total > 1:
                rows_per_s = (total - 1) / (span_ns / 1_000_000_000.0)
                growth_bytes_per_hour = round(
                    bytes_per_record * rows_per_s * 3600.0, 2
                )

        projected_12h = (
            int(growth_bytes_per_hour * 12) if growth_bytes_per_hour is not None else None
        )
        projected_24h = (
            int(growth_bytes_per_hour * 24) if growth_bytes_per_hour is not None else None
        )

        cleanup = self._cleanup_snapshot()

        return {
            # Compatibilidad con el contrato anterior.
            "wal": str(sqlite["journal_mode"]).lower() == "wal",
            "journal_mode": sqlite["journal_mode"],
            "database_path": self.path,
            "total_records": total,
            "pending_records": pending,
            "delivered_records": delivered,
            "oldest_utc_ns": oldest,
            "newest_utc_ns": newest,
            "db_size_bytes": sqlite["db_size_bytes"],
            "wal_size_bytes": sqlite["wal_size_bytes"],
            "writes": self._writes,
            "write_errors": self._write_errors,
            "writes_blocked": writes_blocked,
            "retention_seconds": self.retention_seconds,
            "indexes": indexes,
            "filesystem_total_bytes": disk["disk_total_bytes"],
            "filesystem_used_bytes": disk["disk_used_bytes"],
            "filesystem_free_bytes": disk["disk_free_bytes"],
            # Estado de seguridad.
            "storage_state": state,
            "disk_full_risk": disk_full_risk,
            "disk_total_bytes": disk["disk_total_bytes"],
            "disk_used_bytes": disk["disk_used_bytes"],
            "disk_free_bytes": disk["disk_free_bytes"],
            "disk_free_percent": disk["disk_free_percent"],
            "sqlite_page_size": sqlite["page_size"],
            "sqlite_page_count": sqlite["page_count"],
            "sqlite_freelist_count": sqlite["freelist_count"],
            "sqlite_logical_bytes": sqlite["sqlite_logical_bytes"],
            "sqlite_freelist_bytes": sqlite["sqlite_freelist_bytes"],
            "sqlite_live_bytes": sqlite["sqlite_live_bytes"],
            "sqlite_total_bytes": sqlite["sqlite_total_bytes"],
            "sqlite_effective_bytes": sqlite["sqlite_effective_bytes"],
            "shm_size_bytes": sqlite["shm_size_bytes"],
            "auto_vacuum": sqlite["auto_vacuum"],
            "wal_autocheckpoint": sqlite["wal_autocheckpoint"],
            "synchronous": sqlite["synchronous"],
            "max_db_mb": self.max_db_mb,
            "min_free_disk_percent": self.min_free_disk_percent,
            "critical_free_disk_percent": self.critical_free_disk_percent,
            "retention_batch_size": self.batch_size,
            "bytes_per_record": bytes_per_record,
            "growth_bytes_per_hour": growth_bytes_per_hour,
            "projected_12h_bytes": projected_12h,
            "projected_24h_bytes": projected_24h,
            "cleanup_last_run": cleanup["cleanup_last_run"],
            "cleanup_last_deleted_rows": cleanup["cleanup_last_deleted_rows"],
            "cleanup_total_deleted_rows": cleanup["cleanup_total_deleted_rows"],
            "cleanup_last_deleted_by_age": cleanup["cleanup_last_deleted_by_age"],
            "cleanup_last_deleted_by_size": cleanup["cleanup_last_deleted_by_size"],
            "cleanup_last_deleted_by_disk": cleanup["cleanup_last_deleted_by_disk"],
            "cleanup_last_batches": cleanup["cleanup_last_batches"],
            "cleanup_active": cleanup["cleanup_active"],
            "cleanup_runs": cleanup["cleanup_runs"],
            "cleanup_last_duration_s": cleanup["cleanup_last_duration_s"],
            "cleanup_last_checkpoint": cleanup["cleanup_last_checkpoint"],
            "cleanup_last_error": cleanup["cleanup_last_error"],
            "cleanup_last_vacuum": cleanup["cleanup_last_vacuum"],
            "cleanup_total_vacuum_pages": cleanup["cleanup_total_vacuum_pages"],
        }

    def count(self, delivered: Optional[bool] = None) -> int:
        """Número de filas, opcionalmente filtrando por ``delivered``."""

        with self._lock:
            if self._conn is None:
                return 0
            if delivered is None:
                row = self._conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM sensor_samples WHERE delivered = ?",
                    (1 if delivered else 0,),
                ).fetchone()
        return int(row[0]) if row else 0

    def stats(self) -> Dict[str, Any]:
        """Resumen del almacén para ``/health``."""

        status = self.storage_status()
        return {
            "path": self.path,
            "journal_mode": status["journal_mode"],
            "records": status["total_records"],
            "pending": status["pending_records"],
            "delivered": status["delivered_records"],
            "writes": status["writes"],
            "write_errors": status["write_errors"],
            "writes_blocked": status["writes_blocked"],
            "retention_seconds": status["retention_seconds"],
            "storage_state": status["storage_state"],
            "disk_free_percent": status["disk_free_percent"],
            "disk_full_risk": status["disk_full_risk"],
            "cleanup_active": status["cleanup_active"],
            "cleanup_last_run": status["cleanup_last_run"],
            "cleanup_last_deleted_rows": status["cleanup_last_deleted_rows"],
            "cleanup_total_deleted_rows": status["cleanup_total_deleted_rows"],
            "db_size_bytes": status["db_size_bytes"],
            "wal_size_bytes": status["wal_size_bytes"],
            "sqlite_page_count": status["sqlite_page_count"],
            "sqlite_freelist_count": status["sqlite_freelist_count"],
        }

    # ------------------------------------------------------------------
    # Entrega y retención
    # ------------------------------------------------------------------

    def mark_delivered(self, ids: Iterable[int]) -> int:
        """Marca las muestras indicadas como entregadas."""

        id_list = [int(i) for i in ids]
        if not id_list:
            return 0
        placeholders = ",".join("?" * len(id_list))
        with self._lock:
            if self._conn is None:
                return 0
            cur = self._conn.execute(
                "UPDATE sensor_samples SET delivered = 1 WHERE id IN (%s)" % placeholders,
                id_list,
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def purge_expired(self, now_ns: Optional[int] = None) -> int:
        """Borra las muestras **entregadas** más antiguas que la retención.

        Las pendientes (``delivered = 0``) nunca se borran, aunque hayan
        superado la ventana de retención: son datos que aún no llegaron a la
        AGX. Devuelve el número de filas borradas. Con retención ``0`` no
        borra nada.
        """

        if self.retention_seconds <= 0:
            return 0
        if now_ns is None:
            now_ns = time.time_ns()
        cutoff = int(now_ns) - int(self.retention_seconds * 1_000_000_000)
        deleted, _ = self._delete_delivered_batches("utc_ns < ?", (cutoff,))
        return deleted

    def run_cleanup(self, now_ns: Optional[int] = None) -> Dict[str, Any]:
        """Ejecuta un ciclo completo de retención y seguridad de disco.

        Es idempotente y seguro para llamar desde un hilo aparte: los lotes
        sueltan el cerrojo entre ``DELETE`` y ``commit``. Nunca borra filas
        con ``delivered = 0``. Devuelve un resumen con lo borrado, el
        checkpoint y el estado final.
        """

        started = time.monotonic()
        with self._state_lock:
            if self.cleanup_active:
                return {
                    "skipped": True,
                    "reason": "cleanup_already_active",
                    "deleted_rows": 0,
                    "pending_deleted": 0,
                }
            self.cleanup_active = True
            self.cleanup_runs += 1
            self.cleanup_last_error = None

        deleted_age = 0
        deleted_size = 0
        deleted_disk = 0
        age_batches = 0
        size_batches = 0
        disk_batches = 0
        checkpoint: Optional[Dict[str, Any]] = None
        vacuum: Optional[Dict[str, Any]] = None
        error: Optional[str] = None
        disk: Dict[str, Any] = self._disk_snapshot()

        try:
            now = int(now_ns) if now_ns is not None else time.time_ns()

            # 1. Retención por tiempo: solo entregadas.
            if self.retention_seconds > 0:
                cutoff = now - int(self.retention_seconds * 1_000_000_000)
                deleted_age, age_batches = self._delete_delivered_batches(
                    "utc_ns < ?", (cutoff,)
                )

            # 2. Límite de tamaño. Primero se intenta recuperar WAL sin borrar;
            #    después se borran las entregadas más antiguas hasta el margen.
            max_bytes = (
                int(self.max_db_mb * _BYTES_PER_MB) if self.max_db_mb > 0 else 0
            )
            sqlite = self._sqlite_snapshot()
            if max_bytes and sqlite["sqlite_effective_bytes"] > max_bytes:
                if sqlite["wal_size_bytes"] > 0:
                    checkpoint = self._checkpoint(truncate=True)
                    sqlite = self._sqlite_snapshot()
                target = int(max_bytes * _SAFE_DB_MARGIN)
                while sqlite["sqlite_effective_bytes"] > target:
                    deleted = self._delete_delivered_batch("1 = 1", ())
                    if deleted <= 0:
                        break
                    deleted_size += deleted
                    size_batches += 1
                    sqlite = self._sqlite_snapshot()
                    if size_batches >= _MAX_SIZE_BATCHES_PER_RUN:
                        break

            # 3. Presión de disco: acelerar el borrado de entregadas.
            disk = self._disk_snapshot()
            free_percent = disk["disk_free_percent"]
            if free_percent is not None and free_percent < self.min_free_disk_percent:
                previous_free = disk["disk_free_bytes"]
                while (
                    disk["disk_free_percent"] is not None
                    and disk["disk_free_percent"] < self.min_free_disk_percent
                ):
                    deleted = self._delete_delivered_batch("1 = 1", ())
                    if deleted <= 0:
                        break
                    deleted_disk += deleted
                    disk_batches += 1
                    self._checkpoint(truncate=True)
                    disk = self._disk_snapshot()
                    if disk_batches >= _MAX_DISK_BATCHES_PER_RUN:
                        break
                    if (
                        disk["disk_free_percent"] is None
                        or disk["disk_free_percent"] >= self.min_free_disk_percent
                    ):
                        break
                    # Si tras truncar el WAL no se recupera espacio, seguir
                    # borrando no libera el fichero .db: se reporta y se para.
                    if (
                        previous_free is not None
                        and disk["disk_free_bytes"] is not None
                        and disk["disk_free_bytes"] <= previous_free + 4096
                        and self._file_size(self.path + "-wal") <= 4096
                    ):
                        break
                    previous_free = disk["disk_free_bytes"]

            total_deleted = deleted_age + deleted_size + deleted_disk

            # 4. Devolver al disco un número acotado de páginas libres tras un
            #    borrado real. Solo compacta páginas ya libres: no toca filas.
            #    En bases antiguas (auto_vacuum=NONE) es un no-op. Va antes del
            #    checkpoint para que este vacíe el WAL y trunque el fichero.
            if total_deleted > 0:
                vacuum = self._incremental_vacuum()

            # 5. Checkpoint tras limpieza significativa. Si no hubo borrado,
            #    solo se trunca un WAL anormalmente grande.
            if total_deleted > 0:
                significant = total_deleted >= self.batch_size
                checkpoint = self._checkpoint(
                    truncate=significant
                    or (
                        disk["disk_free_percent"] is not None
                        and disk["disk_free_percent"] < self.min_free_disk_percent
                    )
                )
            elif checkpoint is None:
                sqlite = self._sqlite_snapshot()
                wal_limit = _MIN_WAL_TRUNCATE_BYTES
                if max_bytes:
                    wal_limit = max(wal_limit, int(max_bytes * 0.10))
                if sqlite["wal_size_bytes"] > wal_limit:
                    checkpoint = self._checkpoint(truncate=True)

        except Exception as exc:  # noqa: BLE001 - el worker no debe morir
            error = "%s: %s" % (type(exc).__name__, exc)
            LOGGER.exception("fallo en el ciclo de retención")
        finally:
            total_deleted = deleted_age + deleted_size + deleted_disk
            duration = time.monotonic() - started
            with self._state_lock:
                self.cleanup_active = False
                self.cleanup_last_run = time.time()
                self.cleanup_last_deleted_rows = total_deleted
                self.cleanup_total_deleted_rows += total_deleted
                self.cleanup_last_deleted_by_age = deleted_age
                self.cleanup_last_deleted_by_size = deleted_size
                self.cleanup_last_deleted_by_disk = deleted_disk
                self.cleanup_last_batches = age_batches + size_batches + disk_batches
                self.cleanup_last_duration_s = round(duration, 6)
                self.cleanup_last_checkpoint = checkpoint
                self.cleanup_last_vacuum = vacuum
                if vacuum is not None:
                    self.cleanup_total_vacuum_pages += int(vacuum["reclaimed_pages"])
                self.cleanup_last_error = error

        final = self.storage_status()
        return {
            "deleted_by_age": deleted_age,
            "deleted_by_size": deleted_size,
            "deleted_by_disk": deleted_disk,
            "deleted_rows": total_deleted,
            "pending_deleted": 0,
            "batches": age_batches + size_batches + disk_batches,
            "checkpoint": checkpoint,
            "vacuum": vacuum,
            "duration_s": round(time.monotonic() - started, 6),
            "storage_state": final["storage_state"],
            "disk_full_risk": final["disk_full_risk"],
            "disk_free_percent": final["disk_free_percent"],
            "pending_records": final["pending_records"],
            "writes_blocked": final["writes_blocked"],
            "error": error,
        }

    # ------------------------------------------------------------------
    # Limpieza interna
    # ------------------------------------------------------------------

    def _delete_delivered_batches(
        self, where_sql: str, params: Tuple[Any, ...], max_batches: int = 100000
    ) -> Tuple[int, int]:
        """Borra entregadas en lotes hasta agotar el filtro o el tope."""

        deleted = 0
        batches = 0
        while batches < max_batches:
            count = self._delete_delivered_batch(where_sql, params)
            if count <= 0:
                break
            deleted += count
            batches += 1
            if count < self.batch_size:
                break
        return deleted, batches

    def _delete_delivered_batch(
        self, where_sql: str, params: Tuple[Any, ...]
    ) -> int:
        """Borra un lote de entregadas, de la más antigua a la más reciente."""

        sql = (
            "DELETE FROM sensor_samples WHERE id IN ("
            "SELECT id FROM sensor_samples "
            "WHERE delivered = 1 AND " + where_sql + " "
            "ORDER BY utc_ns ASC, id ASC LIMIT ?)"
        )
        with self._lock:
            if self._conn is None:
                return 0
            cur = self._conn.execute(sql, tuple(params) + (self.batch_size,))
            self._conn.commit()
            return int(cur.rowcount or 0)

    def _incremental_vacuum(self, max_pages: Optional[int] = None) -> Dict[str, Any]:
        """Devuelve al disco como mucho ``max_pages`` páginas libres.

        ``PRAGMA incremental_vacuum(N)`` solo actúa con
        ``auto_vacuum=INCREMENTAL``; en bases antiguas es un no-op y el espacio
        sigue reutilizándose desde la freelist. El tope evita que un ciclo de
        limpieza se convierta en un ``VACUUM`` completo: se devuelve espacio
        de forma acotada y el resto queda disponible para reutilizar.

        El pragma se ejecuta con ``executescript`` porque ``execute()`` solo
        da **un paso** de la sentencia (una página) y la reinicia; hay que
        agotarla para que devuelva las ``N`` páginas pedidas.
        """

        limit = (
            self.max_incremental_vacuum_pages
            if max_pages is None
            else int(max_pages)
        )
        limit = max(0, int(limit))
        result: Dict[str, Any] = {
            "requested_pages": limit,
            "freelist_before": None,
            "freelist_after": None,
            "reclaimed_pages": 0,
            "skipped": None,
            "error": None,
        }
        with self._lock:
            if self._conn is None:
                result["skipped"] = "closed"
                return result
            try:
                auto_vacuum = int(self._conn.execute("PRAGMA auto_vacuum").fetchone()[0])
                if auto_vacuum != _AUTO_VACUUM_INCREMENTAL:
                    result["skipped"] = "auto_vacuum_not_incremental"
                    return result
                before = int(self._conn.execute("PRAGMA freelist_count").fetchone()[0])
                result["freelist_before"] = before
                if before <= 0:
                    result["freelist_after"] = before
                    result["skipped"] = "no_freelist"
                    return result
                target = min(before, limit)
                if target <= 0:
                    result["freelist_after"] = before
                    result["skipped"] = "no_budget"
                    return result

                reclaimed = 0
                calls = 0
                while reclaimed < target and calls < _MAX_INCREMENTAL_VACUUM_CALLS:
                    pending_before = int(
                        self._conn.execute("PRAGMA freelist_count").fetchone()[0]
                    )
                    self._conn.executescript(
                        "PRAGMA incremental_vacuum(%d);" % (target - reclaimed)
                    )
                    pending_after = int(
                        self._conn.execute("PRAGMA freelist_count").fetchone()[0]
                    )
                    gained = pending_before - pending_after
                    calls += 1
                    if gained <= 0:
                        break
                    reclaimed += gained

                after = int(self._conn.execute("PRAGMA freelist_count").fetchone()[0])
                result["freelist_after"] = after
                result["reclaimed_pages"] = max(0, before - after)
            except sqlite3.Error as exc:
                result["error"] = str(exc)
        return result

    def _checkpoint(self, truncate: bool = False) -> Dict[str, Any]:
        """Ejecuta ``wal_checkpoint`` y devuelve el resultado de SQLite."""

        result: Dict[str, Any] = {"passive": None, "truncate": None}
        with self._lock:
            if self._conn is None:
                return result
            try:
                row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                result["passive"] = _checkpoint_row(row)
            except sqlite3.Error as exc:
                result["passive"] = {"error": str(exc)}
                return result
            passive_busy = (
                result["passive"].get("busy")
                if isinstance(result["passive"], dict)
                else None
            )
            if truncate and passive_busy == 0:
                try:
                    row = self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    result["truncate"] = _checkpoint_row(row)
                except sqlite3.Error as exc:
                    result["truncate"] = {"error": str(exc)}
        return result

    # ------------------------------------------------------------------
    # Métricas internas
    # ------------------------------------------------------------------

    def _cleanup_snapshot(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "cleanup_last_run": self.cleanup_last_run,
                "cleanup_last_deleted_rows": self.cleanup_last_deleted_rows,
                "cleanup_total_deleted_rows": self.cleanup_total_deleted_rows,
                "cleanup_last_deleted_by_age": self.cleanup_last_deleted_by_age,
                "cleanup_last_deleted_by_size": self.cleanup_last_deleted_by_size,
                "cleanup_last_deleted_by_disk": self.cleanup_last_deleted_by_disk,
                "cleanup_last_batches": self.cleanup_last_batches,
                "cleanup_active": self.cleanup_active,
                "cleanup_runs": self.cleanup_runs,
                "cleanup_last_duration_s": self.cleanup_last_duration_s,
                "cleanup_last_checkpoint": self.cleanup_last_checkpoint,
                "cleanup_last_error": self.cleanup_last_error,
                "cleanup_last_vacuum": self.cleanup_last_vacuum,
                "cleanup_total_vacuum_pages": self.cleanup_total_vacuum_pages,
            }

    def _sqlite_snapshot(self) -> Dict[str, Any]:
        """PRAGMAs y tamaños separados: lógico, físico, WAL y freelist."""

        with self._lock:
            if self._conn is None:
                return {
                    "journal_mode": "unknown",
                    "page_size": 0,
                    "page_count": 0,
                    "freelist_count": 0,
                    "auto_vacuum": 0,
                    "wal_autocheckpoint": 0,
                    "synchronous": 0,
                    "sqlite_logical_bytes": 0,
                    "sqlite_freelist_bytes": 0,
                    "sqlite_live_bytes": 0,
                    "sqlite_total_bytes": 0,
                    "sqlite_effective_bytes": 0,
                    "db_size_bytes": self._file_size(self.path),
                    "wal_size_bytes": self._file_size(self.path + "-wal"),
                    "shm_size_bytes": self._file_size(self.path + "-shm"),
                }
            try:
                pragmas = {
                    "journal_mode": self._conn.execute("PRAGMA journal_mode").fetchone()[0],
                    "page_size": self._conn.execute("PRAGMA page_size").fetchone()[0],
                    "page_count": self._conn.execute("PRAGMA page_count").fetchone()[0],
                    "freelist_count": self._conn.execute("PRAGMA freelist_count").fetchone()[0],
                    "auto_vacuum": self._conn.execute("PRAGMA auto_vacuum").fetchone()[0],
                    "wal_autocheckpoint": self._conn.execute(
                        "PRAGMA wal_autocheckpoint"
                    ).fetchone()[0],
                    "synchronous": self._conn.execute("PRAGMA synchronous").fetchone()[0],
                }
            except sqlite3.Error:
                pragmas = {
                    "journal_mode": "unknown",
                    "page_size": 0,
                    "page_count": 0,
                    "freelist_count": 0,
                    "auto_vacuum": 0,
                    "wal_autocheckpoint": 0,
                    "synchronous": 0,
                }

        page_size = int(pragmas["page_size"] or 0)
        page_count = int(pragmas["page_count"] or 0)
        freelist_count = int(pragmas["freelist_count"] or 0)
        logical = page_size * page_count
        freelist_bytes = page_size * freelist_count
        live = max(0, logical - freelist_bytes)
        db_size = self._file_size(self.path)
        wal_size = self._file_size(self.path + "-wal")
        shm_size = self._file_size(self.path + "-shm")
        # Tamaño efectivo: páginas del .db que no son reutilizables + WAL.
        effective = max(0, db_size - freelist_bytes) + wal_size

        return {
            "journal_mode": str(pragmas["journal_mode"]),
            "page_size": page_size,
            "page_count": page_count,
            "freelist_count": freelist_count,
            "auto_vacuum": int(pragmas["auto_vacuum"] or 0),
            "wal_autocheckpoint": int(pragmas["wal_autocheckpoint"] or 0),
            "synchronous": int(pragmas["synchronous"] or 0),
            "sqlite_logical_bytes": logical,
            "sqlite_freelist_bytes": freelist_bytes,
            "sqlite_live_bytes": live,
            "sqlite_total_bytes": db_size + wal_size,
            "sqlite_effective_bytes": effective,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "shm_size_bytes": shm_size,
        }

    def _safe_free_disk_percent(self) -> Optional[float]:
        """Porcentaje libre del disco, o ``None`` si no se puede determinar.

        Un fallo al medir (plataforma sin ``statvfs``, error transitorio) no
        debe bloquear la telemetría: si no se sabe, no se bloquea.
        """

        try:
            return self._disk_snapshot()["disk_free_percent"]
        except Exception:  # noqa: BLE001 - medición best-effort
            return None

    def _apply_write_block(self, free_percent: Optional[float]) -> bool:
        """Actualiza el bloqueo de escritura y devuelve si está activo.

        Histéresis: se bloquea por debajo de ``critical_free_disk_percent`` y
        solo se desbloquea a partir de ``min_free_disk_percent``. Nunca borra
        filas pendientes para recuperar espacio.
        """

        with self._state_lock:
            if free_percent is not None:
                if self._writes_blocked:
                    if free_percent >= self.min_free_disk_percent:
                        self._writes_blocked = False
                elif free_percent < self.critical_free_disk_percent:
                    self._writes_blocked = True
            return self._writes_blocked

    def _disk_snapshot(self) -> Dict[str, Any]:
        """statvfs del filesystem que contiene la base de datos."""

        directory = os.path.dirname(os.path.abspath(self.path)) or "."
        try:
            stats = os.statvfs(directory)
        except OSError:
            return {
                "disk_total_bytes": None,
                "disk_used_bytes": None,
                "disk_free_bytes": None,
                "disk_free_percent": None,
            }

        block_size = stats.f_frsize or stats.f_bsize
        total = int(stats.f_blocks * block_size)
        free = max(0, int(stats.f_bavail * block_size))
        used = max(0, total - free)
        percent = round((free * 100.0 / total), 2) if total else None
        return {
            "disk_total_bytes": total,
            "disk_used_bytes": used,
            "disk_free_bytes": free,
            "disk_free_percent": percent,
        }

    def _evaluate_state(
        self,
        disk: Dict[str, Any],
        sqlite: Dict[str, Any],
        delivered: int,
    ) -> Tuple[str, bool]:
        """Calcula ``storage_state`` y ``disk_full_risk``.

        - ``ok``: hay margen de disco y el tamaño efectivo está bajo el límite.
        - ``degraded``: se cruzó un umbral, pero quedan entregadas que se
          pueden borrar o el límite de DB está por encima del objetivo.
        - ``critical``: disco bajo el umbral crítico, o presión sin ninguna
          fila entregada que borrar. Las pendientes nunca se tocan.
        """

        free_percent = disk["disk_free_percent"]
        over_db = bool(
            self.max_db_mb > 0
            and sqlite["sqlite_effective_bytes"] > int(self.max_db_mb * _BYTES_PER_MB)
        )

        if free_percent is None:
            return "degraded", True

        under_min = free_percent < self.min_free_disk_percent
        under_critical = free_percent < self.critical_free_disk_percent

        if under_critical:
            return "critical", True
        if under_min or over_db:
            if delivered <= 0:
                return "critical", True
            return "degraded", under_min
        return "ok", False

    @staticmethod
    def _file_size(path: str) -> int:
        try:
            return int(os.path.getsize(path))
        except OSError:
            return 0

    @staticmethod
    def _to_record(row: sqlite3.Row) -> SampleRecord:
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            payload = {}
        return SampleRecord(
            id=int(row["id"]),
            utc_ns=int(row["utc_ns"]),
            monotonic_ns=int(row["monotonic_ns"]),
            source=str(row["source"]),
            payload=payload,
            delivered=bool(row["delivered"]),
            created_at=int(row["created_at"]),
        )


def _checkpoint_row(row: Optional[sqlite3.Row]) -> Dict[str, int]:
    if row is None:
        return {"busy": 0, "log": 0, "checkpointed": 0}
    return {
        "busy": int(row[0]),
        "log": int(row[1]),
        "checkpointed": int(row[2]),
    }
