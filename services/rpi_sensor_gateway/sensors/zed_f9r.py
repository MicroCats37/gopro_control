"""Lector del ZED-F9R (SparkFun, u-blox ZED-F9R) sobre UART.

El receptor está en ``/dev/serial0`` (ttyAMA0) a 38400 baud, que es la
configuración ya validada en ``train_navigation``.

Dos-discovery importante
-------------------------

El ZED-F9R entrega **NMEA por defecto** y **no** responde a los POLL de UBX
mientras el protocolo UBX esté deshabilitado en el puerto. El servicio, al
arrancar, habilita primero UBX en la entrada/salida de UART1 con
``UBX-CFG-PRT`` (clase 0x06, id 0x00) y después los mensajes que necesita con
``UBX-CFG-MSG`` (clase 0x06, id 0x01):

===========  ======  ==========  ==========================================
Mensaje      Clase   ID          Para qué
===========  ======  ==========  ==========================================
NAV-PVT      0x01    0x07        posición, velocidad, rumbo, precisión, UTC
ESF-STATUS   0x10    0x10        estado de fusión (DR), IMU e inicialización
ESF-ALG      0x10    0x14        yaw/pitch/roll del algoritmo
ESF-INS      0x10    0x15        aceleración y velocidad angular internas
ESF-RAW      0x10    0x03        datos crudos por sensor (opcional)
===========  ======  ==========  ==========================================

``UBX-CFG-MSG`` escribe en la **capa RAM**: el cambio aplica al receptor en
marcha y un reinicio del receptor lo revierte. La configuración persistente en
flash no se toca, así que el arranque en frío del módulo mantiene su
configuración original.

Si el UBX no está disponible, el lector cae al NMEA (GGA/RMC), que es lo que
publicaba el receptor tal como venía de fábrica.
"""

from __future__ import annotations

import calendar
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .base import SensorBase

__all__ = ["ZedF9RSensor", "cfg_msg_payload", "cfg_prt_payload"]

#: Descripción de UBX-fixType (idéntica a la de ``train_navigation``).
FIX_TYPE_NAMES = {
    0: "NO FIX",
    1: "DEAD RECKONING ONLY",
    2: "2D FIX",
    3: "3D FIX",
    4: "GNSS + DEAD RECKONING",
    5: "TIME ONLY",
}

#: fixType que se consideran posición GNSS utilizable.
#:
#: 1 (DEAD RECKONING ONLY) queda fuera a propósito: es una posición estimada,
#: no un fix GNSS, y la Raspberry no emite ``inertial_estimate``.
VALID_FIX_TYPES = (3, 4)

FUSION_MODE_NAMES = {
    0: "INITIALIZING",
    1: "FUSION",
    2: "SUSPENDED",
    3: "DISABLED",
}

INIT_STATUS_NAMES = {
    0: "OFF",
    1: "INITIALIZING",
    2: "INITIALIZED",
}

#: Tipos de sensor ESF que publica UBX-ESF-STATUS.
#:
#: La tabla completa de u-blox no es pública en HTML, así que aquí solo se
#: nombran los tipos con significado funcional para el proyecto y el resto se
#: reporta con su identificador numérico crudo (ver ``status()``).
ESF_SENSOR_TYPE_NAMES = {
    1: "accelerometer",
    2: "gyroscope",
    3: "magnetometer",
    4: "barometer",
    5: "gnss",
    6: "wheel_tick",
    7: "gnss_yaw",
    8: "external_speed_input",
    9: "external_yaw_input",
}

#: Tipo de sensor ESF que corresponde a una entrada de velocidad externa.
ESF_SENSOR_TYPE_EXTERNAL_SPEED = 8

#: Mensajes UBX que se habilitan al arrancar (clase, id, etiqueta).
_UBX_MESSAGES = (
    (0x01, 0x07, "NAV-PVT"),
    (0x10, 0x10, "ESF-STATUS"),
    (0x10, 0x14, "ESF-ALG"),
    (0x10, 0x15, "ESF-INS"),
    (0x10, 0x03, "ESF-RAW"),
)

