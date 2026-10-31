"""Lector del ICM-20948 (IMU externo, sensor de vibración).

El ICM-20948 es un IMU de 6 DOF en I2C. En este proyecto se usa
**principalmente como sensor de vibración**, así que la lectura se publica en
crudo (enteros del sensor, sin filtrar) y sobre ella se calculan las
estadísticas de ventana del eje Z (ver
:mod:`services.rpi_sensor_gateway.telemetry.vibration`).

Mapa de registros
-----------------

El ICM-20948 **no** comparte el mapa lineal del MPU-6050. Sus registros están
repartidos en bancos y se seleccionan escribiendo ``REG_BANK_SEL`` (0x7F):

* ``WHO_AM_I`` (0x00) = ``0xEA`` identifica al ICM-20948.
* Banco 0: ``PWR_MGMT_1`` (0x06), ``PWR_MGMT_2`` (0x07) y el bloque de datos
  desde ``ACCEL_XOUT_H`` (0x2D): acelerómetro (6), giroscopio (6) y
  temperatura (2), en big-endian.
* Banco 2: ``GYRO_SMPLRT_DIV`` (0x00), ``ACCEL_SMPLRT_DIV_1/2`` (0x03/0x04),
  ``ACCEL_CONFIG`` (0x07) y ``ODR_ALIGN_EN`` (0x0D). La tasa de salida se fija
  con los divisores: ``ODR = 1125 / (1 + div)`` para el acelerómetro y
  ``1100 / (1 + div)`` para el giroscopio.

El mapa lineal del MPU-6050/ICM-20689 (``WHO_AM_I`` = 0x12) se mantiene por
compatibilidad: ``PWR_MGMT_1`` 0x6B, ``PWR_MGMT_2`` 0x6C, ``ACCEL_CONFIG``
0x19, ``GYRO_CONFIG`` 0x1A y datos desde 0x3B. En ese mapa la tasa de salida
vive en los bits [7:5] de ``ACCEL_CONFIG`` y ``GYRO_CONFIG``.

Descubrimiento
--------------

Si no se indica bus ni dirección, el lector recorre los buses I2C presentes
y las direcciones habituales (0x68, 0x69) hasta encontrar un dispositivo que
responda con el ``WHO_AM_I`` correcto. Si no lo encuentra, el sensor queda
``unavailable`` y publica el motivo exacto.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..telemetry.vibration import VibrationWindow
from .base import SensorBase

__all__ = ["Icm20948Sensor"]

REG_WHO_AM_I = 0x00
REG_READ_LEN = 14

# -- ICM-20948 (WHO_AM_I = 0xEA): mapa por bancos ---------------------------
ICM_REG_BANK_SEL = 0x7F
ICM_BANK_0 = 0x00
ICM_BANK_2 = 0x20

ICM_REG_PWR_MGMT_1 = 0x06
ICM_REG_PWR_MGMT_2 = 0x07
ICM_REG_ACCEL_XOUT_H = 0x2D

ICM_REG_GYRO_SMPLRT_DIV = 0x00
ICM_REG_GYRO_CONFIG1 = 0x01
ICM_REG_ACCEL_SMPLRT_DIV_1 = 0x03
ICM_REG_ACCEL_SMPLRT_DIV_2 = 0x04
ICM_REG_ACCEL_CONFIG = 0x07
ICM_REG_ODR_ALIGN_EN = 0x0D

#: Frecuencias base de los divisores de tasa del ICM-20948.
ICM_ACCEL_BASE_ODR_HZ = 1125.0
ICM_GYRO_BASE_ODR_HZ = 1100.0

# -- MPU-6050 / ICM-20689 / MPU-9250 (WHO_AM_I = 0x12): mapa lineal ---------
MPU_REG_PWR_MGMT_1 = 0x6B
MPU_REG_PWR_MGMT_2 = 0x6C
MPU_REG_ACCEL_CONFIG = 0x19
MPU_REG_GYRO_CONFIG = 0x1A
MPU_REG_ACCEL_XOUT_H = 0x3B

#: ``WHO_AM_I`` del ICM-20948.
WHO_AM_I_ICM20948 = 0xEA

#: ``WHO_AM_I`` de los IMU de la familia ICM-20689/MPU-9250 (0x12). Se
#: aceptan porque comparten el mapa lineal del MPU-6050.
WHO_AM_I_MPU = 0x12

#: Valores de ``WHO_AM_I`` que identifican un IMU compatible.
VALID_WHO_AM_I = (WHO_AM_I_ICM20948, WHO_AM_I_MPU)

#: Perfil de registros que usa cada ``WHO_AM_I``.
PROFILE_ICM20948 = "icm20948"
PROFILE_MPU = "mpu"

#: Rango del acelerómetro: 0x00 = ±2 g.
ACCEL_FS_FULL_SCALE = 0x00
#: Rango del giroscopio: 0x00 = ±250 °/s.
GYRO_FS_FULL_SCALE = 0x00

#: Compatibilidad con el mapa MPU: código ODR (bits [7:5]) -> frecuencia.
ODR_RATES: Dict[int, int] = {
    0: 0,
    1: 32,
    2: 64,
    3: 100,
    4: 125,
    5: 250,
    6: 500,
    7: 1000,
}

ACCEL_LSB_PER_G = 16384.0   # ACCEL_CONFIG = ±2 g
GYRO_LSB_PER_DPS = 131.0    # GYRO_CONFIG = ±250 °/s

#: Errores consecutivos antes de forzar una reapertura/reconfiguración del bus.
#: Con EIO intermitente esto recupera el sensor sin entrar en un bucle agresivo.
MAX_CONSECUTIVE_READ_ERRORS = 5


def odr_code_for_rate(rate_hz: float) -> int:
    """Código ODR (bits [7:5]) más lento que aún cubre ``rate_hz``."""

    for code in sorted(ODR_RATES):
        if code == 0:
            continue
        if ODR_RATES[code] >= rate_hz:
            return code
    return max(ODR_RATES)


def icm_sample_rate_divider(
    rate_hz: float, base_odr_hz: float, max_divider: int
) -> int:
    """Divisor del ICM-20948 para una tasa de salida objetivo.

    ``ODR = base_odr_hz / (1 + divisor)``. Se elige el divisor que deja una
    ODR igual o superior a ``rate_hz``, sin pasar del máximo del registro.
    """

    if rate_hz <= 0:
        return 0
    divider = int(round(base_odr_hz / rate_hz)) - 1
    return max(0, min(max_divider, divider))


def icm_odr_hz(divider: int, base_odr_hz: float) -> float:
    """Frecuencia real de salida a partir del divisor."""

    return base_odr_hz / (1.0 + max(0, int(divider)))



class Icm20948Sensor(SensorBase):
    """Lector del ICM-20948 por I2C."""

    name = "icm20948"

    def __init__(
        self,
        bus: Optional[int] = None,
        address: Optional[int] = None,
        candidate_buses: Tuple[int, ...] = (),
        candidate_addresses: Tuple[int, ...] = (0x68, 0x69),
        read_rate_hz: float = 100.0,
        window_s: float = 2.0,
        auto_discover: bool = True,
    ) -> None:
        super().__init__()
        self.bus = bus
        self.address = address
        self.candidate_buses = tuple(candidate_buses)
        self.candidate_addresses = tuple(candidate_addresses)
        self.read_rate_hz = float(read_rate_hz)
        self.window_s = float(window_s)
        self.auto_discover = auto_discover

        self._lock = threading.Lock()
        self._window = VibrationWindow(self.window_s)
        self._latest: Optional[Dict[str, Any]] = None
        self._active_bus: Optional[int] = None
        self._active_address: Optional[int] = None
        self._who_am_i: Optional[int] = None
        self._sample_count = 0
        self._reads = 0
        self._successful_reads = 0
        self._read_errors = 0
        self._consecutive_errors = 0
        self._recovery_count = 0
        self._last_error: Optional[str] = None
        self._last_error_at: Optional[float] = None
        self._rate = 0.0
        self._rate_window: List[float] = []
        self._scan_log: List[str] = []
        self._profile: Optional[str] = None
        self._accel_divider = 0
        self._gyro_divider = 0

    # ------------------------------------------------------------------
    # Hilo de lectura
    # ------------------------------------------------------------------

    def _thread_main(self) -> None:
        from smbus2 import SMBus  # import perezoso

        while not self._stop.is_set():
            try:
                target = self._resolve_target()
                if target is None:
                    self._error = "ICM-20948 no encontrado: %s" % "; ".join(self._scan_log[-4:])
                    time.sleep(10.0)
                    continue
                bus_no, address = target
                with SMBus(bus_no) as bus:
                    self._configure(bus, address)
                    self._error = None
                    self._read_loop(bus, address)
            except Exception as exc:
                self._set_error(exc)
                time.sleep(2.0)

    def _resolve_target(self) -> Optional[Tuple[int, int]]:
        """Localiza (bus, dirección) del ICM-20948."""

        from smbus2 import SMBus

        if self.bus is not None and self.address is not None:
            try:
                bus = SMBus(self.bus)
                try:
                    who = bus.read_byte_data(self.address, REG_WHO_AM_I)
                finally:
                    bus.close()
            except Exception as exc:
                self._error = "ICM-20948 en bus %s 0x%02X: %s" % (
                    self.bus, self.address, exc,
                )
                return None
            if who not in VALID_WHO_AM_I:
                self._error = "WHO_AM_I inesperado 0x%02X en bus %s 0x%02X" % (
                    who, self.bus, self.address,
                )
                return None
            with self._lock:
                self._active_bus = self.bus
                self._active_address = self.address
                self._who_am_i = who
                self._profile = (
                    PROFILE_ICM20948 if who == WHO_AM_I_ICM20948 else PROFILE_MPU
                )
                self._scan_log = [
                    "bus %s 0x%02X: WHO_AM_I=0x%02X" % (self.bus, self.address, who)
                ]
            return (self.bus, self.address)

        buses = [self.bus] if self.bus is not None else list(self.candidate_buses)
        addresses = [self.address] if self.address is not None else list(self.candidate_addresses)
        log: List[str] = []

        for bus_no in buses:
            if bus_no is None:
                continue
            try:
                bus = SMBus(bus_no)
            except Exception as exc:
                log.append("bus %s: %s" % (bus_no, exc))
                continue
            try:
                for address in addresses:
                    try:
                        who = bus.read_byte_data(address, REG_WHO_AM_I)
                    except Exception:
                        continue
                    log.append("bus %s 0x%02X: WHO_AM_I=0x%02X" % (bus_no, address, who))
                    if who in VALID_WHO_AM_I:
                        with self._lock:
                            self._active_bus = bus_no
                            self._active_address = address
                            self._who_am_i = who
                            self._profile = (
                                PROFILE_ICM20948
                                if who == WHO_AM_I_ICM20948
                                else PROFILE_MPU
                            )
                            self._scan_log = log
                        return (bus_no, address)
            finally:
                try:
                    bus.close()
                except Exception:
                    pass

        with self._lock:
            self._scan_log = log
        return None

    def _configure(self, bus, address: int) -> None:
        """Despierta y configura el IMU según su ``WHO_AM_I``."""

        if self._who_am_i == WHO_AM_I_ICM20948:
            self._configure_icm20948(bus, address)
        else:
            self._configure_mpu(bus, address)

    def _configure_icm20948(self, bus, address: int) -> None:
        """Configura el ICM-20948 con su mapa por bancos.

        Banco 0: reset, despertar con el oscilador interno y habilitar
        acelerómetro y giroscopio. Banco 2: divisores de tasa (ODR) y rango
        ±2 g / ±250 °/s. Se vuelve al banco 0 para leer los datos.
        """

        accel_div = icm_sample_rate_divider(self.read_rate_hz, ICM_ACCEL_BASE_ODR_HZ, 4095)
        gyro_div = icm_sample_rate_divider(self.read_rate_hz, ICM_GYRO_BASE_ODR_HZ, 255)

        bus.write_byte_data(address, ICM_REG_BANK_SEL, ICM_BANK_0)
        bus.write_byte_data(address, ICM_REG_PWR_MGMT_1, 0x80)  # reset
        time.sleep(0.1)
        bus.write_byte_data(address, ICM_REG_PWR_MGMT_1, 0x01)  # wake + auto clock
        time.sleep(0.01)
        bus.write_byte_data(address, ICM_REG_PWR_MGMT_2, 0x00)  # accel + gyro on

        bus.write_byte_data(address, ICM_REG_BANK_SEL, ICM_BANK_2)
        time.sleep(0.01)
        bus.write_byte_data(address, ICM_REG_GYRO_SMPLRT_DIV, gyro_div & 0xFF)
        bus.write_byte_data(address, ICM_REG_GYRO_CONFIG1, 0x00)
        bus.write_byte_data(
            address, ICM_REG_ACCEL_SMPLRT_DIV_1, (accel_div >> 8) & 0x0F
        )
        bus.write_byte_data(
            address, ICM_REG_ACCEL_SMPLRT_DIV_2, accel_div & 0xFF
        )
        bus.write_byte_data(
            address, ICM_REG_ACCEL_CONFIG, ACCEL_FS_FULL_SCALE
        )
        bus.write_byte_data(address, ICM_REG_ODR_ALIGN_EN, 0x01)
        time.sleep(0.01)
        bus.write_byte_data(address, ICM_REG_BANK_SEL, ICM_BANK_0)
        time.sleep(0.05)

        with self._lock:
            self._accel_divider = accel_div
            self._gyro_divider = gyro_div

    def _configure_mpu(self, bus, address: int) -> None:
        """Configura un MPU-6050/ICM-20689 con el mapa lineal."""

        odr = odr_code_for_rate(self.read_rate_hz)

        bus.write_byte_data(address, MPU_REG_PWR_MGMT_1, 0x80)  # reset
        time.sleep(0.1)
        bus.write_byte_data(address, MPU_REG_PWR_MGMT_1, 0x01)  # wake up
        time.sleep(0.01)
        bus.write_byte_data(address, MPU_REG_PWR_MGMT_2, 0x00)  # accel + gyro on
        bus.write_byte_data(
            address, MPU_REG_ACCEL_CONFIG, (odr << 5) | ACCEL_FS_FULL_SCALE
        )
        bus.write_byte_data(
            address, MPU_REG_GYRO_CONFIG, (odr << 5) | GYRO_FS_FULL_SCALE
        )
        time.sleep(0.05)

        with self._lock:
            self._accel_divider = 0
            self._gyro_divider = 0

    def _read_loop(self, bus, address: int) -> None:
        """Bucle de lectura a la frecuencia configurada."""

        period = 1.0 / self.read_rate_hz if self.read_rate_hz > 0 else 0.01
        next_deadline = time.monotonic()

        while not self._stop.is_set():
            with self._lock:
                self._reads += 1
            try:
                if self._who_am_i == WHO_AM_I_ICM20948:
                    block = bus.read_i2c_block_data(
                        address, ICM_REG_ACCEL_XOUT_H, REG_READ_LEN
                    )
                else:
                    block = bus.read_i2c_block_data(
                        address, MPU_REG_ACCEL_XOUT_H, REG_READ_LEN
                    )
            except Exception as exc:
                message = "%s: %s" % (type(exc).__name__, exc)
                with self._lock:
                    self._read_errors += 1
                    self._consecutive_errors += 1
                    self._last_error = message
                    self._last_error_at = time.time()
                    self._error = message
                    consecutive = self._consecutive_errors
                if consecutive >= MAX_CONSECUTIVE_READ_ERRORS:
                    with self._lock:
                        self._recovery_count += 1
                        self._consecutive_errors = 0
                    # Salir del bucle reabre el bus y reconfigura el sensor.
                    # No se reintenta en caliente para no martillear el I2C.
                    time.sleep(1.0)
                    return
                time.sleep(0.5)
                continue

            if len(block) < REG_READ_LEN:
                continue

            accel_x = _s16(block[0], block[1])
            accel_y = _s16(block[2], block[3])
            accel_z = _s16(block[4], block[5])
            if self._who_am_i == WHO_AM_I_ICM20948:
                # ICM-20948: accel(6), giroscopio(6), temperatura(2).
                gyro_x = _s16(block[6], block[7])
                gyro_y = _s16(block[8], block[9])
                gyro_z = _s16(block[10], block[11])
                temp_raw = _s16(block[12], block[13])
                temp_c = temp_raw / 333.87 + 21.0
            else:
                # MPU-6050: accel(6), temperatura(2), giroscopio(6).
                temp_raw = _s16(block[6], block[7])
                gyro_x = _s16(block[8], block[9])
                gyro_y = _s16(block[10], block[11])
                gyro_z = _s16(block[12], block[13])
                temp_c = temp_raw / 340.0 + 36.53

            now = time.monotonic()
            accel_z_g = accel_z / ACCEL_LSB_PER_G
            self._window.add(accel_z_g, now)

            payload = {
                "available": True,
                "bus": self._active_bus,
                "address": self._active_address,
                "who_am_i": self._who_am_i,
                "profile": self._profile,
                # Valores crudos del sensor, sin filtrar: es el dato de verdad.
                "accel_raw": {"x": accel_x, "y": accel_y, "z": accel_z},
                "gyro_raw": {"x": gyro_x, "y": gyro_y, "z": gyro_z},
                "temp_raw": temp_raw,
                "accel_g": {
                    "x": accel_x / ACCEL_LSB_PER_G,
                    "y": accel_y / ACCEL_LSB_PER_G,
                    "z": accel_z_g,
                },
                "accel_mps2": {
                    "x": accel_x / ACCEL_LSB_PER_G * 9.80665,
                    "y": accel_y / ACCEL_LSB_PER_G * 9.80665,
                    "z": accel_z_g * 9.80665,
                },
                "gyro_dps": {
                    "x": gyro_x / GYRO_LSB_PER_DPS,
                    "y": gyro_y / GYRO_LSB_PER_DPS,
                    "z": gyro_z / GYRO_LSB_PER_DPS,
                },
                "temp_c": temp_c,
                "scale": {
                    "accel_lsb_per_g": ACCEL_LSB_PER_G,
                    "gyro_lsb_per_dps": GYRO_LSB_PER_DPS,
                },
                "received_at": now,
            }

            with self._lock:
                self._latest = payload
                self._sample_count += 1
                self._successful_reads += 1
                self._consecutive_errors = 0
                self._error = None
                self._rate_window.append(now)
                cutoff = now - 10.0
                while self._rate_window and self._rate_window[0] < cutoff:
                    self._rate_window.pop(0)
                if len(self._rate_window) > 1:
                    span = self._rate_window[-1] - self._rate_window[0]
                    if span > 0:
                        self._rate = (len(self._rate_window) - 1) / span

            next_deadline += period
            sleep_for = next_deadline - time.monotonic()
            if sleep_for > 0:
                self._stop.wait(sleep_for)
            else:
                next_deadline = time.monotonic()

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def sample(self) -> Optional[Dict[str, Any]]:
        """Última lectura cruda del IMU (sin estadísticas)."""

        with self._lock:
            return dict(self._latest) if self._latest else None

    def stats(self) -> Dict[str, Any]:
        """Estadísticas de vibración de la ventana actual."""

        return self._window.stats()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            latest = self._latest
            count = self._sample_count
            reads = self._reads
            successful_reads = self._successful_reads
            read_errors = self._read_errors
            recovery_count = self._recovery_count
            last_error = self._last_error
            last_error_at = self._last_error_at
            rate = self._rate
            bus_no = self._active_bus
            address = self._active_address
            who = self._who_am_i
            profile = self._profile
            accel_div = self._accel_divider
            gyro_div = self._gyro_divider
            scan_log = list(self._scan_log)

        if who == WHO_AM_I_MPU:
            model = "MPU-6050/ICM-20689"
            odr_code = odr_code_for_rate(self.read_rate_hz)
            odr_hz = ODR_RATES[odr_code]
            accel_odr = float(odr_hz)
            gyro_odr = float(odr_hz)
        else:
            model = "ICM-20948"
            odr_code = None
            accel_odr = icm_odr_hz(accel_div, ICM_ACCEL_BASE_ODR_HZ)
            gyro_odr = icm_odr_hz(gyro_div, ICM_GYRO_BASE_ODR_HZ)
            odr_hz = round(accel_odr, 3)

        return {
            "name": self.name,
            "model": model,
            "profile": profile,
            "available": latest is not None,
            "running": self.running,
            "error": self._error,
            "bus": bus_no,
            "address": ("0x%02X" % address) if address is not None else None,
            "who_am_i": ("0x%02X" % who) if who is not None else None,
            "sample_count": count,
            "reads": reads,
            "successful_reads": successful_reads,
            "read_errors": read_errors,
            "error_rate": round(read_errors / reads, 6) if reads else 0.0,
            "recovery_count": recovery_count,
            "last_error": last_error,
            "last_error_at": last_error_at,
            "sample_rate_hz": round(rate, 3),
            "actual_sample_rate": round(rate, 3),
            "read_rate_hz": self.read_rate_hz,
            "odr_code": odr_code,
            "odr_hz": odr_hz,
            "accel_odr_hz": round(accel_odr, 3),
            "gyro_odr_hz": round(gyro_odr, 3),
            "accel_smplrt_div": accel_div if who == WHO_AM_I_ICM20948 else None,
            "gyro_smplrt_div": gyro_div if who == WHO_AM_I_ICM20948 else None,
            "window": self.stats(),
            "sample": latest,
            "scan": scan_log,
        }


def _s16(high: int, low: int) -> int:
    """Convierte dos bytes big-endian en entero de 16 bits con signo."""

    value = (int(high) << 8) | int(low)
    if value >= 0x8000:
        value -= 0x10000
    return value
