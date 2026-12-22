"""Esquema y migración segura del catálogo SQLite de la AGX.

El catálogo es el mismo fichero para videos, sesiones, eventos y etiquetas de
captura. La migración es incremental: nunca recrea tablas ni pierde filas.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

SESSION_STATUSES = ("created", "active", "stopped", "completed", "aborted")
TERMINAL_SESSION_STATUSES = ("stopped", "completed", "aborted")
EVENT_TYPES = ("manual", "system", "camera", "spark_detection")

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    title TEXT,
    relative_path TEXT NOT NULL UNIQUE,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    start_utc_ns INTEGER,
    end_utc_ns INTEGER,
    duration_s REAL,
    width INTEGER,
    height INTEGER,
    fps REAL,
    codec TEXT,
    source TEXT NOT NULL DEFAULT 'gopro_native',
    telemetry_processed INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_videos_sha256
    ON videos(sha256);
CREATE INDEX IF NOT EXISTS idx_videos_camera_time
    ON videos(camera_id, start_utc_ns);
CREATE INDEX IF NOT EXISTS idx_videos_start
    ON videos(start_utc_ns);

CREATE TABLE IF NOT EXISTS capture_labels (
    capture_id INTEGER PRIMARY KEY,
    camera_id TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    started_at_utc_ns INTEGER NOT NULL,
    ended_at_utc_ns INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_capture_labels_match
    ON capture_labels(camera_id, source, started_at_utc_ns);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    display_name TEXT,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'created'
        CHECK (status IN ('created', 'active', 'stopped', 'completed', 'aborted')),
    started_at_utc_ns INTEGER,
    ended_at_utc_ns INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_single_active
    ON sessions(status) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_sessions_status_created
    ON sessions(status, created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_started
    ON sessions(started_at_utc_ns);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    session_id TEXT,
    event_type TEXT NOT NULL,
    utc_ns INTEGER NOT NULL,
    camera_id TEXT,
    video_id TEXT,
    frame_index INTEGER,
    severity TEXT,
    confidence REAL,
    latitude REAL,
    longitude REAL,
    metadata_json TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id),
    FOREIGN KEY (video_id) REFERENCES videos(video_id)
);
CREATE INDEX IF NOT EXISTS idx_events_session_time
    ON events(session_id, utc_ns);
CREATE INDEX IF NOT EXISTS idx_events_type_time
    ON events(event_type, utc_ns);
CREATE INDEX IF NOT EXISTS idx_events_camera_time
    ON events(camera_id, utc_ns);
CREATE INDEX IF NOT EXISTS idx_events_video
    ON events(video_id);
CREATE INDEX IF NOT EXISTS idx_events_time
    ON events(utc_ns);

CREATE TABLE IF NOT EXISTS pantograph_calibration (
    camera_id TEXT PRIMARY KEY,
    calibration_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(%s)" % table)
    }


def _ensure_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> bool:
    if column in _columns(connection, table):
        return False
    connection.execute(
        "ALTER TABLE %s ADD COLUMN %s %s" % (table, column, definition)
    )
    return True


def initialize_catalog(connection: sqlite3.Connection) -> None:
    """Crea o migra el catálogo sin destruir datos existentes."""

    connection.executescript(SCHEMA)
    _ensure_column(connection, "videos", "session_id", "TEXT")
    _ensure_column(connection, "videos", "title", "TEXT")
    _ensure_column(
        connection,
        "videos",
        "source",
        "TEXT NOT NULL DEFAULT 'gopro_native'",
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_videos_session
            ON videos(session_id, start_utc_ns)
        """
    )


def integrity_check(path: str) -> str:
    connection = sqlite3.connect(path, timeout=5.0)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
    finally:
        connection.close()
    return str(row[0]) if row is not None else "unknown"
