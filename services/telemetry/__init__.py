"""Telemetria de la AGX: GPMF de GoPro y timeline por frame.

Modulos
-------

``gpmf``      parser KLV/GPMF en Python puro.
``extract``   lectura del contenedor (ffmpeg/ffprobe) sin modificar el MP4.
``timeline``  construccion del timeline de frames y asociacion GPS/ACCL/GYRO.
``pipeline``  procesado completo que escribe los sidecars JSONL.
``api``       consulta reutilizable ``get_frame_telemetry(frame_index)``.
``schema``    enums de fuentes de posicion y aceleracion.
"""

from services.telemetry.api import (
    FRAMES_SUFFIX,
    TELEMETRY_SUFFIX,
    frames_path_for,
    get_frame_telemetry,
    load_frames,
    telemetry_path_for,
)
from services.telemetry.pipeline import ProcessOutcome, process_video
from services.telemetry.schema import (
    AccelSource,
    GyroSource,
    PositionMethod,
    PositionSource,
)
from services.telemetry.timeline import (
    DEFAULT_GPS_DIRECT_THRESHOLD_S,
    FrameTelemetry,
    GpsSample,
    MotionSample,
    TelemetryResult,
    build_timeline,
)

__all__ = [
    "AccelSource",
    "DEFAULT_GPS_DIRECT_THRESHOLD_S",
    "FRAMES_SUFFIX",
    "FrameTelemetry",
    "GpsSample",
    "GyroSource",
    "MotionSample",
    "PositionMethod",
    "PositionSource",
    "ProcessOutcome",
    "TELEMETRY_SUFFIX",
    "TelemetryResult",
    "build_timeline",
    "frames_path_for",
    "get_frame_telemetry",
    "load_frames",
    "process_video",
    "telemetry_path_for",
]
