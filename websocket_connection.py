"""Resilient Twitch EventSub WebSocket connection."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets


logger = logging.getLogger(__name__)
MessageHandler = Callable[[dict[str, Any]], Awaitable[None]]


class TwitchEventSubConnection:
    def __init__(self, uri: str = "wss://eventsub.wss.twitch.tv/ws") -> None:
        self.uri = uri

    async def run(
        self,
        *,
        on_session: MessageHandler,
        on_notification: MessageHandler,
        on_revocation: MessageHandler | None = None,
    ) -> None:
        """Run until cancelled, reconnecting after normal network failures."""

        reconnect_uri = self.uri
        retry_delay = 2

        while True:
            try:
                async with websockets.connect(
                    reconnect_uri,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=10,
                    max_size=4 * 1024 * 1024,
                ) as websocket:
                    logger.info("Connected to Twitch EventSub WebSocket.")
                    welcome = json.loads(await websocket.recv())
                    metadata = welcome.get("metadata", {})
                    if metadata.get("message_type") != "session_welcome":
                        raise RuntimeError("Twitch did not send an EventSub welcome message.")

                    session_id = welcome["payload"]["session"]["id"]
                    await on_session({"session_id": session_id})
                    retry_delay = 2

                    async for raw_message in websocket:
                        message = json.loads(raw_message)
                        message_type = message.get("metadata", {}).get("message_type")

                        if message_type == "session_keepalive":
                            continue
                        if message_type == "notification":
                            await on_notification(message)
                            continue
                        if message_type == "session_reconnect":
                            reconnect_uri = message["payload"]["session"]["reconnect_url"]
                            logger.info("Twitch requested a WebSocket reconnect.")
                            break
                        if message_type == "revocation":
                            if on_revocation:
                                await on_revocation(message)
                            logger.error("Twitch revoked the EventSub subscription.")
                            return

                    if reconnect_uri != self.uri:
                        continue

            except asyncio.CancelledError:
                raise
            except (OSError, websockets.exceptions.WebSocketException) as exc:
                logger.warning("Twitch WebSocket disconnected: %s", exc)
                reconnect_uri = self.uri

            logger.info("Retrying Twitch WebSocket connection in %s seconds.", retry_delay)
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
