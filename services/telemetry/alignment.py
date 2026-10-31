"""Alineacion temporal entre el video, el GPMF y el reloj GNSS (UTC).

Este modulo fija COMO se obtiene el instante UTC de un frame de video y de
una muestra de sensor, sin hardcodear ningun valor.

Los cuatro relojes que conviven en un MP4 de GoPro
-------------------------------------------------

1. **Reloj de video (contenedor)**. El ``PTS`` real de cada paquete de video
   (``time_base`` 1/120000 en el fichero de referencia). El primer frame tiene
   ``PTS = 0``, asi que el contenedor empieza en su propio cero.

2. **Reloj GPMF (sensores)**. Cada stream ``STRM`` lleva un ``STMP``: el
   instante en **microsegundos absolutos desde el inicio de la grabacion** del
   primer sample del stream. ``TSMP`` es el contador acumulado de samples del
   stream. El reloj GPMF es el reloj de la camara, NO el del contenedor: la
   diferencia se deriva bloque a bloque.

3. **Reloj GNSS (UTC)**. La clave ``GPSU`` de cada bloque GPMF publica la hora
   UTC del fix (``YYMMDDHHMMSS.mmm``). Es el unico reloj **absoluto y fiable**
   del fichero: el GNSS no depende de la hora local de la camara.

4. **Hora de la camara (contenedor)**. El ``creation_time`` del MP4. GoPro lo
   escribe con la **hora local** de la camara y un sufijo ``Z`` que NO
   significa UTC. En el fichero de referencia (Lima, UTC-5) vale
   ``2026-10-31T01:55:41Z`` mientras que el GNSS dice ``06:55:41Z``.

Metodo de derivacion
---------------------

**Offset GPMF <-> video** (``derive_stream_offsets``). Cada bloque ``DEVC``
viaja en un paquete del track ``gpmd`` con su propio ``PTS`` en el
contenedor. Emparejando ese ``PTS`` con el ``STMP`` del stream se obtiene el
desfase del reloj GPMF respecto al contenedor:

    offset_bloque = PTS_contenedor - STMP / 1e6

El desplazamiento se toma como la **mediana de todos los bloques**: la fase
del primer sample dentro del bloque deriva (el GPS viene cuantizado a
epochs GNSS y la IMU a su propio reloj), asi que un unico bloque no es
representativo. La mediana es robusta frente a esa deriva.

**Origen temporal / UTC** (``derive_time_origin``). Cada bloque con ``GPSU``
aporta un anchor:

    video_start_utc = GPSU - (STMP/1e6 + offset)

La mediana de esos anchors es el UTC del frame 0. El desfase frente al
``creation_time`` del contenedor se separa en dos partes:

* la parte de **hora entera** es la zona horaria de la camara (UTC-5 en el
  fichero de referencia): se aplica como ``utc_offset_applied_s``;
* la parte restante es el **error del reloj de la camara** y se conserva
  aparte en ``clock_residual_s`` para no contaminar la zona horaria.

El UTC de referencia SIEMPRE viene del GNSS (``GPSU``), nunca del
``creation_time`` mal etiquetado. Si el ``GPSU`` falta o es invalido se cae a
``creation_time`` con confianza baja y sin zona horaria inferida.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "CONFIDENCE_HIGH_P90_MS",
    "CONFIDENCE_MEDIUM_P90_MS",
    "DEFAULT_TIME_ORIGIN_METHOD",
    "GpmfStreamOffset",
    "GnssAnchor",
    "TIMEZONE_MATCH_TOLERANCE_S",
    "TimeAlignment",
    "TimeOrigin",
    "build_time_alignment",
    "compute_drift",
    "derive_stream_offsets",
    "derive_time_origin",
    "format_utc_offset",
    "parse_gpsu",
]

# Margen (segundos) para aceptar que un desfase cae sobre una hora entera.
# Cubre el error de reloj de una camara sin RTC ni NTP (hasta 15 min) sin
# llegar a confundir un desfase real con otra zona horaria.
TIMEZONE_MATCH_TOLERANCE_S = 900.0

# El origen temporal es "high" si el 90 % de los residuals GNSS cabe en este
# margen; por encima se degrada a "medium" y luego a "low".
CONFIDENCE_HIGH_P90_MS = 25.0
CONFIDENCE_MEDIUM_P90_MS = 150.0

# Metodo por defecto cuando solo se puede usar el ``creation_time``.
DEFAULT_TIME_ORIGIN_METHOD = "creation_time_fallback"

# Longitud de la marca ``GPSU`` sin el punto: YYMMDDHHMMSS + mmm.
_GPSU_DIGITS = 13

# Claves de datos GNSS que aportan el anchor UTC.
_GNSS_KEYS = ("GPS5", "GPS9")

# Claves preferidas como reloj primario (la que ancla el UTC).
_PRIMARY_STREAM_KEYS = ("GPS5", "GPS9")


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def parse_gpsu(text: str | None) -> float | None:
    """Convierte el ``GPSU`` de GoPro (``YYMMDDHHMMSS.mmm``) a epoch UTC.

    Devuelve ``None`` si el valor falta o no es una fecha valida (mes 13,
    texto libre, longitud incorrecta...). Un ``GPSU`` invalido se descarta en
    lugar de inventar un instante.
    """
    if not text:
        return None
    digits = text.replace(".", "")
    if len(digits) < _GPSU_DIGITS or not digits.isdigit():
        return None
    try:
        moment = datetime(
            2000 + int(digits[0:2]),
            int(digits[2:4]),
            int(digits[4:6]),
            int(digits[6:8]),
            int(digits[8:10]),
            int(digits[10:12]),
            int(digits[12:15]) * 1000,
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None
    return moment.timestamp()


def format_utc_offset(applied_s: float) -> str:
    """Nombre de la zona horaria a partir del desfase a aplicar.

    ``applied_s`` es lo que hay que SUMAR a la hora local para obtener UTC:
    ``18000`` (5 h) corresponde a una camara en ``UTC-05:00``.
    """
    if applied_s == 0:
        return "UTC"
    total_minutes = int(round(-applied_s / 60.0))
    sign = "+" if total_minutes > 0 else "-"
    total_minutes = abs(total_minutes)
    hours, minutes = divmod(total_minutes, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _percentile(values: Sequence[float], quantile: float) -> float | None:
    """Percentil (interpolacion lineal) de una lista no vacia."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[int(position)])
    weight = position - lower
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * weight)


