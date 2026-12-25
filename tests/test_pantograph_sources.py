"""Tests de las fuentes de fotogramas y de la frontera de dispositivo.

Ni ffmpeg, ni torch, ni Kornia, ni hardware: el proceso de ffmpeg, su flujo
de bytes y la disponibilidad de CUDA son costuras inyectables, así que se
puede ejercitar el final de flujo, un fotograma incompleto, un fallo de
arranque, un CUDA que no está y un cierre limpio sin nada instalado.

Se comprueban dos escenarios del contrato:

- «Local MP4»: los fotogramas del vídeo local entran por el mismo
  ``Processor`` que los de GStreamer, con los mismos metadatos.
- «Backend equivalence path»: sólo cambia el dispositivo resuelto; el
  algoritmo es el mismo.
"""

from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from services.pantograph_worker.contracts import (
    FrameSourceError,
    RawFrame,
)
from services.pantograph_worker.sources import ffmpeg_rawvideo, gstreamer
from services.pantograph_worker.tensor import (
    DeviceContext,
    DeviceUnavailableError,
    RawFrameTensorizer,
    resolve_device_context,
)

WIDTH = 4
HEIGHT = 3
FRAME_BYTES = WIDTH * HEIGHT * 3
FPS = 25.0

FFMPEG_STDERR = (
    "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':\n"
    "  Duration: 00:00:04.00, start: 0.000000, bitrate: 1234 kb/s\n"
    "  Stream #0:0(und): Video: h264 (High) (avc1 / 0x31637661), "
    "yuv420p(tv, top first), 1280x720 [SAR 1:1 DAR 16:9], 3711 kb/s, "
    "30 fps, 30 tbr, 15360 tbn (default)\n"
)


class FakeStream:
    """Flujo de bytes de mentira: entrega lo que se le pide y luego se agota."""

    def __init__(self, payload: bytes = b"", chunk: int | None = None) -> None:
        self._payload = payload
        self._offset = 0
        self._chunk = chunk
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self._chunk is not None:
            size = min(size, self._chunk)
        if size < 0:
            size = len(self._payload) - self._offset
        chunk = self._payload[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class FakeProcess:
    """Proceso de mentira: flujos, código de salida y señales."""

    def __init__(
        self,
        *,
        payload: bytes = b"",
        stderr: bytes = b"",
        code: int = 0,
        hang: bool = False,
    ) -> None:
        self.stdout = FakeStream(payload)
        self.stderr = FakeStream(stderr)
        self._code = code
        self._hang = hang
        self.terminated = False
        self.killed = False

    def poll(self) -> int:
        return self._code

    def wait(self, timeout: float | None = None) -> int:
        if self._hang:
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout or 0)
        return self._code

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


def _info(width: int = WIDTH, height: int = HEIGHT, fps: float = FPS) -> ffmpeg_rawvideo.VideoInfo:
    return ffmpeg_rawvideo.VideoInfo(width=width, height=height, fps=fps)


def _source(process: FakeProcess | None = None, **kwargs) -> ffmpeg_rawvideo.FfmpegRawVideoSource:
    """Fuente de ffmpeg con la sonda y el proceso de mentira."""

    created: list[FakeProcess] = []

    def factory(command):
        if process is not None:
            return process
        fake = FakeProcess(**kwargs.pop("process_kwargs", {}))
        created.append(fake)
        return fake

    kwargs.setdefault("probe", lambda path: _info())
    return ffmpeg_rawvideo.FfmpegRawVideoSource(
        "clip.mp4",
        process_factory=factory,
        **kwargs,
    )


class FrameContractTests(unittest.TestCase):
    """Los metadatos son los mismos para todas las fuentes."""

    def test_a_raw_frame_knows_how_many_bytes_it_weighs(self):
        frame = RawFrame(data=b"\x00" * FRAME_BYTES, width=WIDTH, height=HEIGHT)

        self.assertEqual(frame.frame_bytes, FRAME_BYTES)
        self.assertEqual(frame.channels, 3)
        self.assertEqual(frame.timestamp_ns, 0)

    def test_the_gstreamer_frame_is_a_raw_frame(self):
        frame = gstreamer.VideoFrame(data=b"\x00" * 3, width=320, height=240)

        self.assertIsInstance(frame, RawFrame)
        self.assertEqual(frame.frame_bytes, 320 * 240 * 3)

    def test_both_adapters_expose_the_same_contract(self):
        for adapter in (
            ffmpeg_rawvideo.FfmpegRawVideoSource,
            gstreamer.GstFrameSource,
        ):
            with self.subTest(adapter=adapter.__name__):
                self.assertTrue(callable(adapter.read))
                self.assertTrue(callable(adapter.close))


