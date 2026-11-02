"""Persistencia de telemetría de la AGX en InfluxDB 2.x.

Flujo:

``RPi /ws/telemetry -> NX /ws/sensors -> AGX writer -> InfluxDB``

Reglas temporales:

* ``source_utc_ns`` es el instante UTC de la muestra tal como lo publica el
  sensor (GNSS o reloj del sistema sincronizado). Es la única marca que se
  usa como timestamp en InfluxDB.
* ``nx_received_utc_ns`` y ``agx_received_utc_ns`` documentan la recepción y
  permiten medir latencias. **Nunca** sustituyen a ``source_utc_ns``.
* ``monotonic_ns`` y ``timestamp_source`` se conservan para detectar saltos
  del reloj de pared y saber si el UTC viene de GNSS o del sistema.
* ``utc_ns`` es siempre igual a ``source_utc_ns`` cuando la muestra tiene un
  timestamp válido.
"""

from __future__ import annotations

import asyncio
import csv
import inspect
import io
import math
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import httpx

__all__ = [
    "MEASUREMENTS",
    "DedupeCache",
    "InfluxConfig",
    "InfluxStore",
    "TelemetryPoint",
    "WriterStats",
    "build_points",
    "normalize_sample",
    "run_writer",
]

#: Measurements públicas de la telemetría de sensores.
MEASUREMENTS: Tuple[str, ...] = ("gnss", "imu", "vibration", "system_latency")

_HISTORY_MEASUREMENTS = frozenset(MEASUREMENTS)

_INTEGER_FIELD_SUFFIXES = ("_ns",)
_INTEGER_FIELDS = frozenset(
    {
        "fix_type",
        "num_sv",
        "window_samples",
        "valid",
    }
)

_CSV_RESERVED = frozenset(
    {"", "result", "table", "_start", "_stop", "_time", "_measurement", "_field", "_value"}
)


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value is not None else default


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _escape_tag(value: Any) -> str:
    text = str(value)
    return (
        text.replace("\\", "\\\\")
        .replace(" ", "\\ ")
        .replace(",", "\\,")
        .replace("=", "\\=")
    )


def _escape_string(value: Any) -> str:
    text = str(value)
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _flux_string(value: Any) -> str:
    return '"%s"' % _escape_string(value)


