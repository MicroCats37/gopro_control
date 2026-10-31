"""Lector del GNSS de respaldo (u-blox NEO-M8P).

El NEO-M8P es el segundo receptor GNSS del tren: entra solo si el ZED-F9R no
entrega un fix válido. Es **independiente** del ZED-F9R y sus datos se
publican siempre en ``neo_m8p``, aunque la posición publicada venga del otro.

Estrategia de conexión
----------------------

1. Si se indica ``NEO_M8P_PORT`` se usa ese puerto.
2. Si no, se recorren los candidatos habituales (``/dev/ttyAMA0``,
   ``/dev/serial0``, ``/dev/ttyUSB*``...) **excluyendo el puerto que ya usa el
   ZED-F9R**, porque el UART es exclusivo: dos procesos no pueden abrirlo. La
   exclusión se hace sobre el **dispositivo real**, no sobre la cadena: dos
   alias del mismo UART (por ejemplo ``/dev/serial1`` y ``/dev/ttyS0``) son el
   mismo puerto y no se abren dos veces.
3. En cada candidato se intenta cada baud habitual y se **espía** el tráfico
   durante un instante para deducir el protocolo. La deducción **valida los
   checksums**: una frase NMEA solo cuenta si su checksum XOR coincide y una
   trama UBX solo cuenta si su checksum de Fletcher es correcto. Bytes sueltos
   (ruido de un baud incorrecto) no se consideran tráfico válido.
4. Las frases NMEA se parsean con ``pynmea2.parse()`` linea a linea, el mismo
   enfoque que el ``train_navigation`` ya validado; las tramas UBX con
   ``pyubx2``.

Si no hay ningún puerto con tráfico válido, el sensor queda en estado
``unavailable`` y publica el motivo exacto. No se inventa ningún dato.
"""

from __future__ import annotations

import calendar
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .base import SensorBase

__all__ = [
    "NeoM8PSensor",
    "resolve_device",
    "same_device",
    "sniff_protocol",
    "valid_nmea_sentences",
    "valid_ubx_frames",
]

#: Baud habituales de un NEO-M8P (9600 es el de fábrica).
CANDIDATE_BAUDS = (9600, 38400, 115200, 57600, 4800, 19200)

#: Tiempo que se escucha un puerto para deducir su protocolo.
SNIFF_SECONDS = 2.0

#: Longitud máxima de payload UBX admitida al validar una trama.
MAX_UBX_PAYLOAD = 4096

FIX_TYPE_NAMES = {
    0: "NO FIX",
    1: "DEAD RECKONING ONLY",
    2: "2D FIX",
    3: "3D FIX",
    4: "GNSS + DEAD RECKONING",
    5: "TIME ONLY",
}
VALID_FIX_TYPES = (3, 4)


def resolve_device(path: str) -> str:
    """Ruta real de un nodo de dispositivo.

    ``/dev/serial1`` y ``/dev/ttyS0`` pueden ser el mismo UART. Como el UART
    es exclusivo, las comparaciones deben hacerse sobre el dispositivo real y
    no sobre la cadena que se escribió.
    """

    try:
        return os.path.realpath(path)
    except OSError:
        return path


def same_device(first: str, second: str) -> bool:
    """``True`` si ambas rutas apuntan al mismo dispositivo."""

    return resolve_device(first) == resolve_device(second)


def valid_nmea_sentences(data: bytes) -> List[str]:
    """Frases NMEA del buffer con el checksum XOR correcto."""

    sentences: List[str] = []
    for raw in data.split(b"\n"):
        raw = raw.strip(b"\r")
        if not raw.startswith(b"$"):
            continue
        body = raw[1:]
        if b"*" not in body:
            continue
        payload, _, given = body.rpartition(b"*")
        given = given.strip()[:2]
        if len(given) != 2:
            continue
        try:
            expected = int(given, 16)
        except ValueError:
            continue
        checksum = 0
        for byte in payload:
            checksum ^= byte
        if checksum == expected:
            sentences.append(raw.decode("latin-1"))
    return sentences


