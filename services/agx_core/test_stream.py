"""Controla el stream de prueba (loop de ffmpeg) hacia MediaMTX.

Sirve para probar el worker del pantógrafo por RTSP sin una GoPro conectada:
se publica un clip en bucle (o una fuente sintética) en un path dedicado con
``record: no``, de modo que no ensucia el catálogo real.
"""

from __future__ import annotations

import os
import subprocess
import time

DEFAULT_RTSP_BASE = "rtsp://127.0.0.1:8554"
DEFAULT_PATH = "gopro_test_cam1"
CLIP_ENV = "PANTOGRAPH_TEST_CLIP"
TERMINATE_GRACE_SECONDS = 3.0


class TestStreamController:
    """Un único proceso ffmpeg que publica el stream de prueba."""

    def __init__(
        self,
        *,
        rtsp_base: str | None = None,
        path: str | None = None,
        ffmpeg_binary: str = "ffmpeg",
    ) -> None:
        self._rtsp_base = (
            rtsp_base
            or os.getenv("PANTOGRAPH_TEST_RTSP_BASE", DEFAULT_RTSP_BASE)
        ).rstrip("/")
        self._path = path or os.getenv("PANTOGRAPH_TEST_PATH", DEFAULT_PATH)
        self._ffmpeg = ffmpeg_binary
        self._process: subprocess.Popen | None = None
        self._started_at: float | None = None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def target(self) -> str:
        return f"{self._rtsp_base}/{self._path}"

    def _command(self, clip: str | None) -> list[str]:
        """El comando ffmpeg: clip en bucle o fuente sintética ``testsrc2``."""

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
                clip,
                "-c:v",
                "copy",
                "-bsf:v",
                "h264_mp4toannexb",
            ]
        else:
            source = [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1280x720:rate=30",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "30",
            ]

        return base + source + ["-an", "-f", "rtsp", self.target]

    def start(self, clip: str | None = None) -> dict:
        if self.running:
            return self.status()

        self._process = subprocess.Popen(
            self._command(clip or os.getenv(CLIP_ENV)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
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
            "clip": os.getenv(CLIP_ENV),
            "started_at": self._started_at,
        }
