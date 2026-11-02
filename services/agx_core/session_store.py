"""Sesiones y eventos del catálogo de la AGX.

Una sesión representa una ejecución de negocio (prueba, recorrido, turno).
Como máximo puede existir una sesión ``active`` a la vez: la restricción se
aplica con un índice único parcial en SQLite y se traduce a un conflicto
HTTP 409 en la API.

Los eventos son la unidad mínima de la línea de tiempo. En esta etapa no
hay IA: ``spark_detection`` solo se acepta como tipo para que el contrato
quede preparado.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from services.agx_core.catalog_schema import (
    EVENT_TYPES,
    SESSION_STATUSES,
    initialize_catalog,
    utc_now_iso,
)
from services.agx_core.media_storage import catalog_path

__all__ = [
    "EVENT_TYPES",
    "SESSION_STATUSES",
    "EventStore",
    "SessionConflict",
    "SessionNotFound",
    "SessionStore",
]


class SessionNotFound(LookupError):
    """La sesión solicitada no existe."""


class SessionConflict(RuntimeError):
    """La transición solicitada no es válida o ya hay otra sesión activa."""


def _load_metadata(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _dump_metadata(metadata: dict[str, Any] | None) -> str | None:
    if not metadata:
        return None
    return json.dumps(metadata, ensure_ascii=False, sort_keys=True)


def _session_payload(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["metadata"] = _load_metadata(data.pop("metadata_json", None))
    return data


def _event_payload(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["metadata"] = _load_metadata(data.pop("metadata_json", None))
    return data


def _optional_text(value: Any, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("%s debe ser texto" % field)
    text = value.strip()
    if len(text) > max_length:
        raise ValueError("%s supera %d caracteres" % (field, max_length))
    return text or None


def _optional_int(value: Any, field: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("%s debe ser entero" % field)
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s debe ser entero" % field) from exc
    if number < minimum:
        raise ValueError("%s debe ser >= %d" % (field, minimum))
    return number


def _optional_float(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("%s debe ser numérico" % field)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s debe ser numérico" % field) from exc


class _CatalogConnection:
    """Conexión al mismo catálogo SQLite con migración idempotente."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else catalog_path()

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        initialize_catalog(connection)
        return connection


