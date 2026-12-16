"""Small Twitch Helix API client used by the clipper."""

from __future__ import annotations

from typing import Any

import requests


TWITCH_API_BASE = "https://api.twitch.tv/helix"


class TwitchAPIError(RuntimeError):
    """Raised when Twitch rejects an API request."""


class TwitchAPI:
    def __init__(self, client_id: str, access_token: str, timeout: int = 30) -> None:
        self.client_id = client_id
        self.access_token = access_token
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Client-Id": client_id,
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            }
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self.session.request(
            method, f"{TWITCH_API_BASE}{path}", timeout=self.timeout, **kwargs
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if not response.ok:
            message = payload.get("message", response.text)
            raise TwitchAPIError(f"Twitch API request failed ({response.status_code}): {message}")
        return payload

    def get_authenticated_user(self) -> dict[str, Any]:
        payload = self._request("GET", "/users")
        if not payload.get("data"):
            raise TwitchAPIError("Twitch returned no authenticated user.")
        return payload["data"][0]

    def get_user(self, login: str) -> dict[str, Any]:
        payload = self._request("GET", "/users", params={"login": login})
        if not payload.get("data"):
            raise TwitchAPIError(f"No Twitch user was found for '{login}'.")
        return payload["data"][0]

    def get_stream(self, broadcaster_id: str) -> dict[str, Any] | None:
        payload = self._request("GET", "/streams", params={"user_id": broadcaster_id})
        return payload["data"][0] if payload.get("data") else None

    def subscribe_to_chat(
        self, *, broadcaster_user_id: str, user_id: str, session_id: str
    ) -> tuple[int, dict[str, Any]]:
        payload = {
            "type": "channel.chat.message",
            "version": "1",
            "condition": {
                "broadcaster_user_id": broadcaster_user_id,
                "user_id": user_id,
            },
            "transport": {"method": "websocket", "session_id": session_id},
        }
        response = self.session.post(
            f"{TWITCH_API_BASE}/eventsub/subscriptions",
            json=payload,
            timeout=self.timeout,
        )
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code not in {202, 409}:
            message = body.get("message", response.text)
            raise TwitchAPIError(
                f"Could not subscribe to Twitch chat ({response.status_code}): {message}"
            )
        return response.status_code, body

    def create_clip(
        self, *, broadcaster_id: str, title: str | None = None, duration: float = 30
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "broadcaster_id": broadcaster_id,
            "duration": max(5, min(60, duration)),
        }
        if title:
            params["title"] = title[:255]
        payload = self._request("POST", "/clips", params=params)
        if not payload.get("data"):
            raise TwitchAPIError("Twitch did not return a created clip.")
        return payload["data"][0]