# ---------------------------------------------------------------------------
# Anclajes y offsets
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GnssAnchor:
    """Un fix GNSS con su hora UTC y su instante en el reloj GPMF.

    ``gpmf_time_s`` es el instante (reloj GPMF) del sample al que se
    referencia el ``GPSU`` de su bloque.
    """

    gpsu: str
    epoch_s: float | None
    gpmf_time_s: float
    chunk_index: int = -1

    @property
    def is_usable(self) -> bool:
        return self.epoch_s is not None


@dataclass(frozen=True)
class GpmfStreamOffset:
    """Desfase entre el reloj GPMF de un stream y el PTS del contenedor."""

    data_key: str
    offset_ns: int
    skew_ms: float
    drift_ppm: float | None
    blocks: int
    residuals_ms: tuple[float, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "data_key": self.data_key,
            "offset_ns": self.offset_ns,
            "offset_ms": self.offset_ns / 1e6,
            "skew_ms": self.skew_ms,
            "drift_ppm": self.drift_ppm,
            "blocks": self.blocks,
        }


def derive_stream_offsets(
    devices: Sequence[Any],
    chunk_pts: Sequence[float],
) -> dict[str, GpmfStreamOffset]:
    """Desfase GPMF -> video PTS por clave de datos.

    Para cada bloque ``DEVC`` se empareja el ``PTS`` del paquete ``gpmd`` del
    contenedor con el ``STMP`` del stream. La mediana de todos los bloques da
    el desfase; el rango entre bloques da el *skew* (deriva de fase) y la
    tendencia lineal da la deriva en ppm.
    """
    per_key: dict[str, list[tuple[int, float]]] = {}
    for index, device in enumerate(devices):
        if index >= len(chunk_pts):
            break
        pts = float(chunk_pts[index])
        for stream in getattr(device, "streams", ()):
            stmp_us = getattr(stream, "stmp_us", None)
            data_key = getattr(stream, "data_key", None)
            if stmp_us is None or not data_key:
                continue
            if not getattr(stream, "samples", None):
                continue
            per_key.setdefault(data_key, []).append(
                (index, pts - (stmp_us / 1e6))
            )

    offsets: dict[str, GpmfStreamOffset] = {}
    for data_key, entries in per_key.items():
        values = [value for _, value in entries]
        offset_s = statistics.median(values)
        skew_ms = (max(values) - min(values)) * 1000.0
        drift_ppm = None
        if len(entries) >= 2:
            first_index, first_value = entries[0]
            last_index, last_value = entries[-1]
            span = float(chunk_pts[last_index]) - float(chunk_pts[first_index])
            if span > 0:
                drift_ppm = (last_value - first_value) / span * 1e6
        offsets[data_key] = GpmfStreamOffset(
            data_key=data_key,
            offset_ns=int(round(offset_s * 1e9)),
            skew_ms=skew_ms,
            drift_ppm=drift_ppm,
            blocks=len(entries),
            residuals_ms=tuple((value - offset_s) * 1000.0 for value in values),
        )
    return offsets


