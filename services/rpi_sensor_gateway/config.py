"""Configuración del gateway de sensores de la Raspberry.

Todo se lee de variables de entorno para que el servicio pueda desplegarse en
la Raspberry sin tocar el código, y para que los valores por defecto sean
idénticos en la AGX (tests) y en la Pi (producción).

Variables disponibles
---------------------

``RPI_GATEWAY_HOST`` / ``RPI_GATEWAY_PORT``
    Dirección de escucha del servidor HTTP/WebSocket. Por defecto
    ``0.0.0.0:9000``, que es la que espera el bridge de la NX.

``ZED_F9R_PORT`` / ``ZED_F9R_BAUD``
    UART del ZED-F9R. Por defecto ``/dev/serial0`` a 38400 baud, que es la
    configuración ya validada en ``train_navigation``.

``NEO_M8P_PORT`` / ``NEO_M8P_BAUD``
    UART del GNSS de respaldo. Si ``NEO_M8P_PORT`` está vacío el servicio
    **descubre** el puerto automáticamente entre los candidatos habituales,
    excluyendo el que ya usa el ZED-F9R.

``ICM20948_BUS`` / ``ICM20948_ADDRESS``
    Bus y dirección del ICM-20948. Si se dejan vacíos el servicio los
    **descubre** recorriendo los buses I2C presentes.

``SQLITE_PATH``
    Ruta del fichero SQLite. Por defecto dentro del directorio del servicio.

``SAMPLE_RATE_HZ``
    Cadencia de publicación de muestras de telemetría.

``RPI_TELEMETRY_RETENTION_SECONDS`` / ``RETENTION_SECONDS``
    Retención de la tabla ``sensor_samples``. La variable con prefijo
    ``RPI_TELEMETRY_`` tiene prioridad; ``RETENTION_SECONDS`` se mantiene por
    compatibilidad. ``0`` desactiva el borrado por edad.

``RPI_TELEMETRY_MAX_DB_MB``
    Límite de tamaño efectivo de SQLite (páginas vivas + WAL). Al superarlo se
    borran las muestras entregadas más antiguas por lotes. ``0`` desactiva el
    límite.

``RPI_MIN_FREE_DISK_PERCENT`` / ``RPI_CRITICAL_FREE_DISK_PERCENT``
    Umbrales de espacio libre del sistema de ficheros. Por debajo del mínimo el
    estado es ``degraded`` y se acelera la limpieza; por debajo del crítico es
    ``critical``.

``RPI_RETENTION_CHECK_INTERVAL_SECONDS``
    Cadencia del worker de retención. Se ejecuta fuera del lazo de adquisición.

``RPI_RETENTION_BATCH_SIZE``
    Filas por lote en cada ``DELETE``. Mantiene las transacciones cortas para
    no bloquear la adquisición.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional, Tuple

__all__ = [
    "GatewayConfig",
    "Icm20948Config",
    "NeoM8PConfig",
    "ZedF9RConfig",
    "load_config",
]

#: Candidatos por defecto para el GNSS de respaldo. Se descartan los que ya
#: estén en uso por el ZED-F9R (el UART es exclusivo).
#:
#: La Raspberry expone dos UARTs: el PL011 (``ttyAMA0``) y el mini UART
#: (``ttyS0``); ``serial0``/``serial1`` son alias que el device tree puede
#: intercambiar según los overlays. Por eso se prueban ambos nodos reales y
#: se excluye el que haya ocupado el ZED-F9R, comparando el dispositivo real
#: y no la cadena del alias.
NEO_M8P_CANDIDATE_PORTS: Tuple[str, ...] = (
    "/dev/ttyAMA0",
    "/dev/ttyS0",
    "/dev/serial0",
    "/dev/serial1",
    "/dev/ttyUSB0",
    "/dev/ttyUSB1",
    "/dev/ttyACM0",
)

#: Candidatos por defecto para el barrido I2C del ICM-20948.
ICM20948_CANDIDATE_BUSES: Tuple[int, ...] = (2, 1, 0, 3, 4, 5, 6, 7)

#: Direcciones habituales del ICM-20948 (patilla ADDR a GND o VCC).
ICM20948_CANDIDATE_ADDRESSES: Tuple[int, ...] = (0x68, 0x69)


def _env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return int(raw, 0)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _percent(value: float, default: float) -> float:
    """Normaliza un porcentaje al rango ``0..100``."""

    if value < 0.0 or value > 100.0:
        return default
    return value


@dataclass(frozen=True)
class ZedF9RConfig:
    """UART del ZED-F9R (SparkFun, u-blox ZED-F9R)."""

    #: El ZED-F9R está cableado a GPIO 14/15. En esta Raspberry el overlay
    #: ``uart1`` está en 32/33, así que el PL011 queda en 14/15 como
    #: ``/dev/ttyAMA0``. El servicio confirma la identidad con UBX-MON-VER;
    #: ``ZED_F9R_PORT`` permite moverlo sin tocar código.
    port: str = "/dev/ttyAMA0"
    baud: int = 38400
    #: Mensajes UBX que hay que habilitar por CFG-MSG al arrancar.
    #: Son de capa RAM: un reinicio del receptor los revierte.
    enable_ubx: bool = True
    #: Cadencia de refresco de la lectura de estado (segundos).
    status_refresh_s: float = 1.0


@dataclass(frozen=True)
class NeoM8PConfig:
    """GNSS de respaldo (u-blox NEO-M8P)."""

    port: Optional[str] = None
    baud: int = 9600
    #: Si ``port`` es None se recorren los candidatos en busca de uno válido.
    auto_discover: bool = True
    status_refresh_s: float = 1.0


@dataclass(frozen=True)
class Icm20948Config:
    """IMU externo ICM-20948 (sensor de vibración)."""

    bus: Optional[int] = None
    address: Optional[int] = None
    auto_discover: bool = True
    #: Frecuencia de lectura del sensor (Hz).
    read_rate_hz: float = 100.0
    #: Longitud de la ventana de estadísticas de vibración (segundos).
    window_s: float = 2.0


@dataclass(frozen=True)
class GatewayConfig:
    """Configuración global del gateway."""

    host: str = "0.0.0.0"
    port: int = 9000
    sample_rate_hz: float = 10.0
    sqlite_path: str = ""
    retention_seconds: float = 43200.0
    #: Límite de tamaño efectivo de SQLite (páginas vivas + WAL). 0 lo desactiva.
    max_db_mb: float = 2048.0
    #: Espacio libre mínimo del filesystem; por debajo se acelera la limpieza.
    min_free_disk_percent: float = 20.0
    #: Espacio libre crítico; por debajo el estado es ``critical``.
    critical_free_disk_percent: float = 10.0
    #: Cadencia del worker de retención (fuera del lazo de adquisición).
    retention_check_interval_seconds: float = 60.0
    #: Filas por lote de borrado.
    retention_batch_size: int = 2000
    #: Máximo de muestras pendientes que se reenvían al conectar un consumidor.
    replay_limit: int = 500
    zed: ZedF9RConfig = field(default_factory=ZedF9RConfig)
    neo_m8p: NeoM8PConfig = field(default_factory=NeoM8PConfig)
    icm20948: Icm20948Config = field(default_factory=Icm20948Config)


def load_config() -> GatewayConfig:
    """Construye la configuración a partir del entorno."""

    default_sqlite = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data",
        "telemetry.db",
    )

    neo_port = _env_str("NEO_M8P_PORT") or None

    retention = _env_float("RPI_TELEMETRY_RETENTION_SECONDS", -1.0)
    if retention < 0:
        retention = _env_float("RETENTION_SECONDS", 43200.0)

    max_db_mb = _env_float("RPI_TELEMETRY_MAX_DB_MB", 2048.0)
    if max_db_mb < 0:
        max_db_mb = 0.0
    min_free = _percent(_env_float("RPI_MIN_FREE_DISK_PERCENT", 20.0), 20.0)
    critical_free = _percent(
        _env_float("RPI_CRITICAL_FREE_DISK_PERCENT", 10.0), 10.0
    )
    # El umbral crítico nunca puede quedar por encima del mínimo.
    critical_free = min(critical_free, min_free)

    return GatewayConfig(
        host=_env_str("RPI_GATEWAY_HOST", "0.0.0.0"),
        port=_env_int("RPI_GATEWAY_PORT", 9000),
        sample_rate_hz=_env_float("SAMPLE_RATE_HZ", 10.0),
        sqlite_path=_env_str("SQLITE_PATH", default_sqlite),
        retention_seconds=retention,
        max_db_mb=max_db_mb,
        min_free_disk_percent=min_free,
        critical_free_disk_percent=critical_free,
        retention_check_interval_seconds=max(
            1.0, _env_float("RPI_RETENTION_CHECK_INTERVAL_SECONDS", 60.0)
        ),
        retention_batch_size=max(1, _env_int("RPI_RETENTION_BATCH_SIZE", 2000)),
        replay_limit=max(1, _env_int("REPLAY_LIMIT", 500)),
        zed=ZedF9RConfig(
            port=_env_str("ZED_F9R_PORT", "/dev/ttyAMA0"),
            baud=_env_int("ZED_F9R_BAUD", 38400),
            enable_ubx=_env_bool("ZED_F9R_ENABLE_UBX", True),
        ),
        neo_m8p=NeoM8PConfig(
            port=neo_port,
            baud=_env_int("NEO_M8P_BAUD", 9600),
            auto_discover=_env_bool("NEO_M8P_AUTO_DISCOVER", True),
        ),
        icm20948=Icm20948Config(
            bus=_env_int("ICM20948_BUS", 0) or None,
            address=_env_int("ICM20948_ADDRESS", 0) or None,
            auto_discover=_env_bool("ICM20948_AUTO_DISCOVER", True),
            read_rate_hz=_env_float("ICM20948_READ_RATE_HZ", 100.0),
            window_s=_env_float("ICM20948_WINDOW_S", 2.0),
        ),
    )
