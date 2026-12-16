from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import extract_selected_frames as selected  # noqa: E402
from extract_verified_frame import extract_frame  # noqa: E402


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 ffmpeg/ffprobe")
class SelectedFrameFastTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.source_root = Path(self.temp.name) / "source"
        self.source_root.mkdir()
        self.source = self.source_root / "offset.mp4"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", "testsrc2=size=640x360:rate=30:duration=8",
                "-output_ts_offset", "5", "-c:v", "libx264", "-g", "60", "-bf", "3",
                "-pix_fmt", "yuv420p", "-y", str(self.source),
            ],
            check=True,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_fast_seek_returns_verified_source_pts_and_clip_time(self) -> None:
        output = self.source_root / "stage" / "frame.png"
        with patch.object(selected.subprocess, "run", wraps=subprocess.run) as spy:
            records = selected.extract_selected_frames(
                self.source, [(2.13, output)], self.source_root
            )

        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["source_time_base"], "1/15360")
        self.assertAlmostEqual(record["actual_clip_seconds"], 2.13, delta=1 / 30)
        self.assertAlmostEqual(record["actual_source_seconds"], 7.13, delta=1 / 30)
        self.assertEqual(record["image_dimensions"], [640, 360])
        self.assertEqual(record["extraction_method"], "accurate_input_seek_with_verified_source_pts")
        self.assertTrue(output.is_file())
        with Image.open(output) as image:
            self.assertEqual(image.size, (640, 360))

        exact_output = self.source_root / "stage" / "exact-reference.png"
        extract_frame(
            self.source,
            record["actual_source_pts_ticks"],
            record["source_time_base"],
            exact_output,
            self.source_root,
            "ffmpeg",
            "ffprobe",
            expected_source_sha256=record["source_sha256"],
            expected_source_size=record["source_size"],
            expected_source_mtime_ns=record["source_mtime_ns"],
        )
        with Image.open(output) as actual, Image.open(exact_output) as reference:
            self.assertEqual(list(actual.getdata()), list(reference.getdata()))

        seek_commands = [
            call.args[0] for call in spy.call_args_list
            if "showinfo" in call.args[0]
        ]
        self.assertEqual(len(seek_commands), 1)
        self.assertLess(seek_commands[0].index("-ss"), seek_commands[0].index("-i"))
        self.assertIn("-accurate_seek", seek_commands[0])

    def test_failed_time_tolerance_publishes_nothing(self) -> None:
        output = self.source_root / "stage" / "frame.png"
        with self.assertRaisesRegex(RuntimeError, "seek_frame_time_drift"):
            selected.extract_selected_frames(
                self.source, [(2.001, output)], self.source_root, max_drift_seconds=0
            )
        self.assertFalse(output.exists())

    def test_output_filename_uses_actual_decoded_time(self) -> None:
        requested_name = "人物_林梅_站立_平静_第01集_00分02.1秒.png"
        requested = self.source_root / "stage" / requested_name
        record = selected.extract_selected_frames(
            self.source, [(2.16, requested)], self.source_root
        )[0]
        expected = self.source_root / "stage" / "人物_林梅_站立_平静_第01集_00分02.2秒.png"
        self.assertEqual(Path(record["image_file"]), expected.resolve())
        self.assertTrue(expected.is_file())
        self.assertFalse(requested.exists())

    def test_output_must_stay_under_source_directory(self) -> None:
        with self.assertRaisesRegex(ValueError, "输出图片必须位于指定源目录内"):
            selected.extract_selected_frames(
                self.source, [(2.0, Path(self.temp.name) / "outside.png")], self.source_root
            )


if __name__ == "__main__":
    unittest.main()