def valid_ubx_frames(data: bytes) -> List[Tuple[int, int]]:
    """Tramas UBX del buffer con el checksum de Fletcher correcto.

    Devuelve la lista de pares ``(clase, id)`` de cada trama válida.
    """

    frames: List[Tuple[int, int]] = []
    index = 0
    size = len(data)
    while index + 8 <= size:
        if data[index] != 0xB5 or data[index + 1] != 0x62:
            index += 1
            continue
        cls = data[index + 2]
        mid = data[index + 3]
        length = data[index + 4] | (data[index + 5] << 8)
        if length > MAX_UBX_PAYLOAD:
            index += 1
            continue
        total = 6 + length + 2
        if index + total > size:
            index += 1
            continue
        ck_a = 0
        ck_b = 0
        for byte in data[index + 2:index + 6 + length]:
            ck_a = (ck_a + byte) & 0xFF
            ck_b = (ck_b + ck_a) & 0xFF
        if data[index + 6 + length] == ck_a and data[index + 7 + length] == ck_b:
            frames.append((cls, mid))
            index += total
        else:
            index += 1
    return frames


def sniff_protocol(data: bytes) -> Optional[str]:
    """Deduce el protocolo de un buffer GNSS validando los checksums.

    * ``"ubx"``: hay al menos una trama UBX con el checksum correcto.
    * ``"nmea"``: hay al menos una frase NMEA con el checksum correcto.
    * ``None``: no hay ninguna trama válida (ruido o baud incorrecto).
    """

    if valid_ubx_frames(data):
        return "ubx"
    if valid_nmea_sentences(data):
        return "nmea"
    return None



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
        self._mon_ver: Optional[Dict[str, Any]] = None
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
        tried: List[str] = []
        for port in self.candidate_ports:
            if any(same_device(port, excluded) for excluded in self.exclude_ports):
                attempts.append("%s: EXCLUIDO (lo usa el ZED-F9R)" % port)
                continue
            if not _port_exists(port):
                attempts.append("%s: no existe" % port)
                continue
            # Dos alias del mismo UART (por ejemplo /dev/serial1 y
            # /dev/ttyS0) no se prueban dos veces.
            resolved = resolve_device(port)
            if resolved in tried:
                attempts.append("%s: ya probado (%s)" % (port, resolved))
                continue
            tried.append(resolved)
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
                    attempts.append("%s@%d: sin tráfico válido" % (port, baud))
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
        """Escucha un instante y deduce el protocolo del receptor.

        Solo se acepta tráfico con el checksum correcto: bytes sueltos de un
        baud incorrecto no se consideran una frase NMEA ni una trama UBX.
        """

        deadline = time.monotonic() + SNIFF_SECONDS
        buffer = bytearray()
        while time.monotonic() < deadline:
            try:
                chunk = stream.read(256)
            except Exception:
                return None
            if chunk:
                buffer += chunk
        return sniff_protocol(bytes(buffer))

    def _read_nmea(self, stream) -> None:
        """Lee NMEA con ``pynmea2``.

        Se lee linea a linea y se parsea con ``pynmea2.parse()``, el mismo
        enfoque que usa el ``train_navigation`` ya validado. No se usa ninguna
        clase ``NMEAReader`` porque la version de ``pynmea2`` instalada en la
        Raspberry (1.18.0) no la expone.
        """

        import pynmea2

        while not self._stop.is_set():
            try:
                raw_line = stream.readline()
            except Exception as exc:
                self._set_error(exc)
                time.sleep(1.0)
                continue

            if not raw_line:
                continue
            if isinstance(raw_line, (bytes, bytearray)):
                text = bytes(raw_line).decode("ascii", errors="ignore").strip()
            else:
                text = str(raw_line).strip()
            if not text:
                continue

            try:
                message = pynmea2.parse(text)
            except pynmea2.ParseError:
                # Puede ocurrir si se empieza a leer a mitad de una frase.
                continue
            except Exception as exc:
                self._set_error(exc)
                continue

            sentence = getattr(message, "sentence_type", "")
            if sentence == "GGA":
                self._process_gga(message)
            elif sentence == "RMC":
                self._process_rmc(message)

    def _read_ubx(self, stream) -> None:
        """Lee UBX NAV-PVT y MON-VER con ``pyubx2``."""

        from pyubx2 import POLL, UBXMessage, UBXReader, UBX_PROTOCOL, NMEA_PROTOCOL

        reader = UBXReader(stream, protfilter=UBX_PROTOCOL | NMEA_PROTOCOL)
        try:
            stream.write(UBXMessage("MON", "MON-VER", POLL).serialize())
            stream.flush()
        except Exception:
            pass
        while not self._stop.is_set():
            try:
                _, parsed = reader.read()
            except Exception as exc:
                self._set_error(exc)
                time.sleep(1.0)
                continue
            if parsed is None:
                continue
            identity = getattr(parsed, "identity", None)
            if identity == "NAV-PVT":
                self._process_nav_pvt(parsed)
            elif identity == "MON-VER":
                with self._lock:
                    self._mon_ver = _parse_mon_ver(parsed)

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

        datestamp = getattr(message, "datestamp", None)
        timestamp = getattr(message, "timestamp", None)
        if (
            str(getattr(message, "status", "V")).upper() == "A"
            and datestamp is not None
            and timestamp is not None
        ):
            try:
                utc_ns = calendar.timegm(
                    (
                        datestamp.year,
                        datestamp.month,
                        datestamp.day,
                        timestamp.hour,
                        timestamp.minute,
                        timestamp.second,
                        0,
                        0,
                        0,
                    )
                ) * 1_000_000_000 + int(getattr(timestamp, "microsecond", 0) or 0) * 1000
                fix["utc_ns"] = utc_ns
                fix["utc_valid"] = True
            except (AttributeError, TypeError, ValueError):
                pass

        fix["source_timestamp"] = str(getattr(message, "timestamp", ""))
        fix["received_at"] = time.monotonic()
        self._store_fix(fix)

    def _process_nav_pvt(self, message) -> None:
        fix_type = int(getattr(message, "fixType", 0) or 0)
        valid = bool(getattr(message, "gnssFixOk", 0)) and fix_type in VALID_FIX_TYPES

        utc_ns = None
        if bool(getattr(message, "validDate", 0)) and bool(getattr(message, "validTime", 0)):
            try:
                seconds = calendar.timegm(
                    (
                        int(message.year),
                        int(message.month),
                        int(message.day),
                        int(message.hour),
                        int(message.min),
                        int(message.second),
                        0,
                        0,
                        0,
                    )
                )
                utc_ns = seconds * 1_000_000_000 + int(getattr(message, "nano", 0) or 0)
            except (AttributeError, TypeError, ValueError):
                utc_ns = None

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
            "utc_ns": utc_ns,
            "utc_valid": utc_ns is not None,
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
        """UTC del receptor de respaldo, si NAV-PVT/RMC lo traen válido."""

        with self._lock:
            fix = self._fix
        if fix is None or not fix.get("utc_valid") or fix.get("utc_ns") is None:
            return None
        return int(fix["utc_ns"]), fix.get("source_timestamp")

    def status(self) -> Dict[str, Any]:
        with self._lock:
            attempts = list(self._attempts)
            protocol = self._protocol
            active_port = self._active_port
            active_baud = self._active_baud
            count = self._message_count
            rate = self._rate
            mon_ver = dict(self._mon_ver) if self._mon_ver else None
        model = (mon_ver or {}).get("model")
        fix = self.fix()
        return {
            "name": self.name,
            "role": "neo_m8p_backup",
            "model": model or "unidentified",
            "detected": mon_ver is not None,
            "mon_ver": mon_ver,
            "available": fix is not None,
            "running": self.running,
            "error": self._error,
            "configured_port": self.port,
            "active_port": active_port,
            "active_baud": active_baud,
            "protocol": protocol,
            "message_count": count,
            "rate_hz": round(rate, 3),
            "attempts": attempts,
            "fix": fix,
        }


def _as_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("ascii", errors="ignore").strip("\x00 ")
    return str(value).strip("\x00 ")


def _parse_mon_ver(message: Any) -> Dict[str, Any]:
    """Normaliza UBX-MON-VER para identificar el receptor real."""

    extensions = []
    for index in range(1, 32):
        text = _as_text(getattr(message, "extension_%02d" % index, None))
        if text:
            extensions.append(text)

    model = None
    firmware = None
    protocol_version = None
    for extension in extensions:
        if extension.startswith("MOD="):
            model = extension.split("=", 1)[1].strip() or None
        elif extension.startswith("FWVER="):
            firmware = extension.split("=", 1)[1].strip() or None
        elif extension.startswith("PROTVER="):
            protocol_version = extension.split("=", 1)[1].strip() or None

    return {
        "sw_version": _as_text(getattr(message, "swVersion", None)),
        "hw_version": _as_text(getattr(message, "hwVersion", None)),
        "extensions": extensions,
        "model": model,
        "firmware": firmware,
        "protocol_version": protocol_version,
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