# ---------------------------------------------------------------------------
# Origen temporal
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimeOrigin:
    """UTC del frame 0 y como se ha determinado."""

    video_start_utc_ns: int | None
    method: str
    confidence: str
    utc_offset_applied_s: float
    utc_offset_raw_s: float | None = None
    inferred_camera_timezone: str | None = None
    timezone_confidence: str = "low"
    clock_residual_s: float | None = None
    anchor_count: int = 0
    residual_p90_ms: float | None = None
    residual_spread_ms: float | None = None
    gpsu_first: str | None = None
    gpsu_last: str | None = None
    anchors: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_start_utc_ns": self.video_start_utc_ns,
            "method": self.method,
            "confidence": self.confidence,
            "utc_offset_applied_s": self.utc_offset_applied_s,
            "utc_offset_raw_s": self.utc_offset_raw_s,
            "inferred_camera_timezone": self.inferred_camera_timezone,
            "timezone_confidence": self.timezone_confidence,
            "clock_residual_s": self.clock_residual_s,
            "anchor_count": self.anchor_count,
            "residual_p90_ms": self.residual_p90_ms,
            "residual_spread_ms": self.residual_spread_ms,
            "gpsu_first": self.gpsu_first,
            "gpsu_last": self.gpsu_last,
            "gpsu_anchors": [dict(anchor) for anchor in self.anchors],
        }


def _confidence_from_residuals(
    residuals_ms: Sequence[float],
    anchor_count: int,
) -> str:
    """Confianza del anchor GNSS segun el p90 de los residuals."""
    if anchor_count < 3 or not residuals_ms:
        return "low"
    p90 = _percentile([abs(value) for value in residuals_ms], 0.90)
    if p90 is None:
        return "low"
    if p90 <= CONFIDENCE_HIGH_P90_MS:
        return "high"
    if p90 <= CONFIDENCE_MEDIUM_P90_MS:
        return "medium"
    return "low"


def _timezone_confidence(residual_s: float) -> str:
    """Confianza de la zona horaria segun el error del reloj de la camara."""
    magnitude = abs(residual_s)
    if magnitude <= 60.0:
        return "high"
    if magnitude <= TIMEZONE_MATCH_TOLERANCE_S:
        return "medium"
    return "low"


