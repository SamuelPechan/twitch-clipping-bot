import unittest
import shutil
import subprocess
import tempfile
from pathlib import Path

import os
from unittest import mock

import vod_studio
from vod_studio import (
    VideoProcessingError,
    _copy_command,
    _filter_path,
    _font_file,
    _render_command,
    _split_seek,
    candidate_windows,
    probe_media,
    render_clip,
)


class SeekTests(unittest.TestCase):
    def test_split_seek_keeps_short_lead_in(self) -> None:
        self.assertEqual(_split_seek(10800.0), (10790.0, 10.0))

    def test_split_seek_near_start_never_goes_negative(self) -> None:
        self.assertEqual(_split_seek(4.0), (0.0, 4.0))
        self.assertEqual(_split_seek(0.0), (0.0, 0.0))

    def test_render_command_seeks_before_and_after_input(self) -> None:
        command = _render_command(
            Path("in.mp4"),
            Path("out.mp4"),
            start=3600.0,
            duration=30.0,
            video_filter="null",
            include_audio=True,
        )
        input_index = command.index("-i")
        seek_indexes = [i for i, arg in enumerate(command) if arg == "-ss"]
        self.assertEqual(len(seek_indexes), 2)
        self.assertLess(seek_indexes[0], input_index)
        self.assertGreater(seek_indexes[1], input_index)
        self.assertEqual(command[seek_indexes[0] + 1], "3590.0")
        self.assertEqual(command[seek_indexes[1] + 1], "10.0")

    def test_copy_command_uses_fast_input_seek(self) -> None:
        command = _copy_command(Path("in.mp4"), Path("out.mp4"), start=3600.0, duration=30.0)
        self.assertLess(command.index("-ss"), command.index("-i"))
        self.assertEqual(command.count("-ss"), 1)


class CaptionFontTests(unittest.TestCase):
    def test_filter_path_escapes_windows_drive_and_backslashes(self) -> None:
        self.assertEqual(
            _filter_path("C:\\Windows\\Fonts\\arialbd.ttf"),
            "C\\:/Windows/Fonts/arialbd.ttf",
        )

    def test_font_override_is_preferred(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            font = Path(temp_dir) / "custom.ttf"
            font.write_bytes(b"not really a font")
            with mock.patch.dict(os.environ, {"CAPTION_FONT_FILE": str(font)}):
                self.assertEqual(_font_file(), str(font))

    def test_missing_font_raises_instead_of_dropping_caption(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, mock.patch.object(
            vod_studio, "_font_file", return_value=None
        ):
            with self.assertRaises(VideoProcessingError):
                render_clip(
                    Path(temp_dir) / "missing.mp4",
                    Path(temp_dir) / "out.mp4",
                    start_seconds=0,
                    duration_seconds=5,
                    caption="hello",
                )


class VODStudioTests(unittest.TestCase):
    def test_short_video_gets_one_full_video_candidate(self) -> None:
        candidates = candidate_windows(20)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["start_seconds"], 0.0)
        self.assertEqual(candidates[0]["duration_seconds"], 20.0)

    def test_long_video_gets_three_bounded_candidates(self) -> None:
        candidates = candidate_windows(600, clip_length=30)
        self.assertEqual(len(candidates), 3)
        for candidate in candidates:
            self.assertGreaterEqual(candidate["start_seconds"], 0.0)
            self.assertEqual(candidate["duration_seconds"], 30.0)
            self.assertLessEqual(candidate["start_seconds"] + candidate["duration_seconds"], 600.0)

    def test_chat_spikes_prioritize_distinct_busy_moments(self) -> None:
        candidates = candidate_windows(
            600,
            clip_length=30,
            activity_points=[
                {
                    "relative_seconds": 110,
                    "recent_messages": 18,
                    "baseline_messages_per_second": 0.2,
                },
                {
                    "relative_seconds": 300,
                    "recent_messages": 7,
                    "baseline_messages_per_second": 0.2,
                },
                {
                    "relative_seconds": 520,
                    "recent_messages": 25,
                    "baseline_messages_per_second": 0.2,
                },
            ],
        )

        self.assertEqual(len(candidates), 3)
        self.assertTrue(all(candidate["label"].startswith("Chat spike") for candidate in candidates))
        self.assertEqual(candidates[0]["start_seconds"], 90.5)
        self.assertEqual(candidates[-1]["start_seconds"], 500.5)

    def test_out_of_range_chat_spikes_use_fallback_candidates(self) -> None:
        candidates = candidate_windows(
            120,
            activity_points=[{"relative_seconds": 300, "recent_messages": 40}],
        )
        self.assertTrue(all(candidate["label"].startswith("Suggested moment") for candidate in candidates))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required for render integration test")
    def test_render_normalizes_vertical_video_with_audio(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.mp4"
            output = root / "rendered.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=360x640:rate=30000/1001",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=1000:sample_rate=48000",
                    "-t",
                    "2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(source),
                ],
                check=True,
                capture_output=True,
            )

            result = render_clip(
                source,
                output,
                start_seconds=0,
                duration_seconds=2,
                orientation="vertical",
                # Characters that are special to FFmpeg filters.
                caption="100% real: it's \\ fine",
            )

            # A warning means a fallback dropped the edit.
            self.assertIsNone(result["warning"])
            self.assertGreater(result["size_bytes"], 0)
            self.assertGreater(result["duration_seconds"], 0)
            self.assertGreater(probe_media(output)["duration_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