class SessionStore(_CatalogConnection):
    """CRUD y ciclo de vida de sesiones."""

    def create(
        self,
        *,
        name: str,
        description: str | None = None,
        display_name: str | None = None,
        metadata: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str):
            raise ValueError("name debe ser texto")
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("name es obligatorio")
        if len(clean_name) > 200:
            raise ValueError("name supera 200 caracteres")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata debe ser un objeto JSON")

        identifier = str(session_id or uuid.uuid4())
        now = utc_now_iso()
        with closing(self.connect()) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO sessions (
                        session_id, name, display_name, description, status,
                        started_at_utc_ns, ended_at_utc_ns, created_at,
                        updated_at, metadata_json
                    ) VALUES (?, ?, ?, ?, 'created', NULL, NULL, ?, ?, ?)
                    """,
                    (
                        identifier,
                        clean_name,
                        _optional_text(display_name, "display_name", 200),
                        _optional_text(description, "description", 4000),
                        now,
                        now,
                        _dump_metadata(metadata),
                    ),
                )
        row = self.get(identifier)
        if row is None:  # pragma: no cover - defensivo
            raise RuntimeError("la sesión no quedó registrada")
        return row

    def get(self, session_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _session_payload(row) if row is not None else None

    def list_sessions(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in SESSION_STATUSES:
            raise ValueError("status inválido: %s" % status)
        clauses: list[str] = []
        parameters: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status)
        where = "WHERE %s" % " AND ".join(clauses) if clauses else ""
        parameters.append(max(1, min(int(limit), 1000)))
        with closing(self.connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM sessions
                {where}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [_session_payload(row) for row in rows]

    def get_active(self) -> dict[str, Any] | None:
        with closing(self.connect()) as connection:
            row = connection.execute(
                """
                SELECT * FROM sessions
                WHERE status = 'active'
                ORDER BY started_at_utc_ns ASC
                LIMIT 1
                """
            ).fetchone()
        return _session_payload(row) if row is not None else None

    def start(self, session_id: str) -> dict[str, Any]:
        with closing(self.connect()) as connection:
            try:
                with connection:
                    row = connection.execute(
                        "SELECT * FROM sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    if row is None:
                        raise SessionNotFound(session_id)
                    if row["status"] != "created":
                        raise SessionConflict(
                            "la sesión no está en estado created: %s"
                            % row["status"]
                        )
                    active = connection.execute(
                        "SELECT session_id FROM sessions "
                        "WHERE status = 'active' LIMIT 1"
                    ).fetchone()
                    if active is not None:
                        raise SessionConflict(
                            "ya existe una sesión activa: %s"
                            % active["session_id"]
                        )
                    now_ns = time.time_ns()
                    connection.execute(
                        """
                        UPDATE sessions
                        SET status = 'active', started_at_utc_ns = ?,
                            updated_at = ?
                        WHERE session_id = ?
                        """,
                        (now_ns, utc_now_iso(), session_id),
                    )
            except sqlite3.IntegrityError as exc:
                raise SessionConflict(
                    "ya existe una sesión activa"
                ) from exc
        row = self.get(session_id)
        if row is None:  # pragma: no cover - defensivo
            raise SessionNotFound(session_id)
        return row

    def stop(
        self,
        session_id: str,
        *,
        final_status: str = "completed",
    ) -> dict[str, Any]:
        if final_status not in ("stopped", "completed"):
            raise ValueError("final_status debe ser stopped o completed")
        with closing(self.connect()) as connection:
            with connection:
                row = connection.execute(
                    "SELECT * FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise SessionNotFound(session_id)
                if row["status"] != "active":
                    raise SessionConflict(
                        "la sesión no está activa: %s" % row["status"]
                    )
                now_ns = time.time_ns()
                connection.execute(
                    """
                    UPDATE sessions
                    SET status = ?, ended_at_utc_ns = COALESCE(ended_at_utc_ns, ?),
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (final_status, now_ns, utc_now_iso(), session_id),
                )
        row = self.get(session_id)
        if row is None:  # pragma: no cover - defensivo
            raise SessionNotFound(session_id)
        return row

    def abort(self, session_id: str) -> dict[str, Any]:
        with closing(self.connect()) as connection:
            with connection:
                row = connection.execute(
                    "SELECT * FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise SessionNotFound(session_id)
                if row["status"] not in ("created", "active"):
                    raise SessionConflict(
                        "la sesión ya terminó: %s" % row["status"]
                    )
                now_ns = time.time_ns()
                connection.execute(
                    """
                    UPDATE sessions
                    SET status = 'aborted', ended_at_utc_ns = ?,
                        updated_at = ?
                    WHERE session_id = ?
                    """,
                    (now_ns, utc_now_iso(), session_id),
                )
        row = self.get(session_id)
        if row is None:  # pragma: no cover - defensivo
            raise SessionNotFound(session_id)
        return row

    def record_shutdown_event(self) -> dict[str, Any] | None:
        active = self.get_active()
        if active is None:
            return None
        EventStore(self.path).create(
            session_id=active["session_id"],
            event_type="system",
            utc_ns=time.time_ns(),
            severity="info",
            metadata={"event": "agx_shutdown"},
        )
        return active

    def recover_active_session(self) -> dict[str, Any] | None:
        """Devuelve la sesión activa y registra el reinicio de la AGX.

        No crea una sesión nueva ni detiene la existente: la sesión vive en
        SQLite y el writer de telemetría la vuelve a consultar en cada
        muestra.
        """

        active = self.get_active()
        if active is None:
            return None
        events = EventStore(self.path)
        previous = events.latest_event(
            active["session_id"],
            event_type="system",
        )
        previous_name = (previous or {}).get("metadata", {}).get("event")
        events.create(
            session_id=active["session_id"],
            event_type="system",
            utc_ns=time.time_ns(),
            severity="info",
            metadata={
                "event": "agx_restart",
                "clean_shutdown": previous_name == "agx_shutdown",
                "recovered": True,
            },
        )
        return self.get_active()


class EventStore(_CatalogConnection):
    """CRUD de eventos y consultas de resumen."""

    def create(
        self,
        *,
        event_type: str,
        session_id: str | None = None,
        utc_ns: int | None = None,
        camera_id: str | None = None,
        video_id: str | None = None,
        frame_index: int | None = None,
        severity: str | None = None,
        confidence: float | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        metadata: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        if event_type not in EVENT_TYPES:
            raise ValueError(
                "event_type inválido: %s. Válidos: %s"
                % (event_type, ", ".join(EVENT_TYPES))
            )
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata debe ser un objeto JSON")

        timestamp = time.time_ns() if utc_ns is None else int(utc_ns)
        if timestamp <= 0:
            raise ValueError("utc_ns debe ser positivo")

        frame = _optional_int(frame_index, "frame_index", minimum=0)
        score = _optional_float(confidence, "confidence")
        if score is not None and not 0.0 <= score <= 1.0:
            raise ValueError("confidence debe estar entre 0 y 1")
        lat = _optional_float(latitude, "latitude")
        lon = _optional_float(longitude, "longitude")
        if lat is not None and not -90.0 <= lat <= 90.0:
            raise ValueError("latitude fuera de rango")
        if lon is not None and not -180.0 <= lon <= 180.0:
            raise ValueError("longitude fuera de rango")

        identifier = str(event_id or uuid.uuid4())
        with closing(self.connect()) as connection:
            if session_id is not None:
                session = connection.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if session is None:
                    raise SessionNotFound(session_id)
            if video_id is not None:
                video = connection.execute(
                    "SELECT 1 FROM videos WHERE video_id = ?",
                    (video_id,),
                ).fetchone()
                if video is None:
                    raise ValueError("video_id desconocido: %s" % video_id)
            with connection:
                connection.execute(
                    """
                    INSERT INTO events (
                        event_id, session_id, event_type, utc_ns, camera_id,
                        video_id, frame_index, severity, confidence, latitude,
                        longitude, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        identifier,
                        session_id,
                        event_type,
                        timestamp,
                        _optional_text(camera_id, "camera_id", 64),
                        video_id,
                        frame,
                        _optional_text(severity, "severity", 64),
                        score,
                        lat,
                        lon,
                        _dump_metadata(metadata),
                        utc_now_iso(),
                    ),
                )
        row = self.get(identifier)
        if row is None:  # pragma: no cover - defensivo
            raise RuntimeError("el evento no quedó registrado")
        return row

    def get(self, event_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT * FROM events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        return _event_payload(row) if row is not None else None

    def list_events(
        self,
        *,
        session_id: str | None = None,
        event_type: str | None = None,
        camera_id: str | None = None,
        video_id: str | None = None,
        frame_index: int | None = None,
        from_ns: int | None = None,
        to_ns: int | None = None,
        limit: int = 100,
        ascending: bool = False,
    ) -> list[dict[str, Any]]:
        if event_type is not None and event_type not in EVENT_TYPES:
            raise ValueError("event_type inválido: %s" % event_type)
        clauses: list[str] = []
        parameters: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            parameters.append(session_id)
        if event_type is not None:
            clauses.append("event_type = ?")
            parameters.append(event_type)
        if camera_id is not None:
            clauses.append("camera_id = ?")
            parameters.append(camera_id)
        if video_id is not None:
            clauses.append("video_id = ?")
            parameters.append(video_id)
        if frame_index is not None:
            clauses.append("frame_index = ?")
            parameters.append(int(frame_index))
        if from_ns is not None:
            clauses.append("utc_ns >= ?")
            parameters.append(int(from_ns))
        if to_ns is not None:
            clauses.append("utc_ns <= ?")
            parameters.append(int(to_ns))
        where = "WHERE %s" % " AND ".join(clauses) if clauses else ""
        order = "ASC" if ascending else "DESC"
        parameters.append(max(1, min(int(limit), 5000)))
        with closing(self.connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM events
                {where}
                ORDER BY utc_ns {order}, created_at {order}
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [_event_payload(row) for row in rows]

    def latest_event(
        self,
        session_id: str,
        *,
        event_type: str | None = None,
    ) -> dict[str, Any] | None:
        events = self.list_events(
            session_id=session_id,
            event_type=event_type,
            limit=1,
        )
        return events[0] if events else None

    def summary(self, session_id: str) -> dict[str, Any]:
        with closing(self.connect()) as connection:
            rows = connection.execute(
                """
                SELECT event_type, COUNT(*) AS count,
                       MIN(utc_ns) AS first_utc_ns,
                       MAX(utc_ns) AS last_utc_ns
                FROM events
                WHERE session_id = ?
                GROUP BY event_type
                ORDER BY event_type
                """,
                (session_id,),
            ).fetchall()

        by_type: dict[str, int] = {}
        total = 0
        first_ns: int | None = None
        last_ns: int | None = None
        for row in rows:
            count = int(row["count"])
            by_type[str(row["event_type"])] = count
            total += count
            if row["first_utc_ns"] is not None:
                value = int(row["first_utc_ns"])
                first_ns = value if first_ns is None else min(first_ns, value)
            if row["last_utc_ns"] is not None:
                value = int(row["last_utc_ns"])
                last_ns = value if last_ns is None else max(last_ns, value)

        return {
            "count": total,
            "by_type": by_type,
            "first_utc_ns": first_ns,
            "last_utc_ns": last_ns,
        }
