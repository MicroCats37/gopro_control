"""Controla el stream de prueba (loop de ffmpeg) hacia MediaMTX.

Sirve para probar el worker del pantógrafo por RTSP sin una GoPro conectada:
se publica un clip en bucle (o una fuente sintética) en un path dedicado con
``record: no``, de modo que no ensucia el catálogo real.

El clip se elige de un directorio de clips de prueba (``PANTOGRAPH_TEST_CLIPS_DIR``)
y **siempre se publica a 1280x720**, así el worker recibe el mismo formato que
con una cámara real sin importar la resolución del archivo original.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

DEFAULT_RTSP_BASE = "rtsp://127.0.0.1:8554"
DEFAULT_PATH = "gopro_test_cam1"
DEFAULT_CLIPS_DIR = "/home/jetson/gopro_media/test_clips"
CLIP_ENV = "PANTOGRAPH_TEST_CLIP"
CLIPS_DIR_ENV = "PANTOGRAPH_TEST_CLIPS_DIR"
TERMINATE_GRACE_SECONDS = 3.0
TEST_WIDTH = 1280
TEST_HEIGHT = 720
TEST_FPS = 30


class UnknownClipError(ValueError):
    """El clip pedido no existe en el directorio de clips de prueba."""


class TestStreamController:
    """Un único proceso ffmpeg que publica el stream de prueba."""

    def __init__(
        self,
        *,
        rtsp_base: str | None = None,
        path: str | None = None,
        ffmpeg_binary: str = "ffmpeg",
        clips_dir: str | Path | None = None,
    ) -> None:
        self._rtsp_base = (
            rtsp_base
            or os.getenv("PANTOGRAPH_TEST_RTSP_BASE", DEFAULT_RTSP_BASE)
        ).rstrip("/")
        self._path = path or os.getenv("PANTOGRAPH_TEST_PATH", DEFAULT_PATH)
        self._ffmpeg = ffmpeg_binary
        self._clips_dir = Path(
            clips_dir or os.getenv(CLIPS_DIR_ENV, DEFAULT_CLIPS_DIR)
        )
        self._process: subprocess.Popen | None = None
        self._started_at: float | None = None
        self._clip: str | None = None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def target(self) -> str:
        return f"{self._rtsp_base}/{self._path}"

    @property
    def clips_dir(self) -> Path:
        return self._clips_dir

    def clips(self) -> list[str]:
        """Nombres de los clips disponibles (solo el nombre, sin ruta)."""

        try:
            return sorted(
                item.name
                for item in self._clips_dir.glob("*.mp4")
                if item.is_file()
            )
        except OSError:
            return []

    def resolve(self, clip: str | None) -> str | None:
        """Valida el clip pedido y devuelve su nombre, o ``None`` (sintético).

        Sin ``clip`` se usa ``PANTOGRAPH_TEST_CLIP``; sin nada, fuente sintética.
        """

        if clip is None:
            clip = os.getenv(CLIP_ENV)
            if not clip:
                return None

        name = Path(str(clip)).name
        if name != str(clip) or name not in self.clips():
            raise UnknownClipError(str(clip))
        return name

    def _command(self, clip: str | None) -> list[str]:
        """El comando ffmpeg: clip en bucle a 720p o fuente sintética."""

        base = [
            self._ffmpeg,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-re",
        ]

        if clip:
            source = [
                "-stream_loop",
                "-1",
                "-i",
                str(self._clips_dir / clip),
            ]
        else:
            source = [
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={TEST_WIDTH}x{TEST_HEIGHT}:rate={TEST_FPS}",
            ]

        encode = [
            "-vf",
            f"scale={TEST_WIDTH}:{TEST_HEIGHT}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(TEST_FPS),
            "-r",
            str(TEST_FPS),
        ]

        return base + source + encode + ["-an", "-f", "rtsp", self.target]

    def start(self, clip: str | None = None) -> dict:
        if self.running:
            return self.status()

        name = self.resolve(clip)
        self._process = subprocess.Popen(
            self._command(name),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._clip = name
        self._started_at = time.monotonic()
        return self.status()

    def stop(self) -> dict:
        if self._process is not None:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=TERMINATE_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=TERMINATE_GRACE_SECONDS)
            self._process = None
        self._started_at = None
        return self.status()

    def status(self) -> dict:
        return {
            "running": self.running,
            "pid": self._process.pid if self.running else None,
            "path": self._path,
            "rtsp_url": self.target,
            "clip": self._clip,
            "clips_dir": str(self._clips_dir),
            "started_at": self._started_at,
        }
