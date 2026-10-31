"""Timeline de frames: PTS real del contenedor + asociacion GPS / ACCL / GYRO.

Metodo de alineacion (documentado)
-----------------------------------

1. **Frames**: se leen los PTS reales del contenedor con
   ``ffprobe -show_packets``. No se usa ``frame_index/fps``: el contenedor es
   la unica fuente de verdad del reloj de video. Se conservan TODOS los frames
   (1762 en el GX010678.MP4 de referencia), sin descartar los que no tengan
   GPS.

2. **UTC**: ``utc_ns = creation_time_del_MP4 + pts_time``. Se asume que
   ``creation_time`` del contenedor es el instante UTC del primer frame
   (PTS 0). El reloj de la camara (clave GPMF ``GPSU``) NO coincide con el del
   contenedor: en el fichero de referencia la diferencia es de +5 h, asi que
   ``GPSU`` se conserva como metadato y la correccion de reloj queda para la
   capa de fusion.

3. **Samples GPMF**: el track ``gpmd`` son bloques ``DEVC`` de ~1 s, cada uno
   con su PTS en el contenedor. Para cada stream:

       t_k = PTS_bloque + STMP/1e6 + k * (duracion_bloque / n_samples)

   ``STMP`` es el desplazamiento en microsegundos del primer sample respecto
   al inicio de su bloque y ``n_samples`` es el numero de items del stream
   (``TSMP`` coincide con el ``Repeat Count`` de la clave de datos en todos los
   streams medidos). Con esta regla la rejilla de samples es uniforme y
   continua entre bloques.

4. **GPS <-> frame**: un fix GPS se considera "directo" para el frame si esta
   a menos de ``gps_direct_threshold_s`` (20 ms por defecto, 1/5 del periodo
   GPS medido de ~99.95 ms; ver la nota de ``DEFAULT_GPS_DIRECT_THRESHOLD_S``).
   Entre dos fixes validos se interpola lat/lon/alt de forma lineal (la
   velocidad del tren hace que el arco de la Tierra sea despreciable en este
   intervalo) y se exponen los timestamps vecinos y sus deltas. Fuera del
   rango GPS el frame se conserva con ``method="unavailable"`` y posicion nula.

5. **Aceleracion y giroscopio**: se interpolan linealmente los samples
   originales de ``ACCL``/``GYRO`` (200 Hz) para cada frame, y se registran
   los timestamps de los samples usados. No se resamplea ni se descarta
   ningun sample original: ademas se emiten en crudo en el fichero de
   telemetria.
"""

from __future__ import annotations

import json
import statistics
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from services.telemetry.extract import (
    extract_gpmf_track,
    probe_container,
    probe_packets,
)
from services.telemetry.gpmf import GpmfDevice, GpmfStream, parse_gpmf
from services.telemetry.schema import (
    AccelSource,
    GyroSource,
    PositionMethod,
    PositionSource,
)

__all__ = [
    "DEFAULT_GPS_DIRECT_THRESHOLD_S",
    "FrameTelemetry",
    "GpsSample",
    "MotionSample",
    "TelemetryResult",
    "build_timeline",
    "write_frames_jsonl",
    "write_telemetry_jsonl",
]

# Umbral por defecto para considerar un fix GPS "directo" respecto al frame.
#
# El GPS de la GoPro va a 10 Hz (periodo medido ~99.95 ms en el HERO10 de
# referencia). Un umbral >= la mitad del periodo DEGENERA: todos los frames
# quedan dentro del alcance de algun fix y el metodo "interpolated" nunca se
# usaria. Por defecto se toma 1/5 del periodo (20 ms), que separa de verdad
# los fixes observados de los interpolados. Es configurable (CLI/API).
DEFAULT_GPS_DIRECT_THRESHOLD_S = 0.020

_GPS_KEYS = ("GPS5", "GPS9")
_ACCEL_KEYS = ("ACCL",)
_GYRO_KEYS = ("GYRO",)


