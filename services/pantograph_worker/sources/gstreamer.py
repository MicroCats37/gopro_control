"""Fuente de vídeo del worker: GStreamer ``appsink`` sobre RTSP o fichero.

GStreamer se encarga del origen y del decodificado; el worker sólo recibe
los fotogramas ya decodificados. ``gi`` se importa dentro del método que lo
necesita para que el resto del paquete se pueda probar sin GStreamer
instalado.

``GstFrameSource`` es el adaptador que expone esta fuente con el contrato
común de fotogramas (``FrameSource``): los mismos metadatos que da el
adaptador de ffmpeg para un MP4 local.
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Iterator

from services.pantograph_worker.config import PantographCamera
from services.pantograph_worker.contracts import RawFrame

HARDWARE_DECODER = "nvv4l2decoder"
SOFTWARE_DECODER = "avdec_h264"
DECODER_ENV = "PANTOGRAPH_VIDEO_DECODER"
OUTPUT_FORMAT_ENV = "PANTOGRAPH_OUTPUT_FORMAT"

DEFAULT_LATENCY_MS = 200
PULL_TIMEOUT_MS = 200
STALL_TIMEOUT_S = 10.0


class GstUnavailableError(RuntimeError):
    """GStreamer (PyGObject) no está disponible en este entorno."""


class GstPipelineError(RuntimeError):
    """El pipeline falló (ERROR/EOS del bus) o se quedó sin fotogramas."""


@dataclass(frozen=True)
class VideoFrame(RawFrame):
    """Un fotograma decodificado, en memoria, listo para el tensor.

    Es un ``RawFrame`` (el contrato común) con el ``stride`` del buffer de
    GStreamer, que no siempre es ``width * channels``.
    """

    data: bytes
    width: int
    height: int
    channels: int = 3
    stride: int = 0
    timestamp_ns: int = 0

    @property
    def effective_stride(self) -> int:
        return self.stride or self.width * self.channels


@dataclass(frozen=True)
class BackoffPolicy:
    """Espera exponencial entre reconexiones, con tope."""

    base_delay_s: float = 1.0
    factor: float = 2.0
    max_delay_s: float = 15.0

    def delay_for(self, attempt: int) -> float:
        """Segundos a esperar antes del intento ``attempt`` (1 = el primero)."""

        if attempt <= 0:
            return 0.0
        delay = self.base_delay_s * (self.factor ** (attempt - 1))
        return min(delay, self.max_delay_s)


def quote_pipeline_value(value: str) -> str:
    """Escapa un valor para ir entre comillas en un pipeline de GStreamer."""

    return value.replace("\\", "\\\\").replace('"', '\\"')


def _decoder() -> str:
    return os.getenv(DECODER_ENV, HARDWARE_DECODER)


def _output_format() -> str:
    return os.getenv(OUTPUT_FORMAT_ENV, "RGB")


def _convert_chain(decoder: str) -> str:
    """Cadena de conversión a RGB.

    En la AGX el decodificador de hardware es ``nvv4l2decoder`` y la
    conversión la hace ``nvvidconv``. En un portátil no existe ninguno de
    los dos, así que el modo fichero usa ``videoconvert``.
    """

    if decoder == HARDWARE_DECODER:
        return "nvvidconv ! videoconvert ! "
    return "videoconvert ! "


def build_rtsp_pipeline(
    camera: PantographCamera,
    *,
    decoder: str | None = None,
    latency_ms: int = DEFAULT_LATENCY_MS,
    output_format: str | None = None,
) -> str:
    """Pipeline RTSP -> decodificado -> ``appsink`` en RGB."""

    selected_decoder = decoder or _decoder()
    selected_format = output_format or _output_format()

    return (
        f'rtspsrc location="{quote_pipeline_value(camera.rtsp_url)}" '
        "protocols=tcp "
        f"latency={int(latency_ms)} ! "
        "rtph264depay ! h264parse ! "
        f"{selected_decoder} ! "
        f"{_convert_chain(selected_decoder)}"
        f"video/x-raw,format={selected_format},width={camera.width},height={camera.height} ! "
        "appsink name=sink emit-signals=false sync=false max-buffers=1 drop=true"
    )


def _probe_video_codec(path: str) -> str:
    """Codec del vídeo (``h264`` o ``hevc``) con ``ffprobe``.

    Los nativos de la GoPro son HEVC y las capturas de stream H.264; el
    pipeline necesita el parser correcto para cada uno. Un fallo del probe
    (sin ffprobe, fichero ilegible) se trata como H.264.
    """

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_name",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "h264"

    if result.stdout.strip().lower() in ("hevc", "h265"):
        return "hevc"

    return "h264"


def probe_video_codec(path: str) -> str:
    """Codec del vídeo (``h264`` o ``hevc``) para el preflight ``camtest``."""

    return _probe_video_codec(path)


def build_file_pipeline(
    path: str,
    *,
    width: int = 1280,
    height: int = 720,
    output_format: str | None = None,
) -> str:
    """Pipeline de fichero local -> decodificado -> ``appsink`` en RGB.

    Detecta el codec (H.264 o HEVC) y escala al tamaño pedido. Usa el
    decodificador de software, para no depender del hardware de la AGX.
    """

    selected_format = output_format or _output_format()
    if _probe_video_codec(path) == "hevc":
        parse_decode = "h265parse ! avdec_h265"
    else:
        parse_decode = "h264parse ! avdec_h264"

    return (
        f'filesrc location="{quote_pipeline_value(path)}" ! '
        "qtdemux ! "
        f"{parse_decode} ! "
        "videoconvert ! videoscale ! "
        f"video/x-raw,format={selected_format},width={int(width)},height={int(height)} ! "
        "appsink name=sink emit-signals=false sync=false max-buffers=1 drop=true"
    )


def _import_gst():
    """Importa PyGObject con el error de siempre cuando no está instalado."""

    try:
        import gi  # noqa: PLC0415 - import opcional y perezoso
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise GstUnavailableError(
            "PyGObject no está instalado: el worker necesita GStreamer "
            "(paquete python3-gi y los plugins base)."
        ) from exc

    try:
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst  # noqa: PLC0415 - import opcional
    except (ImportError, ValueError) as exc:  # pragma: no cover
        raise GstUnavailableError(
            "no se pudo cargar GStreamer 1.0: instala los plugins base."
        ) from exc

    Gst.init(None)
    return Gst


def _caps_geometry(caps, channels: int) -> tuple[int, int, int]:
    """Saca ``(width, height, stride)`` de las caps del sample."""

    width = 0
    height = 0
    stride = 0

    if caps is not None:
        # ``Gst.Caps`` de PyGObject expone ``get_size``/``get_structure``,
        # no ``get_structures``: iteramos por índice.
        for index in range(caps.get_size()):
            structure = caps.get_structure(index)
            width = structure.get_value("width") or width
            height = structure.get_value("height") or height
            stride = structure.get_value("stride") or stride

    if width <= 0 or height <= 0:
        raise GstUnavailableError(
            "el sample no trae las dimensiones del fotograma"
        )

    if stride <= 0:
        stride = width * channels

    return int(width), int(height), int(stride)


class GstFrameReader:
    """Lee fotogramas del ``appsink`` de un pipeline de GStreamer."""

    def __init__(
        self,
        pipeline_description: str,
        *,
        pull_timeout_ms: int = PULL_TIMEOUT_MS,
        on_state: Callable[[str], None] | None = None,
        stall_timeout_s: float = STALL_TIMEOUT_S,
    ) -> None:
        self._pipeline_description = pipeline_description
        self._pull_timeout_ms = pull_timeout_ms
        self._on_state = on_state
        self._stall_timeout_s = stall_timeout_s
        self._pipeline = None
        self._sink = None
        self._bus = None
        self._pipeline_error: str | None = None
        self._last_frame_at: float | None = None
        self._connected_at: float | None = None

    def connect(self) -> None:
        """Construye el pipeline y lo deja en PLAYING."""

        gst = _import_gst()
        self._pipeline = gst.parse_launch(self._pipeline_description)
        self._sink = self._pipeline.get_by_name("sink")

        if self._sink is None:
            raise GstUnavailableError(
                "el pipeline no expone un appsink llamado 'sink'"
            )

        self._bus = self._pipeline.get_bus()
        self._pipeline_error = None
        self._last_frame_at = None
        self._connected_at = time.monotonic()
        self._pipeline.set_state(gst.State.PLAYING)
        self._notify("connecting")

    def disconnect(self) -> None:
        """Detiene el pipeline y libera los recursos."""

        if self._pipeline is None:
            return

        gst = _import_gst()
        try:
            self._pipeline.set_state(gst.State.NULL)
        finally:
            self._pipeline = None
            self._sink = None
            self._bus = None
            self._notify("stopped")

    def read_frame(self) -> VideoFrame | None:
        """Devuelve el siguiente fotograma o ``None`` si no llegó nada.

        Un error del pipeline (mensaje ERROR/EOS del bus) o un silencio
        prolongado se elevan como ``GstPipelineError`` en vez de quedar
        ocultos en un ``None`` perpetuo.
        """

        if self._sink is None:
            raise GstUnavailableError("el reader no está conectado")

        gst = _import_gst()
        self._drain_bus(gst)

        if self._pipeline_error is not None:
            raise GstPipelineError(self._pipeline_error)

        sample = self._sink.emit("try-pull-sample", self._pull_timeout_ms * 1_000_000)
        if sample is None:
            if self._stalled(time.monotonic()):
                self._pipeline_error = f"sin fotogramas en {self._stall_timeout_s:.0f} s"
                raise GstPipelineError(self._pipeline_error)
            return None

        self._last_frame_at = time.monotonic()

        buffer_ = sample.get_buffer()
        if buffer_ is None:
            return None

        caps = sample.get_caps()
        width, height, stride = _caps_geometry(caps, channels=3)
        data = buffer_.extract_dup(0, buffer_.get_size())

        pts = buffer_.pts
        if pts == gst.CLOCK_TIME_NONE:
            timestamp_ns = time.monotonic_ns()
        else:
            timestamp_ns = int(pts) * 1000

        return VideoFrame(
            data=data,
            width=width,
            height=height,
            channels=3,
            stride=stride,
            timestamp_ns=timestamp_ns,
        )

    def _drain_bus(self, gst) -> None:
        """Saca los mensajes ERROR/EOS del bus y los deja como error."""

        if self._bus is None:
            return

        message = self._bus.timed_pop_filtered(
            0, gst.MessageType.ERROR | gst.MessageType.EOS
        )
        if message is None:
            return

        if message.type == gst.MessageType.ERROR:
            try:
                error, _debug = message.parse_error()
                self._pipeline_error = getattr(error, "message", None) or str(error)
            except Exception:  # noqa: BLE001 - el detalle no rompe la lectura
                self._pipeline_error = "error del pipeline"
        elif message.type == gst.MessageType.EOS:
            self._pipeline_error = "fin del stream (EOS)"

    def _stalled(self, now: float) -> bool:
        """Verdadero si no llegó un fotograma dentro del margen."""

        if self._stall_timeout_s <= 0:
            return False

        reference = (
            self._last_frame_at
            if self._last_frame_at is not None
            else self._connected_at
        )
        return reference is not None and now - reference > self._stall_timeout_s

    def frames(self) -> Iterator[VideoFrame]:
        """Itera fotogramas hasta que el pipeline se detiene."""

        while True:
            frame = self.read_frame()
            if frame is None:
                continue
            yield frame

    def _notify(self, state: str) -> None:
        if self._on_state is not None:
            self._on_state(state)


class GstFrameSource:
    """La fuente de producción con el contrato común de fotogramas.

    Envuelve al ``GstFrameReader`` —que sabe de pipelines, reconexión y
    backoff— y expone sólo lo que el contrato pide: ``read()`` y
    ``close()``. Los fotogramas que entrega ya son ``RawFrame``.
    """

    kind = "gstreamer"

    def __init__(
        self,
        pipeline_description: str,
        *,
        reader: GstFrameReader | None = None,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        self._reader = reader or GstFrameReader(
            pipeline_description,
            on_state=on_state,
        )

    @property
    def reader(self) -> GstFrameReader:
        return self._reader

    def connect(self) -> None:
        """Construye el pipeline y lo deja en PLAYING."""

        self._reader.connect()

    def read(self) -> RawFrame | None:
        """Siguiente fotograma, o ``None`` si no llegó nada todavía."""

        return self._reader.read_frame()

    def close(self) -> None:
        """Detiene el pipeline. Idempotente."""

        self._reader.disconnect()


def probe_pipeline(
    pipeline_description: str,
    *,
    max_frames: int = 10,
    timeout_s: float = 10.0,
) -> dict:
    """Corre el pipeline acotado y devuelve lo observado, sin GPU.

    Es el preflight de ``camtest``: valida la cadena real de GStreamer
    (depayload/parse/decodificación) con el decodificador por software, sin
    montar el worker ni tocar el detector.
    """

    reader = GstFrameReader(pipeline_description, stall_timeout_s=timeout_s)
    frames = 0
    width = None
    height = None
    error = None
    timestamps: list[float] = []
    started = time.monotonic()

    try:
        reader.connect()
        for frame in reader.frames():
            frames += 1
            if width is None:
                width, height = frame.width, frame.height
            timestamps.append(time.monotonic())
            if frames >= max_frames or timestamps[-1] - started > timeout_s:
                break
    except (GstPipelineError, GstUnavailableError) as exc:
        error = str(exc)
    finally:
        try:
            reader.disconnect()
        except Exception:  # noqa: BLE001 - cierre best effort
            pass

    fps = None
    if len(timestamps) >= 2:
        span = timestamps[-1] - timestamps[0]
        if span > 0:
            fps = round((len(timestamps) - 1) / span, 2)

    return {
        "frames": frames,
        "width": width,
        "height": height,
        "fps": fps,
        "error": error,
    }
