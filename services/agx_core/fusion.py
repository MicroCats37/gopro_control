"""Fusión temporal entre frames de vídeo y telemetría de la AGX.

Este módulo une tres fuentes que viven en relojes distintos:

* el timeline de frames del MP4 (PTS del contenedor y UTC derivado del
  anchor GNSS ``GPSU``),
* la telemetría persistida en InfluxDB (GNSS, IMU y vibración),
* los eventos del catálogo SQLite.

Reglas temporales (no negociables)
----------------------------------

1. El instante de un frame es ``frame_utc_ns``. **Nunca** se usa la hora de
   recepción de la AGX ni la de la NX como tiempo físico.
2. El ancla UTC es el GNSS (``GPSU``). El ``creation_time`` del MP4 solo se
   usa para detectar la zona horaria de la cámara y como fallback explícito
   de baja confianza; nunca se le suma una corrección hardcodeada.
3. Un frame sin telemetría **no se descarta**: se devuelve con
   ``available=false`` en el bloque que falte.
4. El GNSS se interpola solo si hay muestras válidas antes y después, son de
   la misma fuente y el hueco no supera ``GNSS_MAX_INTERPOLATION_GAP_MS``
   (2000 ms por defecto). Si no, se usa la muestra más cercana dentro de
   ``GNSS_NEAREST_MAX_MS``. Un fix inválido (por ejemplo un ZED-F9R en
   ``INITIALIZING``) no se convierte en ``dead_reckoning``.
5. Las ventanas de Influx son pequeñas y se filtran en el servidor:
   GNSS ±2 s, IMU ±50 ms y vibración ±500 ms.

Calidad
-------

La calidad del **frame** y la del **GNSS** son campos separados:

* ``frame.timestamp_quality``: ``high`` si el UTC viene de ``GPSU`` con
  residual p90 <= 25 ms y deriva <= 100 ppm; ``medium`` si el residual es
  <= 150 ms y la deriva <= 1000 ppm; ``low`` para ``creation_time`` o
  ``fps_fallback``; ``unavailable`` si no hay UTC.
* ``gnss.quality.level``: ``good`` (fix válido, fix_type >= 3, h_acc <= 5 m
  y hueco <= máximo), ``degraded`` (fix válido pero con peor precisión),
  ``invalid`` (hay muestra pero no es un fix utilizable) o ``unavailable``.

La calidad global de la fusión se calcula con una regla explícita en
:func:`fusion_quality` y se documenta en el README de la AGX.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import threading
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from services.agx_core.media_storage import resolve_media_path
from services.agx_core.session_store import EventStore
from services.agx_core.telemetry_store import InfluxStore
from services.telemetry.api import frames_path_for
from services.telemetry.extract import FfmpegError, probe_container

__all__ = [
    "DEFAULT_SETTINGS",
    "EVENT_MATCH_TOLERANCE_MS",
    "FrameOutOfRange",
    "FrameTimeline",
    "FrameTimelineUnavailable",
    "FusionSettings",
    "GNSS_MAX_INTERPOLATION_GAP_MS",
    "build_frame_context",
    "build_utc_context",
    "fuse_gnss",
    "fuse_imu",
    "fuse_latency",
    "fuse_vibration",
    "fusion_quality",
    "load_frame_timeline",
    "match_events",
]

#: Hueco máximo (ms) entre dos fixes para interpolar. Un hueco mayor se
#: resuelve con la muestra más cercana o queda ``unavailable``.
GNSS_MAX_INTERPOLATION_GAP_MS = 2000

#: Distancia máxima (ms) para aceptar una muestra GNSS aislada.
GNSS_NEAREST_MAX_MS = 2000

#: Tolerancia (ms) para asociar un evento temporal a un frame.
EVENT_MATCH_TOLERANCE_MS = 50

#: Ventanas de consulta a Influx (nunca se carga la sesión completa).
IMU_QUERY_WINDOW_MS = 50
VIBRATION_QUERY_WINDOW_MS = 500
LATENCY_QUERY_WINDOW_MS = 50

#: Un sidecar JSONL por debajo de este tamaño se carga completo en memoria.
#: Por encima se construye un índice de offsets y se lee un frame a demanda.
FULL_LOAD_MAX_BYTES = 8 * 1024 * 1024

_FRAME_CACHE_LIMIT = 32


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not str(value).strip():
        return int(default)
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return int(default)


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso_from_ns(value: int | None) -> str | None:
    if value is None:
        return None
    moment = datetime.fromtimestamp(value / 1e9, tz=timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def _rate(text: Any) -> float | None:
    if text is None:
        return None
    value = str(text)
    if "/" in value:
        numerator, denominator = value.split("/", 1)
        try:
            num, den = float(numerator), float(denominator)
        except ValueError:
            return None
        return num / den if den else None
    return _float(value)


@dataclass(frozen=True)
class FusionSettings:
    """Parámetros de fusión, configurables por variables de entorno."""

    gnss_max_interpolation_gap_ms: int = GNSS_MAX_INTERPOLATION_GAP_MS
    gnss_nearest_max_ms: int = GNSS_NEAREST_MAX_MS
    event_match_tolerance_ms: int = EVENT_MATCH_TOLERANCE_MS
    imu_query_window_ms: int = IMU_QUERY_WINDOW_MS
    vibration_query_window_ms: int = VIBRATION_QUERY_WINDOW_MS
    latency_query_window_ms: int = LATENCY_QUERY_WINDOW_MS
    imu_window_ms: int = 0
    vibration_window_ms: int = 0

    @classmethod
    def from_env(cls) -> "FusionSettings":
        return cls(
            gnss_max_interpolation_gap_ms=_env_int(
                "GNSS_MAX_INTERPOLATION_GAP_MS",
                GNSS_MAX_INTERPOLATION_GAP_MS,
            ),
            gnss_nearest_max_ms=_env_int(
                "GNSS_NEAREST_MAX_MS",
                GNSS_NEAREST_MAX_MS,
            ),
            event_match_tolerance_ms=_env_int(
                "EVENT_MATCH_TOLERANCE_MS",
                EVENT_MATCH_TOLERANCE_MS,
            ),
        )


DEFAULT_SETTINGS = FusionSettings()


class FrameTimelineUnavailable(RuntimeError):
    """El vídeo no tiene un timeline de frames utilizable."""


class FrameOutOfRange(IndexError):
    """``frame_index`` queda fuera del timeline."""

    def __init__(self, frame_index: int, frame_count: int):
        self.frame_index = frame_index
        self.frame_count = frame_count
        super().__init__(
            "frame_index %d fuera de rango: el timeline tiene %d frames"
            % (frame_index, frame_count)
        )


# ---------------------------------------------------------------------------
# Timeline de frames
# ---------------------------------------------------------------------------


@dataclass
class _SidecarIndex:
    """Índice de offsets de un JSONL grande (no guarda los frames en RAM)."""

    path: Path
    offsets: list[int] = field(default_factory=list)
    lengths: list[int] = field(default_factory=list)
    utc_ns: list[int | None] = field(default_factory=list)
    time_s: list[float | None] = field(default_factory=list)

    def frame(self, index: int) -> dict[str, Any]:
        with self.path.open("rb") as handle:
            handle.seek(self.offsets[index])
            line = handle.read(self.lengths[index])
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}


class FrameTimeline:
    """Timeline de frames de un vídeo, persistido o derivado del contenedor.

    Modos
    -----
    ``sidecar``
        Se usa ``<video>.frames.jsonl`` generado por
        ``services.telemetry.pipeline``. Es la fuente de verdad: conserva el
        PTS real de cada frame y el UTC anclado al GNSS.
    ``fps_fallback``
        Sin sidecar se usa ``duration_s``/``fps`` del catálogo (o ffprobe) y
        ``start_utc_ns``. La confianza es ``low`` y el origen se declara
        ``fps_fallback``: nunca se presenta como si fuera GNSS.
    """

    def __init__(
        self,
        *,
        video_id: str | None,
        video_path: Path,
        frame_count: int,
        source: str,
        fps_nominal: float | None,
        fps_measured: float | None,
        alignment: dict[str, Any] | None,
        raw_creation_time_ns: int | None,
        frames: list[dict[str, Any]] | None = None,
        sidecar: _SidecarIndex | None = None,
        fallback_time_s: list[float] | None = None,
        fallback_utc_ns: list[int | None] | None = None,
    ):
        self.video_id = video_id
        self.video_path = video_path
        self.frame_count = frame_count
        self.source = source
        self.fps_nominal = fps_nominal
        self.fps_measured = fps_measured
        self.alignment = alignment or {}
        self.raw_creation_time_ns = raw_creation_time_ns
        self._frames = frames
        self._sidecar = sidecar
        self._fallback_time_s = fallback_time_s or []
        self._fallback_utc_ns = fallback_utc_ns or []

        if frames is not None:
            self._utc = [self._frame_utc(item) for item in frames]
            self._time = [_float(item.get("pts_time_s")) for item in frames]
        elif sidecar is not None:
            self._utc = list(sidecar.utc_ns)
            self._time = list(sidecar.time_s)
        else:
            self._utc = list(self._fallback_utc_ns)
            self._time = list(self._fallback_time_s)

        self._utc_pairs: list[tuple[int, int]] = sorted(
            (int(value), index)
            for index, value in enumerate(self._utc)
            if value is not None
        )
        self._utc_values: list[int] = [pair[0] for pair in self._utc_pairs]

        if self.fps_measured is None:
            measured = self._measured_fps()
            if measured is not None:
                self.fps_measured = measured

    # -- construcción ---------------------------------------------------
    @classmethod
    def from_video(cls, video_row: dict[str, Any]) -> "FrameTimeline":
        relative_path = video_row.get("relative_path")
        if not relative_path:
            raise FrameTimelineUnavailable("el video no tiene relative_path")
        try:
            video_path = resolve_media_path(str(relative_path))
        except ValueError as exc:
            raise FrameTimelineUnavailable(str(exc)) from exc

        frames_path = frames_path_for(video_path)
        alignment: dict[str, Any] | None = None
        frames: list[dict[str, Any]] | None = None
        sidecar: _SidecarIndex | None = None
        source = "sidecar"

        if frames_path.is_file() and frames_path.stat().st_size > 0:
            alignment = _read_first_alignment(frames_path)
            try:
                if frames_path.stat().st_size <= FULL_LOAD_MAX_BYTES:
                    frames = _load_jsonl(frames_path)
                    if not frames:
                        frames = None
                else:
                    sidecar = _build_sidecar_index(frames_path, alignment)
                    if sidecar is not None and not sidecar.offsets:
                        sidecar = None
            except (OSError, ValueError):
                frames = None
                sidecar = None

        if frames is None and sidecar is None:
            source = "fps_fallback"
            fallback = _fallback_frames(video_row, video_path)
            if fallback is None:
                raise FrameTimelineUnavailable(
                    "el video no tiene sidecar de frames ni metadatos de "
                    "duración/fps para construir un timeline"
                )
            frame_count, fps_nominal, times, utc_values = fallback
            return cls(
                video_id=video_row.get("video_id"),
                video_path=video_path,
                frame_count=frame_count,
                source=source,
                fps_nominal=fps_nominal,
                fps_measured=fps_nominal,
                alignment=None,
                raw_creation_time_ns=_int(video_row.get("start_utc_ns")),
                fallback_time_s=times,
                fallback_utc_ns=utc_values,
            )

        frame_count = len(frames) if frames is not None else len(sidecar.offsets)
        video_metadata = (alignment or {}).get("video_metadata") or {}
        fps_nominal = (
            _float(video_row.get("fps"))
            or _rate(video_metadata.get("avg_frame_rate"))
            or _rate(video_metadata.get("r_frame_rate"))
        )
        return cls(
            video_id=video_row.get("video_id"),
            video_path=video_path,
            frame_count=frame_count,
            source=source,
            fps_nominal=fps_nominal,
            fps_measured=None,
            alignment=alignment,
            raw_creation_time_ns=_int(video_row.get("start_utc_ns")),
            frames=frames,
            sidecar=sidecar,
        )

    # -- acceso ---------------------------------------------------------
    def frame(self, index: int) -> dict[str, Any]:
        self.check_bounds(index)
        if self._frames is not None:
            return self._frames[index]
        if self._sidecar is not None:
            return self._sidecar.frame(index)
        fps = self.fps_nominal or 30.0
        return {
            "frame_index": index,
            "pts": None,
            "pts_time_s": self._fallback_time_s[index],
            "dts_time_s": None,
            "duration_s": 1.0 / fps if fps else None,
            "utc_ns": self._fallback_utc_ns[index],
            "position": _empty_position(),
            "position_context": {},
            "accel": {},
            "gyro": {},
        }

    def check_bounds(self, index: int) -> None:
        if index < 0 or index >= self.frame_count:
            raise FrameOutOfRange(index, self.frame_count)

    def utc_at(self, index: int) -> int | None:
        self.check_bounds(index)
        if index < len(self._utc):
            return self._utc[index]
        return None

    def time_at(self, index: int) -> float | None:
        self.check_bounds(index)
        if index < len(self._time):
            return self._time[index]
        return None

    def frame_at_utc(self, utc_ns: int) -> dict[str, Any] | None:
        """Frame más cercano a ``utc_ns`` y su delta (``utc - frame_utc``)."""
        pairs = self._utc_pairs
        if not pairs:
            return None
        position = bisect_left(self._utc_values, utc_ns)
        candidates: list[tuple[int, int]] = []
        if position > 0:
            candidates.append(pairs[position - 1])
        if position < len(pairs):
            candidates.append(pairs[position])
        if not candidates:
            return None
        frame_utc, frame_index = min(
            candidates,
            key=lambda item: abs(int(item[0]) - utc_ns),
        )
        timing = self.frame_timing(frame_index)
        return {
            "frame_index": frame_index,
            "frame_utc_ns": frame_utc,
            "delta_ns": int(utc_ns) - int(frame_utc),
            "confidence": timing["timestamp_quality"],
            "timestamp_source": timing["timestamp_source"],
        }

    def frames_in_range(self, from_ns: int, to_ns: int) -> list[int]:
        if from_ns > to_ns or not self._utc_values:
            return []
        left = bisect_left(self._utc_values, from_ns)
        right = bisect_right(self._utc_values, to_ns)
        return sorted(index for _, index in self._utc_pairs[left:right])

    def coverage(self) -> tuple[int | None, int | None]:
        if not self._utc_values:
            return None, None
        return self._utc_values[0], self._utc_values[-1]

    # -- modelo de tiempo ----------------------------------------------
    def frame_timing(self, index: int) -> dict[str, Any]:
        self.check_bounds(index)
        frame = self.frame(index)
        alignment = frame.get("time_alignment")
        if isinstance(alignment, dict) and alignment:
            # El bloque por frame no incluye todos los metadatos del modelo
            # (p90, drift, etc.); se completa con el bloque global del sidecar.
            merged = dict(self.alignment)
            merged.update(alignment)
            alignment = merged
        else:
            alignment = self.alignment
        utc_ns = self.utc_at(index)
        return _timing_payload(
            alignment=alignment,
            utc_ns=utc_ns,
            source=self.source,
            raw_creation_time_ns=self.raw_creation_time_ns,
        )

    def frame_payload(
        self,
        index: int,
        video_row: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        frame = self.frame(index)
        timing = self.frame_timing(index)
        row = video_row or {}
        payload = {
            "video_id": row.get("video_id") or self.video_id,
            "camera_id": row.get("camera_id"),
            "frame_index": index,
            "frame_pts": _int(frame.get("pts")),
            "frame_time_s": _float(frame.get("pts_time_s")),
            "frame_utc_ns": timing["utc_ns"],
            "frame_utc": _iso_from_ns(timing["utc_ns"]),
            "timestamp_source": timing["timestamp_source"],
            "timestamp_quality": timing["timestamp_quality"],
            "timing_model": timing["timing_model"],
            "fps_nominal": self.fps_nominal,
            "fps_measured": self.fps_measured,
            "frame_count": self.frame_count,
            "raw_creation_time_ns": timing["raw_creation_time_ns"],
            "raw_creation_time": _iso_from_ns(timing["raw_creation_time_ns"]),
            "inferred_correction_s": timing["inferred_correction_s"],
            "timezone_correction_s": timing["timezone_correction_s"],
            "clock_residual_s": timing["clock_residual_s"],
            "gnss_anchor_utc_ns": timing["gnss_anchor_utc_ns"],
            "gnss_anchor_utc": _iso_from_ns(timing["gnss_anchor_utc_ns"]),
            "residual_p90_ms": timing["residual_p90_ms"],
            "drift_ppm": timing["drift_ppm"],
            "quality_rule": timing["quality_rule"],
            "gopro_gpmf": {
                "position": frame.get("position") or _empty_position(),
                "position_context": frame.get("position_context") or {},
                "accel": frame.get("accel") or {},
                "gyro": frame.get("gyro") or {},
            },
        }
        return payload

    # -- utilidades -----------------------------------------------------
    def _frame_utc(self, frame: dict[str, Any]) -> int | None:
        value = _int(frame.get("utc_ns"))
        if value is not None:
            return value
        anchor = _int(self.alignment.get("video_start_utc_ns"))
        moment = _float(frame.get("pts_time_s"))
        if anchor is None or moment is None:
            return None
        return anchor + int(round(moment * 1e9))

    def _measured_fps(self) -> float | None:
        times = [value for value in self._time if value is not None]
        if len(times) < 2:
            return None
        span = times[-1] - times[0]
        if span <= 0:
            return None
        return (len(times) - 1) / span


# ---------------------------------------------------------------------------
# Carga de sidecars y fallback
# ---------------------------------------------------------------------------


def _read_first_alignment(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    return None
                block = value.get("time_alignment")
                return block if isinstance(block, dict) else None
    except (OSError, ValueError):
        return None
    return None


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            value = json.loads(line)
            if isinstance(value, dict):
                frames.append(value)
    return frames


def _build_sidecar_index(
    path: Path,
    alignment: dict[str, Any] | None,
) -> _SidecarIndex | None:
    index = _SidecarIndex(path=path)
    anchor = _int((alignment or {}).get("video_start_utc_ns"))
    with path.open("rb") as handle:
        offset = 0
        while True:
            line = handle.readline()
            if not line:
                break
            length = len(line)
            if line.strip():
                try:
                    value = json.loads(line)
                except (TypeError, ValueError):
                    value = {}
                utc_ns = _int(value.get("utc_ns")) if isinstance(value, dict) else None
                time_s = _float(value.get("pts_time_s")) if isinstance(value, dict) else None
                if utc_ns is None and anchor is not None and time_s is not None:
                    utc_ns = anchor + int(round(time_s * 1e9))
                index.offsets.append(offset)
                index.lengths.append(length)
                index.utc_ns.append(utc_ns)
                index.time_s.append(time_s)
            offset += length
    return index


def _fallback_frames(
    video_row: dict[str, Any],
    video_path: Path,
) -> tuple[int, float | None, list[float], list[int | None]] | None:
    duration = _float(video_row.get("duration_s"))
    fps = _float(video_row.get("fps"))
    nb_frames = None
    if duration is None or fps is None or nb_frames is None:
        try:
            container = probe_container(video_path)
        except (FfmpegError, OSError, ValueError, TypeError):
            container = {}
        streams = container.get("streams", []) or []
        video_stream = next(
            (stream for stream in streams if stream.get("codec_type") == "video"),
            {},
        )
        container_format = container.get("format", {}) or {}
        if duration is None:
            duration = _float(container_format.get("duration"))
        if duration is None:
            duration = _float(video_stream.get("duration"))
        if fps is None:
            fps = _rate(video_stream.get("avg_frame_rate")) or _rate(
                video_stream.get("r_frame_rate")
            )
        nb_frames = _int(video_stream.get("nb_frames"))

    if fps is None or fps <= 0:
        return None

    if nb_frames is not None and nb_frames > 0:
        frame_count = nb_frames
    elif duration is not None and duration > 0:
        frame_count = max(1, int(round(duration * fps)))
    else:
        return None

    start_ns = _int(video_row.get("start_utc_ns"))
    times = [index / fps for index in range(frame_count)]
    utc_values = [
        start_ns + int(round(moment * 1e9)) if start_ns is not None else None
        for moment in times
    ]
    return frame_count, fps, times, utc_values


# Cache en proceso: la clave incluye mtime/tamaño para invalidar al reprocesar.
_CACHE: dict[tuple[Any, ...], FrameTimeline] = {}
_CACHE_ORDER: list[tuple[Any, ...]] = []
_CACHE_LOCK = threading.Lock()


def _timeline_cache_key(video_row: dict[str, Any], video_path: Path) -> tuple[Any, ...]:
    frames_path = frames_path_for(video_path)
    frames_stat = None
    if frames_path.is_file():
        stat = frames_path.stat()
        frames_stat = (stat.st_mtime_ns, stat.st_size)
    video_stat = None
    if video_path.is_file():
        stat = video_path.stat()
        video_stat = (stat.st_mtime_ns, stat.st_size)
    return (
        video_row.get("video_id"),
        str(video_path),
        frames_stat,
        video_stat,
        _int(video_row.get("start_utc_ns")),
        _float(video_row.get("duration_s")),
        _float(video_row.get("fps")),
    )


def load_frame_timeline(video_row: dict[str, Any]) -> FrameTimeline:
    """Carga (con cache) el timeline de un vídeo del catálogo."""
    try:
        video_path = resolve_media_path(str(video_row.get("relative_path")))
    except ValueError as exc:
        raise FrameTimelineUnavailable(str(exc)) from exc
    key = _timeline_cache_key(video_row, video_path)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return cached

    timeline = FrameTimeline.from_video(video_row)
    with _CACHE_LOCK:
        _CACHE[key] = timeline
        _CACHE_ORDER.append(key)
        while len(_CACHE_ORDER) > _FRAME_CACHE_LIMIT:
            oldest = _CACHE_ORDER.pop(0)
            _CACHE.pop(oldest, None)
    return timeline


# ---------------------------------------------------------------------------
# Modelo de tiempo del frame
# ---------------------------------------------------------------------------

_TIMESTAMP_SOURCE_MAP = {
    "gpsu_gnss_anchor": "gpmf_gpsu_anchor",
    "creation_time_fallback": "creation_time_fallback",
    "unavailable": "unavailable",
}


def _timing_payload(
    *,
    alignment: dict[str, Any],
    utc_ns: int | None,
    source: str,
    raw_creation_time_ns: int | None,
) -> dict[str, Any]:
    if source == "fps_fallback":
        timestamp_source = "fps_fallback"
        timing_model = "fps_fallback"
    else:
        origin_method = str(alignment.get("time_origin_method") or "")
        timestamp_source = _TIMESTAMP_SOURCE_MAP.get(
            origin_method,
            "sidecar_alignment" if alignment else "unavailable",
        )
        timing_model = str(alignment.get("method") or timestamp_source)

    origin_confidence = str(alignment.get("time_origin_confidence") or "low")
    residual_p90 = _float(alignment.get("gpsu_residual_p90_ms"))
    drift_ppm = _float(alignment.get("gpmf_to_video_drift_ppm"))
    quality = _timing_quality(
        timestamp_source=timestamp_source,
        origin_confidence=origin_confidence,
        residual_p90_ms=residual_p90,
        drift_ppm=drift_ppm,
        has_utc=utc_ns is not None,
    )
    clock_residual_ns = _int(alignment.get("clock_residual_ns"))
    return {
        "utc_ns": utc_ns,
        "timestamp_source": timestamp_source,
        "timestamp_quality": quality,
        "timing_model": timing_model,
        "raw_creation_time_ns": raw_creation_time_ns,
        "inferred_correction_s": _float(alignment.get("utc_offset_raw_s")),
        "timezone_correction_s": _float(alignment.get("utc_offset_applied_s")),
        "clock_residual_s": (
            clock_residual_ns / 1e9 if clock_residual_ns is not None else None
        ),
        "gnss_anchor_utc_ns": _int(alignment.get("video_start_utc_ns")),
        "residual_p90_ms": residual_p90,
        "drift_ppm": drift_ppm,
        "quality_rule": (
            "high = GPSU + origin high + residual_p90<=25ms + drift<=5000ppm; "
            "medium = GPSU + origin high/medium + residual_p90<=150ms + "
            "drift<=5000ppm; low = creation_time/fps_fallback or worse "
            "residual/drift; unavailable = sin UTC"
        ),
    }


def _timing_quality(
    *,
    timestamp_source: str,
    origin_confidence: str,
    residual_p90_ms: float | None,
    drift_ppm: float | None,
    has_utc: bool,
) -> str:
    if not has_utc:
        return "unavailable"
    if timestamp_source in ("fps_fallback", "creation_time_fallback"):
        return "low"
    if timestamp_source == "unavailable":
        return "unavailable"
    if timestamp_source != "gpmf_gpsu_anchor":
        return "low"
    residual_ok = residual_p90_ms is None or residual_p90_ms <= 25.0
    drift_ok = drift_ppm is None or abs(drift_ppm) <= 5000.0
    if origin_confidence == "high" and residual_ok and drift_ok:
        return "high"
    residual_medium = residual_p90_ms is None or residual_p90_ms <= 150.0
    if (
        origin_confidence in ("high", "medium")
        and residual_medium
        and drift_ok
    ):
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# GNSS
# ---------------------------------------------------------------------------

_POSITION_SOURCES = {
    "zed_f9r": "zed_f9r_gnss",
    "zed_f9r_gnss": "zed_f9r_gnss",
    "zed_gnss": "zed_f9r_gnss",
    "neo_m8p": "neo_m8p_backup",
    "neo_m8p_backup": "neo_m8p_backup",
    "neo_gnss": "neo_m8p_backup",
    "dead_reckoning": "dead_reckoning",
    "inertial_estimate": "inertial_estimate",
    "gopro_gps": "gopro_gps",
    "unavailable": "unavailable",
}

_TIMESTAMP_SOURCES = {
    "system",
    "agx_synced_system",
    "system_holdover",
    "gnss",
    "zed_gnss",
    "neo_gnss",
    "unknown",
}


def _empty_position() -> dict[str, Any]:
    return {
        "lat": None,
        "lon": None,
        "alt_m": None,
        "speed_mps": None,
        "heading_deg": None,
        "source": "unavailable",
        "method": "unavailable",
        "quality": None,
    }


def _normalise_gnss(item: dict[str, Any]) -> dict[str, Any]:
    tags = item.get("tags") if isinstance(item.get("tags"), dict) else {}
    fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}

    source_raw = tags.get("source")
    timestamp_source = tags.get("timestamp_source")
    session_id = tags.get("session_id")

    # Compatibilidad con escrituras antiguas que dejaron el origen de
    # posición en el tag ``session_id`` y el origen del reloj en ``source``.
    if (
        isinstance(source_raw, str)
        and source_raw in _TIMESTAMP_SOURCES
        and isinstance(session_id, str)
        and session_id in _POSITION_SOURCES
    ):
        timestamp_source = source_raw
        source_raw = session_id
        session_id = None

    if isinstance(source_raw, str) and source_raw in _POSITION_SOURCES:
        source = _POSITION_SOURCES[source_raw]
    elif isinstance(timestamp_source, str) and timestamp_source in _POSITION_SOURCES:
        source = _POSITION_SOURCES[timestamp_source]
    elif source_raw:
        source = str(source_raw)
    else:
        source = "unavailable"

    valid_raw = fields.get("valid")
    valid = bool(valid_raw) if valid_raw is not None else (
        fields.get("lat") is not None and fields.get("lon") is not None
    )
    fix_type = _int(fields.get("fix_type"))
    return {
        "utc_ns": _int(item.get("source_utc_ns")),
        "lat": _float(fields.get("lat")),
        "lon": _float(fields.get("lon")),
        "alt_m": _float(fields.get("alt_m")),
        "speed_mps": _float(fields.get("speed_mps")),
        "heading_deg": _float(fields.get("heading_deg")),
        "source": source,
        "source_raw": str(source_raw) if source_raw else None,
        "timestamp_source": (
            str(timestamp_source) if timestamp_source else None
        ),
        "method": tags.get("method"),
        "session_id": session_id,
        "quality": {
            "valid": valid,
            "gnss_fix_ok": bool(valid),
            "fix_type": fix_type,
            "num_sv": _int(fields.get("num_sv")),
            "h_acc_m": _float(fields.get("h_acc_m")),
            "v_acc_m": _float(fields.get("v_acc_m")),
            "hdop": _float(fields.get("hdop")),
        },
    }


def _gnss_sample_payload(sample: dict[str, Any] | None) -> dict[str, Any] | None:
    if sample is None:
        return None
    return {
        "utc_ns": sample["utc_ns"],
        "utc": _iso_from_ns(sample["utc_ns"]),
        "lat": sample["lat"],
        "lon": sample["lon"],
        "alt_m": sample["alt_m"],
        "speed_mps": sample["speed_mps"],
        "heading_deg": sample["heading_deg"],
        "source": sample["source"],
        "timestamp_source": sample["timestamp_source"],
        "quality": dict(sample["quality"]),
    }


def _usable_fix(sample: dict[str, Any]) -> bool:
    return (
        sample.get("lat") is not None
        and sample.get("lon") is not None
        and bool(sample.get("quality", {}).get("valid"))
    )


def _interpolate_angle(first: float, second: float, ratio: float) -> float:
    difference = ((second - first + 180.0) % 360.0) - 180.0
    return (first + ratio * difference) % 360.0


def _gnss_quality(
    *,
    available: bool,
    reason: str | None,
    samples: Sequence[dict[str, Any]],
    gap_ms: float | None,
    max_gap_ms: int,
) -> dict[str, Any]:
    if not samples:
        return {
            "level": "unavailable",
            "valid": False,
            "gnss_fix_ok": False,
            "fix_type": None,
            "num_sv": None,
            "h_acc_m": None,
            "v_acc_m": None,
            "hdop": None,
            "gap_ms": gap_ms,
            "reason": reason or "no_samples",
        }
    qualities = [sample["quality"] for sample in samples]
    valid = all(bool(quality.get("valid")) for quality in qualities)
    fix_types = [
        quality["fix_type"]
        for quality in qualities
        if quality.get("fix_type") is not None
    ]
    fix_type = min(fix_types) if fix_types else None
    sv_values = [
        quality["num_sv"]
        for quality in qualities
        if quality.get("num_sv") is not None
    ]
    hacc_values = [
        quality["h_acc_m"]
        for quality in qualities
        if quality.get("h_acc_m") is not None
    ]
    h_acc = max(hacc_values) if hacc_values else None
    any_valid = any(bool(quality.get("valid")) for quality in qualities)
    if reason in ("no_frame_utc", "no_samples"):
        level = "unavailable"
    elif reason == "invalid_fix" and not any_valid:
        level = "invalid"
    elif not available:
        level = "degraded" if any_valid else "invalid"
    elif valid and (fix_type is None or fix_type >= 3) and (
        h_acc is None or h_acc <= 5.0
    ) and (gap_ms is None or gap_ms <= max_gap_ms):
        level = "good"
    else:
        level = "degraded"
    return {
        "level": level,
        "valid": valid,
        "gnss_fix_ok": valid,
        "fix_type": fix_type,
        "num_sv": min(sv_values) if sv_values else None,
        "h_acc_m": h_acc,
        "v_acc_m": _max_optional(
            [quality.get("v_acc_m") for quality in qualities]
        ),
        "hdop": _max_optional([quality.get("hdop") for quality in qualities]),
        "gap_ms": gap_ms,
        "reason": reason,
    }


def _max_optional(values: Iterable[Any]) -> float | None:
    numbers = [value for value in (_float(item) for item in values) if value is not None]
    return max(numbers) if numbers else None


def fuse_gnss(
    frame_utc_ns: int | None,
    items: Sequence[dict[str, Any]],
    settings: FusionSettings | None = None,
) -> dict[str, Any]:
    """Fusiona un frame con la ventana GNSS ya descargada de Influx."""
    settings = settings or DEFAULT_SETTINGS
    samples = sorted(
        (
            sample
            for sample in (
                _normalise_gnss(item) for item in items if isinstance(item, dict)
            )
            if sample["utc_ns"] is not None
        ),
        key=lambda sample: sample["utc_ns"],
    )
    max_gap_ns = int(settings.gnss_max_interpolation_gap_ms) * 1_000_000
    nearest_ns = int(settings.gnss_nearest_max_ms) * 1_000_000

    if frame_utc_ns is None:
        return {
            "available": False,
            "reason": "no_frame_utc",
            "source": "unavailable",
            "method": "unavailable",
            "lat": None,
            "lon": None,
            "alt_m": None,
            "speed_mps": None,
            "heading_deg": None,
            "interpolation_fraction": None,
            "before_utc_ns": None,
            "after_utc_ns": None,
            "age_before_ms": None,
            "age_after_ms": None,
            "gap_ms": None,
            "delta_ms": None,
            "before": None,
            "after": None,
            "quality": _gnss_quality(
                available=False,
                reason="no_frame_utc",
                samples=samples,
                gap_ms=None,
                max_gap_ms=settings.gnss_max_interpolation_gap_ms,
            ),
            "sample_count": len(samples),
        }

    if not samples:
        return {
            "available": False,
            "reason": "no_samples",
            "source": "unavailable",
            "method": "unavailable",
            "lat": None,
            "lon": None,
            "alt_m": None,
            "speed_mps": None,
            "heading_deg": None,
            "interpolation_fraction": None,
            "before_utc_ns": None,
            "after_utc_ns": None,
            "age_before_ms": None,
            "age_after_ms": None,
            "gap_ms": None,
            "delta_ms": None,
            "before": None,
            "after": None,
            "quality": _gnss_quality(
                available=False,
                reason="no_samples",
                samples=samples,
                gap_ms=None,
                max_gap_ms=settings.gnss_max_interpolation_gap_ms,
            ),
            "sample_count": 0,
        }

    times = [sample["utc_ns"] for sample in samples]
    position = bisect_left(times, frame_utc_ns)
    before = samples[position - 1] if position > 0 else None
    after = samples[position] if position < len(samples) else None

    before_payload = _gnss_sample_payload(before)
    after_payload = _gnss_sample_payload(after)

    before_utc = before["utc_ns"] if before else None
    after_utc = after["utc_ns"] if after else None
    age_before = (
        (frame_utc_ns - before_utc) / 1e6 if before_utc is not None else None
    )
    age_after = (
        (after_utc - frame_utc_ns) / 1e6 if after_utc is not None else None
    )
    gap_ns = (
        after_utc - before_utc
        if before_utc is not None and after_utc is not None
        else None
    )

    candidates = [sample for sample in (before, after) if sample is not None]
    nearest = min(candidates, key=lambda sample: abs(sample["utc_ns"] - frame_utc_ns))
    nearest_delta = frame_utc_ns - nearest["utc_ns"]
    usable_candidates = [sample for sample in candidates if _usable_fix(sample)]
    nearest_usable = (
        min(
            usable_candidates,
            key=lambda sample: abs(sample["utc_ns"] - frame_utc_ns),
        )
        if usable_candidates
        else None
    )

    selected: dict[str, Any] | None = None
    method = "unavailable"
    reason: str | None = None
    interpolation_fraction: float | None = None
    source = "unavailable"
    quality_samples: list[dict[str, Any]] = []

    if (
        after is not None
        and after["utc_ns"] == frame_utc_ns
        and _usable_fix(after)
    ):
        selected = after
        method = "nearest"
        source = after["source"]
        quality_samples = [after]
    elif (
        before is not None
        and after is not None
        and gap_ns is not None
        and 0 <= gap_ns <= max_gap_ns
        and _usable_fix(before)
        and _usable_fix(after)
        and before["source"] == after["source"]
    ):
        interpolation_fraction = (
            0.0 if gap_ns == 0 else (frame_utc_ns - before["utc_ns"]) / gap_ns
        )
        interpolation_fraction = min(max(interpolation_fraction, 0.0), 1.0)
        selected = {
            "utc_ns": frame_utc_ns,
            "lat": _lerp(before["lat"], after["lat"], interpolation_fraction),
            "lon": _lerp(before["lon"], after["lon"], interpolation_fraction),
            "alt_m": _lerp_optional(
                before["alt_m"], after["alt_m"], interpolation_fraction
            ),
            "speed_mps": _lerp_optional(
                before["speed_mps"], after["speed_mps"], interpolation_fraction
            ),
            "heading_deg": _interpolate_heading(
                before["heading_deg"],
                after["heading_deg"],
                interpolation_fraction,
            ),
            "source": before["source"],
        }
        method = "interpolated"
        source = before["source"]
        quality_samples = [before, after]
    elif nearest_usable is not None and abs(
        frame_utc_ns - nearest_usable["utc_ns"]
    ) <= nearest_ns:
        selected = nearest_usable
        method = "nearest"
        source = nearest_usable["source"]
        quality_samples = [nearest_usable]
    else:
        reason = (
            "invalid_fix" if nearest_usable is None else "outside_window"
        )
        quality_samples = candidates

    available = selected is not None
    quality = _gnss_quality(
        available=available,
        reason=reason,
        samples=quality_samples,
        gap_ms=(gap_ns / 1e6) if gap_ns is not None else abs(nearest_delta) / 1e6,
        max_gap_ms=settings.gnss_max_interpolation_gap_ms,
    )
    return {
        "available": available,
        "reason": reason,
        "source": (
            source
            if available
            else ("unavailable" if not quality_samples else nearest["source"])
        ),
        "method": method,
        "lat": selected["lat"] if selected else None,
        "lon": selected["lon"] if selected else None,
        "alt_m": selected["alt_m"] if selected else None,
        "speed_mps": selected["speed_mps"] if selected else None,
        "heading_deg": selected["heading_deg"] if selected else None,
        "interpolation_fraction": interpolation_fraction,
        "before_utc_ns": before_utc,
        "after_utc_ns": after_utc,
        "age_before_ms": age_before,
        "age_after_ms": age_after,
        "gap_ms": quality["gap_ms"],
        "delta_ms": (
            0.0 if method == "interpolated" else nearest_delta / 1e6
        ),
        "before": before_payload,
        "after": after_payload,
        "quality": quality,
        "sample_count": len(samples),
    }


def _lerp(first: float, second: float, ratio: float) -> float:
    return first + ratio * (second - first)


def _lerp_optional(
    first: float | None,
    second: float | None,
    ratio: float,
) -> float | None:
    if first is None or second is None:
        return None
    return _lerp(first, second, ratio)


def _interpolate_heading(
    first: float | None,
    second: float | None,
    ratio: float,
) -> float | None:
    if first is None or second is None:
        return None
    return _interpolate_angle(first, second, ratio)


# ---------------------------------------------------------------------------
# IMU, vibración y latencia
# ---------------------------------------------------------------------------


def _normalise_imu(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}
    accel = {
        "x": _float(fields.get("accel_x")),
        "y": _float(fields.get("accel_y")),
        "z": _float(fields.get("accel_z")),
    }
    gyro = {
        "x": _float(fields.get("gyro_x")),
        "y": _float(fields.get("gyro_y")),
        "z": _float(fields.get("gyro_z")),
    }
    tags = item.get("tags") if isinstance(item.get("tags"), dict) else {}
    return {
        "utc_ns": _int(item.get("source_utc_ns")),
        "accel_mps2": accel,
        "gyro_dps": gyro,
        "accel_z_g": _float(fields.get("accel_z_g")),
        "temperature_c": _float(fields.get("temperature_c")),
        "sensor": tags.get("sensor") or "icm20948",
    }


def _magnitude(values: Sequence[float | None]) -> float | None:
    if any(value is None for value in values):
        return None
    return math.sqrt(sum(float(value) ** 2 for value in values))


def _rms(values: Sequence[float | None]) -> float | None:
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return None
    return math.sqrt(sum(value * value for value in numbers) / len(numbers))


def fuse_imu(
    frame_utc_ns: int | None,
    items: Sequence[dict[str, Any]],
    *,
    window_ms: int = 0,
    query_window_ms: int = IMU_QUERY_WINDOW_MS,
) -> dict[str, Any]:
    """Fusiona el frame con la ventana IMU (nearest + agregado opcional)."""
    samples = sorted(
        (
            sample
            for sample in (
                _normalise_imu(item) for item in items if isinstance(item, dict)
            )
            if sample["utc_ns"] is not None
        ),
        key=lambda sample: sample["utc_ns"],
    )
    empty = {
        "available": False,
        "source": "icm20948",
        "window_ms": int(window_ms),
        "query_window_ms": int(query_window_ms),
        "nearest_sample": None,
        "delta_ms": None,
        "count": 0,
        "accel_rms": None,
        "gyro_rms": None,
        "samples": [],
        "window_start_utc_ns": None,
        "window_end_utc_ns": None,
    }
    if frame_utc_ns is None:
        empty["reason"] = "no_frame_utc"
        return empty
    if not samples:
        empty["reason"] = "no_samples_in_window"
        return empty

    nearest = min(samples, key=lambda sample: abs(sample["utc_ns"] - frame_utc_ns))
    delta_ns = frame_utc_ns - nearest["utc_ns"]
    if abs(delta_ns) > int(query_window_ms) * 1_000_000:
        empty["reason"] = "nearest_outside_window"
        empty["delta_ms"] = delta_ns / 1e6
        return empty

    if window_ms > 0:
        selected = [
            sample
            for sample in samples
            if abs(sample["utc_ns"] - frame_utc_ns)
            <= int(window_ms) * 1_000_000
        ]
    else:
        selected = [nearest]
    if not selected:
        selected = [nearest]

    accel_rms = _rms(
        [
            _magnitude(
                [
                    sample["accel_mps2"].get("x"),
                    sample["accel_mps2"].get("y"),
                    sample["accel_mps2"].get("z"),
                ]
            )
            for sample in selected
        ]
    )
    gyro_rms = _rms(
        [
            _magnitude(
                [
                    sample["gyro_dps"].get("x"),
                    sample["gyro_dps"].get("y"),
                    sample["gyro_dps"].get("z"),
                ]
            )
            for sample in selected
        ]
    )
    limited = sorted(selected, key=lambda sample: abs(sample["utc_ns"] - frame_utc_ns))[:8]
    payload_samples = [
        {
            "utc_ns": sample["utc_ns"],
            "utc": _iso_from_ns(sample["utc_ns"]),
            "delta_ms": (frame_utc_ns - sample["utc_ns"]) / 1e6,
            "accel_mps2": dict(sample["accel_mps2"]),
            "gyro_dps": dict(sample["gyro_dps"]),
        }
        for sample in sorted(limited, key=lambda sample: sample["utc_ns"])
    ]
    return {
        "available": True,
        "reason": None,
        "source": str(nearest.get("sensor") or "icm20948"),
        "window_ms": int(window_ms),
        "query_window_ms": int(query_window_ms),
        "nearest_sample": {
            "utc_ns": nearest["utc_ns"],
            "utc": _iso_from_ns(nearest["utc_ns"]),
            "delta_ms": delta_ns / 1e6,
            "accel_mps2": dict(nearest["accel_mps2"]),
            "gyro_dps": dict(nearest["gyro_dps"]),
            "temperature_c": nearest["temperature_c"],
        },
        "delta_ms": delta_ns / 1e6,
        "count": len(selected),
        "accel_rms": accel_rms,
        "gyro_rms": gyro_rms,
        "samples": payload_samples,
        "window_start_utc_ns": (
            min(sample["utc_ns"] for sample in selected) if window_ms > 0 else None
        ),
        "window_end_utc_ns": (
            max(sample["utc_ns"] for sample in selected) if window_ms > 0 else None
        ),
    }


def _normalise_vibration(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}
    tags = item.get("tags") if isinstance(item.get("tags"), dict) else {}
    return {
        "utc_ns": _int(item.get("source_utc_ns")),
        "rms": _float(fields.get("accel_z_rms")),
        "mean": _float(fields.get("accel_z_mean")),
        "peak": _float(fields.get("accel_z_peak")),
        "peak_to_peak": _float(fields.get("accel_z_peak_to_peak")),
        "window_samples": _int(fields.get("window_samples")),
        "window_s": _float(fields.get("window_s")),
        "sensor": tags.get("sensor") or "icm20948",
        "axis": tags.get("axis") or "z",
    }


def fuse_vibration(
    frame_utc_ns: int | None,
    items: Sequence[dict[str, Any]],
    *,
    window_ms: int = 0,
    query_window_ms: int = VIBRATION_QUERY_WINDOW_MS,
) -> dict[str, Any]:
    """Fusiona el frame con la vibración (nearest + agregado opcional)."""
    samples = sorted(
        (
            sample
            for sample in (
                _normalise_vibration(item) for item in items if isinstance(item, dict)
            )
            if sample["utc_ns"] is not None
        ),
        key=lambda sample: sample["utc_ns"],
    )
    empty = {
        "available": False,
        "source": "icm20948",
        "axis": "z",
        "window_ms": int(window_ms),
        "query_window_ms": int(query_window_ms),
        "match": None,
        "delta_ms": None,
        "count": 0,
        "rms": None,
        "peak": None,
        "peak_to_peak": None,
        "window_start_utc_ns": None,
        "window_end_utc_ns": None,
    }
    if frame_utc_ns is None:
        empty["reason"] = "no_frame_utc"
        return empty
    if not samples:
        empty["reason"] = "no_samples_in_window"
        return empty

    nearest = min(samples, key=lambda sample: abs(sample["utc_ns"] - frame_utc_ns))
    delta_ns = frame_utc_ns - nearest["utc_ns"]
    if abs(delta_ns) > int(query_window_ms) * 1_000_000:
        empty["reason"] = "nearest_outside_window"
        empty["delta_ms"] = delta_ns / 1e6
        return empty

    if window_ms > 0:
        selected = [
            sample
            for sample in samples
            if abs(sample["utc_ns"] - frame_utc_ns)
            <= int(window_ms) * 1_000_000
        ]
    else:
        selected = [nearest]
    if not selected:
        selected = [nearest]

    rms = _rms([sample["rms"] for sample in selected])
    peaks = [sample["peak"] for sample in selected if sample["peak"] is not None]
    peaks_to_peak = [
        sample["peak_to_peak"]
        for sample in selected
        if sample["peak_to_peak"] is not None
    ]
    return {
        "available": True,
        "reason": None,
        "source": str(nearest.get("sensor") or "icm20948"),
        "axis": str(nearest.get("axis") or "z"),
        "window_ms": int(window_ms),
        "query_window_ms": int(query_window_ms),
        "match": {
            "utc_ns": nearest["utc_ns"],
            "utc": _iso_from_ns(nearest["utc_ns"]),
            "delta_ms": delta_ns / 1e6,
            "rms": nearest["rms"],
            "peak": nearest["peak"],
            "peak_to_peak": nearest["peak_to_peak"],
            "window_samples": nearest["window_samples"],
            "window_s": nearest["window_s"],
        },
        "delta_ms": delta_ns / 1e6,
        "count": len(selected),
        "rms": rms,
        "peak": max(peaks) if peaks else None,
        "peak_to_peak": max(peaks_to_peak) if peaks_to_peak else None,
        "window_start_utc_ns": (
            min(sample["utc_ns"] for sample in selected) if window_ms > 0 else None
        ),
        "window_end_utc_ns": (
            max(sample["utc_ns"] for sample in selected) if window_ms > 0 else None
        ),
    }


def _normalise_latency(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}
    return {
        "utc_ns": _int(item.get("source_utc_ns")),
        "nx_received_utc_ns": _int(fields.get("nx_received_utc_ns")),
        "agx_received_utc_ns": _int(fields.get("agx_received_utc_ns")),
        "source_to_nx_ms": _ns_to_ms(fields.get("source_to_nx_ns")),
        "nx_to_agx_ms": _ns_to_ms(fields.get("nx_to_agx_ns")),
        "source_to_agx_ms": _ns_to_ms(fields.get("source_to_agx_ns")),
    }


def _ns_to_ms(value: Any) -> float | None:
    number = _float(value)
    return number / 1e6 if number is not None else None


def fuse_latency(
    frame_utc_ns: int | None,
    items: Sequence[dict[str, Any]],
    *,
    query_window_ms: int = LATENCY_QUERY_WINDOW_MS,
) -> dict[str, Any]:
    """Latencia de diagnóstico; nunca se usa como tiempo físico."""
    samples = sorted(
        (
            sample
            for sample in (
                _normalise_latency(item) for item in items if isinstance(item, dict)
            )
            if sample["utc_ns"] is not None
        ),
        key=lambda sample: sample["utc_ns"],
    )
    empty = {
        "available": False,
        "diagnostic_only": True,
        "query_window_ms": int(query_window_ms),
        "match": None,
        "delta_ms": None,
        "nx_received_utc_ns": None,
        "agx_received_utc_ns": None,
        "source_to_nx_ms": None,
        "nx_to_agx_ms": None,
        "source_to_agx_ms": None,
    }
    if frame_utc_ns is None:
        empty["reason"] = "no_frame_utc"
        return empty
    if not samples:
        empty["reason"] = "no_samples_in_window"
        return empty
    nearest = min(samples, key=lambda sample: abs(sample["utc_ns"] - frame_utc_ns))
    delta_ns = frame_utc_ns - nearest["utc_ns"]
    if abs(delta_ns) > int(query_window_ms) * 1_000_000:
        empty["reason"] = "nearest_outside_window"
        empty["delta_ms"] = delta_ns / 1e6
        return empty
    return {
        "available": True,
        "reason": None,
        "diagnostic_only": True,
        "query_window_ms": int(query_window_ms),
        "match": {
            "utc_ns": nearest["utc_ns"],
            "utc": _iso_from_ns(nearest["utc_ns"]),
            "delta_ms": delta_ns / 1e6,
        },
        "delta_ms": delta_ns / 1e6,
        "nx_received_utc_ns": nearest["nx_received_utc_ns"],
        "agx_received_utc_ns": nearest["agx_received_utc_ns"],
        "source_to_nx_ms": nearest["source_to_nx_ms"],
        "nx_to_agx_ms": nearest["nx_to_agx_ms"],
        "source_to_agx_ms": nearest["source_to_agx_ms"],
    }


# ---------------------------------------------------------------------------
# Eventos
# ---------------------------------------------------------------------------


def _event_payload(
    event: dict[str, Any],
    match_type: str,
    delta_ms: float | None,
) -> dict[str, Any]:
    return {
        **event,
        "match_type": match_type,
        "delta_ms": delta_ms,
    }


def match_events(
    event_store: EventStore,
    *,
    video_id: str | None,
    frame_index: int | None,
    frame_utc_ns: int | None,
    session_id: str | None,
    tolerance_ms: int,
) -> dict[str, Any]:
    """Eventos exactos por frame + eventos temporales por UTC."""
    exact: list[dict[str, Any]] = []
    exact_ids: set[str] = set()
    if video_id is not None and frame_index is not None:
        exact = event_store.list_events(
            session_id=session_id,
            video_id=video_id,
            frame_index=frame_index,
            limit=200,
        )
        exact_ids = {str(event.get("event_id")) for event in exact}

    temporal: list[dict[str, Any]] = []
    tolerance_ns = int(tolerance_ms) * 1_000_000
    if frame_utc_ns is not None:
        candidates = event_store.list_events(
            session_id=session_id,
            from_ns=frame_utc_ns - tolerance_ns,
            to_ns=frame_utc_ns + tolerance_ns,
            limit=500,
        )
        for event in candidates:
            if str(event.get("event_id")) in exact_ids:
                continue
            event_utc = _int(event.get("utc_ns"))
            if event_utc is None:
                continue
            if abs(event_utc - frame_utc_ns) <= tolerance_ns:
                temporal.append(event)

    exact_payload = [
        _event_payload(
            event,
            "exact_frame_match",
            (
                (_int(event.get("utc_ns")) - frame_utc_ns) / 1e6
                if _int(event.get("utc_ns")) is not None and frame_utc_ns is not None
                else None
            ),
        )
        for event in exact
    ]
    temporal_payload = [
        _event_payload(
            event,
            "temporal_match",
            (_int(event.get("utc_ns")) - frame_utc_ns) / 1e6
            if _int(event.get("utc_ns")) is not None and frame_utc_ns is not None
            else None,
        )
        for event in temporal
    ]
    temporal_payload.sort(key=lambda event: abs(event.get("delta_ms") or 0.0))
    return {
        "items": exact_payload + temporal_payload,
        "exact_count": len(exact_payload),
        "temporal_count": len(temporal_payload),
        "count": len(exact_payload) + len(temporal_payload),
        "tolerance_ms": int(tolerance_ms),
        "session_scoped": session_id is not None,
    }


# ---------------------------------------------------------------------------
# Calidad global
# ---------------------------------------------------------------------------


def fusion_quality(
    *,
    frame_quality: str | None,
    gnss: dict[str, Any],
    imu: dict[str, Any],
    vibration: dict[str, Any],
) -> dict[str, Any]:
    """Calidad global con regla explícita y componentes separados."""
    frame_component = frame_quality or "unavailable"
    gnss_component = str(gnss.get("quality", {}).get("level") or "unavailable")
    imu_ok = bool(imu.get("available"))
    vibration_ok = bool(vibration.get("available"))
    components_present = (
        frame_component != "unavailable"
        or gnss_component != "unavailable"
        or imu_ok
        or vibration_ok
    )

    if not components_present:
        level = "unavailable"
    elif (
        frame_component == "high"
        and gnss_component == "good"
        and imu_ok
        and vibration_ok
    ):
        level = "high"
    elif (
        frame_component in ("high", "medium")
        and gnss_component in ("good", "degraded")
    ) or (
        frame_component == "high" and gnss_component == "unavailable" and imu_ok and vibration_ok
    ):
        level = "medium"
    else:
        level = "low"
    return {
        "level": level,
        "components": {
            "frame": frame_component,
            "gnss": gnss_component,
            "imu": "good" if imu_ok else "unavailable",
            "vibration": "good" if vibration_ok else "unavailable",
        },
        "rule": (
            "high = frame high + GNSS good + IMU + vibration; "
            "medium = frame high/medium + GNSS good/degraded, or frame high "
            "with IMU+vibration and no GNSS; low = partial/degraded; "
            "unavailable = no frame timing and no telemetry"
        ),
    }


# ---------------------------------------------------------------------------
# Contexto HTTP
# ---------------------------------------------------------------------------


async def _safe_history(
    store: InfluxStore,
    measurement: str,
    *,
    from_ns: int,
    to_ns: int,
    limit: int,
    session_id: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    if not getattr(store, "enabled", True):
        return [], "influx_disabled"
    try:
        items = await store.history(
            measurement,
            from_ns=from_ns,
            to_ns=to_ns,
            limit=limit,
            session_id=session_id,
        )
        return list(items), None
    except Exception as exc:  # pragma: no cover - depende de la red
        return [], "%s: %s" % (type(exc).__name__, exc)


async def _context(
    *,
    store: InfluxStore,
    event_store: EventStore,
    settings: FusionSettings,
    include_latency: bool,
    query_utc_ns: int | None,
    frame: dict[str, Any] | None,
    frame_index: int | None,
    video_row: dict[str, Any] | None,
    session_id: str | None,
    session_scope: str,
    camera_id: str | None,
    requested_utc_ns: int | None = None,
    frame_at: dict[str, Any] | None = None,
) -> dict[str, Any]:
    errors: dict[str, str] = {}
    if query_utc_ns is None:
        gnss_items: list[dict[str, Any]] = []
        imu_items: list[dict[str, Any]] = []
        vibration_items: list[dict[str, Any]] = []
        latency_items: list[dict[str, Any]] = []
    else:
        gnss_window = settings.gnss_max_interpolation_gap_ms * 1_000_000
        imu_window = settings.imu_query_window_ms * 1_000_000
        vibration_window = settings.vibration_query_window_ms * 1_000_000
        latency_window = settings.latency_query_window_ms * 1_000_000
        tasks = [
            _safe_history(
                store,
                "gnss",
                from_ns=query_utc_ns - gnss_window,
                to_ns=query_utc_ns + gnss_window,
                limit=500,
                session_id=session_id,
            ),
            _safe_history(
                store,
                "imu",
                from_ns=query_utc_ns - imu_window,
                to_ns=query_utc_ns + imu_window,
                limit=200,
                session_id=session_id,
            ),
            _safe_history(
                store,
                "vibration",
                from_ns=query_utc_ns - vibration_window,
                to_ns=query_utc_ns + vibration_window,
                limit=200,
                session_id=session_id,
            ),
        ]
        if include_latency:
            tasks.append(
                _safe_history(
                    store,
                    "system_latency",
                    from_ns=query_utc_ns - latency_window,
                    to_ns=query_utc_ns + latency_window,
                    limit=100,
                    session_id=session_id,
                )
            )
        results = await asyncio.gather(*tasks)
        gnss_items, gnss_error = results[0]
        imu_items, imu_error = results[1]
        vibration_items, vibration_error = results[2]
        latency_items, latency_error = results[3] if include_latency else ([], None)
        for name, error in (
            ("gnss", gnss_error),
            ("imu", imu_error),
            ("vibration", vibration_error),
            ("system_latency", latency_error),
        ):
            if error:
                errors[name] = error

    gnss = fuse_gnss(query_utc_ns, gnss_items, settings)
    imu = fuse_imu(
        query_utc_ns,
        imu_items,
        window_ms=settings.imu_window_ms,
        query_window_ms=settings.imu_query_window_ms,
    )
    vibration = fuse_vibration(
        query_utc_ns,
        vibration_items,
        window_ms=settings.vibration_window_ms,
        query_window_ms=settings.vibration_query_window_ms,
    )
    latency = (
        fuse_latency(
            query_utc_ns,
            latency_items,
            query_window_ms=settings.latency_query_window_ms,
        )
        if include_latency
        else {
            "available": False,
            "diagnostic_only": True,
            "reason": "disabled",
        }
    )

    video_id = video_row.get("video_id") if video_row else None
    events = await asyncio.to_thread(
        match_events,
        event_store,
        video_id=video_id,
        frame_index=frame_index,
        frame_utc_ns=query_utc_ns,
        session_id=session_id,
        tolerance_ms=settings.event_match_tolerance_ms,
    )

    quality = fusion_quality(
        frame_quality=(
            frame.get("timestamp_quality") if isinstance(frame, dict) else None
        ),
        gnss=gnss,
        imu=imu,
        vibration=vibration,
    )
    fusion = {
        "frame_to_gnss_delta_ms": gnss.get("delta_ms"),
        "frame_to_imu_delta_ms": imu.get("delta_ms"),
        "frame_to_vibration_delta_ms": vibration.get("delta_ms"),
        "session_scoped": session_id is not None,
        "session_scope": session_scope,
        "session_id": session_id,
        "query_utc_ns": query_utc_ns,
        "query_utc": _iso_from_ns(query_utc_ns),
        "requested_utc_ns": requested_utc_ns,
        "influx_windows": {
            "gnss_ms": settings.gnss_max_interpolation_gap_ms,
            "imu_ms": settings.imu_query_window_ms,
            "vibration_ms": settings.vibration_query_window_ms,
            "latency_ms": (
                settings.latency_query_window_ms if include_latency else None
            ),
        },
        "query_errors": errors,
        "quality": quality,
    }

    return {
        "ok": True,
        "video_id": video_id,
        "session_id": session_id,
        "camera_id": camera_id or (video_row.get("camera_id") if video_row else None),
        "frame_index": frame_index,
        "frame": frame,
        "frame_at": frame_at,
        "gnss": gnss,
        "imu": imu,
        "vibration": vibration,
        "latency": latency,
        "events": events,
        "fusion": fusion,
    }


async def build_frame_context(
    video_row: dict[str, Any],
    frame_index: int,
    *,
    store: InfluxStore,
    event_store: EventStore,
    settings: FusionSettings | None = None,
    include_latency: bool = True,
) -> dict[str, Any]:
    """Contexto completo de un frame concreto."""
    settings = settings or DEFAULT_SETTINGS
    timeline = await asyncio.to_thread(load_frame_timeline, video_row)
    timeline.check_bounds(frame_index)
    frame = timeline.frame_payload(frame_index, video_row)
    session_id = video_row.get("session_id")
    session_scope = "video_session" if session_id else "global_temporal"
    return await _context(
        store=store,
        event_store=event_store,
        settings=settings,
        include_latency=include_latency,
        query_utc_ns=frame.get("frame_utc_ns"),
        frame=frame,
        frame_index=frame_index,
        video_row=video_row,
        session_id=session_id,
        session_scope=session_scope,
        camera_id=video_row.get("camera_id"),
    )


async def build_utc_context(
    utc_ns: int,
    *,
    video_row: dict[str, Any] | None,
    store: InfluxStore,
    event_store: EventStore,
    settings: FusionSettings | None = None,
    session_id: str | None = None,
    camera_id: str | None = None,
    include_latency: bool = True,
) -> dict[str, Any]:
    """Contexto de fusión en un instante UTC, con o sin vídeo."""
    settings = settings or DEFAULT_SETTINGS
    frame = None
    frame_index = None
    frame_at = None
    timeline = None
    if video_row is not None:
        timeline = await asyncio.to_thread(load_frame_timeline, video_row)
        frame_at = timeline.frame_at_utc(utc_ns)
        if frame_at is not None:
            frame_index = frame_at["frame_index"]
            frame = timeline.frame_payload(frame_index, video_row)

    scope_session = session_id
    if scope_session is None and video_row is not None:
        scope_session = video_row.get("session_id")
    if session_id is not None:
        session_scope = "explicit_session"
    elif scope_session:
        session_scope = "video_session"
    else:
        session_scope = "global_temporal"

    query_utc = (
        frame.get("frame_utc_ns")
        if isinstance(frame, dict) and frame.get("frame_utc_ns") is not None
        else utc_ns
    )
    return await _context(
        store=store,
        event_store=event_store,
        settings=settings,
        include_latency=include_latency,
        query_utc_ns=query_utc,
        frame=frame,
        frame_index=frame_index,
        video_row=video_row,
        session_id=scope_session,
        session_scope=session_scope,
        camera_id=camera_id or (video_row.get("camera_id") if video_row else None),
        requested_utc_ns=utc_ns,
        frame_at=frame_at,
    )
