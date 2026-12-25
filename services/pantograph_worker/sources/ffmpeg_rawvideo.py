"""Vídeos locales leídos del ffmpeg del sistema como RGB crudo.

No hay OpenCV ni decodificador nuevo en Python: se lanza el ``ffmpeg`` del
sistema y se leen sus fotogramas RGB planos (``-f rawvideo -pix_fmt rgb24``)
de la salida estándar.

El módulo no importa ffmpeg ni numpy. La sonda, el arranque del proceso y
el flujo de bytes son costuras inyectables, así que las pruebas pueden
ejercitar el final de flujo, un fotograma parcial, un fallo de arranque y
el cierre sin tener ffmpeg instalado.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from services.pantograph_worker.contracts import FrameSourceError, RawFrame

FFMPEG_BINARY = "ffmpeg"
DEFAULT_STDERR_LIMIT = 2048
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_FPS = 30.0

#: ``Stream #0:0: Video: h264 ..., 1280x720 [SAR 1:1 ...], 30 fps``
SIZE_PATTERN = re.compile(r"(\d{2,5})x(\d{2,5})")
FPS_PATTERN = re.compile(r"([\d.]+)\s+fps\b")


@dataclass(frozen=True)
class VideoInfo:
    """Lo que la sonda dice de un vídeo: tamaño y cadencia."""

    width: int
    height: int
    fps: float


def _bounded(text: str, limit: int) -> str:
    """Últimos ``limit`` caracteres: el error no arrastra medio vídeo."""

    return text[-limit:] if limit > 0 else ""


def parse_video_info(stderr: str) -> VideoInfo:
    """Lee el tamaño y la cadencia de la salida de error de ffmpeg.

    Separate de la sonda para que se pueda probar sin ffmpeg instalado.
    """

    size = SIZE_PATTERN.search(stderr)
    if size is None:
        raise FrameSourceError(
            f"ffmpeg no ha podido leer el vídeo {_bounded(stderr, 400)!r}"
        )

    fps = FPS_PATTERN.search(stderr)
    return VideoInfo(
        width=int(size.group(1)),
        height=int(size.group(2)),
        fps=float(fps.group(1)) if fps else DEFAULT_FPS,
    )


def probe_video(path: str, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> VideoInfo:
    """Sonda el vídeo con ffmpeg y devuelve su tamaño y su cadencia.

    ``ffmpeg -i`` sin salida termina con error a propósito, así que el código
    de salida no dice nada: lo que importa es que su salida de error
    describa un flujo de vídeo.
    """

    try:
        result = subprocess.run(
            [FFMPEG_BINARY, "-hide_banner", "-i", path],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except FileNotFoundError as exc:
        raise FrameSourceError(
            "ffmpeg no está instalado: hace falta el paquete ffmpeg para "
            "leer vídeos locales"
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise FrameSourceError(f"no se pudo lanzar ffmpeg: {exc}") from exc

    return parse_video_info(result.stderr or "")


def _spawn(command: Sequence[str]) -> Any:
    """Arranca el ffmpeg con su salida estándar en una tubería."""

    return subprocess.Popen(
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class FfmpegRawVideoSource:
    """Fotogramas RGB de un vídeo local, leídos del ffmpeg del sistema.

    Los fotogramas se leen **exactos**: ``width * height * 3`` bytes. Un final
    de flujo limpio (cero bytes) es el fin del vídeo; un fotograma a medias
    es un error, porque el resto ya no se puede alinear con nada.

    Las marcas de tiempo se derivan del índice de fotograma y de la cadencia
    (``índice / fps``), así que son deterministas y no dependen del reloj.
    """

    kind = "ffmpeg"

    def __init__(
        self,
        path: str,
        *,
        fps: float | None = None,
        width: int | None = None,
        height: int | None = None,
        probe: Callable[[str], VideoInfo] | None = None,
        process_factory: Callable[[Sequence[str]], Any] | None = None,
        stderr_limit: int = DEFAULT_STDERR_LIMIT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._path = path
        self._requested_fps = fps
        self._requested_width = width
        self._requested_height = height
        self._probe = probe or probe_video
        self._process_factory = process_factory or _spawn
        self._stderr_limit = stderr_limit
        self._timeout_s = timeout_s
        self._info: VideoInfo | None = None
        self._process: Any | None = None
        self._index = 0
        self._closed = False

    @property
    def path(self) -> str:
        return self._path

    @property
    def info(self) -> VideoInfo | None:
        """Lo que se sabe del vídeo hasta ahora (si ya se ha sondeado)."""

        return self._info

    def command(self) -> list[str]:
        """La orden exacta que se ejecuta."""

        return [
            FFMPEG_BINARY,
            "-v",
            "error",
            "-i",
            self._path,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]

    def read(self) -> RawFrame | None:
        """Siguiente fotograma, o ``None`` si el vídeo se ha terminado."""

        if self._closed:
            raise FrameSourceError("la fuente está cerrada")

        self._ensure_started()
        payload = self._read_exact(self._frame_bytes)

        if payload is None:
            return None

        index = self._index
        self._index += 1
        info = self._info
        if info is None:  # pragma: no cover - _ensure_started la ha resuelto
            raise FrameSourceError("el vídeo no tiene tamaño conocido")
        fps = info.fps if info.fps > 0 else DEFAULT_FPS


        return RawFrame(
            data=payload,
            width=info.width,
            height=info.height,
            channels=3,
            timestamp_ns=int(round(index * 1_000_000_000 / fps)),
        )

    def close(self) -> None:
        """Termina el ffmpeg y libera los recursos. Idempotente."""

        if self._closed:
            return

        self._closed = True
        process = self._process
        self._process = None

        if process is None:
            return

        try:
            process.terminate()
        except (OSError, subprocess.SubprocessError):  # pragma: no cover
            pass

        try:
            process.wait(timeout=self._timeout_s)
        except (subprocess.TimeoutExpired, OSError):
            try:
                process.kill()
            except (OSError, subprocess.SubprocessError):  # pragma: no cover
                pass
            try:
                process.wait(timeout=self._timeout_s)
            except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
                pass

        for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
            if stream is None:
                continue
            try:
                stream.close()
            except (OSError, ValueError):  # pragma: no cover
                pass

    def _ensure_started(self) -> None:
        """Sonda el vídeo y arranca el ffmpeg si hace falta."""

        if self._process is not None:
            return

        self._info = self._resolve_info()
        self._process = self._spawn()

    def _resolve_info(self) -> VideoInfo:
        """Tamaño y cadencia: los configurados mandan sobre los sondeados."""

        probed: VideoInfo | None = None
        needs_probe = not (
            self._requested_width and self._requested_height and self._requested_fps
        )

        if needs_probe:
            probed = self._probe(self._path)

        return VideoInfo(
            width=self._requested_width or (probed.width if probed else 0),
            height=self._requested_height or (probed.height if probed else 0),
            fps=self._requested_fps or (probed.fps if probed else DEFAULT_FPS),
        )

    def _spawn(self) -> Any:
        try:
            return self._process_factory(self.command())
        except FileNotFoundError as exc:
            raise FrameSourceError(
                "ffmpeg no está instalado: hace falta el paquete ffmpeg para "
                "leer vídeos locales"
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise FrameSourceError(f"no se pudo arrancar ffmpeg: {exc}") from exc

    @property
    def _frame_bytes(self) -> int:
        info = self._info
        if info is None:  # pragma: no cover - _ensure_started la ha resuelto
            return 0
        return info.width * info.height * 3

    def _read_exact(self, size: int) -> bytes | None:
        """Lee ``size`` bytes exactos, o ``None`` si el flujo se acabó limpio."""

        chunks: list[bytes] = []
        remaining = size

        while remaining > 0:
            chunk = self._read_chunk(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)

        if remaining == 0:
            return b"".join(chunks)

        if not chunks:
            self._check_exit()
            return None

        code = self._exit_code()
        suffix = (
            f" (ffmpeg terminó con código {code})" if code not in (None, 0) else ""
        )
        raise FrameSourceError(
            f"fotograma incompleto: {size - remaining} de {size} bytes "
            f"en {self._path!r}{suffix}"
        )

    def _read_chunk(self, size: int) -> bytes:
        stream = getattr(self._process, "stdout", None)
        if stream is None:
            raise FrameSourceError("ffmpeg no entregó un flujo de salida")

        try:
            chunk = stream.read(size)
        except (OSError, ValueError) as exc:
            raise FrameSourceError(f"no se pudo leer de ffmpeg: {exc}") from exc

        return chunk or b""

    def _exit_code(self) -> int | None:
        """Código de salida de ffmpeg si ya terminó, sin esperarlo."""

        process = self._process
        if process is None:  # pragma: no cover - sólo con proceso vivo
            return None

        try:
            return process.poll()
        except (OSError, ValueError):  # pragma: no cover
            return None

    def _check_exit(self) -> None:
        """Comprueba cómo terminó ffmpeg y reporta su error con salida acotada."""

        process = self._process
        if process is None:  # pragma: no cover - sólo con proceso vivo
            return

        code = process.poll()
        if code is None:
            # sigue vivo: se termina para poder leer su salida de error
            try:
                process.terminate()
            except (OSError, subprocess.SubprocessError):  # pragma: no cover
                pass
            try:
                process.wait(timeout=self._timeout_s)
            except (subprocess.TimeoutExpired, OSError):  # pragma: no cover
                pass
            code = process.poll()

        if code in (0, None):
            return

        raise FrameSourceError(
            f"ffmpeg terminó con código {code}: {self._stderr_tail()}"
        )

    def _stderr_tail(self) -> str:
        """Lo último que dijo ffmpeg, acotado."""

        stream = getattr(self._process, "stderr", None)
        if stream is None:
            return ""

        try:
            data = stream.read() or b""
        except (OSError, ValueError):  # pragma: no cover
            return ""

        text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
        return _bounded(text, self._stderr_limit)


__all__ = ["FfmpegRawVideoSource", "VideoInfo", "probe_video"]
