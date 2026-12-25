"""Muestras de centralidad del contacto en JSON y CSV (versionadas).

El informe es deliberadamente pequeño: una fila por fotograma procesado,
con la posición del contacto sobre el eje de trabajo. No hay hojas de
cálculo ni informes de ángulo: el ángulo del pantógrafo no es la primera
métrica y no se publica todavía.

Dos formatos, los dos versionados:

- ``<camera>-centrality.jsonl``: un objeto JSON por línea, cada uno con su
  ``schema_version``.
- ``<camera>-centrality.csv``: cabecera fija + una fila por muestra.

**Schema v2** (2026-12-23): las filas JSON llevan ``schema_version=2`` y los
tiempos por etapa (``inference_ms``, ``overlay_ms``, ``encode_publish_ms``,
``total_ms``). En el CSV las columnas nuevas van **al final**: las de
siempre se quedan donde estaban y conservan su significado, así que un
lector de la v1 sigue leyendo las mismas columnas en las mismas posiciones.
``latency_ms`` sigue siendo el tiempo total.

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

REPORT_SCHEMA_VERSION = 2
REPORT_DIR_ENV = "PANTOGRAPH_REPORT_DIR"

#: Las columnas de siempre, en su sitio de siempre. Las nuevas van detrás.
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
    # --- schema v2 (añadidas al final) ---
    "latency_ms",
    "inference_ms",
    "overlay_ms",
    "encode_publish_ms",
    "total_ms",
    "publication_enabled",
    "algorithm_version",
    "conformant",
    "accuracy_validated",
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
    # --- schema v2 ---
    latency_ms: float | None = None
    inference_ms: float | None = None
    overlay_ms: float | None = None
    encode_publish_ms: float | None = None
    total_ms: float | None = None
    publication_enabled: bool = True
    algorithm_version: str | None = None
    conformant: bool = False
    accuracy_validated: bool = False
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
        inference_ms: float | None = None,
        overlay_ms: float | None = None,
        encode_publish_ms: float | None = None,
        total_ms: float | None = None,
        publication_enabled: bool = True,
        algorithm_version: str | None = None,
        conformant: bool = False,
        accuracy_validated: bool = False,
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
            latency_ms=total_ms,
            inference_ms=inference_ms,
            overlay_ms=overlay_ms,
            encode_publish_ms=encode_publish_ms,
            total_ms=total_ms,
            publication_enabled=publication_enabled,
            algorithm_version=algorithm_version,
            conformant=conformant,
            accuracy_validated=accuracy_validated,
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
            "latency_ms": self.latency_ms,
            "inference_ms": self.inference_ms,
            "overlay_ms": self.overlay_ms,
            "encode_publish_ms": self.encode_publish_ms,
            "total_ms": self.total_ms,
            "publication_enabled": self.publication_enabled,
            "algorithm_version": self.algorithm_version,
            "conformant": self.conformant,
            "accuracy_validated": self.accuracy_validated,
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
