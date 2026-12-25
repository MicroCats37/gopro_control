"""Fachada de compatibilidad de la fuente de vídeo por GStreamer.

La implementación vive en ``sources.gstreamer``. Los nombres públicos del
módulo nuevo (la clase del reader, los builders de pipeline, las
excepciones) se resuelven aquí, así que
``from services.pantograph_worker.gstreamer_source import ...`` sigue
funcionando sin cambios.
"""

from __future__ import annotations

from services.pantograph_worker.sources import gstreamer as _implementation
from services.pantograph_worker.sources.gstreamer import (
    BackoffPolicy,
    GstFrameReader,
    GstFrameSource,
    GstPipelineError,
    GstUnavailableError,
    VideoFrame,
    build_file_pipeline,
    build_rtsp_pipeline,
    probe_pipeline,
    probe_video_codec,
    quote_pipeline_value,
)

__all__ = [
    "BackoffPolicy",
    "GstFrameReader",
    "GstFrameSource",
    "GstPipelineError",
    "GstUnavailableError",
    "VideoFrame",
    "build_file_pipeline",
    "build_rtsp_pipeline",
    "probe_pipeline",
    "probe_video_codec",
    "quote_pipeline_value",
]


def __getattr__(name: str):
    """Delega en la implementación los nombres que ya no están aquí."""

    return getattr(_implementation, name)
