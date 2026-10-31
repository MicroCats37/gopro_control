"""Lector del ICM-20948 (IMU externo, sensor de vibración).

El ICM-20948 es un IMU de 6 DOF en I2C. En este proyecto se usa
**principalmente como sensor de vibración**, así que la lectura se publica en
crudo (enteros del sensor, sin filtrar) y sobre ella se calculan las
estadísticas de ventana del eje Z (ver
:mod:`services.rpi_sensor_gateway.telemetry.vibration`).

Direcciones y registros
-----------------------

* ``WHO_AM_I`` (0x00) = ``0xEA`` identifica al ICM-20948.
* ``PWR_MGMT_1`` (0x6B) despierta el sensor y elige la fuente de reloj.
* ``PWR_MGMT_2`` (0x6C) habilita acelerómetro y giroscopio.
* ``ACCEL_CONFIG`` (0x19) = ±2 g (16384 LSB/g) y la tasa de salida del
  acelerómetro en los bits [7:5].
* ``GYRO_CONFIG`` (0x1A) = ±250 °/s (131 LSB/°/s) y la tasa de salida del
  giroscopio en los bits [7:5].
* Bloque de lectura continuo desde ``0x3B`` (14 bytes): acelerómetro (6),
  temperatura (2) y giroscopio (6).

El mapa de registros del ICM-20948 **no** es el del MPU-6050: el rango y la
tasa del acelerómetro están en ``0x19`` y los del giroscopio en ``0x1A``
(``0x1B`` y ``0x1C`` son ``GYRO_CONFIG2`` y ``ACCEL_CONFIG2``). Además la
tasa de salida (ODR) vive en los bits [7:5] de esos mismos registros: si el
ODR vale 0 el sensor no genera ninguna muestra y los registros de datos se
leen a cero aunque el sensor esté bien cableado.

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
REG_PWR_MGMT_1 = 0x6B
REG_PWR_MGMT_2 = 0x6C
REG_ACCEL_CONFIG = 0x19
REG_GYRO_CONFIG = 0x1A
REG_ACCEL_XOUT_H = 0x3B
REG_READ_LEN = 14  # accel(6) + temp(2) + gyro(6)

#: ``WHO_AM_I`` del ICM-20948.
WHO_AM_I_ICM20948 = 0xEA

#: ``WHO_AM_I`` de los IMU de la familia ICM-20689/MPU-9250 (0x12). Se
#: aceptan porque comparten mapa de registros.
WHO_AM_I_ICM20689 = 0x12

#: Valores de ``WHO_AM_I`` que identifican un IMU compatible.
VALID_WHO_AM_I = (WHO_AM_I_ICM20948, WHO_AM_I_ICM20689)

#: Rango del acelerómetro: 0x00 = ±2 g.
ACCEL_FS_FULL_SCALE = 0x00
#: Rango del giroscopio: 0x00 = ±250 °/s.
GYRO_FS_FULL_SCALE = 0x00

#: Tasas de salida del ICM-20948: código ODR -> frecuencia en Hz.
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


def odr_code_for_rate(rate_hz: float) -> int:
    """Código ODR (bits [7:5]) más lento que aún cubre ``rate_hz``."""

    for code in sorted(ODR_RATES):
        if code == 0:
            continue
        if ODR_RATES[code] >= rate_hz:
            return code
    return max(ODR_RATES)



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
        self._rate = 0.0
        self._rate_window: List[float] = []
        self._scan_log: List[str] = []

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
        """Despierta y configura el IMU.

        La secuencia es la de la hoja de datos del ICM-20948: reset, despertar
        con el oscilador interno, habilitar acelerómetro y giroscopio y
        finalmente fijar rango **y** tasa de salida.

        Los bits [7:5] de ``ACCEL_CONFIG`` y ``GYRO_CONFIG`` son la tasa de
        salida (ODR). Con ODR = 0 el sensor no emite ninguna muestra, así que
        una configuración sin ODR deja los registros de datos a cero aunque el
        sensor esté bien cableado.
        """

        odr = odr_code_for_rate(self.read_rate_hz)

        bus.write_byte_data(address, REG_PWR_MGMT_1, 0x80)  # reset
        time.sleep(0.1)
        bus.write_byte_data(address, REG_PWR_MGMT_1, 0x01)  # wake up + internal osc
        time.sleep(0.01)
        bus.write_byte_data(address, REG_PWR_MGMT_2, 0x00)  # accel + gyro on
        # Rango +-2 g / +-250 dps y ODR suficiente para la cadencia pedida.
        bus.write_byte_data(address, REG_ACCEL_CONFIG, (odr << 5) | ACCEL_FS_FULL_SCALE)
        bus.write_byte_data(address, REG_GYRO_CONFIG, (odr << 5) | GYRO_FS_FULL_SCALE)
        time.sleep(0.05)

    def _read_loop(self, bus, address: int) -> None:
        """Bucle de lectura a la frecuencia configurada."""

        period = 1.0 / self.read_rate_hz if self.read_rate_hz > 0 else 0.01
        next_deadline = time.monotonic()

        while not self._stop.is_set():
            try:
                block = bus.read_i2c_block_data(address, REG_ACCEL_XOUT_H, REG_READ_LEN)
            except Exception as exc:
                self._set_error(exc)
                time.sleep(0.5)
                continue

            if len(block) < REG_READ_LEN:
                continue

            accel_x = _s16(block[0], block[1])
            accel_y = _s16(block[2], block[3])
            accel_z = _s16(block[4], block[5])
            temp_raw = _s16(block[6], block[7])
            gyro_x = _s16(block[8], block[9])
            gyro_y = _s16(block[10], block[11])
            gyro_z = _s16(block[12], block[13])

            now = time.monotonic()
            accel_z_g = accel_z / ACCEL_LSB_PER_G
            self._window.add(accel_z_g, now)

            payload = {
                "available": True,
                "bus": self._active_bus,
                "address": self._active_address,
                "who_am_i": self._who_am_i,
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
                "temp_c": temp_raw / 333.87 + 21.0,
                "scale": {
                    "accel_lsb_per_g": ACCEL_LSB_PER_G,
                    "gyro_lsb_per_dps": GYRO_LSB_PER_DPS,
                },
                "received_at": now,
            }

            with self._lock:
                self._latest = payload
                self._sample_count += 1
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
            rate = self._rate
            bus_no = self._active_bus
            address = self._active_address
            who = self._who_am_i
            scan_log = list(self._scan_log)

        return {
            "name": self.name,
            "model": "ICM-20948",
            "available": latest is not None,
            "running": self.running,
            "error": self._error,
            "bus": bus_no,
            "address": ("0x%02X" % address) if address is not None else None,
            "who_am_i": ("0x%02X" % who) if who is not None else None,
            "sample_count": count,
            "sample_rate_hz": round(rate, 3),
            "read_rate_hz": self.read_rate_hz,
            "odr_code": odr_code_for_rate(self.read_rate_hz),
            "odr_hz": ODR_RATES[odr_code_for_rate(self.read_rate_hz)],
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
