"""Persistencia de la calibración del pantógrafo en el catálogo SQLite.

La calibración (ROI + eje de trabajo) vive en la misma base del catálogo de
la AGX, en una fila por cámara. El Core la valida con el schema v1 del
worker antes de guardarla y se la pasa al worker en cada arranque, de modo
que dibujar en el frontend no obliga a copiar ficheros ni a reiniciar nada.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from services.agx_core.catalog_schema import initialize_catalog, utc_now_iso
from services.pantograph_worker.calibration import (
    CalibrationError,
    PantographCalibration,
)


class CalibrationStore:
    """Acceso a las calibraciones del pantógrafo, una fila por cámara."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        initialize_catalog(connection)
        connection.row_factory = sqlite3.Row
        return connection

    def get(self, camera_id: str) -> PantographCalibration | None:
        """La calibración guardada de una cámara, o ``None`` si no hay."""

        if not self.path.exists():
            return None

        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT calibration_json FROM pantograph_calibration "
                "WHERE camera_id = ?",
                (camera_id,),
            ).fetchone()

        if row is None:
            return None

        try:
            return PantographCalibration.from_json(row["calibration_json"])
        except CalibrationError:
            return None

    def put(self, calibration: PantographCalibration) -> None:
        """Guarda (o reemplaza) la calibración de una cámara."""

        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO pantograph_calibration
                    (camera_id, calibration_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(camera_id) DO UPDATE SET
                    calibration_json = excluded.calibration_json,
                    updated_at = excluded.updated_at
                """,
                (calibration.camera_id, calibration.to_json(), utc_now_iso()),
            )
            connection.commit()
