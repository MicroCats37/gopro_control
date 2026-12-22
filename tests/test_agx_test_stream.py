"""Tests del controlador del stream de prueba (loop ffmpeg siempre a 720p)."""

import os
import tempfile
import unittest
from pathlib import Path

from services.agx_core.test_stream import TestStreamController, UnknownClipError


class TestStreamControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clips_dir = Path(self.tmp.name)
        (self.clips_dir / "GX050235.mp4").write_bytes(b"fake")
        (self.clips_dir / "GX030235.mp4").write_bytes(b"fake")
        (self.clips_dir / "nota.txt").write_text("x", encoding="utf-8")
        self._previous_clip = os.environ.pop("PANTOGRAPH_TEST_CLIP", None)
        self.controller = TestStreamController(
            rtsp_base="rtsp://127.0.0.1:8554",
            path="gopro_test_cam1",
            clips_dir=self.clips_dir,
        )

    def tearDown(self):
        if self._previous_clip is not None:
            os.environ["PANTOGRAPH_TEST_CLIP"] = self._previous_clip
        self.tmp.cleanup()

    def test_clips_lists_only_mp4_files(self):
        self.assertEqual(
            self.controller.clips(),
            ["GX030235.mp4", "GX050235.mp4"],
        )

    def test_clips_is_empty_when_the_directory_is_missing(self):
        controller = TestStreamController(clips_dir=self.clips_dir / "nope")

        self.assertEqual(controller.clips(), [])

    def test_resolve_accepts_a_known_clip(self):
        self.assertEqual(
            self.controller.resolve("GX050235.mp4"),
            "GX050235.mp4",
        )

    def test_resolve_rejects_unknown_paths_and_traversal(self):
        for bad in (
            "nope.mp4",
            "../GX050235.mp4",
            "/etc/passwd",
            "GX050235.mp4/../x",
            "sub/GX050235.mp4",
        ):
            with self.subTest(clip=bad):
                with self.assertRaises(UnknownClipError):
                    self.controller.resolve(bad)

    def test_resolve_without_clip_falls_back_to_the_synthetic_source(self):
        self.assertIsNone(self.controller.resolve(None))

    def test_command_loops_the_clip_and_publishes_720p(self):
        command = self.controller._command("GX050235.mp4")

        self.assertIn("-stream_loop", command)
        self.assertIn(str(self.clips_dir / "GX050235.mp4"), command)
        self.assertEqual(command[command.index("-vf") + 1], "scale=1280:720")
        self.assertEqual(command[command.index("-c:v") + 1], "libx264")
        self.assertIn("-an", command)
        self.assertEqual(command[-1], "rtsp://127.0.0.1:8554/gopro_test_cam1")

    def test_synthetic_command_is_also_720p(self):
        command = self.controller._command(None)

        self.assertIn("testsrc2=size=1280x720:rate=30", command)
        self.assertEqual(command[command.index("-vf") + 1], "scale=1280:720")
        self.assertEqual(command[-1], "rtsp://127.0.0.1:8554/gopro_test_cam1")


if __name__ == "__main__":
    unittest.main()
