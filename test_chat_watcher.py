import unittest

from chat_watcher import ChatSpikeDetector


class ChatSpikeDetectorTests(unittest.TestCase):
    def test_quiet_chat_does_not_trigger(self) -> None:
        detector = ChatSpikeDetector(
            spike_window_seconds=10,
            baseline_window_seconds=60,
            multiplier=2,
            minimum_messages=5,
        )
        for timestamp in range(0, 20, 5):
            self.assertIsNone(detector.add_message(timestamp=float(timestamp)))

    def test_burst_triggers_after_minimum(self) -> None:
        detector = ChatSpikeDetector(
            spike_window_seconds=10,
            baseline_window_seconds=60,
            multiplier=2,
            minimum_messages=5,
        )
        for timestamp in range(0, 50, 10):
            detector.add_message(timestamp=float(timestamp))

        spike = None
        for index in range(5):
            spike = detector.add_message(timestamp=50.0 + index)

        self.assertIsNotNone(spike)
        assert spike is not None
        self.assertEqual(spike.recent_messages, 5)


if __name__ == "__main__":
    unittest.main()