class FfmpegSourceTests(unittest.TestCase):
    """Escenario «Local MP4»: fotogramas exactos y errores acotados."""

    def test_the_command_is_the_rawvideo_pipe(self):
        source = _source()

        self.assertEqual(
            source.command(),
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                "clip.mp4",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
        )

    def test_a_frame_is_read_exactly(self):
        payload = bytes(range(FRAME_BYTES))
        source = _source(process=FakeProcess(payload=payload))

        frame = source.read()

        self.assertIsNotNone(frame)
        self.assertEqual(frame.data, payload)
        self.assertEqual(frame.width, WIDTH)
        self.assertEqual(frame.height, HEIGHT)
        self.assertEqual(frame.channels, 3)

    def test_the_timestamps_come_from_the_index_and_the_fps(self):
        payload = bytes(FRAME_BYTES)
        source = _source(process=FakeProcess(payload=payload * 3))

        first = source.read()
        second = source.read()
        third = source.read()

        self.assertEqual(first.timestamp_ns, 0)
        self.assertEqual(second.timestamp_ns, int(round(1_000_000_000 / FPS)))
        self.assertEqual(third.timestamp_ns, int(round(2_000_000_000 / FPS)))

    def test_a_clean_end_of_stream_returns_none(self):
        source = _source(process=FakeProcess(payload=b""))

        self.assertIsNone(source.read())

    def test_a_partial_frame_is_an_error(self):
        source = _source(process=FakeProcess(payload=b"\x00" * (FRAME_BYTES - 5)))

        with self.assertRaises(FrameSourceError) as ctx:
            source.read()

        self.assertIn("incompleto", str(ctx.exception))

    def test_a_non_zero_exit_is_reported_with_its_stderr(self):
        source = _source(
            process=FakeProcess(payload=b"", stderr=b"Invalid data found", code=1)
        )

        with self.assertRaises(FrameSourceError) as ctx:
            source.read()

        self.assertIn("código 1", str(ctx.exception))
        self.assertIn("Invalid data found", str(ctx.exception))

    def test_the_stderr_in_the_error_is_bounded(self):
        noise = b"x" * 10_000
        source = _source(
            process=FakeProcess(payload=b"", stderr=noise, code=2),
            stderr_limit=64,
        )

        with self.assertRaises(FrameSourceError) as ctx:
            source.read()

        self.assertLess(len(str(ctx.exception)), 200)

    def test_a_missing_ffmpeg_is_reported(self):
        def factory(command):
            raise FileNotFoundError("ffmpeg")

        source = ffmpeg_rawvideo.FfmpegRawVideoSource(
            "clip.mp4",
            probe=lambda path: _info(),
            process_factory=factory,
        )

        with self.assertRaises(FrameSourceError) as ctx:
            source.read()

        self.assertIn("ffmpeg", str(ctx.exception))

    def test_a_spawn_failure_is_reported(self):
        def factory(command):
            raise OSError("no se pudo crear el proceso")

        source = ffmpeg_rawvideo.FfmpegRawVideoSource(
            "clip.mp4",
            probe=lambda path: _info(),
            process_factory=factory,
        )

        with self.assertRaises(FrameSourceError) as ctx:
            source.read()

        self.assertIn("arrancar ffmpeg", str(ctx.exception))

    def test_a_probe_failure_is_reported(self):
        def probe(path):
            raise FrameSourceError("ffmpeg no ha podido leer el vídeo")

        source = ffmpeg_rawvideo.FfmpegRawVideoSource(
            "clip.mp4",
            probe=probe,
            process_factory=lambda command: FakeProcess(),
        )

        with self.assertRaises(FrameSourceError):
            source.read()

    def test_the_configured_size_skips_the_probe(self):
        calls: list[str] = []

        def probe(path):
            calls.append(path)
            return _info()

        source = ffmpeg_rawvideo.FfmpegRawVideoSource(
            "clip.mp4",
            width=WIDTH,
            height=HEIGHT,
            fps=FPS,
            probe=probe,
            process_factory=lambda command: FakeProcess(payload=bytes(FRAME_BYTES)),
        )

        source.read()

        self.assertEqual(calls, [])

    def test_close_is_idempotent(self):
        process = FakeProcess(payload=bytes(FRAME_BYTES))
        source = _source(process=process)
        source.read()

        source.close()
        source.close()

        self.assertTrue(process.terminated)
        self.assertFalse(process.killed)

    def test_close_kills_a_process_that_does_not_stop(self):
        process = FakeProcess(payload=bytes(FRAME_BYTES), hang=True)
        source = _source(process=process)
        source.read()

        source.close()

        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)

    def test_reading_after_close_is_an_error(self):
        source = _source(process=FakeProcess())

        source.close()

        with self.assertRaises(FrameSourceError):
            source.read()