@dataclass
class GpsSample:
    """Un fix GPS original del GPMF."""

    timestamp_s: float
    lat: float
    lon: float
    alt_m: float
    speed2d: float = 0.0
    speed3d: float = 0.0
    fix: int | None = None
    precision: float | None = None
    precision_unit: str | None = None
    units: list[str] = field(default_factory=list)
    camera_utc: str | None = None
    chunk_index: int = -1
    sample_index: int = -1

    def quality(self) -> dict[str, Any]:
        """Calidad del fix tal cual la publica GoPro.

        ``fix`` es el estado del fix (3 = fix 3D), ``precision`` la precision
        declarada por la camara y ``units`` las unidades de los campos GPS5
        (lat, lon, alt, speed2d, speed3d).
        """
        return {
            "fix": self.fix,
            "precision": self.precision,
            "precision_unit": self.precision_unit,
            "units": self.units,
        }


@dataclass
class MotionSample:
    """Un sample original de acelerometro o giroscopio."""

    timestamp_s: float
    x: float
    y: float
    z: float
    kind: str = "accel"
    chunk_index: int = -1
    sample_index: int = -1


@dataclass
class FrameTelemetry:
    """Telemetria de un frame de video."""

    frame_index: int
    pts: int
    pts_time_s: float
    dts_time_s: float | None = None
    duration_s: float | None = None
    utc_ns: int | None = None
    position: dict[str, Any] = field(default_factory=dict)
    position_context: dict[str, Any] = field(default_factory=dict)
    accel: dict[str, Any] = field(default_factory=dict)
    gyro: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_index": self.frame_index,
            "pts": self.pts,
            "pts_time_s": self.pts_time_s,
            "dts_time_s": self.dts_time_s,
            "duration_s": self.duration_s,
            "utc_ns": self.utc_ns,
            "utc_timestamp": _iso_from_ns(self.utc_ns),
            "position": self.position,
            "position_context": self.position_context,
            "accel": self.accel,
            "gyro": self.gyro,
        }


