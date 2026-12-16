"""Twitch OAuth helpers for the local Twitch clipper application."""

from __future__ import annotations

import http.server
import secrets
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv, set_key


TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
TWITCH_VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
DEFAULT_REDIRECT_URI = "http://localhost:3000"
DEFAULT_SCOPES = ("user:read:chat", "clips:edit")


class TokenError(RuntimeError):
    """Raised when Twitch authentication cannot be completed."""


class OAuthClient:
    """Twitch OAuth client for the hosted dashboard callback flow."""

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri

    def authorization_url(self, state: str, scopes: tuple[str, ...] = DEFAULT_SCOPES) -> str:
        query = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "state": state,
            }
        )
        return f"{TWITCH_AUTHORIZE_URL}?{query}"

    @staticmethod
    def _response_data(response: requests.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code != 200:
            try:
                detail = data.get("message", response.text)
            except AttributeError:
                detail = response.text
            raise TokenError(
                f"Twitch authentication failed ({response.status_code}): {detail}"
            )
        return data

    def exchange_code(self, code: str) -> dict[str, Any]:
        response = requests.post(
            TWITCH_TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": self.redirect_uri,
            },
            timeout=30,
        )
        return self._response_data(response)

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        response = requests.post(
            TWITCH_TOKEN_URL,
            data={
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=30,
        )
        return self._response_data(response)


class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    """Capture the OAuth callback without printing a request log for every hit."""

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        parsed = urllib.parse.urlparse(self.path)
        values = urllib.parse.parse_qs(parsed.query)
        self.server.oauth_result = {key: items[0] for key, items in values.items()}  # type: ignore[attr-defined]

        if "error" in values:
            message = "Twitch authorization was denied. You can close this tab."
            status = 400
        else:
            message = "Twitch authorization completed. You can close this tab."
            status = 200

        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


class TokenManager:
    """Load, validate, refresh, and acquire Twitch user access tokens."""

    def __init__(self, env_path: str | Path = ".env") -> None:
        self.env_path = Path(env_path)
        load_dotenv(self.env_path, override=False)

    def _value(self, *names: str) -> str | None:
        import os

        for name in names:
            value = os.getenv(name)
            if value:
                return value
        return None

    def client_credentials(self) -> tuple[str, str]:
        client_id = self._value("TWITCH_CLIENT_ID", "client_id")
        client_secret = self._value("TWITCH_CLIENT_SECRET", "client_secret")
        if not client_id or not client_secret:
            raise TokenError(
                "Missing Twitch credentials. Add TWITCH_CLIENT_ID and "
                "TWITCH_CLIENT_SECRET to .env."
            )
        return client_id, client_secret

    def redirect_uri(self) -> str:
        return self._value("TWITCH_REDIRECT_URI") or DEFAULT_REDIRECT_URI

    def _save_values(self, values: dict[str, str]) -> None:
        self.env_path.touch(exist_ok=True)
        for key, value in values.items():
            set_key(str(self.env_path), key, value)
        load_dotenv(self.env_path, override=True)

    def _save_token(self, token_data: dict[str, Any]) -> None:
        values = {
            "TWITCH_ACCESS_TOKEN": str(token_data["access_token"]),
            "TWITCH_TOKEN_EXPIRES_AT": str(
                int(time.time()) + int(token_data.get("expires_in", 0))
            ),
        }
        if token_data.get("refresh_token"):
            values["TWITCH_REFRESH_TOKEN"] = str(token_data["refresh_token"])
        if token_data.get("scope"):
            values["TWITCH_TOKEN_SCOPES"] = " ".join(token_data["scope"])
        self._save_values(values)

    @staticmethod
    def _token_error(response: requests.Response) -> TokenError:
        try:
            detail = response.json().get("message", response.text)
        except ValueError:
            detail = response.text
        return TokenError(f"Twitch authentication failed ({response.status_code}): {detail}")

    def validate(self, access_token: str) -> dict[str, Any] | None:
        response = requests.get(
            TWITCH_VALIDATE_URL,
            headers={"Authorization": f"OAuth {access_token}"},
            timeout=30,
        )
        if response.status_code != 200:
            return None
        return response.json()

    def refresh(self, refresh_token: str) -> str:
        client_id, client_secret = self.client_credentials()
        response = requests.post(
            TWITCH_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=30,
        )
        if response.status_code != 200:
            raise self._token_error(response)
        token_data = response.json()
        self._save_token(token_data)
        return str(token_data["access_token"])

    def _authorization_url(
        self, client_id: str, redirect_uri: str, scopes: tuple[str, ...], state: str
    ) -> str:
        query = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "state": state,
            }
        )
        return f"{TWITCH_AUTHORIZE_URL}?{query}"

    def authorize(
        self,
        *,
        scopes: tuple[str, ...] = DEFAULT_SCOPES,
        open_browser: bool = True,
        timeout_seconds: int = 300,
    ) -> dict[str, Any]:
        """Run Twitch's local authorization-code flow and save the resulting token."""

        client_id, client_secret = self.client_credentials()
        redirect_uri = self.redirect_uri()
        parsed_uri = urllib.parse.urlparse(redirect_uri)
        if parsed_uri.hostname not in {"localhost", "127.0.0.1"}:
            raise TokenError(
                "TWITCH_REDIRECT_URI must use localhost for this local callback flow."
            )

        state = secrets.token_urlsafe(24)
        url = self._authorization_url(client_id, redirect_uri, scopes, state)
        print("Open this Twitch authorization URL if it did not open automatically:")
        print(url)
        if open_browser:
            webbrowser.open(url)

        server = http.server.HTTPServer(
            (parsed_uri.hostname, parsed_uri.port or 80), _OAuthCallbackHandler
        )
        server.timeout = 1
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline and not hasattr(server, "oauth_result"):
            server.handle_request()
        result = getattr(server, "oauth_result", None)
        server.server_close()

        if not result:
            raise TokenError("Timed out waiting for Twitch authorization.")
        if result.get("state") != state:
            raise TokenError("Twitch authorization returned an invalid state value.")
        if result.get("error"):
            raise TokenError(result.get("error_description", result["error"]))
        if not result.get("code"):
            raise TokenError("Twitch authorization did not return an authorization code.")

        response = requests.post(
            TWITCH_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": result["code"],
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
            timeout=30,
        )
        if response.status_code != 200:
            raise self._token_error(response)
        token_data = response.json()
        self._save_token(token_data)
        return token_data

    def get_user_access_token(
        self,
        *,
        required_scopes: tuple[str, ...] = DEFAULT_SCOPES,
        open_browser: bool = True,
    ) -> str:
        """Return a valid token, refreshing or interactively authorizing as needed."""

        self.client_credentials()
        access_token = self._value("TWITCH_ACCESS_TOKEN", "access_token")
        if access_token:
            validation = self.validate(access_token)
            scopes = set(validation.get("scopes", [])) if validation else set()
            if validation and set(required_scopes).issubset(scopes):
                return access_token

        refresh_token = self._value("TWITCH_REFRESH_TOKEN", "refresh_token")
        if refresh_token:
            try:
                access_token = self.refresh(refresh_token)
                validation = self.validate(access_token)
                scopes = set(validation.get("scopes", [])) if validation else set()
                if validation and set(required_scopes).issubset(scopes):
                    return access_token
            except TokenError:
                pass

        token_data = self.authorize(scopes=required_scopes, open_browser=open_browser)
        if not token_data.get("access_token"):
            raise TokenError("Twitch did not return an access token.")
        return str(token_data["access_token"])