def _format_field(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return "%di" % value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return repr(value)
    return '"%s"' % _escape_string(value)


@dataclass(frozen=True)
class InfluxConfig:
    """Configuración de la instancia propia de InfluxDB (nunca 8086)."""

    url: str = "http://127.0.0.1:8087"
    token: str = ""
    org: str = "gopro"
    bucket: str = "train_telemetry"
    measurement: str = ""

    @classmethod
    def from_env(cls) -> "InfluxConfig":
        return cls(
            url=_env("INFLUX_URL", "http://127.0.0.1:8087").rstrip("/"),
            token=_env("INFLUX_TOKEN"),
            org=_env("INFLUX_ORG", "gopro"),
            bucket=_env("INFLUX_BUCKET", "train_telemetry"),
        )


@dataclass(frozen=True)
class TelemetryPoint:
    """Un point de InfluxDB con timestamp de origen."""

    measurement: str
    tags: Dict[str, str]
    fields: Dict[str, Any]
    timestamp_ns: int
    sample_id: Optional[str] = None
    delivery_mode: Optional[str] = None

    def key(self) -> Tuple[Any, ...]:
        return (
            self.measurement,
            tuple(sorted(self.tags.items())),
            self.timestamp_ns,
        )

    def to_line(self) -> str:
        tag_part = ",".join(
            "%s=%s" % (_escape_tag(k), _escape_tag(v))
            for k, v in sorted(self.tags.items())
        )
        field_part = ",".join(
            "%s=%s" % (k, formatted)
            for k, formatted in (
                (key, _format_field(value)) for key, value in self.fields.items()
            )
            if formatted is not None
        )
        if not field_part:
            return ""
        series = self.measurement
        if tag_part:
            series += "," + tag_part
        return "%s %s %d" % (series, field_part, self.timestamp_ns)


def normalize_sample(sample: Any) -> Dict[str, Any]:
    """Valida y normaliza el sobre temporal de una muestra.

    Devuelve una copia con ``source_utc_ns``, ``utc_ns``, ``monotonic_ns``,
    ``timestamp_source`` y ``sample_id``. Lanza ``ValueError`` si la muestra
    no trae un instante de origen válido: la hora de llegada **nunca** se usa
    como sustituto.
    """

    if not isinstance(sample, dict):
        raise ValueError("la muestra no es un objeto JSON")

    timestamp = sample.get("timestamp")
    if not isinstance(timestamp, dict):
        timestamp = {}

    source_utc_ns = _as_int(sample.get("source_utc_ns"))
    if source_utc_ns is None:
        source_utc_ns = _as_int(timestamp.get("utc_ns"))
    if source_utc_ns is None or source_utc_ns <= 0:
        raise ValueError("la muestra no trae source_utc_ns válido")

    monotonic_ns = _as_int(sample.get("monotonic_ns"))
    if monotonic_ns is None:
        monotonic_ns = _as_int(timestamp.get("monotonic_ns"))

    timestamp_source = sample.get("timestamp_source")
    if not timestamp_source:
        timestamp_source = timestamp.get("timestamp_source")
    if not timestamp_source:
        timestamp_source = "unknown"

    sample_id = sample.get("sample_id")
    if not sample_id and isinstance(timestamp, dict):
        sample_id = timestamp.get("sample_id")

    normalized = dict(sample)
    normalized["source_utc_ns"] = source_utc_ns
    normalized["utc_ns"] = source_utc_ns
    normalized["monotonic_ns"] = monotonic_ns
    normalized["timestamp_source"] = str(timestamp_source)
    normalized["sample_id"] = sample_id
    normalized["timestamp"] = timestamp
    return normalized


def _add_point(
    points: List[TelemetryPoint],
    measurement: str,
    tags: Dict[str, Any],
    fields: Dict[str, Any],
    timestamp_ns: int,
    sample_id: Optional[str],
    delivery_mode: Optional[str],
    session_id: Optional[str] = None,
) -> None:
    clean_fields = {
        key: value
        for key, value in fields.items()
        if value is not None and not (isinstance(value, float) and not math.isfinite(value))
    }
    if not clean_fields:
        return
    clean_tags = {
        str(key): str(value)
        for key, value in tags.items()
        if value is not None and str(value) != ""
    }
    if session_id:
        clean_tags["session_id"] = str(session_id)
    points.append(
        TelemetryPoint(
            measurement=measurement,
            tags=clean_tags,
            fields=clean_fields,
            timestamp_ns=int(timestamp_ns),
            sample_id=str(sample_id) if sample_id else None,
            delivery_mode=delivery_mode,
        )
    )


def build_points(
    sample: Any,
    *,
    agx_received_utc_ns: Optional[int] = None,
    nx_received_utc_ns: Optional[int] = None,
    session_id: Optional[str] = None,
) -> List[TelemetryPoint]:
    """Convierte una muestra normalizada en los points de InfluxDB.

    ``timestamp`` de todos los points = ``source_utc_ns``. Las recepciones se
    publican como campos de ``system_latency``, nunca como timestamp. Si hay
    una sesión activa, ``session_id`` viaja como tag en todos los points.
    """

    normalized = normalize_sample(sample)
    source_ns = int(normalized["source_utc_ns"])
    timestamp_source = str(normalized["timestamp_source"])
    sample_id = normalized.get("sample_id")
    delivery_mode = normalized.get("delivery_mode")

    if nx_received_utc_ns is None:
        nx_received_utc_ns = _as_int(normalized.get("nx_received_utc_ns"))
    if agx_received_utc_ns is None:
        agx_received_utc_ns = _as_int(normalized.get("agx_received_utc_ns"))

    points: List[TelemetryPoint] = []

    position = normalized.get("position")
    if isinstance(position, dict):
        quality = position.get("quality")
        if not isinstance(quality, dict):
            quality = {}
        _add_point(
            points,
            "gnss",
            {
                "source": position.get("source", "unavailable"),
                "method": position.get("method", "unavailable"),
                "timestamp_source": timestamp_source,
            },
            {
                "lat": _as_float(position.get("lat")),
                "lon": _as_float(position.get("lon")),
                "alt_m": _as_float(position.get("alt_m")),
                "speed_mps": _as_float(position.get("speed_mps")),
                "heading_deg": _as_float(position.get("heading_deg")),
                "valid": 1 if quality.get("valid") else 0,
                "fix_type": _as_int(quality.get("fix_type")),
                "num_sv": _as_int(quality.get("num_sv")),
                "h_acc_m": _as_float(quality.get("h_acc_m")),
                "v_acc_m": _as_float(quality.get("v_acc_m")),
                "hdop": _as_float(quality.get("hdop")),
            },
            source_ns,
            sample_id,
            delivery_mode,
            session_id,
        )

    icm = normalized.get("icm20948")
    if isinstance(icm, dict) and icm.get("available"):
        accel = icm.get("accel_mps2")
        if not isinstance(accel, dict):
            accel = {}
        gyro = icm.get("gyro_dps")
        if not isinstance(gyro, dict):
            gyro = {}
        _add_point(
            points,
            "imu",
            {
                "sensor": "icm20948",
                "timestamp_source": timestamp_source,
            },
            {
                "accel_x": _as_float(accel.get("x")),
                "accel_y": _as_float(accel.get("y")),
                "accel_z": _as_float(accel.get("z")),
                "gyro_x": _as_float(gyro.get("x")),
                "gyro_y": _as_float(gyro.get("y")),
                "gyro_z": _as_float(gyro.get("z")),
                "temperature_c": _as_float(icm.get("temp_c")),
                "accel_z_g": _as_float((icm.get("accel_g") or {}).get("z")),
            },
            source_ns,
            sample_id,
            delivery_mode,
            session_id,
        )

        window = icm.get("window")
        if isinstance(window, dict):
            _add_point(
                points,
                "vibration",
                {
                    "sensor": "icm20948",
                    "axis": "z",
                    "timestamp_source": timestamp_source,
                },
                {
                    "accel_z_mean": _as_float(window.get("accel_z_mean")),
                    "accel_z_rms": _as_float(window.get("accel_z_rms")),
                    "accel_z_peak": _as_float(window.get("accel_z_peak")),
                    "accel_z_peak_to_peak": _as_float(
                        window.get("accel_z_peak_to_peak")
                    ),
                    "window_samples": _as_int(window.get("window_samples")),
                    "window_s": _as_float(window.get("window_s")),
                },
                source_ns,
                sample_id,
                delivery_mode,
                session_id,
            )

    latency_fields: Dict[str, Any] = {
        "sample_id": sample_id,
        "delivery_mode": delivery_mode,
        "source_to_agx_ns": (
            int(agx_received_utc_ns) - source_ns
            if agx_received_utc_ns is not None
            else None
        ),
        "agx_received_utc_ns": agx_received_utc_ns,
        "nx_received_utc_ns": nx_received_utc_ns,
        "nx_to_agx_ns": (
            int(agx_received_utc_ns) - int(nx_received_utc_ns)
            if agx_received_utc_ns is not None and nx_received_utc_ns is not None
            else None
        ),
        "source_to_nx_ns": (
            int(nx_received_utc_ns) - source_ns
            if nx_received_utc_ns is not None
            else None
        ),
    }
    if any(value is not None for value in latency_fields.values()):
        _add_point(
            points,
            "system_latency",
            {"timestamp_source": timestamp_source},
            latency_fields,
            source_ns,
            sample_id,
            delivery_mode,
            session_id,
        )

    return points


class DedupeCache:
    """LRU acotada de claves ``measurement+tags+source_utc_ns``."""

    def __init__(self, max_entries: int = 100_000) -> None:
        self.max_entries = max(1, int(max_entries))
        self._keys: "OrderedDict[Tuple[Any, ...], None]" = OrderedDict()
        self.hits = 0

    def __contains__(self, key: Tuple[Any, ...]) -> bool:
        return key in self._keys

    def add(self, key: Tuple[Any, ...]) -> bool:
        """Añade la clave. Devuelve ``False`` si ya existía."""

        if key in self._keys:
            self._keys.move_to_end(key)
            self.hits += 1
            return False
        self._keys[key] = None
        if len(self._keys) > self.max_entries:
            self._keys.popitem(last=False)
        return True

    def __len__(self) -> int:
        return len(self._keys)


@dataclass
class WriterStats:
    """Contadores del writer para ``/storage/status``."""

    started_utc_ns: int = field(default_factory=time.time_ns)
    connections: int = 0
    samples_received: int = 0
    samples_valid: int = 0
    samples_invalid: int = 0
    replay_samples: int = 0
    live_samples: int = 0
    points_written: int = 0
    points_duplicate: int = 0
    write_errors: int = 0
    last_sample_utc_ns: Optional[int] = None
    last_agx_received_utc_ns: Optional[int] = None
    last_error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "started_utc_ns": self.started_utc_ns,
            "connections": self.connections,
            "samples_received": self.samples_received,
            "samples_valid": self.samples_valid,
            "samples_invalid": self.samples_invalid,
            "replay_samples": self.replay_samples,
            "live_samples": self.live_samples,
            "points_written": self.points_written,
            "points_duplicate": self.points_duplicate,
            "write_errors": self.write_errors,
            "last_sample_utc_ns": self.last_sample_utc_ns,
            "last_agx_received_utc_ns": self.last_agx_received_utc_ns,
            "last_error": self.last_error,
        }


