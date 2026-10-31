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
por retención (``RETENTION_SECONDS``), para poder auditar lo entregado.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

__all__ = ["SampleRecord", "SqliteStore"]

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

    def __init__(self, path: str, retention_seconds: float = 3600.0) -> None:
        self.path = path
        self.retention_seconds = float(retention_seconds)
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._writes = 0
        self._write_errors = 0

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
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.commit()
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @property
    def journal_mode(self) -> str:
        """Modo de journal actual de la base (``wal`` esperado)."""

        if self._conn is None:
            return "unknown"
        row = self._conn.execute("PRAGMA journal_mode").fetchone()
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
        """Guarda una muestra y devuelve su ``id``."""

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

        return {
            "path": self.path,
            "journal_mode": self.journal_mode,
            "records": self.count(),
            "pending": self.count(delivered=False),
            "delivered": self.count(delivered=True),
            "writes": self._writes,
            "write_errors": self._write_errors,
            "retention_seconds": self.retention_seconds,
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
        """Borra las muestras más antiguas que la retención configurada.

        Devuelve el número de filas borradas. Con retención ``0`` no borra
        nada.
        """

        if self.retention_seconds <= 0:
            return 0
        if now_ns is None:
            now_ns = time.time_ns()
        cutoff = now_ns - int(self.retention_seconds * 1_000_000_000)
        with self._lock:
            if self._conn is None:
                return 0
            cur = self._conn.execute(
                "DELETE FROM sensor_samples WHERE created_at < ?", (cutoff,)
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # Utilidades
    # ------------------------------------------------------------------

    @staticmethod
    def _to_record(row: sqlite3.Row) -> SampleRecord:
        try:
            payload = json.loads(row["payload_json"])
        except (json.JSONDecodeError, TypeError):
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