def derive_time_origin(
    anchors: Sequence[GnssAnchor],
    creation_ns: int | None,
    *,
    gpmf_to_video_offset_s: float = 0.0,
) -> TimeOrigin:
    """Deduce el UTC del frame 0 a partir de los anchors GNSS.

    ``anchors`` son los fixes con ``GPSU`` de cada bloque GPMF.
    ``creation_ns`` es el ``creation_time`` del contenedor ya normalizado a
    epoch (nanosegundos). ``gpmf_to_video_offset_s`` convierte el instante
    GPMF de un sample a su instante de video.
    """
    usable = [anchor for anchor in anchors if anchor.is_usable]
    creation_s = creation_ns / 1e9 if creation_ns is not None else None

    gpsu_values = [anchor.gpsu for anchor in usable]
    gpsu_first = gpsu_values[0] if gpsu_values else None
    gpsu_last = gpsu_values[-1] if gpsu_values else None

    residuals_ms: list[float] = []
    anchor_details: list[dict[str, Any]] = []
    if usable:
        candidates = [
            anchor.epoch_s - (anchor.gpmf_time_s + gpmf_to_video_offset_s)
            for anchor in usable
        ]
        video_start_s = statistics.median(candidates)
        residuals_ms = [(value - video_start_s) * 1000.0 for value in candidates]
        for anchor, candidate, residual in zip(usable, candidates, residuals_ms):
            anchor_details.append(
                {
                    "gpsu": anchor.gpsu,
                    "epoch_s": anchor.epoch_s,
                    "gpmf_time_s": anchor.gpmf_time_s,
                    "video_start_utc_s": candidate,
                    "residual_ms": residual,
                    "chunk_index": anchor.chunk_index,
                }
            )
        method = "gpsu_gnss_anchor"
        confidence = _confidence_from_residuals(residuals_ms, len(usable))
    elif creation_s is not None:
        video_start_s = creation_s
        method = DEFAULT_TIME_ORIGIN_METHOD
        confidence = "low"
    else:
        video_start_s = None
        method = "unavailable"
        confidence = "low"

    utc_offset_applied_s = 0.0
    utc_offset_raw_s = None
    timezone = None
    timezone_confidence = "low"
    clock_residual_s = None

    if (
        creation_s is not None
        and video_start_s is not None
        and method == "gpsu_gnss_anchor"
    ):
        utc_offset_raw_s = video_start_s - creation_s
        hours = round(utc_offset_raw_s / 3600.0)
        residual_s = utc_offset_raw_s - hours * 3600.0
        if abs(residual_s) <= TIMEZONE_MATCH_TOLERANCE_S:
            utc_offset_applied_s = float(hours * 3600)
            timezone = format_utc_offset(utc_offset_applied_s)
            timezone_confidence = _timezone_confidence(residual_s)
            clock_residual_s = residual_s
        else:
            # El desfase no cae sobre una hora entera: se aplica tal cual y
            # NO se inventa una zona horaria.
            utc_offset_applied_s = utc_offset_raw_s
            clock_residual_s = 0.0
            timezone_confidence = "low"

    residual_p90 = _percentile([abs(value) for value in residuals_ms], 0.90)
    residual_spread = (
        (max(residuals_ms) - min(residuals_ms)) if residuals_ms else None
    )

    return TimeOrigin(
        video_start_utc_ns=(
            int(round(video_start_s * 1e9)) if video_start_s is not None else None
        ),
        method=method,
        confidence=confidence,
        utc_offset_applied_s=utc_offset_applied_s,
        utc_offset_raw_s=utc_offset_raw_s,
        inferred_camera_timezone=timezone,
        timezone_confidence=timezone_confidence,
        clock_residual_s=clock_residual_s,
        anchor_count=len(usable),
        residual_p90_ms=residual_p90,
        residual_spread_ms=residual_spread,
        gpsu_first=gpsu_first,
        gpsu_last=gpsu_last,
        anchors=tuple(anchor_details),
    )


