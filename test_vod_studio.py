import unittest

from vod_studio import candidate_windows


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


if __name__ == "__main__":
    unittest.main()
