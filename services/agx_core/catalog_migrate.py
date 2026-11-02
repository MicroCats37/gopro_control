"""Migración idempotente y verificación del catálogo SQLite de la AGX.

Uso:

    python -m services.agx_core.catalog_migrate
    python -m services.agx_core.catalog_migrate --path /home/jetson/gopro_media/catalog.db

Nunca recrea tablas ni borra filas: sólo crea lo que falta y añade
``videos.session_id`` si la base existente es anterior a las sesiones.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from services.agx_core.catalog_schema import initialize_catalog, integrity_check
from services.agx_core.media_storage import catalog_path


def migrate(path: str | Path | None = None) -> dict:
    target = Path(path) if path is not None else catalog_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(target, timeout=10.0)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")
        initialize_catalog(connection)
        connection.commit()
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        video_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(videos)")
        }
        counts = {}
        for table in ("videos", "sessions", "events"):
            if table in tables:
                counts[table] = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM %s" % table
                    ).fetchone()[0]
                )
            else:
                counts[table] = 0
    finally:
        connection.close()

    integrity = integrity_check(str(target))
    return {
        "ok": integrity == "ok",
        "path": str(target),
        "integrity_check": integrity,
        "tables": sorted(tables),
        "videos_session_id": "session_id" in video_columns,
        "counts": counts,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migra el catálogo SQLite de la AGX sin recrearlo."
    )
    parser.add_argument("--path", default=None)
    args = parser.parse_args()
    result = migrate(args.path)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