# ---------------------------------------------------------------------------
# Modelo de alineacion
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimeAlignment:
    """Alineacion temporal de un MP4: video <-> GPMF <-> UTC.

    ``video_start_utc_ns`` es el UTC del frame 0 (``PTS`` 0) y es la unica
    fuente de verdad del instante absoluto. ``gpmf_to_video_offset_ns`` es el
    desfase a sumar a un instante GPMF para obtener su instante de video.
    """

    video_start_utc_ns: int | None
    gpmf_to_video_offset_ns: int
    utc_offset_applied_ns: int
    method: str
    confidence: str
    time_origin_method: str
    time_origin_confidence: str
    inferred_camera_timezone: str | None
    video_pts_zero_s: float
    gpmf_zero_s: float
    gpmf_to_video_offset_ms: float
    gpmf_to_video_offset_by_stream_ns: Mapping[str, int] = field(
        default_factory=dict
    )
    gpmf_video_skew_ms: float | None = None
    gpmf_to_video_drift_ppm: float | None = None
    primary_stream: str | None = None
    clock_residual_ns: int | None = None
    utc_offset_raw_s: float | None = None
    timezone_confidence: str = "low"
    gpsu_first: str | None = None
    gpsu_last: str | None = None
    gpsu_anchor_count: int = 0
    gpsu_residual_p90_ms: float | None = None
    gpsu_residual_spread_ms: float | None = None
    gpsu_anchors: tuple[dict[str, Any], ...] = ()
    gpmf_first_sample_s: float | None = None
    video_metadata: Mapping[str, Any] = field(default_factory=dict)

    # -- conversiones --------------------------------------------------
    def frame_pts_to_utc_ns(self, pts_time_s: float) -> int | None:
        """UTC (ns) de un frame a partir de su ``pts_time``."""
        if self.video_start_utc_ns is None:
            return None
        return self.video_start_utc_ns + int(round(pts_time_s * 1e9))

    def sensor_sample_to_video_time(
        self,
        gpmf_time_s: float,
        stream: str | None = None,
    ) -> float | None:
        """Instante de video (s) de una muestra GPMF."""
        offset_ns = self._offset_ns(stream)
        return gpmf_time_s + offset_ns / 1e9

    def gpmf_time_to_utc_ns(
        self,
        gpmf_time_s: float,
        stream: str | None = None,
    ) -> int | None:
        """UTC (ns) de una muestra GPMF."""
        video_time = self.sensor_sample_to_video_time(gpmf_time_s, stream)
        if video_time is None or self.video_start_utc_ns is None:
            return None
        return self.video_start_utc_ns + int(round(video_time * 1e9))

    def _offset_ns(self, stream: str | None) -> int:
        if stream is not None:
            return int(self.gpmf_to_video_offset_by_stream_ns.get(
                stream, self.gpmf_to_video_offset_ns
            ))
        return int(self.gpmf_to_video_offset_ns)

    # -- serializacion -------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Version JSON-serializable del modelo."""
        return {
            "video_start_utc_ns": self.video_start_utc_ns,
            "video_start_utc": _iso_from_ns(self.video_start_utc_ns),
            "gpmf_to_video_offset_ns": self.gpmf_to_video_offset_ns,
            "gpmf_to_video_offset_ms": self.gpmf_to_video_offset_ms,
            "gpmf_to_video_offset_by_stream_ns": dict(
                self.gpmf_to_video_offset_by_stream_ns
            ),
            "utc_offset_applied_ns": self.utc_offset_applied_ns,
            "utc_offset_applied_s": self.utc_offset_applied_ns / 1e9,
            "utc_offset_raw_s": self.utc_offset_raw_s,
            "clock_residual_ns": self.clock_residual_ns,
            "clock_residual_s": (
                self.clock_residual_ns / 1e9
                if self.clock_residual_ns is not None
                else None
            ),
            "method": self.method,
            "confidence": self.confidence,
            "time_origin_method": self.time_origin_method,
            "time_origin_confidence": self.time_origin_confidence,
            "inferred_camera_timezone": self.inferred_camera_timezone,
            "timezone_confidence": self.timezone_confidence,
            "video_pts_zero_s": self.video_pts_zero_s,
            "gpmf_zero_s": self.gpmf_zero_s,
            "gpmf_video_skew_ms": self.gpmf_video_skew_ms,
            "gpmf_to_video_drift_ppm": self.gpmf_to_video_drift_ppm,
            "primary_stream": self.primary_stream,
            "gpsu_first": self.gpsu_first,
            "gpsu_last": self.gpsu_last,
            "gpsu_anchor_count": self.gpsu_anchor_count,
"gpsu_residual_p90_ms": self.gpsu_residual_p90_ms,
            "gpsu_residual_spread_ms": self.gpsu_residual_spread_ms,
            "gpsu_anchors": [dict(anchor) for anchor in self.gpsu_anchors],
            "gpmf_first_sample_s": self.gpmf_first_sample_s,
        }


