"""Lector del GNSS de respaldo (u-blox NEO-M8P).

El NEO-M8P es el segundo receptor GNSS del tren: entra solo si el ZED-F9R no
entrega un fix válido. Es **independiente** del ZED-F9R y sus datos se
publican siempre en ``neo_m8p``, aunque la posición publicada venga del otro.

Estrategia de conexión
----------------------

1. Si se indica ``NEO_M8P_PORT`` se usa ese puerto.
2. Si no, se recorren los candidatos habituales (``/dev/ttyS0``,
   ``/dev/serial1``, ``/dev/ttyUSB*``...) **excluyendo el puerto que ya usa el
   ZED-F9R**, porque el UART es exclusivo: dos procesos no pueden abrirlo.
3. En cada candidato se intenta cada baud habitual y se **espía** el tráfico
   durante un instante para deducir el protocolo:
   * frases NMEA (``$``) -> se parsea con ``pynmea2`` (mismo enfoque que
     ``train_navigation/nmea_reader.py``),
   * tramas UBX (``b5 62``) -> se parsea con ``pyubx2``.

Si no hay ningún puerto con tráfico, el sensor queda en estado
``unavailable`` y publica el motivo exacto. No se inventa ningún dato.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .base import SensorBase

__all__ = ["NeoM8PSensor"]

#: Baud habituales de un NEO-M8P (9600 es el de fábrica).
CANDIDATE_BAUDS = (9600, 38400, 115200, 57600, 4800, 19200)

#: Tiempo que se escucha un puerto para deducir su protocolo.
SNIFF_SECONDS = 2.0

FIX_TYPE_NAMES = {
    0: "NO FIX",
    1: "DEAD RECKONING ONLY",
    2: "2D FIX",
    3: "3D FIX",
    4: "GNSS + DEAD RECKONING",
    5: "TIME ONLY",
}
VALID_FIX_TYPES = (3, 4)


def _safe_float(value) -> Optional[float]:
    """Convierte a float tolerando campos NMEA vacíos."""

    try:
        if value in ("", None):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value) -> Optional[int]:
    try:
        if value in ("", None):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


class NeoM8PSensor(SensorBase):
    """Lector del GNSS de respaldo."""

    name = "neo_m8p"

    def __init__(
        self,
        port: Optional[str] = None,
        baud: int = 9600,
        candidate_ports: Tuple[str, ...] = (),
        candidate_bauds: Tuple[int, ...] = CANDIDATE_BAUDS,
        exclude_ports: Tuple[str, ...] = (),
        auto_discover: bool = True,
    ) -> None:
        super().__init__()
        self.port = port
        self.baud = baud
        self.candidate_ports = tuple(candidate_ports)
        self.candidate_bauds = tuple(candidate_bauds)
        self.exclude_ports = tuple(exclude_ports)
        self.auto_discover = auto_discover

        self._lock = threading.Lock()
        self._fix: Optional[Dict[str, Any]] = None
        self._protocol: Optional[str] = None
        self._active_port: Optional[str] = None
        self._active_baud: Optional[int] = None
        self._attempts: List[str] = []
        self._message_count = 0
        self._rate = 0.0
        self._rate_window: List[float] = []

    # ------------------------------------------------------------------
    # Hilo de lectura
    # ------------------------------------------------------------------

    def _thread_main(self) -> None:
        while not self._stop.is_set():
            try:
                if self.port:
                    self._read_fixed_port(self.port, self.baud)
                elif self.auto_discover:
                    self._discover_and_read()
                else:
                    self._error = "sin puerto configurado"
                    time.sleep(5.0)
                    return
            except Exception as exc:
                self._set_error(exc)
                time.sleep(2.0)

    def _read_fixed_port(self, port: str, baud: int) -> None:
        """Lee un puerto concreto, autodetectando el protocolo."""

        import serial

        with serial.Serial(port=port, baudrate=baud, timeout=0.5) as stream:
            protocol = self._sniff(stream)
            self._set_active(port, baud, protocol)
            if protocol == "ubx":
                self._read_ubx(stream)
            else:
                self._read_nmea(stream)

    def _discover_and_read(self) -> None:
        """Busca un puerto con tráfico GNSS entre los candidatos."""

        import serial

        attempts: List[str] = []
        for port in self.candidate_ports:
            if port in self.exclude_ports:
                attempts.append("%s: EXCLUIDO (lo usa el ZED-F9R)" % port)
                continue
            if not _port_exists(port):
                attempts.append("%s: no existe" % port)
                continue
            for baud in self.candidate_bauds:
                if self._stop.is_set():
                    return
                try:
                    with serial.Serial(port=port, baudrate=baud, timeout=0.3) as stream:
                        protocol = self._sniff(stream)
                except Exception as exc:
                    attempts.append("%s@%d: %s" % (port, baud, exc))
                    continue
                if protocol is None:
                    attempts.append("%s@%d: sin tráfico" % (port, baud))
                    continue
                attempts.append("%s@%d: %s OK" % (port, baud, protocol))
                with self._lock:
                    self._attempts = attempts
                self._read_fixed_port(port, baud)
                return
        with self._lock:
            self._attempts = attempts
        self._error = "sin receptor GNSS de respaldo: %s" % "; ".join(attempts[-4:])
        time.sleep(10.0)

    # ------------------------------------------------------------------
    # Protocolos
    # ------------------------------------------------------------------

    @staticmethod
    def _sniff(stream) -> Optional[str]:
        """Escucha un instante y deduce el protocolo del receptor."""

        deadline = time.monotonic() + SNIFF_SECONDS
        buffer = bytearray()
        while time.monotonic() < deadline:
            try:
                chunk = stream.read(256)
            except Exception:
                return None
            if chunk:
                buffer += chunk
        if not buffer:
            return None
        if b"\xb5\x62" in buffer:
            return "ubx"
        if b"$" in buffer:
            return "nmea"
        return None

    def _read_nmea(self, stream) -> None:
        """Lee NMEA con ``pynmea2`` (mismo enfoque que ``nmea_reader.py``)."""

        from pynmea2 import NMEAReader, ParseError

        reader = NMEAReader(stream)
        while not self._stop.is_set():
            try:
                message = reader.read()
            except ParseError:
                continue
            except Exception as exc:
                self._set_error(exc)
                time.sleep(1.0)
                continue
            if message is None:
                continue
            sentence = getattr(message, "sentence_type", "")
            if sentence == "GGA":
                self._process_gga(message)
            elif sentence == "RMC":
                self._process_rmc(message)

    def _read_ubx(self, stream) -> None:
        """Lee UBX NAV-PVT con ``pyubx2``."""

        from pyubx2 import UBXReader, UBX_PROTOCOL, NMEA_PROTOCOL

        reader = UBXReader(stream, protfilter=UBX_PROTOCOL | NMEA_PROTOCOL)
        while not self._stop.is_set():
            try:
                _, parsed = reader.read()
            except Exception as exc:
                self._set_error(exc)
                time.sleep(1.0)
                continue
            if parsed is None:
                continue
            if getattr(parsed, "identity", None) == "NAV-PVT":
                self._process_nav_pvt(parsed)

    # ------------------------------------------------------------------
    # Procesado
    # ------------------------------------------------------------------

    def _process_gga(self, message) -> None:
        quality = _safe_int(getattr(message, "gps_qual", 0)) or 0
        fix = {
            "available": True,
            "valid": quality > 0,
            "fix_type": 3 if quality > 0 else 0,
            "fix_type_name": "3D FIX" if quality > 0 else "NO FIX",
            "num_sv": _safe_int(getattr(message, "num_sats", 0)) or 0,
            "lat": _safe_float(getattr(message, "latitude", None)),
            "lon": _safe_float(getattr(message, "longitude", None)),
            "alt_m": _safe_float(getattr(message, "altitude", None)),
            "speed_mps": None,
            "heading_deg": None,
            "h_acc_m": None,
            "v_acc_m": None,
            "hdop": _safe_float(getattr(message, "horizontal_dilution", None)),
            "utc_ns": None,
            "utc_valid": False,
            "source_timestamp": str(getattr(message, "timestamp", "")),
            "received_at": time.monotonic(),
        }
        self._store_fix(fix)

    def _process_rmc(self, message) -> None:
        with self._lock:
            fix = dict(self._fix) if self._fix else None
        if fix is None:
            return
        speed_knots = _safe_float(getattr(message, "spd_over_grnd", None))
        if speed_knots is not None:
            fix["speed_mps"] = speed_knots * 0.514444
        course = _safe_float(getattr(message, "true_course", None))
        if course is not None:
            fix["heading_deg"] = course
        fix["source_timestamp"] = str(getattr(message, "timestamp", ""))
        fix["received_at"] = time.monotonic()
        self._store_fix(fix)

    def _process_nav_pvt(self, message) -> None:
        fix_type = int(getattr(message, "fixType", 0) or 0)
        valid = bool(getattr(message, "gnssFixOk", 0)) and fix_type in VALID_FIX_TYPES
        fix = {
            "available": True,
            "valid": valid,
            "fix_type": fix_type,
            "fix_type_name": FIX_TYPE_NAMES.get(fix_type, "UNKNOWN"),
            "num_sv": int(getattr(message, "numSV", 0) or 0),
            "lat": getattr(message, "lat", None),
            "lon": getattr(message, "lon", None),
            "alt_m": _scale(getattr(message, "hMSL", None), 1000.0),
            "speed_mps": _scale(getattr(message, "gSpeed", None), 1000.0),
            "heading_deg": getattr(message, "headMot", None),
            "h_acc_m": _scale(getattr(message, "hAcc", None), 1000.0),
            "v_acc_m": _scale(getattr(message, "vAcc", None), 1000.0),
            "hdop": getattr(message, "pDOP", None),
            "utc_ns": None,
            "utc_valid": False,
            "source_timestamp": getattr(message, "iTOW", None),
            "received_at": time.monotonic(),
        }
        self._store_fix(fix)

    def _store_fix(self, fix: Dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            self._fix = fix
            self._message_count += 1
            self._rate_window.append(now)
            cutoff = now - 10.0
            while self._rate_window and self._rate_window[0] < cutoff:
                self._rate_window.pop(0)
            if len(self._rate_window) > 1:
                span = self._rate_window[-1] - self._rate_window[0]
                if span > 0:
                    self._rate = (len(self._rate_window) - 1) / span

    def _set_active(self, port: str, baud: int, protocol: Optional[str]) -> None:
        with self._lock:
            self._active_port = port
            self._active_baud = baud
            self._protocol = protocol
        self._error = None

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def fix(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._fix is None:
                return None
            fix = dict(self._fix)
        fix["age_s"] = max(0.0, time.monotonic() - fix.get("received_at", time.monotonic()))
        return fix

    def timestamp(self) -> Optional[Tuple[int, Any]]:
        """El NEO-M8P no aporta UTC de forma utilizable: devuelve ``None``.

        La AGX prioriza el UTC del ZED-F9R, y el del respaldo se usaría solo si
        el primario no lo tuviera.
        """

        return None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            attempts = list(self._attempts)
            protocol = self._protocol
            active_port = self._active_port
            active_baud = self._active_baud
            count = self._message_count
            rate = self._rate
        return {
            "name": self.name,
            "model": "NEO-M8P",
            "available": self.fix() is not None,
            "running": self.running,
            "error": self._error,
            "configured_port": self.port,
            "active_port": active_port,
            "active_baud": active_baud,
            "protocol": protocol,
            "message_count": count,
            "rate_hz": round(rate, 3),
            "attempts": attempts,
            "fix": self.fix(),
        }


def _port_exists(path: str) -> bool:
    import os

    return os.path.exists(path)


def _scale(value, divisor: float) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value) / divisor
    except (TypeError, ValueError):
        return None
