"""Rolling live-stream buffer for automatic moment capture.

While the chat monitor runs, Streamlink writes the live stream to stdout as
MPEG-TS. This module slices that byte stream into short chunk files, each
stamped with the wall-clock time its bytes arrived, and keeps only the last few
minutes on disk. When chat spikes, ``capture`` joins the chunks that cover the
moment into one playable ``.ts`` file.

MPEG-TS is a sequence of fixed 188-byte packets, so chunks are cut on packet
boundaries and consecutive chunks can be concatenated byte-for-byte. A clip
may begin mid-GOP; decoders skip ahead to the next keyframe, which is why
captures include a few seconds of lead-in.

Streamlink receives the stream as a viewer would, so arrival times line up
closely with what chat was reacting to.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

TS_PACKET_SIZE = 188
DEFAULT_QUALITY = "720p60,720p,best"


class RecorderError(RuntimeError):
    """Raised when the live stream cannot be recorded or captured."""


class ByteReader(Protocol):
    async def read(self, n: int = -1) -> bytes: ...


@dataclass(frozen=True)
class BufferChunk:
    path: Path
    start: float
    end: float
    size_bytes: int


@dataclass(frozen=True)
class CapturedMoment:
    path: Path
    start: float
    end: float
    size_bytes: int

    @property
    def duration_seconds(self) -> float:
        return max(0.0, self.end - self.start)


def streamlink_command(channel: str, quality: str = DEFAULT_QUALITY) -> list[str]:
    """Build the Streamlink command that writes a Twitch channel to stdout."""

    return [
        sys.executable,
        "-m",
        "streamlink",
        "--stdout",
        "--loglevel",
        "warning",
        f"https://www.twitch.tv/{channel}",
        quality,
    ]


class StreamRecorder:
    """Keep the most recent minutes of a live stream as timestamped chunks."""

    def __init__(
        self,
        channel: str,
        buffer_dir: Path,
        *,
        quality: str = DEFAULT_QUALITY,
        chunk_seconds: float = 2.0,
        buffer_seconds: float = 300.0,
        retry_seconds: float = 15.0,
        command: list[str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if chunk_seconds <= 0 or buffer_seconds <= chunk_seconds:
            raise ValueError("buffer_seconds must be longer than chunk_seconds.")
        self.channel = channel
        self.buffer_dir = Path(buffer_dir)
        self.chunk_seconds = chunk_seconds
        self.buffer_seconds = buffer_seconds
        self.retry_seconds = retry_seconds
        self.command = command or streamlink_command(channel, quality)
        self._clock = clock
        self._chunks: deque[BufferChunk] = deque()
        self._next_index = 0
        self._running = False
        self._last_data_at: float | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------------ status

    @property
    def running(self) -> bool:
        return self._running

    @property
    def receiving(self) -> bool:
        """True when stream data arrived recently."""

        if self._last_data_at is None:
            return False
        return self._clock() - self._last_data_at < max(10.0, self.chunk_seconds * 3)

    def buffered_seconds(self) -> float:
        if not self._chunks:
            return 0.0
        return round(self._chunks[-1].end - self._chunks[0].start, 1)

    def status(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "receiving": self.receiving,
            "buffered_seconds": self.buffered_seconds(),
            "last_error": self.last_error,
        }

    # --------------------------------------------------------------- recording

    async def run(self) -> None:
        """Record until cancelled, retrying while the channel is offline."""

        self.buffer_dir.mkdir(parents=True, exist_ok=True)
        self._running = True
        try:
            while True:
                await self._record_once()
                await asyncio.sleep(self.retry_seconds)
        finally:
            self._running = False

    async def _record_once(self) -> None:
        # Plain subprocess plus reader threads, not asyncio's subprocess API:
        # `uvicorn --reload` on Windows uses an event loop without support for it.
        try:
            process = subprocess.Popen(
                self.command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RecorderError(f"Could not start the recorder: {exc}") from exc

        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        stderr_parts: list[bytes] = []

        def pump_stdout() -> None:
            try:
                while data := process.stdout.read1(256 * 1024):  # type: ignore[union-attr]
                    loop.call_soon_threadsafe(reader.feed_data, data)
                loop.call_soon_threadsafe(reader.feed_eof)
            except RuntimeError:
                pass  # The event loop closed while the app was shutting down.

        def pump_stderr() -> None:
            stderr_parts.append(process.stderr.read())  # type: ignore[union-attr]

        threads = [
            threading.Thread(target=target, daemon=True) for target in (pump_stdout, pump_stderr)
        ]
        for thread in threads:
            thread.start()
        try:
            await self.consume(reader)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            for thread in threads:
                thread.join(timeout=5)
            process.stdout.close()  # type: ignore[union-attr]
            process.stderr.close()  # type: ignore[union-attr]

        stderr = b"".join(stderr_parts).decode("utf-8", "replace").strip()
        if stderr:
            # Streamlink exits with "No playable streams found" while offline.
            self.last_error = stderr.splitlines()[-1][:300]
            logger.info("Streamlink stopped for %s: %s", self.channel, self.last_error)

    async def consume(self, reader: ByteReader) -> None:
        """Slice a byte stream into timestamped chunk files until EOF."""

        pending = bytearray()
        chunk_start: float | None = None
        while True:
            try:
                data = await asyncio.wait_for(reader.read(256 * 1024), self.chunk_seconds)
            except asyncio.TimeoutError:
                # The stream stalled; flush what we have so captures can use it.
                if pending and chunk_start is not None:
                    pending = self._flush(pending, chunk_start, self._clock())
                    chunk_start = None
                continue
            now = self._clock()
            if not data:
                if pending and chunk_start is not None:
                    self._flush(pending, chunk_start, now, final=True)
                return
            self._last_data_at = now
            self.last_error = None
            if chunk_start is None:
                chunk_start = now
            pending.extend(data)
            if now - chunk_start >= self.chunk_seconds:
                pending = self._flush(pending, chunk_start, now)
                # Any remainder (a partial TS packet) belongs to the next chunk.
                chunk_start = now if pending else None

    def _flush(
        self, pending: bytearray, start: float, end: float, *, final: bool = False
    ) -> bytearray:
        usable = len(pending) if final else len(pending) - len(pending) % TS_PACKET_SIZE
        if usable <= 0:
            return pending
        path = self.buffer_dir / f"chunk_{self._next_index:07d}.ts"
        self._next_index += 1
        path.write_bytes(pending[:usable])
        self._chunks.append(BufferChunk(path, start, end, usable))
        self._prune(end)
        return bytearray(pending[usable:])

    def _prune(self, now: float) -> None:
        oldest_allowed = now - self.buffer_seconds
        while self._chunks and self._chunks[0].end < oldest_allowed:
            self._chunks.popleft().path.unlink(missing_ok=True)

    # ----------------------------------------------------------------- capture

    async def capture(
        self,
        start: float,
        end: float,
        output: Path,
        *,
        poll_seconds: float = 0.5,
    ) -> CapturedMoment:
        """Write the buffered video covering ``start``..``end`` to ``output``.

        Waits until the end of the window has been recorded, or until the
        recorder stops, so a capture can be requested the moment chat spikes.
        """

        if end <= start:
            raise ValueError("The capture end must be after its start.")
        ready_at = end + self.chunk_seconds
        while self._running and self._clock() < ready_at:
            await asyncio.sleep(poll_seconds)

        chunks = [chunk for chunk in list(self._chunks) if chunk.end > start and chunk.start < end]
        if not chunks:
            raise RecorderError(
                "No recorded video covers this moment. The stream may be offline "
                "or the buffer had not filled yet."
            )

        output.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with output.open("wb") as target:
                for chunk in chunks:
                    with chunk.path.open("rb") as source:
                        shutil.copyfileobj(source, target)
                    written += chunk.size_bytes
        except FileNotFoundError as exc:
            output.unlink(missing_ok=True)
            raise RecorderError("Part of this moment was removed from the buffer.") from exc
        return CapturedMoment(output, chunks[0].start, chunks[-1].end, written)

    def cleanup(self) -> None:
        """Delete all buffered chunks."""

        while self._chunks:
            self._chunks.popleft().path.unlink(missing_ok=True)
        shutil.rmtree(self.buffer_dir, ignore_errors=True)
