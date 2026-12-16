"""Listen to Twitch chat and create clips when message activity spikes."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SpikeEvent:
    recent_messages: int
    baseline_messages_per_second: float
    observed_at: float


class ChatSpikeDetector:
    """Compare recent chat volume with the preceding rolling baseline."""

    def __init__(
        self,
        *,
        spike_window_seconds: int = 30,
        baseline_window_seconds: int = 300,
        multiplier: float = 2.5,
        minimum_messages: int = 10,
    ) -> None:
        if baseline_window_seconds <= spike_window_seconds:
            raise ValueError("The baseline window must be longer than the spike window.")
        self.spike_window_seconds = spike_window_seconds
        self.baseline_window_seconds = baseline_window_seconds
        self.multiplier = multiplier
        self.minimum_messages = minimum_messages
        self.timestamps: deque[float] = deque()

    def add_message(self, timestamp: float | None = None) -> SpikeEvent | None:
        now = time.monotonic() if timestamp is None else timestamp
        self.timestamps.append(now)

        oldest_allowed = now - self.baseline_window_seconds
        while self.timestamps and self.timestamps[0] < oldest_allowed:
            self.timestamps.popleft()

        recent_cutoff = now - self.spike_window_seconds
        recent_count = sum(timestamp >= recent_cutoff for timestamp in self.timestamps)
        baseline_count = sum(timestamp < recent_cutoff for timestamp in self.timestamps)
        baseline_duration = self.baseline_window_seconds - self.spike_window_seconds
        baseline_rate = baseline_count / baseline_duration
        expected_spike_count = max(
            self.minimum_messages,
            baseline_rate * self.spike_window_seconds * self.multiplier,
        )

        if recent_count >= self.minimum_messages and recent_count >= expected_spike_count:
            return SpikeEvent(recent_count, baseline_rate, now)
        return None


class ChatWatcher:
    def __init__(
        self,
        *,
        api: Any,
        broadcaster: dict[str, Any],
        chat_user_id: str,
        detector: ChatSpikeDetector,
        clip_duration: float = 30,
        clip_title: str = "Chat spike",
        clip_cooldown_seconds: int = 120,
        enable_clipping: bool = False,
        event_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.api = api
        self.broadcaster = broadcaster
        self.chat_user_id = chat_user_id
        self.detector = detector
        self.clip_duration = clip_duration
        self.clip_title = clip_title
        self.clip_cooldown_seconds = clip_cooldown_seconds
        self.enable_clipping = enable_clipping
        self.event_callback = event_callback
        self.connection: Any = None
        self.last_clip_at = 0.0

    async def _emit_event(self, event: dict[str, Any]) -> None:
        if self.event_callback:
            await self.event_callback(event)

    async def _subscribe(self, session_message: dict[str, Any]) -> None:
        status, _ = self.api.subscribe_to_chat(
            broadcaster_user_id=self.broadcaster["id"],
            user_id=self.chat_user_id,
            session_id=session_message["session_id"],
        )
        if status == 202:
            logger.info("Subscribed to %s's chat.", self.broadcaster["display_name"])
        else:
            logger.info("The Twitch chat subscription already exists.")

    async def _handle_notification(self, message: dict[str, Any]) -> None:
        event = message.get("payload", {}).get("event", {})
        chat_message = event.get("message", {}).get("text", "")
        if not chat_message:
            return

        spike = self.detector.add_message()
        logger.debug("Chat message from %s: %s", event.get("chatter_user_name"), chat_message)
        if spike is None:
            return

        now = time.monotonic()
        if now - self.last_clip_at < self.clip_cooldown_seconds:
            return

        logger.info(
            "Chat spike detected: %s messages in %ss (baseline %.2f messages/s).",
            spike.recent_messages,
            self.detector.spike_window_seconds,
            spike.baseline_messages_per_second,
        )
        await self._emit_event(
            {
                "type": "spike",
                "recent_messages": spike.recent_messages,
                "baseline_messages_per_second": round(
                    spike.baseline_messages_per_second, 3
                ),
                "message": chat_message,
            }
        )
        self.last_clip_at = now

        if not self.enable_clipping:
            logger.info("Clipping is disabled. Use --enable-clipping to create Twitch clips.")
            return

        clip = await asyncio.to_thread(
            self.api.create_clip,
            broadcaster_id=self.broadcaster["id"],
            title=self.clip_title,
            duration=self.clip_duration,
        )
        logger.info("Clip requested: %s", clip.get("edit_url") or clip.get("id"))
        await self._emit_event(
            {
                "type": "clip",
                "clip_id": clip.get("id"),
                "edit_url": clip.get("edit_url"),
            }
        )

    async def _handle_revocation(self, message: dict[str, Any]) -> None:
        payload = message.get("payload", {})
        logger.error("Subscription revoked: %s", payload.get("subscription", {}).get("status"))

    async def run(self) -> None:
        from websocket_connection import TwitchEventSubConnection

        self.connection = TwitchEventSubConnection()
        await self.connection.run(
            on_session=self._subscribe,
            on_notification=self._handle_notification,
            on_revocation=self._handle_revocation,
        )