#: ``CFG-PRT``: UART1, 8N1, UBX+NMEA de entrada y salida.
CFG_PRT_MODE_8N1 = 0x000008C0
CFG_PRT_PROTO_UBX_NMEA = 0x0003


def cfg_prt_payload(baud: int) -> bytes:
    """Payload de ``UBX-CFG-PRT`` para habilitar UBX en UART1."""

    rate = int(baud)
    return bytes([
        0x01, 0x00,              # portID = UART1, reserved
        0x00, 0x00,              # txReady
        CFG_PRT_MODE_8N1 & 0xFF, (CFG_PRT_MODE_8N1 >> 8) & 0xFF,
        (CFG_PRT_MODE_8N1 >> 16) & 0xFF, (CFG_PRT_MODE_8N1 >> 24) & 0xFF,
        rate & 0xFF, (rate >> 8) & 0xFF,
        (rate >> 16) & 0xFF, (rate >> 24) & 0xFF,
        CFG_PRT_PROTO_UBX_NMEA & 0xFF, (CFG_PRT_PROTO_UBX_NMEA >> 8) & 0xFF,
        CFG_PRT_PROTO_UBX_NMEA & 0xFF, (CFG_PRT_PROTO_UBX_NMEA >> 8) & 0xFF,
        0x00, 0x00,              # flags
        0x00, 0x00,              # reserved
    ])


def cfg_msg_payload(cls: int, mid: int, rate_uart1: int = 1) -> bytes:
    """Payload de ``UBX-CFG-MSG``: tasa del mensaje en UART1."""

    return bytes([cls & 0xFF, mid & 0xFF, 0x00, rate_uart1 & 0xFF,
                  0x00, 0x00, 0x00, 0x00])


def _utc_ns_from_parts(year: int, month: int, day: int,
                       hour: int, minute: int, second: int,
                       nano: int = 0) -> int:
    """Convierte fecha/hora UTC del receptor a nanosegundos desde epoch."""

    seconds = calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))
    return seconds * 1_000_000_000 + int(nano)