@dataclass
class TelemetryResult:
    """Resultado completo del procesado de un MP4."""

    video_path: Path
    frames: list[FrameTelemetry]
    gps_samples: list[GpsSample]
    accel_samples: list[MotionSample]
    gyro_samples: list[MotionSample]
    metadata: dict[str, Any] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _iso_from_ns(value: int | None) -> str | None:
    if value is None:
        return None
    moment = datetime.fromtimestamp(value / 1e9, tz=timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def _parse_creation_time(value: str | None) -> int | None:
    """Convierte el ``creation_time`` del contenedor a epoch en nanosegundos."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1e9)


def _float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rate(text: str | None) -> float | None:
    """Convierte ``"120000/1001"`` en 119.88."""
    if not text:
        return None
    if "/" in text:
        num, den = text.split("/", 1)
        try:
            numerator, denominator = float(num), float(den)
        except ValueError:
            return None
        if denominator == 0:
            return None
        return numerator / denominator
    return _float(text)


# ---------------------------------------------------------------------------
# Muestras GPMF
# ---------------------------------------------------------------------------

def _chunk_times(
    chunk_count: int,
    chunk_pts: Sequence[float],
    chunk_durations: Sequence[float],
) -> tuple[list[float], list[float]]:
    """Devuelve (tiempos, duraciones) por bloque DEVC."""
    if not chunk_pts:
        # Fallback: bloques consecutivos de 1 s a partir del inicio.
        fallback = statistics.median(chunk_durations) if chunk_durations else 1.0
        times = [index * fallback for index in range(chunk_count)]
        return times, [fallback] * chunk_count

    times = list(chunk_pts)
    durations = list(chunk_durations)
    if len(durations) < len(times):
        durations.extend(
            [durations[-1] if durations else 1.0] * (len(times) - len(durations))
        )
    return times, durations[:len(times)]


def _stream_sample_times(
    streams: Sequence[GpmfStream],
    chunk_times: Sequence[float],
) -> list[list[float]]:
    """Tiempos absolutos (s) de los samples de cada bloque de un stream.

    ``STMP`` es el timestamp ABSOLUTO en microsegundos del primer sample del
    bloque (respecto al inicio de la grabacion) y ``TSMP`` es el contador
    acumulado de samples del stream (201, 402, 604... en un HERO10 real). El
    periodo de muestreo de un bloque se deduce del ``STMP`` del bloque
    siguiente, lo que reproduce el jitter real del sensor.
    """
    stamps = [
        (stream.stmp_us / 1e6) if stream.stmp_us is not None
        else (chunk_times[index] if index < len(chunk_times) else 0.0)
        for index, stream in enumerate(streams)
    ]
    counts = [len(stream.samples) for stream in streams]

    periods: list[float | None] = []
    for index, count in enumerate(counts):
        if count > 0 and index + 1 < len(streams):
            periods.append((stamps[index + 1] - stamps[index]) / count)
        else:
            periods.append(None)

    known = [period for period in periods if period]
    fallback = statistics.median(known) if known else 0.0

    result: list[list[float]] = []
    for index, count in enumerate(counts):
        period = periods[index]
        if period is None:
            period = fallback
        result.append([stamps[index] + step * period for step in range(count)])
    return result


def _group_streams_by_key(
    devices: Sequence[GpmfDevice],
    data_keys: Sequence[str],
) -> list[tuple[int, GpmfStream]]:
    """Streams de las claves pedidas, en orden de bloque."""
    grouped: list[tuple[int, GpmfStream]] = []
    for chunk_index, device in enumerate(devices):
        for stream in device.streams:
            if stream.data_key in data_keys:
                grouped.append((chunk_index, stream))
    return grouped


def build_gps_samples(
    devices: Sequence[GpmfDevice],
    chunk_times: Sequence[float],
) -> list[GpsSample]:
    """Extrae los fixes GPS de todos los bloques, con su timestamp."""
    grouped = _group_streams_by_key(devices, _GPS_KEYS)
    if not grouped:
        return []

    by_key: dict[str, list[tuple[int, GpmfStream]]] = {}
    for chunk_index, stream in grouped:
        key = stream.data_key or ""
        by_key.setdefault(key, []).append((chunk_index, stream))

    samples: list[GpsSample] = []
    for data_key, entries in by_key.items():
        streams = [stream for _, stream in entries]
        times_per_chunk = _stream_sample_times(streams, chunk_times)
        for position, (chunk_index, stream) in enumerate(entries):
            fix = stream.metadata.get("GPSF")
            precision = stream.metadata.get("GPSP")
            unit = stream.metadata.get("UNIT")
            camera_utc = stream.metadata.get("GPSU")
            units = unit if isinstance(unit, list) else []
            times = times_per_chunk[position]
            for index, sample in enumerate(stream.samples):
                samples.append(
                    GpsSample(
                        timestamp_s=times[index],
                        lat=float(sample.get("lat", 0.0)),
                        lon=float(sample.get("lon", 0.0)),
                        alt_m=float(sample.get("alt", 0.0)),
                        speed2d=float(sample.get("speed2d", 0.0)),
                        speed3d=float(sample.get("speed3d", 0.0)),
                        fix=int(fix) if isinstance(fix, (int, float)) else None,
                        precision=(
                            float(precision)
                            if isinstance(precision, (int, float))
                            else None
                        ),
                        precision_unit=unit if isinstance(unit, str) else None,
                        units=[str(item) for item in units],
                        camera_utc=camera_utc if isinstance(camera_utc, str) else None,
                        chunk_index=chunk_index,
                        sample_index=index,
                    )
                )
    samples.sort(key=lambda item: item.timestamp_s)
    return samples


def build_motion_samples(
    devices: Sequence[GpmfDevice],
    chunk_times: Sequence[float],
    data_keys: Sequence[str],
    kind: str,
) -> list[MotionSample]:
    """Extrae los samples originales de ACCL o GYRO, sin resamplear."""
    grouped = _group_streams_by_key(devices, data_keys)
    if not grouped:
        return []

    by_key: dict[str, list[tuple[int, GpmfStream]]] = {}
    for chunk_index, stream in grouped:
        key = stream.data_key or ""
        by_key.setdefault(key, []).append((chunk_index, stream))

    samples: list[MotionSample] = []
    for data_key, entries in by_key.items():
        streams = [stream for _, stream in entries]
        times_per_chunk = _stream_sample_times(streams, chunk_times)
        for position, (chunk_index, stream) in enumerate(entries):
            times = times_per_chunk[position]
            for index, sample in enumerate(stream.samples):
                samples.append(
                    MotionSample(
                        timestamp_s=times[index],
                        x=float(sample.get("x", 0.0)),
                        y=float(sample.get("y", 0.0)),
                        z=float(sample.get("z", 0.0)),
                        kind=kind,
                        chunk_index=chunk_index,
                        sample_index=index,
                    )
                )
    samples.sort(key=lambda item: item.timestamp_s)
    return samples


# ---------------------------------------------------------------------------
# Asociacion
# ---------------------------------------------------------------------------

def _bracket(
    times: Sequence[float],
    value: float,
) -> tuple[int | None, int | None]:
    """Indices de los samples que rodean a ``value``."""
    if not times:
        return None, None
    right = bisect_right(times, value)
    previous = right - 1 if right > 0 else None
    following = right if right < len(times) else None
    return previous, following


def associate_position(
    samples: Sequence[GpsSample],
    frame_time: float,
    threshold_s: float = DEFAULT_GPS_DIRECT_THRESHOLD_S,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Asocia un frame con el GPS disponible.

    Devuelve ``(position, position_context)``.
    """
    empty_position = {
        "lat": None,
        "lon": None,
        "alt_m": None,
        "source": None,
        "method": PositionMethod.UNAVAILABLE.value,
        "quality": None,
    }
    empty_context = {
        "previous_timestamp": None,
        "next_timestamp": None,
        "delta_previous_ms": None,
        "delta_next_ms": None,
    }

    if not samples:
        return empty_position, empty_context

    times = [sample.timestamp_s for sample in samples]
    previous_index, next_index = _bracket(times, frame_time)

    previous = samples[previous_index] if previous_index is not None else None
    following = samples[next_index] if next_index is not None else None

    context = {
        "previous_timestamp": previous.timestamp_s if previous else None,
        "next_timestamp": following.timestamp_s if following else None,
        "delta_previous_ms": (
            (frame_time - previous.timestamp_s) * 1000.0 if previous else None
        ),
        "delta_next_ms": (
            (following.timestamp_s - frame_time) * 1000.0 if following else None
        ),
    }

    candidates = [s for s in (previous, following) if s is not None]
    if not candidates:
        return empty_position, context

    nearest = min(candidates, key=lambda s: abs(s.timestamp_s - frame_time))
    delta = abs(nearest.timestamp_s - frame_time)

    if delta <= threshold_s:
        return (
            {
                "lat": nearest.lat,
                "lon": nearest.lon,
                "alt_m": nearest.alt_m,
                "source": PositionSource.GOPRO_GPS.value,
                "method": PositionMethod.DIRECT.value,
                "quality": nearest.quality(),
            },
            context,
        )

    if previous is not None and following is not None:
        span = following.timestamp_s - previous.timestamp_s
        if span <= 0:
            ratio = 0.0
        else:
            ratio = (frame_time - previous.timestamp_s) / span
        ratio = min(max(ratio, 0.0), 1.0)
        return (
            {
                "lat": previous.lat + ratio * (following.lat - previous.lat),
                "lon": previous.lon + ratio * (following.lon - previous.lon),
                "alt_m": previous.alt_m + ratio * (following.alt_m - previous.alt_m),
                "source": PositionSource.GOPRO_GPS.value,
                "method": PositionMethod.INTERPOLATED.value,
                "quality": None,
            },
            context,
        )

    return empty_position, context


def associate_motion(
    samples: Sequence[MotionSample],
    frame_time: float,
    source: str,
) -> dict[str, Any]:
    """Interpola linealmente el sample de IMU mas cercano al frame."""
    if not samples:
        return {
            "x": None,
            "y": None,
            "z": None,
            "source": source,
            "timestamp_s": None,
            "method": "unavailable",
            "sample_timestamps_s": [],
        }

    times = [sample.timestamp_s for sample in samples]
    previous_index, next_index = _bracket(times, frame_time)
    previous = samples[previous_index] if previous_index is not None else None
    following = samples[next_index] if next_index is not None else None

    nearest = previous if previous is not None else following
    if nearest is None:
        return {
            "x": None,
            "y": None,
            "z": None,
            "source": source,
            "timestamp_s": None,
            "method": "unavailable",
            "sample_timestamps_s": [],
        }

    ratio = 0.0
    if previous is not None and following is not None:
        span = following.timestamp_s - previous.timestamp_s
        ratio = 0.0 if span <= 0 else (frame_time - previous.timestamp_s) / span
        ratio = min(max(ratio, 0.0), 1.0)

    if previous is None:
        x, y, z = nearest.x, nearest.y, nearest.z
        method = "nearest"
        used = [nearest.timestamp_s]
    elif following is None:
        x, y, z = previous.x, previous.y, previous.z
        method = "nearest"
        used = [previous.timestamp_s]
    else:
        x = previous.x + ratio * (following.x - previous.x)
        y = previous.y + ratio * (following.y - previous.y)
        z = previous.z + ratio * (following.z - previous.z)
        method = "interpolated"
        used = [previous.timestamp_s, following.timestamp_s]

    return {
        "x": x,
        "y": y,
        "z": z,
        "source": source,
        "timestamp_s": frame_time,
        "method": method,
        "sample_timestamps_s": used,
    }


# ---------------------------------------------------------------------------
# Construccion del timeline
# ---------------------------------------------------------------------------

def _clock_skew_ms(
    devices: Sequence[GpmfDevice],
    chunk_pts: Sequence[float],
) -> float | None:
    """Desfase maximo entre el reloj GPMF (STMP) y el PTS del contenedor.

    El GPMF y el contenedor usan el mismo reloj de camara, pero la rejilla de
    samples no cae justo en el limite del bloque, asi que la fase dentro del
    bloque deriva. Se informa del valor maximo medido para que la capa de
    fusion pueda juzgar el error de alineacion.
    """
    offsets: list[float] = []
    for index, device in enumerate(devices):
        if index >= len(chunk_pts):
            break
        for stream in device.streams:
            if stream.stmp_us is None or not stream.samples:
                continue
            offsets.append(
                (stream.stmp_us / 1e6 - chunk_pts[index]) * 1000.0
            )
    if not offsets:
        return None
    return max(offsets) - min(offsets)


def _parse_camera_utc(text: str | None) -> float | None:
    """Convierte el ``GPSU`` de GoPro (YYMMDDHHMMSS.mmm) a epoch en segundos."""
    if not text:
        return None
    digits = text.replace(".", "")
    if len(digits) < 13 or not digits.isdigit():
        return None
    year = 2000 + int(digits[0:2])
    month = int(digits[2:4])
    day = int(digits[4:6])
    hour = int(digits[6:8])
    minute = int(digits[8:10])
    second = int(digits[10:12])
    millis = int(digits[12:15])
    try:
        moment = datetime(
            year, month, day, hour, minute, second, millis * 1000,
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None
    return moment.timestamp()


def _gnss_offset_s(
    gps_samples: Sequence[GpsSample],
    creation_ns: int | None,
) -> float | None:
    """Diferencia media entre el reloj GNSS (GPMF ``GPSU``) y el contenedor.

    La camara escribe ``GPSU`` con su zona horaria y el contenedor escribe el
    ``creation_time`` en hora local con sufijo ``Z``. Se mide la diferencia
    para que la capa de fusion pueda corregir el reloj.
    """
    if creation_ns is None or not gps_samples:
        return None
    creation_s = creation_ns / 1e9
    deltas: list[float] = []
    seen: set[str] = set()
    for sample in gps_samples:
        if not sample.camera_utc or sample.camera_utc in seen:
            continue
        seen.add(sample.camera_utc)
        epoch = _parse_camera_utc(sample.camera_utc)
        if epoch is None:
            continue
        deltas.append(epoch - creation_s - sample.timestamp_s)
    if not deltas:
        return None
    return statistics.median(deltas)


def build_timeline(
    video_path: str | Path,
    *,
    gps_direct_threshold_s: float = DEFAULT_GPS_DIRECT_THRESHOLD_S,
    gpmf_path: str | Path | None = None,
    keep_gpmf: bool = False,
) -> TelemetryResult:
    """Procesa un MP4 y devuelve el timeline de frames con telemetria."""
    source = Path(video_path)
    container = probe_container(source)
    streams = container.get("streams", [])
    video_stream = next(
        (s for s in streams if s.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise ValueError(f"{source.name} no tiene stream de video")

    packets = probe_packets(source, stream_specifier="v:0")
    if not packets:
        raise ValueError(f"{source.name} no tiene paquetes de video")

    # Bloques GPMF y sus timestamps en el contenedor.
    gpmd_index = None
    for stream in streams:
        if str(stream.get("codec_tag_string", "")).lower() == "gpmd":
            gpmd_index = int(stream["index"])
            break

    temporary: Path | None = None
    if gpmf_path is not None:
        track_path = Path(gpmf_path)
    elif gpmd_index is not None:
        import os
        import tempfile

        handle, name = tempfile.mkstemp(prefix="gopro-gpmf-", suffix=".gpmf")
        os.close(handle)
        temporary = Path(name)
        track_path = temporary
    else:
        track_path = None

    try:
        if track_path is None:
            devices: list[GpmfDevice] = []
            chunk_pts: list[float] = []
            chunk_durations: list[float] = []
        else:
            if gpmf_path is None:
                extract_gpmf_track(source, track_path, stream_index=gpmd_index)
            devices = parse_gpmf(track_path.read_bytes())

            gpmd_packets = (
                probe_packets(source, stream_specifier=str(gpmd_index))
                if gpmd_index is not None
                else []
            )
            chunk_pts = []
            chunk_durations = []
            for packet in gpmd_packets:
                pts_time = _float(packet.get("pts_time"))
                duration = _float(packet.get("duration_time"))
                if pts_time is None:
                    continue
                chunk_pts.append(pts_time)
                chunk_durations.append(duration if duration is not None else 1.0)

        chunk_times, chunk_duration_list = _chunk_times(
            len(devices), chunk_pts, chunk_durations
        )

        gps_samples = build_gps_samples(devices, chunk_times)
        accel_samples = build_motion_samples(
            devices, chunk_times, _ACCEL_KEYS, "accel"
        )
        gyro_samples = build_motion_samples(
            devices, chunk_times, _GYRO_KEYS, "gyro"
        )
    finally:
        if temporary is not None and not keep_gpmf:
            temporary.unlink(missing_ok=True)

    creation_ns = _parse_creation_time(
        container.get("format", {}).get("tags", {}).get("creation_time")
    )

    frames: list[FrameTelemetry] = []
    for index, packet in enumerate(packets):
        pts = packet.get("pts")
        pts_time = _float(packet.get("pts_time"))
        if pts_time is None:
            pts_time = (float(pts) / 120000.0) if pts is not None else index / 30.0
        dts_time = _float(packet.get("dts_time"))
        duration = _float(packet.get("duration_time"))

        position, context = associate_position(
            gps_samples, pts_time, gps_direct_threshold_s
        )
        accel = associate_motion(
            accel_samples, pts_time, AccelSource.GOPRO_GPMF.value
        )
        gyro = associate_motion(gyro_samples, pts_time, GyroSource.GOPRO_GPMF.value)

        utc_ns = (
            creation_ns + int(round(pts_time * 1e9))
            if creation_ns is not None
            else None
        )

        frames.append(
            FrameTelemetry(
                frame_index=index,
                pts=int(pts) if pts is not None else -1,
                pts_time_s=pts_time,
                dts_time_s=dts_time,
                duration_s=duration,
                utc_ns=utc_ns,
                position=position,
                position_context=context,
                accel=accel,
                gyro=gyro,
            )
        )

    metadata = {
        "video_path": str(source),
        "video_name": source.name,
        "creation_time": container.get("format", {}).get("tags", {}).get(
            "creation_time"
        ),
        "duration_s": _float(container.get("format", {}).get("duration")),
        "fps": _rate(video_stream.get("r_frame_rate")),
        "avg_frame_rate": _rate(video_stream.get("avg_frame_rate")),
        "time_base": video_stream.get("time_base"),
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "nb_frames": video_stream.get("nb_frames"),
        "gps_direct_threshold_s": gps_direct_threshold_s,
        "utc_method": (
            "creation_time del contenedor + pts_time; se asume que "
            "creation_time es el instante UTC del frame 0 (PTS 0)"
        ),
        "gpmf_chunks": len(devices),
        "gpmf_keys": sorted(
            {
                stream.data_key
                for device in devices
                for stream in device.streams
                if stream.data_key
            }
        ),
        "device_name": devices[0].device_name if devices else None,
        "device_id": devices[0].device_id if devices else None,
        "gpmf_video_skew_ms": _clock_skew_ms(devices, chunk_pts),
        "gnss_clock_offset_s": _gnss_offset_s(gps_samples, creation_ns),
    }

    result = TelemetryResult(
        video_path=source,
        frames=frames,
        gps_samples=gps_samples,
        accel_samples=accel_samples,
        gyro_samples=gyro_samples,
        metadata=metadata,
    )
    result.stats = compute_stats(result)
    return result


def compute_stats(result: TelemetryResult) -> dict[str, Any]:
    """Estadisticas del timeline procesado."""
    frames = result.frames
    gps = result.gps_samples
    accel = result.accel_samples
    gyro = result.gyro_samples

    direct = 0
    interpolated = 0
    unavailable = 0
    for frame in frames:
        method = frame.position.get("method")
        if method == PositionMethod.DIRECT.value:
            direct += 1
        elif method == PositionMethod.INTERPOLATED.value:
            interpolated += 1
        else:
            unavailable += 1

    gaps = [
        gps[index + 1].timestamp_s - gps[index].timestamp_s
        for index in range(len(gps) - 1)
    ]

    def _hz(samples: Sequence[Any]) -> float | None:
        if len(samples) < 2:
            return None
        span = samples[-1].timestamp_s - samples[0].timestamp_s
        if span <= 0:
            return None
        return (len(samples) - 1) / span

    direct_example = next(
        (f for f in frames if f.position.get("method") == PositionMethod.DIRECT.value),
        None,
    )
    interpolated_example = next(
        (
            f
            for f in frames
            if f.position.get("method") == PositionMethod.INTERPOLATED.value
        ),
        None,
    )

    return {
        "total_frames": len(frames),
        "video_fps": result.metadata.get("fps"),
        "video_duration_s": result.metadata.get("duration_s"),
        "gps_samples": len(gps),
        "gps_hz": _hz(gps),
        "gps_keys": result.metadata.get("gpmf_keys"),
        "accel_samples": len(accel),
        "accel_hz": _hz(accel),
        "gyro_samples": len(gyro),
        "gyro_hz": _hz(gyro),
        "frames_direct_gps": direct,
        "frames_interpolated_gps": interpolated,
        "frames_without_gps": unavailable,
        "max_gps_gap_ms": (max(gaps) * 1000.0) if gaps else None,
        "median_gps_gap_ms": (statistics.median(gaps) * 1000.0) if gaps else None,
        "min_gps_gap_ms": (min(gaps) * 1000.0) if gaps else None,
        "gps_direct_threshold_s": result.metadata.get("gps_direct_threshold_s"),
        "example_direct_frame": (
            direct_example.to_dict() if direct_example is not None else None
        ),
        "example_interpolated_frame": (
            interpolated_example.to_dict() if interpolated_example is not None else None
        ),
    }


# ---------------------------------------------------------------------------
# Salida
# ---------------------------------------------------------------------------

def write_frames_jsonl(path: str | Path, frames: Iterable[FrameTelemetry]) -> Path:
    """Escribe un JSON por frame."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as handle:
        for frame in frames:
            handle.write(json.dumps(frame.to_dict(), ensure_ascii=False))
            handle.write("\n")
    return target


def write_telemetry_jsonl(path: str | Path, result: TelemetryResult) -> Path:
    """Escribe un JSON por sample original (GPS, ACCL o GYRO)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    creation_ns = _parse_creation_time(result.metadata.get("creation_time"))

    def utc_of(timestamp_s: float) -> int | None:
        if creation_ns is None:
            return None
        return creation_ns + int(round(timestamp_s * 1e9))

    rows: list[dict[str, Any]] = []
    for sample in result.gps_samples:
        rows.append(
            {
                "timestamp_s": sample.timestamp_s,
                "utc_ns": utc_of(sample.timestamp_s),
                "source": PositionSource.GOPRO_GPS.value,
                "kind": "gps",
                "gps": {
                    "lat": sample.lat,
                    "lon": sample.lon,
                    "alt_m": sample.alt_m,
                    "speed2d": sample.speed2d,
                    "speed3d": sample.speed3d,
                },
                "accel": None,
                "gyro": None,
                "quality": sample.quality(),
                "camera_utc": sample.camera_utc,
                "chunk_index": sample.chunk_index,
                "sample_index": sample.sample_index,
            }
        )
    for kind, motion_samples, source in (
        ("accel", result.accel_samples, AccelSource.GOPRO_GPMF.value),
        ("gyro", result.gyro_samples, GyroSource.GOPRO_GPMF.value),
    ):
        for motion in motion_samples:
            values = {"x": motion.x, "y": motion.y, "z": motion.z}
            rows.append(
                {
                    "timestamp_s": motion.timestamp_s,
                    "utc_ns": utc_of(motion.timestamp_s),
                    "source": source,
                    "kind": kind,
                    "gps": None,
                    "accel": values if kind == "accel" else None,
                    "gyro": values if kind == "gyro" else None,
                    "quality": None,
                    "chunk_index": motion.chunk_index,
                    "sample_index": motion.sample_index,
                }
            )

    rows.sort(key=lambda row: (row["timestamp_s"], row["kind"]))
    with target.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False))
            handle.write("\n")
    return target
