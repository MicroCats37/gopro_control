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
"""

from __future__ import annotations

from enum import Enum

__all__ = [
    "AccelSource",
    "GyroSource",
    "PositionMethod",
    "PositionSource",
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