class ZedF9RSensor(SensorBase):
    """Lector del ZED-F9R por UART."""

    name = "zed_f9r"

    def __init__(self, port: str = "/dev/serial0", baud: int = 38400,
                 enable_ubx: bool = True) -> None:
        super().__init__()
        self.port = port
        self.baud = baud
        self.enable_ubx = enable_ubx

        self._lock = threading.Lock()
        self._nav_pvt: Optional[Dict[str, Any]] = None
        self._esf_status: Optional[Dict[str, Any]] = None
        self._esf_alg: Optional[Dict[str, Any]] = None
        self._esf_ins: Optional[Dict[str, Any]] = None
        self._nmea_gga: Optional[Dict[str, Any]] = None
        self._nmea_rmc: Optional[Dict[str, Any]] = None
        self._mon_ver: Optional[Dict[str, Any]] = None
        self._mon_ver_polled_at: Optional[float] = None

        self._ubx_enabled: Dict[str, bool] = {}
        self._ubx_nacked: List[str] = []
        self._pending_cfg_requests: List[str] = []
        self._nav_pvt_count = 0
        self._nav_pvt_window: list = []
        self._nav_pvt_rate = 0.0
        self._ubx_seen = False
        self._open_count = 0

    # ------------------------------------------------------------------
    # Hilo de lectura
    # ------------------------------------------------------------------

    def _thread_main(self) -> None:
        import serial  # import perezoso: si falta, el estado lo refleja

        while not self._stop.is_set():
            try:
                self._open_count += 1
                with serial.Serial(
                    port=self.port,
                    baudrate=self.baud,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    timeout=0.5,
                ) as stream:
                    self._error = None
                    if self.enable_ubx:
                        self._enable_ubx_messages(stream)
                    self._read_loop(stream)
            except Exception as exc:
                self._set_error(exc)
                time.sleep(2.0)

    def _enable_ubx_messages(self, stream) -> None:
        """Habilita por CFG-MSG los mensajes UBX necesarios (capa RAM).

        El receptor responde ACK o NAK a cada CFG-MSG. El NAK no dice a qué
        mensaje corresponde, pero las respuestas llegan en el mismo orden que
        las peticiones, así que se emparejan con una cola.
        """

        from pyubx2 import UBXMessage, SET

        self._pending_cfg_requests = []

        # CFG-PRT: UBX puede estar deshabilitado en la entrada UART1 tras un
        # ciclo de alimentación. Sin este paso el receptor ignora los
        # CFG-MSG y el gateway se queda solo con NMEA (sin UTC ni NAV-PVT).
        prt_payload = cfg_prt_payload(self.baud)
        try:
            stream.write(
                UBXMessage("CFG", "CFG-PRT", SET, payload=prt_payload).serialize()
            )
            stream.flush()
            self._pending_cfg_requests.append("CFG-PRT")
            self._ubx_enabled["CFG-PRT"] = True
        except Exception:
            self._ubx_enabled["CFG-PRT"] = False
        time.sleep(0.1)

        for cls, mid, label in _UBX_MESSAGES:
            try:
                payload = cfg_msg_payload(cls, mid)
                stream.write(UBXMessage("CFG", "CFG-MSG", SET, payload=payload).serialize())
                stream.flush()
                self._pending_cfg_requests.append(label)
                self._ubx_enabled[label] = True
            except Exception:
                self._ubx_enabled[label] = False
            time.sleep(0.05)

        # La identificación del receptor se hace siempre por MON-VER, nunca
        # por el nombre del puerto ni por el modelo esperado.
        self._poll_mon_ver(stream)

    def _poll_mon_ver(self, stream) -> None:
        """Pide UBX-MON-VER para identificar el receptor."""

        from pyubx2 import POLL, UBXMessage

        try:
            stream.write(UBXMessage("MON", "MON-VER", POLL).serialize())
            stream.flush()
            self._mon_ver_polled_at = time.monotonic()
        except Exception:
            return

    def _handle_mon_ver(self, message) -> None:
        """Guarda la identidad real del receptor (MON-VER)."""

        payload = _parse_mon_ver(message)
        with self._lock:
            self._mon_ver = payload
            self._ubx_seen = True

    def _handle_ack_ack(self, message) -> None:
        """ACK del receptor: el mensaje pendiente quedó habilitado."""

        with self._lock:
            if self._pending_cfg_requests:
                label = self._pending_cfg_requests.pop(0)
                self._ubx_enabled[label] = True

    def _handle_ack_nak(self, message) -> None:
        """NAK del receptor: el mensaje pendiente no se pudo habilitar.

        ESF-RAW es el caso habitual: si el receptor no tiene sensores en crudo
        conectados, rechaza habilitarlo.
        """

        with self._lock:
            if self._pending_cfg_requests:
                label = self._pending_cfg_requests.pop(0)
                self._ubx_enabled[label] = False
                self._ubx_nacked.append(label)

    def _read_loop(self, stream) -> None:
        from pyubx2 import UBXReader, UBX_PROTOCOL, NMEA_PROTOCOL

        reader = UBXReader(stream, protfilter=UBX_PROTOCOL | NMEA_PROTOCOL)

        while not self._stop.is_set():
            if self._mon_ver is None:
                last_poll = self._mon_ver_polled_at or 0.0
                if time.monotonic() - last_poll > 30.0:
                    self._poll_mon_ver(stream)
            try:
                _, parsed = reader.read()
            except Exception as exc:
                self._set_error(exc)
                time.sleep(0.5)
                continue
            if parsed is None:
                continue
            identity = getattr(parsed, "identity", None)
            if identity is None:
                continue
            handler = self._resolve_handler(identity)
            if handler is not None:
                try:
                    handler(parsed)
                except Exception as exc:
                    self._set_error(exc)

    def _resolve_handler(self, identity: str):
        """Localiza el handler de un mensaje UBX o NMEA.

        Los mensajes NMEA llevan el talker delante (``GNGGA``, ``GPGGA``...), así
        que además del nombre exacto se busca por su sufijo de 3 letras.
        """

        key = identity.replace("-", "_").lower()
        handler = getattr(self, "_handle_%s" % key, None)
        if handler is not None:
            return handler
        if len(identity) == 5 and identity[:2].isalpha():
            handler = getattr(self, "_handle_%s" % identity[2:].lower(), None)
            if handler is not None:
                return handler
        return None

    # ------------------------------------------------------------------
    # Handlers de mensajes
    # ------------------------------------------------------------------

    def _handle_nav_pvt(self, message) -> None:
        fix_type = int(getattr(message, "fixType", 0) or 0)
        valid = bool(getattr(message, "gnssFixOk", 0)) and fix_type in VALID_FIX_TYPES

        valid_date = bool(getattr(message, "validDate", 0))
        valid_time = bool(getattr(message, "validTime", 0))
        utc_ns = None
        if valid_date and valid_time:
            try:
                utc_ns = _utc_ns_from_parts(
                    int(message.year), int(message.month), int(message.day),
                    int(message.hour), int(message.min), int(message.second),
                    int(getattr(message, "nano", 0) or 0),
                )
            except (AttributeError, TypeError, ValueError):
                utc_ns = None

        now = time.monotonic()
        payload = {
            "available": True,
            "valid": valid,
            "fix_type": fix_type,
            "fix_type_name": FIX_TYPE_NAMES.get(fix_type, "UNKNOWN"),
            "num_sv": int(getattr(message, "numSV", 0) or 0),
            "lat": getattr(message, "lat", None),
            "lon": getattr(message, "lon", None),
            "alt_m": _scaled(getattr(message, "hMSL", None), 1000.0),
            "speed_mps": _scaled(getattr(message, "gSpeed", None), 1000.0),
            "heading_deg": getattr(message, "headMot", None),
            "h_acc_m": _scaled(getattr(message, "hAcc", None), 1000.0),
            "v_acc_m": _scaled(getattr(message, "vAcc", None), 1000.0),
            "hdop": getattr(message, "pDOP", None),
            "utc_ns": utc_ns,
            "utc_valid": utc_ns is not None,
            "source_timestamp": getattr(message, "iTOW", None),
            "itow_ms": getattr(message, "iTOW", None),
            "received_at": now,
        }

        with self._lock:
            self._nav_pvt = payload
            self._ubx_seen = True
            self._nav_pvt_count += 1
            self._nav_pvt_window.append(now)
            cutoff = now - 10.0
            while self._nav_pvt_window and self._nav_pvt_window[0] < cutoff:
                self._nav_pvt_window.pop(0)
            if len(self._nav_pvt_window) > 1:
                span = self._nav_pvt_window[-1] - self._nav_pvt_window[0]
                if span > 0:
                    self._nav_pvt_rate = (len(self._nav_pvt_window) - 1) / span

    def _handle_esf_status(self, message) -> None:
        num_sens = int(getattr(message, "numSens", 0) or 0)
        sensors = []
        for index in range(1, num_sens + 1):
            sensor_type = int(getattr(message, "type_%02d" % index, 0) or 0)
            sensors.append(
                {
                    "index": index,
                    "type": sensor_type,
                    "type_name": ESF_SENSOR_TYPE_NAMES.get(sensor_type, "type_%d" % sensor_type),
                    "used": bool(getattr(message, "used_%02d" % index, 0)),
                    "ready": bool(getattr(message, "ready_%02d" % index, 0)),
                    "calib_status": int(getattr(message, "calibStatus_%02d" % index, 0) or 0),
                    "time_status": int(getattr(message, "timeStatus_%02d" % index, 0) or 0),
                    "freq_hz": int(getattr(message, "freq_%02d" % index, 0) or 0),
                }
            )

        fusion_mode = int(getattr(message, "fusionMode", 0) or 0)
        imu_init = int(getattr(message, "imuInitStatus", 0) or 0)
        ins_init = int(getattr(message, "insInitStatus", 0) or 0)
        mnt_alg = int(getattr(message, "mntAlgStatus", 0) or 0)
        wt_init = int(getattr(message, "wtInitStatus", 0) or 0)

        payload = {
            "available": True,
            "fusion_mode": fusion_mode,
            "fusion_mode_name": FUSION_MODE_NAMES.get(fusion_mode, "UNKNOWN"),
            "imu_init_status": imu_init,
            "imu_init_status_name": INIT_STATUS_NAMES.get(imu_init, "UNKNOWN"),
            "ins_init_status": ins_init,
            "ins_init_status_name": INIT_STATUS_NAMES.get(ins_init, "UNKNOWN"),
            "mnt_alg_status": mnt_alg,
            "mnt_alg_status_name": INIT_STATUS_NAMES.get(mnt_alg, "UNKNOWN"),
            "wt_init_status": wt_init,
            "wt_init_status_name": INIT_STATUS_NAMES.get(wt_init, "UNKNOWN"),
            "num_sensors": num_sens,
            "sensors": sensors,
            # La entrada de velocidad externa solo existe si el receptor tiene
            # un sensor ESF de ese tipo conectado y en uso.
            "external_speed_input": any(
                sensor["type"] == ESF_SENSOR_TYPE_EXTERNAL_SPEED for sensor in sensors
            ),
            "dead_reckoning_active": fusion_mode == 1,
            "itow_ms": getattr(message, "iTOW", None),
            "received_at": time.monotonic(),
        }

        with self._lock:
            self._esf_status = payload

    def _handle_esf_alg(self, message) -> None:
        payload = {
            "available": True,
            "yaw_deg": getattr(message, "yaw", None),
            "pitch_deg": getattr(message, "pitch", None),
            "roll_deg": getattr(message, "roll", None),
            "status": int(getattr(message, "status", 0) or 0),
            "yaw_alg_error": getattr(message, "yawAlgError", None),
            "angle_error": getattr(message, "angleError", None),
            "tilt_alg_error": getattr(message, "tiltAlgError", None),
            "auto_mnt_alg_on": bool(getattr(message, "autoMntAlgOn", 0)),
            "received_at": time.monotonic(),
        }
        with self._lock:
            self._esf_alg = payload

    def _handle_esf_ins(self, message) -> None:
        payload = {
            "available": True,
            "accel_valid": bool(getattr(message, "xAccelValid", 0)),
            "accel_x_mps2": getattr(message, "xAccel", None),
            "accel_y_mps2": getattr(message, "yAccel", None),
            "accel_z_mps2": getattr(message, "zAccel", None),
            "angrate_valid": bool(getattr(message, "xAngRateValid", 0)),
            "angrate_x_dps": getattr(message, "xAngRate", None),
            "angrate_y_dps": getattr(message, "yAngRate", None),
            "angrate_z_dps": getattr(message, "zAngRate", None),
            "received_at": time.monotonic(),
        }
        with self._lock:
            self._esf_ins = payload

    # -- NMEA (respaldo si UBX no está disponible) ----------------------

    def _handle_gga(self, message) -> None:
        payload = {
            "available": True,
            "valid": int(getattr(message, "quality", 0) or 0) > 0,
            "fix_type": 3,
            "fix_type_name": "3D FIX",
            "num_sv": int(getattr(message, "numSV", 0) or 0),
            "lat": getattr(message, "lat", None),
            "lon": getattr(message, "lon", None),
            "alt_m": getattr(message, "alt", None),
            "speed_mps": None,
            "heading_deg": None,
            "h_acc_m": None,
            "v_acc_m": None,
            "hdop": getattr(message, "HDOP", None),
            "utc_ns": None,
            "utc_valid": False,
            "source_timestamp": str(getattr(message, "time", "")),
            "received_at": time.monotonic(),
        }
        with self._lock:
            self._nmea_gga = payload

    def _handle_rmc(self, message) -> None:
        payload = {
            "available": True,
            "valid": str(getattr(message, "status", "V")).upper() == "A",
            "speed_mps": _knots_to_mps(getattr(message, "spd", None)),
            "heading_deg": getattr(message, "cog", None),
            "date": str(getattr(message, "date", "")),
            "time": str(getattr(message, "time", "")),
            "received_at": time.monotonic(),
        }
        with self._lock:
            self._nmea_rmc = payload

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def fix(self) -> Optional[Dict[str, Any]]:
        """Fix del ZED-F9R (UBX NAV-PVT, con respaldo NMEA GGA)."""

        with self._lock:
            nav = self._nav_pvt
            gga = self._nmea_gga
            rmc = self._nmea_rmc

        if nav is not None and nav.get("utc_valid"):
            return dict(nav)

        if nav is not None:
            merged = dict(nav)
            if gga is not None and gga.get("valid"):
                merged.setdefault("lat", gga.get("lat"))
            return merged

        if gga is not None:
            merged = dict(gga)
            if rmc is not None:
                if merged.get("speed_mps") is None:
                    merged["speed_mps"] = rmc.get("speed_mps")
                if merged.get("heading_deg") is None:
                    merged["heading_deg"] = rmc.get("heading_deg")
            return merged

        return None

    def timestamp(self) -> Optional[Tuple[int, Any]]:
        """UTC del receptor (``(utc_ns, iTOW_ms)``) si el fix lo trae."""

        with self._lock:
            nav = self._nav_pvt
        if nav is None or not nav.get("utc_valid"):
            return None
        return int(nav["utc_ns"]), nav.get("source_timestamp")

    def status(self) -> Dict[str, Any]:
        with self._lock:
            nav = self._nav_pvt
            esf_status = self._esf_status
            esf_alg = self._esf_alg
            esf_ins = self._esf_ins
            rate = self._nav_pvt_rate
            enabled = dict(self._ubx_enabled)
            nacked = list(self._ubx_nacked)
            seen = self._ubx_seen
            mon_ver = dict(self._mon_ver) if self._mon_ver else None

        model = (mon_ver or {}).get("model")
        fix = self.fix()
        status: Dict[str, Any] = {
            "name": self.name,
            "role": "zed_f9r",
            "model": model or "unidentified",
            "detected": mon_ver is not None,
            "mon_ver": mon_ver,
            "available": nav is not None or self.running,
            "running": self.running,
            "error": self._error,
            "port": self.port,
            "baud": self.baud,
            "ubx_enabled": enabled,
            "ubx_nacked": nacked,
            "ubx_data_seen": seen,
            "nav_pvt_rate_hz": round(rate, 3),
            "nav_pvt_count": self._nav_pvt_count,
            "fix": fix,
            "esf_status": esf_status,
            "esf_alg": esf_alg,
            "esf_ins": esf_ins,
        }
        if esf_status:
            status["fusion_mode"] = esf_status.get("fusion_mode")
            status["fusion_mode_name"] = esf_status.get("fusion_mode_name")
            status["external_speed_input"] = esf_status.get("external_speed_input")
        return status


def _as_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("ascii", errors="ignore").strip("\x00 ")
    return str(value).strip("\x00 ")


def _parse_mon_ver(message: Any) -> Dict[str, Any]:
    """Normaliza UBX-MON-VER a un diccionario estable."""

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


def _scaled(value: Optional[float], divisor: float) -> Optional[float]:
    """Divide un entero de u-blox (mm, mm/s, ...) por su escala."""

    if value is None:
        return None
    try:
        return float(value) / divisor
    except (TypeError, ValueError):
        return None


def _knots_to_mps(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value) * 0.514444
    except (TypeError, ValueError):
        return None
