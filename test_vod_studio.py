import unittest
import shutil
import subprocess
import tempfile
from pathlib import Path

from vod_studio import candidate_windows, probe_media, render_clip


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
            )

            self.assertGreater(result["size_bytes"], 0)
            self.assertGreater(result["duration_seconds"], 0)
            self.assertGreater(probe_media(output)["duration_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