def _rfc3339_from_ns(value: int) -> str:
    seconds, nanos = divmod(int(value), 1_000_000_000)
    base = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return base.strftime("%Y-%m-%dT%H:%M:%S") + ".%09dZ" % nanos


_RFC3339_RE = re.compile(
    r"^(?P<base>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<fraction>\d+))?"
    r"(?P<offset>Z|[+-]\d{2}:\d{2})?$"
)


def _parse_influx_time(value: str) -> Optional[int]:
    """Convierte el ``_time`` RFC3339Nano de Flux a nanosegundos exactos."""

    if not value:
        return None
    text = value.strip()
    match = _RFC3339_RE.match(text)
    if match is None:
        return None
    offset = match.group("offset") or "Z"
    if offset == "Z":
        offset = "+00:00"
    try:
        parsed = datetime.fromisoformat(match.group("base") + offset)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    fraction = (match.group("fraction") or "").ljust(9, "0")[:9]
    epoch_s = int(parsed.timestamp())
    return epoch_s * 1_000_000_000 + int(fraction or "0")


def _history_flux(
    bucket: str,
    measurement: str,
    *,
    from_ns: Optional[int],
    to_ns: Optional[int],
    limit: int,
    session_id: Optional[str] = None,
) -> str:
    """Construye la consulta de historial con filtro de sesión server-side."""

    start = _rfc3339_from_ns(from_ns if from_ns is not None else 0)
    stop = _rfc3339_from_ns(to_ns if to_ns is not None else time.time_ns())
    session_filter = ""
    if session_id is not None:
        session_filter = " and r.session_id == %s" % _flux_string(session_id)
    # Sin ``group()``: agrupar todas las series mezcla float e int en la
    # misma tabla y Flux falla con "schema collision". ``limit`` se aplica
    # por tabla (campo); el recorte global se hace en Python.
    return (
        'from(bucket: "%s")\n'
        '  |> range(start: %s, stop: %s)\n'
        '  |> filter(fn: (r) => r._measurement == "%s"%s)\n'
        '  |> sort(columns: ["_time"])\n'
        "  |> limit(n: %d)\n"
    ) % (bucket, start, stop, measurement, session_filter, int(limit))


