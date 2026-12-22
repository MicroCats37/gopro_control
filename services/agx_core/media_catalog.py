"""Catálogo SQLite de videos de la AGX.

La base guarda únicamente metadatos y rutas relativas: el MP4 sigue en
``AGX_MEDIA_ROOT``. ``video_id`` se deriva del SHA256, así que es estable
entre reinicios y reindexados.
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from services.agx_core.catalog_schema import initialize_catalog, utc_now_iso

VIDEO_NAMESPACE = uuid.UUID("e5b3f4a2-6c1d-5f4e-9a7b-2d8c0e1f3a45")


def video_id_for_sha(sha256: str) -> str:
    return str(uuid.uuid5(VIDEO_NAMESPACE, f"gopro-media:{sha256}"))


def _utc_now() -> str:
    return utc_now_iso()


class MediaCatalog:
    """Acceso al catálogo SQLite de videos."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            connection = sqlite3.connect(
                f"file:{self.path}?mode=ro",
                uri=True,
                timeout=5.0,
            )
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=5.0)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA busy_timeout=5000")
            initialize_catalog(connection)
        connection.row_factory = sqlite3.Row
        return connection

    def upsert_video(
        self,
        *,
        camera_id: str,
        filename: str,
        title: str | None = None,
        relative_path: str,
        size_bytes: int,
        sha256: str,
        metadata: dict[str, Any] | None = None,
        session_id: str | None = None,
        source: str = "gopro_native",
    ) -> dict[str, Any]:
        """Registra un video o devuelve el existente si el SHA ya está.

        Returns:
            ``{"video": dict, "created": bool, "duplicate_sha": bool}``.
        """
        meta = metadata or {}
        now = _utc_now()
        values = {
            "camera_id": camera_id,
            "filename": filename,
            "title": title,
            "relative_path": relative_path,
            "size_bytes": int(size_bytes),
            "sha256": sha256,
            "start_utc_ns": meta.get("start_utc_ns"),
            "end_utc_ns": meta.get("end_utc_ns"),
            "duration_s": meta.get("duration_s"),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "fps": meta.get("fps"),
            "codec": meta.get("codec"),
            "session_id": session_id,
            "source": source,
        }

        with closing(self._connect()) as connection:
            existing = connection.execute(
                "SELECT * FROM videos WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
            if existing is not None:
                if title and not existing["title"]:
                    with connection:
                        connection.execute(
                            """
                            UPDATE videos
                            SET title = ?, updated_at = ?
                            WHERE video_id = ?
                            """,
                            (title, now, existing["video_id"]),
                        )
                    existing = connection.execute(
                        "SELECT * FROM videos WHERE video_id = ?",
                        (existing["video_id"],),
                    ).fetchone()
                return {
                    "video": dict(existing),
                    "created": False,
                    "duplicate_sha": True,
                }

            existing_path = connection.execute(
                "SELECT * FROM videos WHERE relative_path = ?",
                (relative_path,),
            ).fetchone()

            try:
                with connection:
                    if existing_path is not None:
                        connection.execute(
                            """
                            UPDATE videos SET
                                camera_id = ?,
                                filename = ?,
                                title = ?,
                                size_bytes = ?,
                                sha256 = ?,
                                start_utc_ns = ?,
                                end_utc_ns = ?,
                                duration_s = ?,
                                width = ?,
                                height = ?,
                                fps = ?,
                                codec = ?,
                                source = ?,
                                telemetry_processed = 0,
                                session_id = COALESCE(session_id, ?),
                                updated_at = ?
                            WHERE relative_path = ?
                            """,
                            (
                                values["camera_id"],
                                values["filename"],
                                values["title"],
                                values["size_bytes"],
                                values["sha256"],
                                values["start_utc_ns"],
                                values["end_utc_ns"],
                                values["duration_s"],
                                values["width"],
                                values["height"],
                                values["fps"],
                                values["codec"],
                                values["source"],
                                values["session_id"],
                                now,
                                relative_path,
                            ),
                        )
                        created = False
                    else:
                        connection.execute(
                            """
                            INSERT INTO videos (
                                video_id, camera_id, filename, title, relative_path,
                                size_bytes, sha256, start_utc_ns, end_utc_ns,
                                duration_s, width, height, fps, codec, source,
                                telemetry_processed, session_id, created_at,
                                updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                            """,
                            (
                                video_id_for_sha(sha256),
                                values["camera_id"],
                                values["filename"],
                                values["title"],
                                values["relative_path"],
                                values["size_bytes"],
                                values["sha256"],
                                values["start_utc_ns"],
                                values["end_utc_ns"],
                                values["duration_s"],
                                values["width"],
                                values["height"],
                                values["fps"],
                                values["codec"],
                                values["source"],
                                values["session_id"],
                                now,
                                now,
                            ),
                        )
                        created = True
            except sqlite3.IntegrityError:
                duplicate = connection.execute(
                    "SELECT * FROM videos WHERE sha256 = ?",
                    (sha256,),
                ).fetchone()
                if duplicate is None:
                    raise
                return {
                    "video": dict(duplicate),
                    "created": False,
                    "duplicate_sha": True,
                }

            row = connection.execute(
                "SELECT * FROM videos WHERE relative_path = ?",
                (relative_path,),
            ).fetchone()

        if row is None:
            raise RuntimeError("el video no quedó registrado en el catálogo")
        return {
            "video": dict(row),
            "created": created,
            "duplicate_sha": False,
        }

    def get_video(self, video_id: str) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        with closing(self._connect(readonly=True)) as connection:
            row = connection.execute(
                "SELECT * FROM videos WHERE video_id = ?",
                (video_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_by_sha(self, sha256: str) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        with closing(self._connect(readonly=True)) as connection:
            row = connection.execute(
                "SELECT * FROM videos WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
        return dict(row) if row is not None else None

    def has_relative_path(self, relative_path: str) -> bool:
        if not self.path.exists():
            return False
        with closing(self._connect(readonly=True)) as connection:
            row = connection.execute(
                "SELECT 1 FROM videos WHERE relative_path = ?",
                (relative_path,),
            ).fetchone()
        return row is not None

    def list_videos(
        self,
        *,
        camera_id: str | None = None,
        session_id: str | None = None,
        from_ns: int | None = None,
        to_ns: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []

        clauses: list[str] = []
        parameters: list[Any] = []

        if camera_id is not None:
            clauses.append("camera_id = ?")
            parameters.append(camera_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            parameters.append(session_id)
        if from_ns is not None:
            clauses.append("start_utc_ns IS NOT NULL AND start_utc_ns >= ?")
            parameters.append(from_ns)
        if to_ns is not None:
            clauses.append("start_utc_ns IS NOT NULL AND start_utc_ns <= ?")
            parameters.append(to_ns)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(int(limit))

        with closing(self._connect(readonly=True)) as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM videos
                {where}
                ORDER BY COALESCE(start_utc_ns, 0) DESC, created_at DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [dict(row) for row in rows]

    def count(self) -> int:
        return self.count_videos()

    def prune_missing_paths(
        self,
        *,
        source: str,
        existing_relative_paths: set[str],
    ) -> int:
        """Remove catalog rows for source files that no longer exist."""
        if not self.path.exists():
            return 0

        with closing(self._connect()) as connection:
            with connection:
                rows = connection.execute(
                    "SELECT relative_path FROM videos WHERE source = ?",
                    (source,),
                ).fetchall()
                missing = [
                    row["relative_path"]
                    for row in rows
                    if row["relative_path"] not in existing_relative_paths
                ]
                if missing:
                    connection.executemany(
                        """
                        DELETE FROM videos
                        WHERE relative_path = ? AND source = ?
                        """,
                        [(path, source) for path in missing],
                    )
        return len(missing)

    def count_videos(self, session_id: str | None = None) -> int:
        if not self.path.exists():
            return 0
        with closing(self._connect(readonly=True)) as connection:
            if session_id is None:
                row = connection.execute(
                    "SELECT COUNT(*) FROM videos"
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM videos WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
        return int(row[0]) if row is not None else 0

    def assign_session(self, video_id: str, session_id: str) -> bool:
        """Asocia un video a una sesión sin sobrescribir una ya asignada."""

        if not self.path.exists():
            return False
        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE videos
                    SET session_id = ?, updated_at = ?
                    WHERE video_id = ? AND session_id IS NULL
                    """,
                    (session_id, _utc_now(), video_id),
                )
        return cursor.rowcount > 0

    def begin_capture_label(
        self,
        *,
        camera_id: str,
        source: str,
        title: str | None,
        started_at_utc_ns: int,
    ) -> None:
        """Starts a capture window and closes any previous one for the source."""

        now = _utc_now()
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE capture_labels
                    SET ended_at_utc_ns = ?, updated_at = ?
                    WHERE camera_id = ? AND source = ? AND ended_at_utc_ns IS NULL
                    """,
                    (started_at_utc_ns, now, camera_id, source),
                )
                if title is not None:
                    connection.execute(
                        """
                        INSERT INTO capture_labels (
                            camera_id, source, title, started_at_utc_ns,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (camera_id, source, title, started_at_utc_ns, now, now),
                    )

    def end_capture_label(
        self,
        *,
        camera_id: str,
        source: str,
        ended_at_utc_ns: int,
    ) -> None:
        """Closes the active label window after its source stops."""

        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    UPDATE capture_labels
                    SET ended_at_utc_ns = ?, updated_at = ?
                    WHERE camera_id = ? AND source = ? AND ended_at_utc_ns IS NULL
                    """,
                    (
                        ended_at_utc_ns,
                        _utc_now(),
                        camera_id,
                        source,
                    ),
                )

    def capture_title_for(
        self,
        *,
        camera_id: str,
        source: str,
        captured_at_utc_ns: int | None,
    ) -> str | None:
        """Returns the label whose capture window contains an acquisition time.

        The connection is writable on purpose: an existing catalog written
        before capture labels has no ``capture_labels`` table, and the
        migration only runs on a writable connection. A read-only lookup would
        raise and stall the stream indexer until the first write.
        """

        if captured_at_utc_ns is None:
            return None

        # A camera keeps sealing its file for a moment after the operator
        # presses stop, and the two clocks can differ by a few seconds. The
        # grace period keeps a capture that ended at the very last frame
        # inside its own window instead of losing its label.
        grace_ns = 60 * 1_000_000_000

        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT title
                FROM capture_labels
                WHERE camera_id = ?
                  AND source = ?
                  AND started_at_utc_ns <= ?
                  AND (
                      ended_at_utc_ns IS NULL
                      OR ? <= ended_at_utc_ns + ?
                  )
                ORDER BY started_at_utc_ns DESC
                LIMIT 1
                """,
                (
                    camera_id,
                    source,
                    captured_at_utc_ns,
                    captured_at_utc_ns,
                    grace_ns,
                ),
            ).fetchone()
        return str(row["title"]) if row is not None else None

    def mark_telemetry_processed(
        self,
        relative_path: str,
        processed: bool = True,
    ) -> bool:
        if not self.path.exists():
            return False
        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """
                    UPDATE videos
                    SET telemetry_processed = ?, updated_at = ?
                    WHERE relative_path = ?
                    """,
                    (1 if processed else 0, _utc_now(), relative_path),
                )
        return cursor.rowcount > 0

    def health(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "path": str(self.path),
            "exists": self.path.exists(),
        }
        if not result["exists"]:
            result.update({"ok": True, "videos": 0})
            return result
        try:
            result["videos"] = self.count()
            result["ok"] = True
        except (sqlite3.Error, OSError) as exc:
            result.update(
                {
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                }
            )
        return result
