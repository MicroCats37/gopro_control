"""Muestras de centralidad del contacto en JSON y CSV (versionadas).

El informe es deliberadamente pequeño: una fila por fotograma procesado,
con la posición del contacto sobre el eje de trabajo. No hay hojas de
cálculo ni informes de ángulo: el ángulo del pantógrafo no es la primera
métrica y no se publica todavía.

Dos formatos, los dos versionados:

- ``<camera>-centrality.jsonl``: un objeto JSON por línea, cada uno con su
  ``schema_version``.
- ``<camera>-centrality.csv``: cabecera fija + una fila por muestra.

El destino se configura con ``PANTOGRAPH_REPORT_DIR``. Sin esa variable no
se escribe nada.
"""

from __future__ import annotations

import csv
import json
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from services.pantograph_worker.contracts import ProcessingResult

REPORT_SCHEMA_VERSION = 1
REPORT_DIR_ENV = "PANTOGRAPH_REPORT_DIR"

CSV_COLUMNS = (
    "schema_version",
    "camera_id",
    "source_kind",
    "source_ref",
    "recorded_at",
    "frame_timestamp_ns",
    "position_mm",
    "offset_mm",
    "centrality",
    "in_range",
    "state",
    "confidence",
    "detector",
    "calibration_version",
    "validity_reason",
)


@dataclass(frozen=True)
class CentralitySample:
    """Una muestra de centralidad de un fotograma."""

    camera_id: str
    source_kind: str
    source_ref: str
    frame_timestamp_ns: int
    recorded_at: str
    position_mm: float | None = None
    offset_mm: float | None = None
    centrality: float | None = None
    in_range: bool | None = None
    state: str = "unavailable"
    confidence: float = 0.0
    detector: str = "none"
    calibration_version: int | None = None
    validity_reason: str | None = None
    schema_version: int = REPORT_SCHEMA_VERSION

    @classmethod
    def from_result(
        cls,
        result: ProcessingResult,
        *,
        camera_id: str,
        source_kind: str,
        source_ref: str = "",
        recorded_at: str | None = None,
    ) -> "CentralitySample":
        """Construye la muestra a partir del resultado de procesamiento."""

        return cls(
            camera_id=camera_id,
            source_kind=source_kind,
            source_ref=source_ref,
            frame_timestamp_ns=result.frame_timestamp_ns,
            recorded_at=recorded_at or datetime.now(timezone.utc).isoformat(),
            position_mm=result.position_mm,
            offset_mm=result.offset_mm,
            centrality=result.centrality,
            in_range=result.centrality_in_range,
            state=result.centrality_state,
            confidence=result.confidence,
            detector=result.detector,
            calibration_version=result.calibration_version,
            validity_reason=result.validity_reason,
        )

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "camera_id": self.camera_id,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "recorded_at": self.recorded_at,
            "frame_timestamp_ns": self.frame_timestamp_ns,
            "position_mm": self.position_mm,
            "offset_mm": self.offset_mm,
            "centrality": self.centrality,
            "in_range": self.in_range,
            "state": self.state,
            "confidence": self.confidence,
            "detector": self.detector,
            "calibration_version": self.calibration_version,
            "validity_reason": self.validity_reason,
        }

    def to_csv_row(self) -> list:
        payload = self.to_dict()
        return ["" if payload[column] is None else payload[column] for column in CSV_COLUMNS]


class CentralityReportWriter:
    """Escribe las muestras en JSON (una por línea) y en CSV."""

    def __init__(
        self,
        directory: str | Path,
        *,
        camera_id: str,
        source_kind: str,
        source_ref: str = "",
    ) -> None:
        self._directory = Path(directory)
        self._camera_id = camera_id
        self._source_kind = source_kind
        self._source_ref = source_ref
        self._lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def json_path(self) -> Path:
        return self._directory / f"{self._camera_id}-centrality.jsonl"

    @property
    def csv_path(self) -> Path:
        return self._directory / f"{self._camera_id}-centrality.csv"

    def write(self, sample: CentralitySample) -> None:
        """Añade una muestra a los dos ficheros."""

        with self._lock:
            self._directory.mkdir(parents=True, exist_ok=True)

            with self.json_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(sample.to_dict(), ensure_ascii=False) + "\n")

            write_header = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
            with self.csv_path.open("a", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                if write_header:
                    writer.writerow(CSV_COLUMNS)
                writer.writerow(sample.to_csv_row())


def build_report_writer(
    camera_id: str,
    *,
    source_kind: str,
    source_ref: str = "",
    directory: str | Path | None = None,
) -> CentralityReportWriter | None:
    """Crea el escritor si hay destino configurado; ``None`` si no."""

    resolved = directory or os.getenv(REPORT_DIR_ENV)
    if not resolved:
        return None

    return CentralityReportWriter(
        resolved,
        camera_id=camera_id,
        source_kind=source_kind,
        source_ref=source_ref,
    )


__all__ = [
    "CSV_COLUMNS",
    "REPORT_DIR_ENV",
    "REPORT_SCHEMA_VERSION",
    "CentralityReportWriter",
    "CentralitySample",
    "build_report_writer",
]