def _session_summary_flux(
    bucket: str,
    measurement: str,
    session_id: str,
) -> str:
    """Cuenta y primer/último timestamp por measurement, sin traer muestras."""

    return (
        'from(bucket: "%s")\n'
        "  |> range(start: 0)\n"
        '  |> filter(fn: (r) => r._measurement == "%s"'
        " and r.session_id == %s)\n"
        '  |> keep(columns: ["_time"])\n'
        "  |> group()\n"
        '  |> unique(column: "_time")\n'
        "  |> reduce(\n"
        "      identity: {count: 0, "
        "first: 1970-01-01T00:00:00Z, last: 1970-01-01T00:00:00Z},\n"
        "      fn: (r, accumulator) => ({\n"
        "          count: accumulator.count + 1,\n"
        "          first: if accumulator.count == 0 then r._time "
        "else accumulator.first,\n"
        "          last: r._time,\n"
        "      }),\n"
        "  )\n"
    ) % (bucket, measurement, _flux_string(session_id))


def _parse_session_summary_csv(text: str) -> Dict[str, Any]:
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    if not lines:
        return {
            "count": 0,
            "first_utc_ns": None,
            "last_utc_ns": None,
        }
    for row in csv.DictReader(io.StringIO("\n".join(lines))):
        if row.get("count") in (None, ""):
            continue
        try:
            count = int(float(row["count"]))
        except (TypeError, ValueError):
            continue
        return {
            "count": count,
            "first_utc_ns": _parse_influx_time(row.get("first", "")),
            "last_utc_ns": _parse_influx_time(row.get("last", "")),
        }
    return {
        "count": 0,
        "first_utc_ns": None,
        "last_utc_ns": None,
    }


