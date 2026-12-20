import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

from stream_recorder import TS_PACKET_SIZE, RecorderError, StreamRecorder, streamlink_command

PACKET = b"G" + b"\x00" * (TS_PACKET_SIZE - 1)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class ScriptedReader:
    """Return scripted byte blocks, advancing the fake clock before each one."""

    def __init__(self, clock: FakeClock, script: list[tuple[float, bytes]]) -> None:
        self.clock = clock
        self.script = list(script)

    async def read(self, n: int = -1) -> bytes:
        await asyncio.sleep(0)
        if not self.script:
            return b""
        advance, data = self.script.pop(0)
        self.clock.now += advance
        return data


class StreamRecorderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_recorder(self, **kwargs) -> StreamRecorder:
        options = {"chunk_seconds": 2.0, "buffer_seconds": 60.0, "clock": self.clock}
        options.update(kwargs)
        return StreamRecorder("example", self.root / "buffer", **options)

    def feed(self, recorder: StreamRecorder, script: list[tuple[float, bytes]]) -> None:
        recorder.buffer_dir.mkdir(parents=True, exist_ok=True)
        asyncio.run(recorder.consume(ScriptedReader(self.clock, script)))

    def test_chunks_are_timestamped_and_packet_aligned(self) -> None:
        recorder = self.make_recorder()
        # 10 one-second reads of 3.5 packets each: chunks cut every 2 seconds.
        block = PACKET * 3 + PACKET[:94]
        self.feed(recorder, [(1.0, block)] * 10)

        chunks = list(recorder._chunks)
        self.assertGreaterEqual(len(chunks), 4)
        for chunk in chunks[:-1]:
            self.assertEqual(chunk.size_bytes % TS_PACKET_SIZE, 0)
            self.assertEqual(chunk.path.stat().st_size, chunk.size_bytes)
        total = sum(chunk.size_bytes for chunk in chunks)
        self.assertEqual(total, len(block) * 10)
        for earlier, later in zip(chunks, chunks[1:]):
            self.assertLessEqual(earlier.start, later.start)

    def test_old_chunks_are_pruned_from_disk(self) -> None:
        recorder = self.make_recorder(buffer_seconds=10.0)
        self.feed(recorder, [(1.0, PACKET * 4)] * 40)
        chunks = list(recorder._chunks)
        self.assertLessEqual(chunks[-1].end - chunks[0].start, 14.0)
        on_disk = sorted(recorder.buffer_dir.glob("chunk_*.ts"))
        self.assertEqual(len(on_disk), len(chunks))

    def test_capture_joins_chunks_covering_the_window(self) -> None:
        recorder = self.make_recorder()
        # One distinct byte value per second so the output can be checked.
        script = [(1.0, bytes([index]) * TS_PACKET_SIZE) for index in range(1, 31)]
        self.feed(recorder, script)

        start, end = 1010.0, 1020.0
        moment = asyncio.run(recorder.capture(start, end, self.root / "moment.ts"))

        data = moment.path.read_bytes()
        self.assertEqual(len(data), moment.size_bytes)
        self.assertLessEqual(moment.start, start + recorder.chunk_seconds)
        self.assertGreaterEqual(moment.end, end - recorder.chunk_seconds)
        self.assertIn(bytes([15]) * TS_PACKET_SIZE, data)
        self.assertNotIn(bytes([2]) * TS_PACKET_SIZE, data)
        self.assertNotIn(bytes([29]) * TS_PACKET_SIZE, data)

    def test_capture_without_video_raises(self) -> None:
        recorder = self.make_recorder()
        with self.assertRaises(RecorderError):
            asyncio.run(recorder.capture(1.0, 5.0, self.root / "moment.ts"))

    def test_capture_waits_for_the_end_of_the_window(self) -> None:
        recorder = self.make_recorder()
        self.feed(recorder, [(1.0, PACKET)] * 10)
        recorder._running = True

        async def scenario() -> float:
            async def stop_later() -> None:
                await asyncio.sleep(0.05)
                self.clock.now += 100
                recorder._running = False

            stopper = asyncio.create_task(stop_later())
            await recorder.capture(1002.0, 1050.0, self.root / "moment.ts", poll_seconds=0.001)
            await stopper
            return self.clock.now

        finished_at = asyncio.run(scenario())
        self.assertGreaterEqual(finished_at, 1050.0)

    def test_run_records_from_a_subprocess_and_cleanup_removes_buffer(self) -> None:
        # The selector loop is what `uvicorn --reload` uses on Windows.
        for loop_factory in (asyncio.new_event_loop, asyncio.SelectorEventLoop):
            with self.subTest(loop_factory=loop_factory):
                self.check_subprocess_recording(loop_factory)

    def check_subprocess_recording(self, loop_factory) -> None:
        packets = 50
        command = [
            sys.executable,
            "-c",
            f"import sys; sys.stdout.buffer.write(b'G' * {TS_PACKET_SIZE * packets})",
        ]
        recorder = StreamRecorder(
            "example",
            self.root / "buffer",
            chunk_seconds=0.05,
            buffer_seconds=60.0,
            retry_seconds=60.0,
            command=command,
        )

        async def scenario() -> None:
            task = asyncio.create_task(recorder.run())
            for _ in range(200):
                await asyncio.sleep(0.05)
                if sum(chunk.size_bytes for chunk in recorder._chunks) >= TS_PACKET_SIZE * packets:
                    break
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        loop = loop_factory()
        try:
            loop.run_until_complete(scenario())
        finally:
            loop.close()
        self.assertEqual(sum(chunk.size_bytes for chunk in recorder._chunks), TS_PACKET_SIZE * packets)
        self.assertFalse(recorder.running)
        recorder.cleanup()
        self.assertFalse(recorder.buffer_dir.exists())

    def test_streamlink_command_targets_channel_and_quality(self) -> None:
        command = streamlink_command("somechannel", "720p")
        self.assertIn("--stdout", command)
        self.assertIn("https://www.twitch.tv/somechannel", command)
        self.assertEqual(command[-1], "720p")


if __name__ == "__main__":
    unittest.main()
