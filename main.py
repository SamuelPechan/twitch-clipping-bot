"""Command-line entry point for the Twitch clipper."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

from chat_watcher import ChatSpikeDetector, ChatWatcher
from get_streamer import TwitchAPI
from get_token import DEFAULT_SCOPES, TokenManager


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be a number.") from exc


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create Twitch clips from chat activity spikes.")
    parser.add_argument(
        "--auth",
        action="store_true",
        help="Authorize the Twitch account and save the token, then exit.",
    )
    parser.add_argument("--streamer", help="Twitch channel to monitor; overrides STREAMER_NAME.")
    parser.add_argument(
        "--enable-clipping",
        action="store_true",
        help="Actually request Twitch clips when a spike is detected.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the Twitch authorization URL without opening a browser.",
    )
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    env_path = Path(".env")
    load_dotenv(env_path, override=False)
    token_manager = TokenManager(env_path)

    if args.auth:
        token_manager.authorize(
            scopes=DEFAULT_SCOPES,
            open_browser=not args.no_browser,
        )
        print("Twitch authorization succeeded. Token details were saved to .env.")
        return 0

    client_id, _ = token_manager.client_credentials()
    access_token = token_manager.get_user_access_token(
        required_scopes=DEFAULT_SCOPES,
        open_browser=not args.no_browser,
    )
    api = TwitchAPI(client_id, access_token)
    authenticated_user = api.get_authenticated_user()

    streamer_name = args.streamer or os.getenv("STREAMER_NAME")
    if not streamer_name:
        streamer_name = input("Enter the Twitch streamer to monitor: ").strip()
    if not streamer_name:
        raise ValueError("A Twitch streamer name is required.")

    broadcaster = api.get_user(streamer_name)
    stream = api.get_stream(broadcaster["id"])
    if stream:
        logging.info("%s is live: %s", broadcaster["display_name"], stream["title"])
    else:
        logging.warning("%s is currently offline; waiting for chat events anyway.", broadcaster["display_name"])

    detector = ChatSpikeDetector(
        spike_window_seconds=_env_int("CHAT_SPIKE_WINDOW_SECONDS", 30),
        baseline_window_seconds=_env_int("CHAT_BASELINE_WINDOW_SECONDS", 300),
        multiplier=_env_float("CHAT_SPIKE_MULTIPLIER", 2.5),
        minimum_messages=_env_int("MIN_MESSAGES_FOR_SPIKE", 10),
    )
    enable_clipping = args.enable_clipping or _env_bool("ENABLE_CLIPPING")
    if enable_clipping:
        logging.warning("Clipping is enabled; chat spikes will request Twitch clips.")

    watcher = ChatWatcher(
        api=api,
        broadcaster=broadcaster,
        chat_user_id=authenticated_user["id"],
        detector=detector,
        clip_duration=_env_float("CLIP_DURATION_SECONDS", 30),
        clip_title=os.getenv("CLIP_TITLE") or f"Chat spike - {broadcaster['display_name']}",
        clip_cooldown_seconds=_env_int("CLIP_COOLDOWN_SECONDS", 120),
        enable_clipping=enable_clipping,
    )

    logging.info(
        "Monitoring %s as %s. Press Ctrl+C to stop.",
        broadcaster["display_name"],
        authenticated_user["display_name"],
    )
    asyncio.run(watcher.run())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nStopped Twitch clipper.")