def _parse_value(field: str, value: str) -> Any:
    if value is None or value == "":
        return None
    lowered = value.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if field.endswith(_INTEGER_FIELD_SUFFIXES) or field in _INTEGER_FIELDS:
        try:
            return int(float(value))
        except ValueError:
            return value
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


class InfluxStore:
    """Cliente mínimo de InfluxDB 2.x (write + query Flux + salud)."""

    def __init__(
        self,
        config: Optional[InfluxConfig] = None,
        *,
        dedupe_entries: int = 100_000,
    ) -> None:
        self.config = config or InfluxConfig.from_env()
        self.stats = WriterStats()
        self.dedupe = DedupeCache(dedupe_entries)

    @property
    def enabled(self) -> bool:
        return bool(self.config.token)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": "Token %s" % self.config.token,
            "Content-Type": "text/plain; charset=utf-8",
        }

    def prepare(
        self,
        sample: Any,
        *,
        agx_received_utc_ns: Optional[int] = None,
        nx_received_utc_ns: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> List[TelemetryPoint]:
        """Normaliza, construye points y aplica dedupe.

        Los points devueltos son los que hay que escribir. La clave de dedupe
        es ``measurement+tags+source_utc_ns``; por eso una muestra escrita sin
        sesión y otra con sesión no colisionan entre sí.
        """

        points = build_points(
            sample,
            agx_received_utc_ns=agx_received_utc_ns,
            nx_received_utc_ns=nx_received_utc_ns,
            session_id=session_id,
        )
        fresh: List[TelemetryPoint] = []
        for point in points:
            key = point.key()
            if key in self.dedupe:
                self.stats.points_duplicate += 1
                continue
            fresh.append(point)
        return fresh

    def commit(self, points: Sequence[TelemetryPoint]) -> None:
        for point in points:
            self.dedupe.add(point.key())

    async def write_points(self, points: Sequence[TelemetryPoint]) -> int:
        lines = [point.to_line() for point in points]
        body = "\n".join(line for line in lines if line)
        if not body:
            return 0
        url = "%s/api/v2/write" % self.config.url
        params = {
            "org": self.config.org,
            "bucket": self.config.bucket,
            "precision": "ns",
        }
        last_error: Optional[Exception] = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    response = await client.post(
                        url,
                        params=params,
                        content=body.encode("utf-8"),
                        headers=self._headers(),
                    )
                if response.status_code in (204, 200):
                    self.stats.points_written += len(points)
                    self.commit(points)
                    return len(points)
                last_error = RuntimeError(
                    "InfluxDB write HTTP %s: %s"
                    % (response.status_code, response.text[:300])
                )
            except Exception as exc:  # pragma: no cover - red
                last_error = exc
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))
        self.stats.write_errors += 1
        self.stats.last_error = str(last_error)
        raise RuntimeError(str(last_error))

    async def health(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "url": self.config.url,
            "org": self.config.org,
            "bucket": self.config.bucket,
            "enabled": self.enabled,
        }
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                response = await client.get("%s/health" % self.config.url)
                response.raise_for_status()
                result["health"] = response.json()
        except Exception as exc:
            result["health"] = {
                "status": "fail",
                "error": type(exc).__name__,
                "message": str(exc),
            }
        return result

    async def bucket_info(self) -> Dict[str, Any]:
        if not self.enabled:
            return {"name": self.config.bucket, "error": "influx_disabled"}
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                response = await client.get(
                    "%s/api/v2/buckets" % self.config.url,
                    params={"name": self.config.bucket, "org": self.config.org},
                    headers={"Authorization": "Token %s" % self.config.token},
                )
                response.raise_for_status()
                buckets = response.json().get("buckets", [])
                return buckets[0] if buckets else {"name": self.config.bucket}
        except Exception as exc:
            return {
                "name": self.config.bucket,
                "error": type(exc).__name__,
                "message": str(exc),
            }

    async def history(
        self,
        measurement: str,
        *,
        from_ns: Optional[int] = None,
        to_ns: Optional[int] = None,
        limit: int = 500,
        session_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Lee un measurement y devuelve items en orden cronológico.

        ``session_id`` se filtra en Flux, nunca descargando toda la serie
        para filtrar en Python.
        """

        if measurement not in _HISTORY_MEASUREMENTS:
            raise ValueError("measurement desconocido: %s" % measurement)
        if not self.enabled:
            raise RuntimeError("InfluxDB no configurado (falta INFLUX_TOKEN)")

        flux = _history_flux(
            self.config.bucket,
            measurement,
            from_ns=from_ns,
            to_ns=to_ns,
            limit=limit,
            session_id=session_id,
        )

        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                "%s/api/v2/query" % self.config.url,
                params={"org": self.config.org},
                headers={
                    "Authorization": "Token %s" % self.config.token,
                    "Content-Type": "application/vnd.flux",
                    "Accept": "application/csv",
                },
                content=flux.encode("utf-8"),
            )
        response.raise_for_status()
        items = _parse_flux_csv(response.text)
        items.sort(key=lambda item: item["source_utc_ns"])
        return items[: int(limit)]

    async def session_summary(self, session_id: str) -> Dict[str, Any]:
        """Conteo y extremos por measurement para una sesión.

        Cada consulta agrega en InfluxDB y devuelve una sola fila; nunca se
        descargan las muestras crudas.
        """

        result: Dict[str, Any] = {}
        if not self.enabled:
            for measurement in MEASUREMENTS:
                result[measurement] = {
                    "count": None,
                    "first_utc_ns": None,
                    "last_utc_ns": None,
                    "error": "influx_disabled",
                }
            return result

        for measurement in MEASUREMENTS:
            flux = _session_summary_flux(
                self.config.bucket,
                measurement,
                session_id,
            )
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    response = await client.post(
                        "%s/api/v2/query" % self.config.url,
                        params={"org": self.config.org},
                        headers={
                            "Authorization": "Token %s" % self.config.token,
                            "Content-Type": "application/vnd.flux",
                            "Accept": "application/csv",
                        },
                        content=flux.encode("utf-8"),
                    )
                response.raise_for_status()
                result[measurement] = _parse_session_summary_csv(response.text)
            except Exception as exc:
                result[measurement] = {
                    "count": None,
                    "first_utc_ns": None,
                    "last_utc_ns": None,
                    "error": "%s: %s" % (type(exc).__name__, exc),
                }
        return result

    async def counts(self) -> Dict[str, int]:
        """Número de points por measurement (para ``/storage/status``)."""

        if not self.enabled:
            return {}
        result: Dict[str, int] = {}
        for measurement in MEASUREMENTS:
            flux = (
                'from(bucket: "%s")\n'
                "  |> range(start: 0)\n"
                '  |> filter(fn: (r) => r._measurement == "%s")\n'
                '  |> keep(columns: ["_time"])\n'
                "  |> group()\n"
                '  |> distinct(column: "_time")\n'
                '  |> map(fn: (r) => ({_value: string(v: r._value)}))\n'
                '  |> count(column: "_value")\n'
            ) % (self.config.bucket, measurement)
            try:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    response = await client.post(
                        "%s/api/v2/query" % self.config.url,
                        params={"org": self.config.org},
                        headers={
                            "Authorization": "Token %s" % self.config.token,
                            "Content-Type": "application/vnd.flux",
                            "Accept": "application/csv",
                        },
                        content=flux.encode("utf-8"),
                    )
                response.raise_for_status()
                value = _first_flux_value(response.text)
                result[measurement] = int(float(value)) if value else 0
            except Exception:
                result[measurement] = -1
        return result


def _first_flux_value(text: str) -> Optional[str]:
    """Primer valor de la columna ``_value`` de una respuesta Flux."""

    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    if not lines:
        return None
    for row in csv.DictReader(io.StringIO("\n".join(lines))):
        value = row.get("_value")
        if value not in (None, ""):
            return value
    return None


def _parse_flux_csv(text: str) -> List[Dict[str, Any]]:
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    if not lines:
        return []
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    grouped: "OrderedDict[Tuple[Any, ...], Dict[str, Any]]" = OrderedDict()
    for row in reader:
        timestamp = _parse_influx_time(row.get("_time", ""))
        if timestamp is None:
            continue
        measurement = row.get("_measurement") or ""
        tags = {
            key: value
            for key, value in row.items()
            if key not in _CSV_RESERVED and value not in (None, "")
        }
        key = (timestamp, measurement, tuple(sorted(tags.items())))
        item = grouped.get(key)
        if item is None:
            item = {
                "source_utc_ns": timestamp,
                "measurement": measurement,
                "tags": tags,
                "fields": {},
            }
            grouped[key] = item
        field = row.get("_field")
        if field:
            item["fields"][field] = _parse_value(field, row.get("_value", ""))
    return list(grouped.values())


async def run_writer(
    nx_client: Any,
    store: InfluxStore,
    *,
    reconnect_delay_s: float = 2.0,
    session_id_provider: Any = None,
) -> None:
    """Consume ``/ws/sensors`` de la NX y escribe en InfluxDB.

    ``session_id_provider`` se consulta por muestra (sync o async). Si la
    consulta falla o no hay sesión activa, el tag ``session_id`` queda
    ausente y la escritura continúa.
    """

    while True:
        store.stats.connections += 1
        try:
            async for sample in nx_client.websocket("/ws/sensors"):
                received_ns = time.time_ns()
                store.stats.samples_received += 1
                session_id = None
                if session_id_provider is not None:
                    try:
                        session_id = session_id_provider()
                        if inspect.isawaitable(session_id):
                            session_id = await session_id
                    except Exception:
                        session_id = None
                try:
                    points = store.prepare(
                        sample,
                        agx_received_utc_ns=received_ns,
                        session_id=session_id,
                    )
                except ValueError as exc:
                    store.stats.samples_invalid += 1
                    store.stats.last_error = str(exc)
                    continue
                store.stats.samples_valid += 1
                normalized = normalize_sample(sample)
                if normalized.get("delivery_mode") == "replay":
                    store.stats.replay_samples += 1
                elif normalized.get("delivery_mode") == "live":
                    store.stats.live_samples += 1
                store.stats.last_sample_utc_ns = normalized["source_utc_ns"]
                store.stats.last_agx_received_utc_ns = received_ns
                if points:
                    try:
                        await store.write_points(points)
                    except Exception:
                        # El error ya quedó contabilizado en write_points().
                        continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            store.stats.write_errors += 1
            store.stats.last_error = "%s: %s" % (type(exc).__name__, exc)
            await asyncio.sleep(reconnect_delay_s)
