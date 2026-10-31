"""Esquema de telemetría del sistema ferroviario.

Este módulo fija el CONTRATO de las fuentes de posición y aceleración. No
implementa ninguna lectura de sensor externo: la Raspberry (ZED-F9R, NEO-M8P,
ICM-20948) todavía no está conectada al bus de telemetría y su lectura es una
iteración posterior.

Enums definidos
---------------

``PositionSource``
    De dónde sale la posición del frame: ``zed_f9r``, ``neo_m8p_backup``,
    ``gopro_gps`` o ``inertial_estimate`` (reservado, no se calcula todavía).

``AccelSource``
    De dónde sale la aceleración: ``zed_f9r``, ``gopro_gpmf`` o ``icm20948``.

``PositionMethod``
    Cómo se obtuvo la posición del frame: ``direct`` (fix GPS dentro del
    umbral), ``interpolated`` (interpolación lineal entre dos fixes),
    ``unavailable`` (sin GPS utilizable) o ``inertial_estimate`` (reservado).

Prioridad futura de fuentes
----------------------------

El orden de preferencia para la posición es:

1. ``zed_f9r``  - GNSS de mayor tasa y calidad, en la Raspberry.
2. ``neo_m8p_backup`` - GNSS de respaldo si el ZED-F9R no responde.
3. ``gopro_gps`` - GPS embebido en la GoPro (10 Hz en los HERO), útil como
   respaldo inmediato y como referencia de calidad.
4. IMU a corto plazo (integración de la velocidad) únicamente como puente
   mientras no hay fix GNSS.

La doble integración de la IMU DERIVA: el error crece con el cubo del tiempo
y no es recuperable. Por eso la posición inercial solo se usa como valor
intermedio y SIEMPRE se corrige contra GNSS cuando hay fix disponible.

Contrato de timestamps de fuentes externas
------------------------------------------

``SensorSampleTiming`` fija los campos que **deberá** traer cualquier
muestra que llegue de la Raspberry (ZED-F9R, NEO-M8P, ICM-20948) cuando se
implemente la fusión. Hoy no hay ninguna lectura de sensor externo: esto es
solo el contrato, no una implementación.

El motivo es que la AGX fusiona **por UTC**, nunca por índice de sample:
el vídeo de GoPro, el GPMF y la Raspberry son fuentes con tasas y desfases
distintos, así que la única clave de unión es el instante absoluto.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

__all__ = [
    "AccelSource",
    "GyroSource",
    "PositionMethod",
    "PositionSource",
    "REQUIRED_SENSOR_SAMPLE_FIELDS",
    "SensorSampleTiming",
]


class PositionSource(str, Enum):
    """Origen de la posición de un frame."""

    ZED_F9R = "zed_f9r"
    NEO_M8P_BACKUP = "neo_m8p_backup"
    GOPRO_GPS = "gopro_gps"
    INERTIAL_ESTIMATE = "inertial_estimate"


class PositionMethod(str, Enum):
    """Cómo se obtuvo la posición de un frame."""

    DIRECT = "direct"
    INTERPOLATED = "interpolated"
    UNAVAILABLE = "unavailable"
    INERTIAL_ESTIMATE = "inertial_estimate"


class AccelSource(str, Enum):
    """Origen de la aceleración de un frame."""

    ZED_F9R = "zed_f9r"
    GOPRO_GPMF = "gopro_gpmf"
    ICM20948 = "icm20948"


class GyroSource(str, Enum):
    """Origen del giroscopio de un frame."""

    GOPRO_GPMF = "gopro_gpmf"
    ICM20948 = "icm20948"


#: Campos obligatorios de una muestra de sensor externa (Raspberry).
REQUIRED_SENSOR_SAMPLE_FIELDS = ("utc_ns", "monotonic_ns", "source_timestamp")


@dataclass(frozen=True)
class SensorSampleTiming:
    """Timestamps obligatorios de una muestra de sensor externa.

    ``utc_ns``
        Instante absoluto en UTC (ns desde epoch). Es la clave de fusión:
        una muestra se asocia al frame cuyo ``utc_ns`` cae en su ventana de
        tolerancia, **nunca** por índice de sample.
    ``monotonic_ns``
        Reloj monotónico del emisor (ns). Permite detectar Lost Events del
        reloj del emisor, que el UTC no revela porque NTP puede moverlo.
    ``source_timestamp``
        Marca temporal original del sensor, tal cual la publica el
        dispositivo. Documenta el origen y el retardo de la muestra.
    """

    utc_ns: int
    monotonic_ns: int
    source_timestamp: float | str

    @property
    def is_usable(self) -> bool:
        """Una muestra sin UTC no se puede fusionar con el vídeo."""
        return self.utc_ns is not None and self.utc_ns > 0