class ProbeTests(unittest.TestCase):
    """La lectura de la salida de ffmpeg, sin ffmpeg."""

    def test_the_size_and_the_fps_are_parsed(self):
        info = ffmpeg_rawvideo.parse_video_info(FFMPEG_STDERR)

        self.assertEqual(info.width, 1280)
        self.assertEqual(info.height, 720)
        self.assertEqual(info.fps, 30.0)

    def test_a_video_without_a_stream_is_an_error(self):
        with self.assertRaises(FrameSourceError):
            ffmpeg_rawvideo.parse_video_info("Input #0, mov, from 'clip.mp4':\n")


class DeviceBoundaryTests(unittest.TestCase):
    """Escenario «Backend equivalence path»: un solo dispositivo resuelto."""

    def test_auto_uses_cuda_when_it_is_available(self):
        context = resolve_device_context("auto", cuda_available=True)

        self.assertEqual(context.device, "cuda")
        self.assertTrue(context.is_cuda)
        self.assertEqual(context.requested, "auto")

    def test_auto_falls_back_to_cpu(self):
        context = resolve_device_context("auto", cuda_available=False)

        self.assertEqual(context.device, "cpu")
        self.assertFalse(context.is_cuda)

    def test_cpu_is_always_cpu(self):
        context = resolve_device_context("cpu", cuda_available=True)

        self.assertEqual(context.device, "cpu")

    def test_explicit_cuda_works_when_it_is_available(self):
        context = resolve_device_context("cuda", cuda_available=True)

        self.assertEqual(context.device, "cuda")

    def test_explicit_cuda_without_cuda_is_an_actionable_error(self):
        with self.assertRaises(DeviceUnavailableError) as ctx:
            resolve_device_context("cuda", cuda_available=False)

        self.assertIn("CUDA", str(ctx.exception))
        self.assertIn("cpu", str(ctx.exception))

    def test_an_unknown_device_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_device_context("gpu", cuda_available=False)

    def test_the_tensorizer_places_the_frame_in_the_resolved_device(self):
        seen: dict = {}

        def converter(data, width, height, *, channels=3, device=None):
            seen["data"] = data
            seen["width"] = width
            seen["height"] = height
            seen["channels"] = channels
            seen["device"] = device
            return "tensor"

        tensorizer = RawFrameTensorizer(
            DeviceContext(requested="auto", device="cpu"),
            converter=converter,
        )
        frame = RawFrame(data=b"\x01\x02\x03", width=WIDTH, height=HEIGHT)

        self.assertEqual(tensorizer.to_tensor(frame), "tensor")
        self.assertEqual(seen["data"], b"\x01\x02\x03")
        self.assertEqual(seen["width"], WIDTH)
        self.assertEqual(seen["height"], HEIGHT)
        self.assertEqual(seen["channels"], 3)
        self.assertEqual(seen["device"], "cpu")

    def test_the_tensorizer_keeps_the_context(self):
        tensorizer = RawFrameTensorizer(
            DeviceContext(requested="auto", device="cpu"),
            converter=lambda *args, **kwargs: None,
        )

        self.assertEqual(tensorizer.context.device, "cpu")
        self.assertEqual(tensorizer.context.to_dict(), {"requested": "auto", "device": "cpu"})

    def test_the_device_boundary_is_resolved_once(self):
        with mock.patch(
            "services.pantograph_worker.tensor.cuda_is_available",
            return_value=False,
        ):
            context = resolve_device_context("auto")

        self.assertEqual(context.device, "cpu")


class GstSourceTests(unittest.TestCase):
    """La fuente de producción con el mismo contrato."""

    def test_the_gstreamer_source_delivers_raw_frames(self):
        class _Reader:
            def __init__(self, pipeline, **kwargs):
                self._frame = gstreamer.VideoFrame(
                    data=b"\x00" * 6,
                    width=2,
                    height=1,
                    timestamp_ns=123,
                )

            def read_frame(self):
                return self._frame

            def disconnect(self):
                self.closed = True

        source = gstreamer.GstFrameSource("pipeline", reader=_Reader("pipeline"))

        frame = source.read()

        self.assertIsInstance(frame, RawFrame)
        self.assertEqual(frame.width, 2)
        self.assertEqual(frame.height, 1)
        self.assertEqual(frame.timestamp_ns, 123)

    def test_the_gstreamer_source_closes_the_reader(self):
        class _Reader:
            def __init__(self, pipeline, **kwargs):
                self.closed = False

            def read_frame(self):
                return None

            def disconnect(self):
                self.closed = True

        reader = _Reader("pipeline")
        source = gstreamer.GstFrameSource("pipeline", reader=reader)

        source.close()
        source.close()

        self.assertTrue(reader.closed)

    def test_the_old_import_path_still_works(self):
        from services.pantograph_worker import gstreamer_source

        self.assertIs(gstreamer_source.GstFrameReader, gstreamer.GstFrameReader)
        self.assertIs(
            gstreamer_source.build_rtsp_pipeline,
            gstreamer.build_rtsp_pipeline,
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
