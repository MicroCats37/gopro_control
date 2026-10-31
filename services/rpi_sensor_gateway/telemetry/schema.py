"""Contrato de telemetría del gateway de sensores de la Raspberry.

Este módulo fija la forma exacta del JSON que viaja por ``/ws/telemetry`` y
que consume la AGX. La estructura es **exactamente**::

    {
      "sample_id": "rpi-<utc_ns>-<sequence>",
      "timestamp": {
        "utc_ns": int,
        "utc_iso": str,
        "monotonic_ns": int,
        "source_timestamp": float | str | None,
        "timestamp_source": str
      },
      "position": {
        "lat": float | None,
        "lon": float | None,
        "alt_m": float | None,
        "speed_mps": float | None,
        "heading_deg": float | None,
        "source": str,
        "method": str,
        "quality": {...}
      },
      "zed_f9r": {...},
      "neo_m8p": {...},
      "icm20948": {...}
    }

``sample_id`` es determinista y no aleatorio: ``rpi-<utc_ns>-<sequence>``,
donde ``sequence`` es un contador monótono del proceso. Los mensajes WebSocket
añaden ``delivery_mode`` (``live`` o ``replay``) sin modificar el payload
almacenado.

Los valores de ``position.source`` y ``position.method`` son los mismos que
usa el contrato de la AGX (``services/telemetry/schema.py``):

* ``source``: ``zed_f9r``, ``neo_m8p_backup`` o ``unavailable``.
* ``method``: ``direct`` o ``unavailable``.

``inertial_estimate`` **no** se emite: la Raspberry no calcula posición
inercial. La regla de selección es puramente "GNSS válido", implementada en
:mod:`services.rpi_sensor_gateway.telemetry.position`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional

__all__ = [
    "AccelSource",
    "GyroSource",
    "PositionMethod",
    "PositionSource",
    "PositionQuality",
    "SampleTiming",
    "TimestampSource",
    "make_sample_id",
    "normalize_sample",
]


class PositionSource(str, Enum):
    """De dónde sale la posición publicada."""

    ZED_F9R = "zed_f9r"
    NEO_M8P_BACKUP = "neo_m8p_backup"
    UNAVAILABLE = "unavailable"


class PositionMethod(str, Enum):
    """Cómo se obtuvo la posición publicada."""

    DIRECT = "direct"
    UNAVAILABLE = "unavailable"


class TimestampSource(str, Enum):
    """De dónde sale el instante UTC de la muestra.

    La jerarquía aplicada por el gateway es:

    * ``zed_gnss`` / ``neo_gnss``: UTC válido del propio receptor.
    * ``agx_synced_system``: reloj del sistema sincronizado por chrony contra
      la NX/AGX.
    * ``system_holdover``: chrony confirma que no hay referencia; el reloj
      sigue libre.
    * ``system``: valor legado cuando no hay evidencia fiable de sincronía.
    """

    ZED_GNSS = "zed_gnss"
    NEO_GNSS = "neo_gnss"
    AGX_SYNCED_SYSTEM = "agx_synced_system"
    SYSTEM_HOLDOVER = "system_holdover"
    #: Valores legados aceptados por consumidores ya desplegados.
    GNSS = "gnss"
    SYSTEM = "system"


class AccelSource(str, Enum):
    """Origen de la aceleración."""

    ZED_F9R = "zed_f9r"
    ICM20948 = "icm20948"


class GyroSource(str, Enum):
    """Origen del giroscopio."""

    ICM20948 = "icm20948"


@dataclass(frozen=True)
class PositionQuality:
    """Calidad de la posición publicada.

    Se serializa como diccionario dentro de ``position.quality``.
    """

    valid: bool = False
    fix_type: int = 0
    fix_type_name: str = "NO FIX"
    num_sv: int = 0
    h_acc_m: Optional[float] = None
    v_acc_m: Optional[float] = None
    hdop: Optional[float] = None
    #: Antigüedad del fix más reciente, en segundos.
    age_s: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "fix_type": self.fix_type,
            "fix_type_name": self.fix_type_name,
            "num_sv": self.num_sv,
            "h_acc_m": self.h_acc_m,
            "v_acc_m": self.v_acc_m,
            "hdop": self.hdop,
            "age_s": self.age_s,
        }


@dataclass(frozen=True)
class SampleTiming:
    """Timestamps obligatorios de una muestra.

    ``utc_ns``
        Instante absoluto en UTC (ns desde epoch). Es la clave de fusión en
        la AGX: el vídeo, el GPMF y los sensores se unen **por instante**, nunca
        por índice de muestra.
    ``utc_iso``
        El mismo instante en ISO-8601, para consumo humano y logs.
    ``monotonic_ns``
        Reloj monotónico del emisor (ns). Detecta Lost Events del reloj de
        pared, que el UTC no revela porque NTP puede moverlo.
    ``source_utc_ns``
        Instante UTC de origen de la muestra. Coincide con ``utc_ns`` y nunca
        se sustituye por la hora de recepción en la NX o la AGX.
    ``source_timestamp``
        Marca temporal original tal cual la publica el sensor.
    ``timestamp_source``
        De dónde salió ``utc_ns``: ``zed_gnss``, ``neo_gnss``,
        ``agx_synced_system``, ``system_holdover`` o el legado ``system``.
    ``clock_sync``
        Evidencia de sincronía del reloj cuando el UTC no viene de un GNSS.
    """

    utc_ns: int
    utc_iso: str
    monotonic_ns: int
    source_timestamp: Optional[Any]
    timestamp_source: TimestampSource
    source_utc_ns: Optional[int] = None
    utc_anchor_ns: Optional[int] = None
    monotonic_elapsed_ns: Optional[int] = None
    clock_sync: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        result = {
            "utc_ns": self.utc_ns,
            "utc_iso": self.utc_iso,
            "monotonic_ns": self.monotonic_ns,
            "source_utc_ns": self.source_utc_ns if self.source_utc_ns is not None else self.utc_ns,
            "source_timestamp": self.source_timestamp,
            "timestamp_source": self.timestamp_source.value,
        }
        if self.utc_anchor_ns is not None:
            result["utc_anchor_ns"] = self.utc_anchor_ns
        if self.monotonic_elapsed_ns is not None:
            result["monotonic_elapsed_ns"] = self.monotonic_elapsed_ns
        if self.clock_sync is not None:
            result["clock_sync"] = self.clock_sync
        return result


#: Claves que todo payload de telemetría debe llevar en la raíz.
TELEMETRY_ROOT_KEYS = (
    "sample_id",
    "timestamp",
    "position",
    "zed_f9r",
    "neo_m8p",
    "icm20948",
)


def empty_sensor_payload() -> Dict[str, Any]:
    """Payload vacío de un sensor que no ha-reported nada todavía."""

    return {"available": False, "reason": "no_data"}


def make_sample_id(utc_ns: int, sequence: int) -> str:
    """Identificador determinista de una muestra.

    No usa UUID ni aleatoriedad: el mismo ``utc_ns`` y la misma ``sequence``
    producen siempre el mismo ``sample_id``. La secuencia desambigua muestras
    que comparten UTC (por ejemplo, cuando el ZED-F9R entrega NAV-PVT cada
    varios segundos y el lazo de muestreo publica más rápido).
    """

    return "rpi-%d-%d" % (int(utc_ns), int(sequence))


def normalize_sample(
    payload: Any, fallback_sequence: Optional[int] = None
) -> Dict[str, Any]:
    """Devuelve una copia del payload con el contrato completo.

    Los bloques ausentes se rellenan con ``{}`` y los sensores ausentes con
    ``{"available": false}``. Si la muestra guardada es anterior a la
    introducción de ``sample_id``, se deriva de forma determinista a partir de
    ``utc_ns`` y del número de fila (``fallback_sequence``). Nunca modifica el
    JSON almacenado en SQLite.
    """

    result: Dict[str, Any] = dict(payload) if isinstance(payload, dict) else {}
    timestamp = result.get("timestamp")
    timestamp = dict(timestamp) if isinstance(timestamp, dict) else {}
    result["timestamp"] = timestamp
    if timestamp.get("source_utc_ns") is None and timestamp.get("utc_ns") is not None:
        timestamp["source_utc_ns"] = timestamp.get("utc_ns")
    result.setdefault("position", {})
    for key in ("zed_f9r", "neo_m8p", "icm20948"):
        result.setdefault(key, empty_sensor_payload())

    if not result.get("sample_id"):
        timestamp = result.get("timestamp")
        utc_ns = timestamp.get("utc_ns") if isinstance(timestamp, dict) else None
        if utc_ns is None and isinstance(payload, dict):
            utc_ns = payload.get("utc_ns")
        if utc_ns is not None and fallback_sequence is not None:
            result["sample_id"] = make_sample_id(utc_ns, fallback_sequence)
        else:
            result["sample_id"] = None

    return result