def _iso_from_ns(value: int | None) -> str | None:
    if value is None:
        return None
    moment = datetime.fromtimestamp(value / 1e9, tz=timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def build_time_alignment(
    origin: TimeOrigin,
    offsets: Mapping[str, GpmfStreamOffset],
    *,
    video_metadata: Mapping[str, Any] | None = None,
    primary_stream: str | None = None,
    gpmf_first_sample_s: float | None = None,
) -> TimeAlignment:
    """Construye el modelo de alineacion a partir del origen y los offsets."""
    by_stream = {
        key: int(value.offset_ns) for key, value in offsets.items()
    }

    if primary_stream is None:
        for candidate in _PRIMARY_STREAM_KEYS:
            if candidate in by_stream:
                primary_stream = candidate
                break
        else:
            if offsets:
                primary_stream = max(
                    offsets,
                    key=lambda key: (offsets[key].blocks, key),
                )

    primary_offset_ns = by_stream.get(primary_stream, 0) if primary_stream else 0
    primary = offsets.get(primary_stream) if primary_stream else None

    method = (
        f"{origin.method}+gpmf_stmp_median"
        if offsets
        else origin.method
    )

    skew_ms = None
    drift_ppm = None
    if offsets:
        skew_ms = max(value.skew_ms for value in offsets.values())
        drifts = [
            value.drift_ppm for value in offsets.values()
            if value.drift_ppm is not None
        ]
        if drifts:
            drift_ppm = max(drifts, key=abs)

    return TimeAlignment(
        video_start_utc_ns=origin.video_start_utc_ns,
        gpmf_to_video_offset_ns=primary_offset_ns,
        utc_offset_applied_ns=int(round(origin.utc_offset_applied_s * 1e9)),
        method=method,
        confidence=origin.confidence,
        time_origin_method=origin.method,
        time_origin_confidence=origin.confidence,
        inferred_camera_timezone=origin.inferred_camera_timezone,
        video_pts_zero_s=primary_offset_ns / 1e9,
        gpmf_zero_s=0.0,
        gpmf_to_video_offset_ms=primary_offset_ns / 1e6,
        gpmf_to_video_offset_by_stream_ns=by_stream,
        gpmf_video_skew_ms=skew_ms,
        gpmf_to_video_drift_ppm=drift_ppm,
        primary_stream=primary_stream,
        clock_residual_ns=(
            int(round(origin.clock_residual_s * 1e9))
            if origin.clock_residual_s is not None
            else None
        ),
        utc_offset_raw_s=origin.utc_offset_raw_s,
        timezone_confidence=origin.timezone_confidence,
        gpsu_first=origin.gpsu_first,
        gpsu_last=origin.gpsu_last,
        gpsu_anchor_count=origin.anchor_count,
        gpsu_residual_p90_ms=origin.residual_p90_ms,
        gpsu_residual_spread_ms=origin.residual_spread_ms,
        gpsu_anchors=tuple(origin.anchors),
        gpmf_first_sample_s=gpmf_first_sample_s,
        video_metadata=dict(video_metadata or {}),
    )


# ---------------------------------------------------------------------------
# Deriva
# ---------------------------------------------------------------------------

def compute_drift(samples: Sequence[tuple[float, float]]) -> dict[str, Any]:
    """Estima el error y la deriva a partir de ``(posicion_s, error_ms)``.

    ``start_to_end_drift_ms`` compara la media del primer cuarto de las
    muestras con la del ultimo cuarto: distingue un error de offset puro
    (deriva ~0) de una deriva real del reloj.
    """
    if not samples:
        return {
            "count": 0,
            "mean_error_ms": None,
            "median_error_ms": None,
            "max_error_ms": None,
            "min_error_ms": None,
            "start_to_end_drift_ms": None,
            "slope_ms_per_s": None,
            "start_error_ms": None,
            "end_error_ms": None,
        }

    positions = [float(position) for position, _ in samples]
    errors = [float(error) for _, error in samples]

    quarter = max(1, len(samples) // 4)
    start_mean = statistics.fmean(errors[:quarter])
    end_mean = statistics.fmean(errors[-quarter:])

    mean_position = statistics.fmean(positions)
    mean_error = statistics.fmean(errors)
    denominator = sum(
        (position - mean_position) ** 2 for position in positions
    )
    slope = None
    if denominator > 0:
        slope = sum(
            (position - mean_position) * (error - mean_error)
            for position, error in zip(positions, errors)
        ) / denominator

    return {
        "count": len(samples),
        "mean_error_ms": statistics.fmean(errors),
        "median_error_ms": statistics.median(errors),
        "max_error_ms": max(errors),
        "min_error_ms": min(errors),
        "start_to_end_drift_ms": end_mean - start_mean,
        "slope_ms_per_s": slope,
        "start_error_ms": start_mean,
        "end_error_ms": end_mean,
    }
