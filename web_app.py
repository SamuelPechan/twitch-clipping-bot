"""Private web dashboard for the Twitch clipper."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from chat_watcher import ChatSpikeDetector, ChatWatcher
from get_streamer import TwitchAPI, TwitchAPIError
from get_token import DEFAULT_SCOPES, OAuthClient, TokenError
from stream_recorder import DEFAULT_QUALITY, RecorderError, StreamRecorder
from vod_studio import (
    VIDEO_EXTENSIONS,
    VideoProcessingError,
    candidate_windows,
    copy_upload,
    probe_media,
    remove_media,
    remux_to_mp4,
    render_clip,
)


load_dotenv()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "")
OWNER_TWITCH_LOGIN = os.getenv("OWNER_TWITCH_LOGIN", "").strip().lower()
WEB_REDIRECT_URI = os.getenv(
    "WEB_REDIRECT_URI", "http://localhost:8000/auth/callback"
)
DATABASE_PATH = Path(
    os.getenv("DATABASE_PATH", "data/twitch_clipper.db")
)
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", "data/media"))
UPLOAD_ROOT = MEDIA_ROOT / "uploads"
RENDER_ROOT = MEDIA_ROOT / "renders"
MOMENT_ROOT = MEDIA_ROOT / "moments"
BUFFER_ROOT = MEDIA_ROOT / "buffer"
RECORD_QUALITY = os.getenv("RECORD_QUALITY", DEFAULT_QUALITY)
RECORD_BUFFER_SECONDS = int(os.getenv("RECORD_BUFFER_SECONDS", "300"))
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(500 * 1024 * 1024)))
APP_SECRET = os.getenv("APP_SECRET_KEY", "")

# Fail fast instead of silently falling back to a guessable or shared secret.
# APP_SECRET_KEY signs sessions and encrypts the stored Twitch tokens, so it
# must be its own long random value.
_config_problems = []
if len(APP_SECRET) < 32:
    _config_problems.append(
        "APP_SECRET_KEY must be set to a random value of at least 32 characters. "
        'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
    )
if not OWNER_TWITCH_LOGIN:
    _config_problems.append(
        "OWNER_TWITCH_LOGIN must be set to the Twitch login allowed to use this dashboard."
    )
if _config_problems:
    raise RuntimeError("Dashboard configuration error:\n- " + "\n- ".join(_config_problems))


def _fernet_from_secret(secret: str) -> Fernet:
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class TokenStore:
    """Persist the single authorized user's token in an encrypted SQLite row."""

    def __init__(self, path: Path, encryption_secret: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path), check_same_thread=False)
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS twitch_credentials (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                encrypted_payload BLOB NOT NULL
            )
            """
        )
        self.connection.commit()
        self.fernet = _fernet_from_secret(encryption_secret)

    def save(self, token_data: dict[str, Any], user: dict[str, Any]) -> None:
        payload = {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token"),
            "expires_at": int(time.time()) + int(token_data.get("expires_in", 0)),
            "scope": token_data.get("scope", list(DEFAULT_SCOPES)),
            "user": user,
        }
        encrypted = self.fernet.encrypt(json.dumps(payload).encode("utf-8"))
        self.connection.execute(
            "INSERT INTO twitch_credentials (id, encrypted_payload) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET encrypted_payload=excluded.encrypted_payload",
            (encrypted,),
        )
        self.connection.commit()

    def load(self) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT encrypted_payload FROM twitch_credentials WHERE id = 1"
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(self.fernet.decrypt(row[0]).decode("utf-8"))
        except (InvalidToken, ValueError, TypeError) as exc:
            logger.error("Could not decrypt the stored Twitch credentials: %s", exc)
            return None

    def clear(self) -> None:
        self.connection.execute("DELETE FROM twitch_credentials WHERE id = 1")
        self.connection.commit()


class MediaStore:
    """Small SQLite catalog for uploaded VODs and rendered clips."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path), check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS vods (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                duration_seconds REAL NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS renders (
                id TEXT PRIMARY KEY,
                vod_id TEXT NOT NULL REFERENCES vods(id),
                filename TEXT NOT NULL,
                path TEXT NOT NULL,
                start_seconds REAL NOT NULL,
                duration_seconds REAL NOT NULL,
                orientation TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_spikes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                streamer TEXT NOT NULL,
                stream_started_at REAL,
                observed_at REAL NOT NULL,
                relative_seconds REAL,
                recent_messages INTEGER NOT NULL,
                baseline_messages_per_second REAL NOT NULL,
                message TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            );
            """
        )
        # Databases created before automatic moments lack this column.
        vod_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(vods)")}
        if "moment_json" not in vod_columns:
            self.connection.execute("ALTER TABLE vods ADD COLUMN moment_json TEXT")
        self.connection.commit()

    def add_vod(
        self,
        *,
        vod_id: str,
        filename: str,
        path: Path,
        size_bytes: int,
        duration_seconds: float,
        moment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.connection.execute(
            "INSERT INTO vods (id, filename, path, size_bytes, duration_seconds, created_at, "
            "moment_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                vod_id,
                filename,
                str(path),
                size_bytes,
                duration_seconds,
                int(time.time()),
                json.dumps(moment) if moment else None,
            ),
        )
        self.connection.commit()
        return self.get_vod(vod_id)  # type: ignore[return-value]

    def get_vod(self, vod_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM vods WHERE id = ?", (vod_id,)).fetchone()
        if not row:
            return None
        vod = dict(row)
        renders = self.connection.execute(
            "SELECT id, filename, path, start_seconds, duration_seconds, orientation, caption, "
            "size_bytes, created_at FROM renders WHERE vod_id = ? ORDER BY created_at DESC",
            (vod_id,),
        ).fetchall()
        vod["renders"] = [dict(render) for render in renders]
        return vod

    def list_vods(self) -> list[dict[str, Any]]:
        rows = self.connection.execute("SELECT id FROM vods ORDER BY created_at DESC").fetchall()
        vods: list[dict[str, Any]] = []
        for row in rows:
            vod = self.get_vod(row[0])
            if vod:
                vods.append(vod)
        return vods

    def get_render(self, render_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM renders WHERE id = ?", (render_id,)
        ).fetchone()
        return dict(row) if row else None

    def add_render(
        self,
        *,
        render_id: str,
        vod_id: str,
        filename: str,
        path: Path,
        start_seconds: float,
        duration_seconds: float,
        orientation: str,
        caption: str,
        size_bytes: int,
    ) -> dict[str, Any]:
        self.connection.execute(
            "INSERT INTO renders (id, vod_id, filename, path, start_seconds, duration_seconds, "
            "orientation, caption, size_bytes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                render_id,
                vod_id,
                filename,
                str(path),
                start_seconds,
                duration_seconds,
                orientation,
                caption,
                size_bytes,
                int(time.time()),
            ),
        )
        self.connection.commit()
        return self.get_render(render_id)  # type: ignore[return-value]

    def delete_vod(self, vod_id: str) -> dict[str, Any] | None:
        vod = self.get_vod(vod_id)
        if not vod:
            return None
        self.connection.execute("DELETE FROM renders WHERE vod_id = ?", (vod_id,))
        self.connection.execute("DELETE FROM vods WHERE id = ?", (vod_id,))
        self.connection.commit()
        return vod

    def add_chat_spike(
        self,
        *,
        streamer: str,
        stream_started_at: float | None,
        observed_at: float,
        recent_messages: int,
        baseline_messages_per_second: float,
        message: str,
    ) -> None:
        relative_seconds = (
            observed_at - stream_started_at
            if stream_started_at is not None
            else None
        )
        self.connection.execute(
            "INSERT INTO chat_spikes (streamer, stream_started_at, observed_at, "
            "relative_seconds, recent_messages, baseline_messages_per_second, message, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                streamer,
                stream_started_at,
                observed_at,
                relative_seconds,
                recent_messages,
                baseline_messages_per_second,
                message,
                int(time.time()),
            ),
        )
        self.connection.commit()

    def list_chat_spikes(self, *, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT streamer, stream_started_at, observed_at, relative_seconds, "
            "recent_messages, baseline_messages_per_second, message "
            "FROM chat_spikes ORDER BY observed_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]


class MonitorRequest(BaseModel):
    streamer: str = Field(min_length=1, max_length=100)
    enable_clipping: bool = False
    spike_window_seconds: int = Field(default=30, ge=5, le=300)
    baseline_window_seconds: int = Field(default=300, ge=30, le=3600)
    spike_multiplier: float = Field(default=2.5, ge=1.0, le=20.0)
    minimum_messages: int = Field(default=10, ge=1, le=1000)
    cooldown_seconds: int = Field(default=120, ge=0, le=3600)
    clip_duration_seconds: float = Field(default=30, ge=5, le=60)
    # Automatic moments: record the stream and save the video around each spike.
    record_stream: bool = False
    moment_before_seconds: int = Field(default=40, ge=5, le=120)
    moment_after_seconds: int = Field(default=15, ge=5, le=60)


class RenderRequest(BaseModel):
    start_seconds: float = Field(default=0, ge=0)
    duration_seconds: float = Field(default=30, ge=5, le=60)
    orientation: str = Field(default="vertical", pattern="^(vertical|landscape)$")
    caption: str = Field(default="", max_length=180)


app = FastAPI(title="Private Twitch Clipper")
app.add_middleware(SessionMiddleware, secret_key=APP_SECRET, same_site="lax")
token_store = TokenStore(DATABASE_PATH, APP_SECRET)
media_store = MediaStore(DATABASE_PATH)
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
RENDER_ROOT.mkdir(parents=True, exist_ok=True)
MOMENT_ROOT.mkdir(parents=True, exist_ok=True)
oauth_states: set[str] = set()
monitor_task: asyncio.Task[Any] | None = None
recorder: StreamRecorder | None = None
recorder_task: asyncio.Task[Any] | None = None
moment_tasks: set[asyncio.Task[Any]] = set()
moment_settings: dict[str, int] = {"before": 40, "after": 15}
monitor_state: dict[str, Any] = {
    "running": False,
    "target": None,
    "live": None,
    "stream_started_at": None,
    "started_at": None,
    "last_error": None,
    "recording": False,
}
activity_log: deque[dict[str, Any]] = deque(maxlen=40)


def _oauth_client() -> OAuthClient:
    if not CLIENT_ID or not CLIENT_SECRET:
        raise TokenError(
            "Set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET before connecting Twitch."
        )
    return OAuthClient(CLIENT_ID, CLIENT_SECRET, WEB_REDIRECT_URI)


async def _credentials() -> dict[str, Any] | None:
    credentials = token_store.load()
    if not credentials:
        return None
    if credentials.get("expires_at", 0) > int(time.time()) + 60:
        return credentials

    refresh_token = credentials.get("refresh_token")
    if not refresh_token:
        return None
    try:
        refreshed = await asyncio.to_thread(
            _oauth_client().refresh, refresh_token
        )
    except (TokenError, OSError) as exc:
        logger.warning("Twitch token refresh failed: %s", exc)
        return None

    if not refreshed.get("refresh_token"):
        refreshed["refresh_token"] = refresh_token
    if not refreshed.get("scope"):
        refreshed["scope"] = credentials.get("scope", list(DEFAULT_SCOPES))
    token_store.save(refreshed, credentials["user"])
    return token_store.load()


async def _require_credentials(request: Request) -> dict[str, Any]:
    credentials = await _credentials()
    if not credentials or request.session.get("user_id") != credentials["user"]["id"]:
        raise HTTPException(status_code=401, detail="Connect your Twitch account first.")
    return credentials


async def _record_event(event: dict[str, Any]) -> None:
    event = {"time": time.strftime("%H:%M:%S"), **event}
    if event.get("type") == "spike":
        observed_at = time.time()
        stream_started_at = monitor_state.get("stream_started_at")
        if isinstance(stream_started_at, (int, float)):
            event["relative_seconds"] = round(observed_at - stream_started_at, 3)
        media_store.add_chat_spike(
            streamer=str(monitor_state.get("target") or ""),
            stream_started_at=(
                float(stream_started_at)
                if isinstance(stream_started_at, (int, float))
                else None
            ),
            observed_at=observed_at,
            recent_messages=int(event.get("recent_messages", 0)),
            baseline_messages_per_second=float(
                event.get("baseline_messages_per_second", 0)
            ),
            message=str(event.get("message") or ""),
        )
        if recorder is not None and recorder.running:
            task = asyncio.create_task(_save_moment(recorder, observed_at, event))
            moment_tasks.add(task)
            task.add_done_callback(moment_tasks.discard)
    activity_log.appendleft(event)


async def _save_moment(
    active_recorder: StreamRecorder, observed_at: float, spike: dict[str, Any]
) -> None:
    """Cut the buffered video around a chat spike and add it to VOD Studio."""

    moment_id = uuid.uuid4().hex
    ts_path = MOMENT_ROOT / f"{moment_id}.ts"
    try:
        captured = await active_recorder.capture(
            observed_at - moment_settings["before"],
            observed_at + moment_settings["after"],
            ts_path,
        )
    except RecorderError as exc:
        await _record_event({"type": "system", "message": f"Could not save moment: {exc}"})
        return

    # Prefer MP4 for downloads and editing; keep the raw .ts if FFmpeg is missing.
    path = ts_path
    mp4_path = MOMENT_ROOT / f"{moment_id}.mp4"
    try:
        await asyncio.to_thread(remux_to_mp4, ts_path, mp4_path)
        ts_path.unlink(missing_ok=True)
        path = mp4_path
    except VideoProcessingError as exc:
        logger.warning("Keeping moment as MPEG-TS; MP4 conversion failed: %s", exc)

    try:
        duration = (await asyncio.to_thread(probe_media, path))["duration_seconds"]
    except VideoProcessingError:
        duration = round(captured.duration_seconds, 3)

    # Where the spike falls inside the saved clip, so Suggest moments can
    # centre the edit on it.
    spike_offset = min(max(0.0, observed_at - captured.start), duration)
    streamer = str(monitor_state.get("target") or "stream")
    label = time.strftime("%Y-%m-%d %H-%M-%S", time.localtime(observed_at))
    vod = media_store.add_vod(
        vod_id=moment_id,
        filename=f"{streamer} moment {label}{path.suffix}",
        path=path,
        size_bytes=path.stat().st_size,
        duration_seconds=duration,
        moment={
            "relative_seconds": round(spike_offset, 3),
            "recent_messages": int(spike.get("recent_messages", 0)),
            "baseline_messages_per_second": float(
                spike.get("baseline_messages_per_second", 0)
            ),
        },
    )
    await _record_event(
        {
            "type": "moment",
            "vod_id": vod["id"],
            "message": f"Saved a {round(duration)}s moment to VOD Studio.",
        }
    )


async def _stop_recorder() -> None:
    """Stop recording, let pending moment captures finish, then clear the buffer."""

    global recorder, recorder_task
    if recorder_task and not recorder_task.done():
        recorder_task.cancel()
        try:
            await recorder_task
        except (asyncio.CancelledError, RecorderError):
            pass
    if moment_tasks:
        await asyncio.wait(set(moment_tasks), timeout=120)
    if recorder is not None:
        recorder.cleanup()
    recorder = None
    recorder_task = None
    monitor_state["recording"] = False


def _recorder_finished(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error:
        monitor_state["last_error"] = f"Stream recording stopped: {error}"
        logger.error("Stream recording stopped: %s", error)
    monitor_state["recording"] = False


def _parse_twitch_timestamp(value: Any) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _task_finished(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error:
        monitor_state["last_error"] = str(error)
        logger.error("The Twitch monitor stopped with an error: %s", error)
    monitor_state["running"] = False
    # Without chat there are no spikes, so stop recording too.
    if recorder is not None:
        asyncio.get_running_loop().create_task(_stop_recorder())


@app.get("/", response_class=HTMLResponse)
async def homepage() -> str:
    return DASHBOARD_HTML.replace("__OWNER_LOGIN__", html.escape(OWNER_TWITCH_LOGIN))


@app.get("/auth/login")
async def auth_login(request: Request) -> Response:
    try:
        oauth = _oauth_client()
    except TokenError as exc:
        return HTMLResponse(
            f"<h1>Configuration needed</h1><p>{html.escape(str(exc))}</p>", status_code=500
        )

    state = secrets.token_urlsafe(24)
    oauth_states.add(state)
    request.session["oauth_state"] = state
    return RedirectResponse(oauth.authorization_url(state), status_code=303)


@app.get("/auth/callback")
async def auth_callback(request: Request) -> Response:
    params = request.query_params
    state = params.get("state")
    expected_state = request.session.pop("oauth_state", None)
    if not state or state not in oauth_states or state != expected_state:
        return HTMLResponse("Invalid OAuth state. Please try again.", status_code=400)
    oauth_states.discard(state)

    if params.get("error"):
        return HTMLResponse(
            "<h1>Twitch authorization was not completed</h1>"
            f"<p>{html.escape(params.get('error_description') or params.get('error') or '')}</p>",
            status_code=400,
        )

    code = params.get("code")
    if not code:
        return HTMLResponse("Twitch did not return an authorization code.", status_code=400)

    try:
        token_data = await asyncio.to_thread(_oauth_client().exchange_code, code)
        api = TwitchAPI(CLIENT_ID, token_data["access_token"])
        user = await asyncio.to_thread(api.get_authenticated_user)
    except (TokenError, TwitchAPIError, OSError) as exc:
        return HTMLResponse(
            f"<h1>Twitch connection failed</h1><p>{html.escape(str(exc))}</p>", status_code=502
        )

    if user["login"].lower() != OWNER_TWITCH_LOGIN:
        return HTMLResponse(
            "<h1>Private dashboard</h1>"
            f"<p>This dashboard is reserved for @{html.escape(OWNER_TWITCH_LOGIN)}.</p>",
            status_code=403,
        )

    token_store.save(token_data, user)
    request.session["user_id"] = user["id"]
    return RedirectResponse("/", status_code=303)


@app.get("/api/status")
async def status(request: Request) -> dict[str, Any]:
    credentials = await _credentials()
    authenticated = bool(
        credentials and request.session.get("user_id") == credentials["user"]["id"]
    )
    return {
        "authenticated": authenticated,
        "user": credentials["user"] if authenticated else None,
        "monitor": monitor_state,
        "recorder": recorder.status() if recorder else None,
        "activity": list(activity_log),
    }


def _public_vod(vod: dict[str, Any]) -> dict[str, Any]:
    public = {
        key: value
        for key, value in vod.items()
    }
    public.pop("path", None)
    moment_json = public.pop("moment_json", None)
    public["moment"] = json.loads(moment_json) if moment_json else None
    public["download_url"] = f"/api/vods/{vod['id']}/download"
    public["renders"] = [
        {
            key: value
            for key, value in render.items()
            if key != "path"
        }
        | {"download_url": f"/api/renders/{render['id']}/download"}
        for render in vod.get("renders", [])
    ]
    return public


@app.get("/api/vods")
async def list_vods(request: Request) -> dict[str, Any]:
    await _require_credentials(request)
    return {"vods": [_public_vod(vod) for vod in media_store.list_vods()]}


@app.post("/api/vods/upload")
async def upload_vod(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    await _require_credentials(request)
    original_name = file.filename or "uploaded-video.mp4"
    extension = Path(original_name).suffix.lower()
    if extension not in VIDEO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported video type. Use: {', '.join(sorted(VIDEO_EXTENSIONS))}",
        )

    vod_id = uuid.uuid4().hex
    destination = UPLOAD_ROOT / f"{vod_id}{extension}"
    try:
        size_bytes = await asyncio.to_thread(copy_upload, file, destination, MAX_UPLOAD_BYTES)
        metadata = await asyncio.to_thread(probe_media, destination)
        vod = media_store.add_vod(
            vod_id=vod_id,
            filename=original_name,
            path=destination,
            size_bytes=size_bytes,
            duration_seconds=metadata["duration_seconds"],
        )
    except VideoProcessingError as exc:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await file.close()
    return {"vod": _public_vod(vod)}


@app.post("/api/vods/{vod_id}/scan")
async def scan_vod(request: Request, vod_id: str) -> dict[str, Any]:
    await _require_credentials(request)
    vod = media_store.get_vod(vod_id)
    if not vod or not Path(vod["path"]).exists():
        raise HTTPException(status_code=404, detail="VOD not found.")

    if vod.get("moment_json"):
        # An automatically saved moment already knows where its spike is.
        candidates = candidate_windows(
            vod["duration_seconds"], count=1, activity_points=[json.loads(vod["moment_json"])]
        )
        return {
            "vod_id": vod_id,
            "mode": "moment",
            "message": "This clip was saved automatically from a chat spike. The "
            "suggestion includes the build-up and the reaction.",
            "candidates": candidates,
        }

    spike_sessions: dict[tuple[str, float], list[dict[str, Any]]] = {}
    for spike in media_store.list_chat_spikes():
        if spike.get("relative_seconds") is None or spike.get("stream_started_at") is None:
            continue
        relative_seconds = float(spike["relative_seconds"])
        stream_started_at = float(spike["stream_started_at"])
        if 0 <= relative_seconds <= float(vod["duration_seconds"]):
            session_key = (str(spike.get("streamer") or ""), stream_started_at)
            spike_sessions.setdefault(session_key, []).append(spike)

    # A private dashboard may monitor different channels over time. Use the
    # newest session with timestamps that fit this VOD instead of mixing old
    # spikes from unrelated streams into the suggestions.
    chat_spikes: list[dict[str, Any]] = []
    if spike_sessions:
        latest_session = max(spike_sessions, key=lambda key: key[1])
        chat_spikes = spike_sessions[latest_session]
    candidates = candidate_windows(
        vod["duration_seconds"],
        activity_points=chat_spikes,
    )
    if any(str(candidate.get("label", "")).startswith("Chat spike") for candidate in candidates):
        mode = "chat-aware"
        message = (
            f"Found {len(chat_spikes)} recorded chat spike(s). These candidates include "
            "context around the busiest moments in the monitored stream."
        )
    else:
        mode = "free-fallback"
        message = (
            "No matching chat spikes were recorded for this video, so these are "
            "evenly distributed starting points. Start monitoring before your next "
            "stream to make future suggestions chat-aware."
        )
    return {
        "vod_id": vod_id,
        "mode": mode,
        "message": message,
        "candidates": candidates,
    }


@app.post("/api/vods/{vod_id}/render")
async def render_vod(
    request: Request, vod_id: str, settings: RenderRequest
) -> dict[str, Any]:
    await _require_credentials(request)
    vod = media_store.get_vod(vod_id)
    if not vod or not Path(vod["path"]).exists():
        raise HTTPException(status_code=404, detail="VOD not found.")
    if settings.start_seconds >= vod["duration_seconds"]:
        raise HTTPException(status_code=400, detail="The start time is beyond the VOD length.")

    render_id = uuid.uuid4().hex
    output = RENDER_ROOT / f"{render_id}.mp4"
    try:
        metadata = await asyncio.to_thread(
            render_clip,
            Path(vod["path"]),
            output,
            start_seconds=settings.start_seconds,
            duration_seconds=min(
                settings.duration_seconds,
                vod["duration_seconds"] - settings.start_seconds,
            ),
            orientation=settings.orientation,
            caption=settings.caption,
        )
    except VideoProcessingError as exc:
        output.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    render = media_store.add_render(
        render_id=render_id,
        vod_id=vod_id,
        filename=f"{Path(vod['filename']).stem}-{settings.orientation}-{render_id[:8]}.mp4",
        path=output,
        start_seconds=metadata["start_seconds"],
        duration_seconds=metadata["duration_seconds"],
        orientation=settings.orientation,
        caption=settings.caption.strip(),
        size_bytes=metadata["size_bytes"],
    )
    return {
        "render": render | {"download_url": f"/api/renders/{render_id}/download"},
        "warning": metadata["warning"],
    }


@app.get("/api/vods/{vod_id}/download")
async def download_vod(request: Request, vod_id: str) -> FileResponse:
    await _require_credentials(request)
    vod = media_store.get_vod(vod_id)
    if not vod or not Path(vod["path"]).exists():
        raise HTTPException(status_code=404, detail="VOD not found.")
    media_type = "video/mp2t" if vod["path"].endswith(".ts") else "video/mp4"
    return FileResponse(vod["path"], filename=vod["filename"], media_type=media_type)


@app.delete("/api/vods/{vod_id}")
async def delete_vod(request: Request, vod_id: str) -> dict[str, bool]:
    await _require_credentials(request)
    vod = media_store.delete_vod(vod_id)
    if not vod:
        raise HTTPException(status_code=404, detail="VOD not found.")
    remove_media(Path(vod["path"]))
    for render in vod.get("renders", []):
        if render.get("path"):
            remove_media(Path(render["path"]))
    return {"ok": True}


@app.get("/api/renders/{render_id}/download")
async def download_render(request: Request, render_id: str) -> FileResponse:
    await _require_credentials(request)
    render = media_store.get_render(render_id)
    if not render or not Path(render["path"]).exists():
        raise HTTPException(status_code=404, detail="Rendered clip not found.")
    return FileResponse(render["path"], filename=render["filename"], media_type="video/mp4")


@app.post("/api/monitor/start")
async def start_monitor(request: Request, settings: MonitorRequest) -> dict[str, Any]:
    global monitor_task, recorder, recorder_task
    credentials = await _require_credentials(request)
    if monitor_task and not monitor_task.done():
        raise HTTPException(status_code=409, detail="A monitor is already running.")
    if settings.baseline_window_seconds <= settings.spike_window_seconds:
        raise HTTPException(
            status_code=400,
            detail="The baseline window must be longer than the spike window.",
        )
    if settings.record_stream and (
        settings.moment_before_seconds + settings.moment_after_seconds
        >= RECORD_BUFFER_SECONDS - 10
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Moments must be shorter than the {RECORD_BUFFER_SECONDS}s recording buffer.",
        )
    # A previous monitor may have ended on its own and left a recorder behind.
    await _stop_recorder()

    api = TwitchAPI(CLIENT_ID, credentials["access_token"])
    streamer = settings.streamer.strip()
    try:
        broadcaster = await asyncio.to_thread(api.get_user, streamer)
        stream = await asyncio.to_thread(api.get_stream, broadcaster["id"])
    except TwitchAPIError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    detector = ChatSpikeDetector(
        spike_window_seconds=settings.spike_window_seconds,
        baseline_window_seconds=settings.baseline_window_seconds,
        multiplier=settings.spike_multiplier,
        minimum_messages=settings.minimum_messages,
    )
    watcher = ChatWatcher(
        api=api,
        broadcaster=broadcaster,
        chat_user_id=credentials["user"]["id"],
        detector=detector,
        clip_duration=settings.clip_duration_seconds,
        clip_title=f"Chat spike - {broadcaster['display_name']}",
        clip_cooldown_seconds=settings.cooldown_seconds,
        enable_clipping=settings.enable_clipping,
        event_callback=_record_event,
    )

    activity_log.clear()
    await _record_event(
        {
            "type": "system",
            "message": f"Starting monitoring for {broadcaster['display_name']}.",
        }
    )
    monitor_state.update(
        {
            "running": True,
            "target": broadcaster["display_name"],
            "live": bool(stream),
            "stream_started_at": _parse_twitch_timestamp(
                stream.get("started_at") if stream else None
            ),
            "started_at": int(time.time()),
            "last_error": None,
            "recording": settings.record_stream,
        }
    )
    if settings.record_stream:
        moment_settings.update(
            before=settings.moment_before_seconds, after=settings.moment_after_seconds
        )
        recorder = StreamRecorder(
            broadcaster["login"],
            BUFFER_ROOT / uuid.uuid4().hex,
            quality=RECORD_QUALITY,
            buffer_seconds=RECORD_BUFFER_SECONDS,
        )
        recorder_task = asyncio.create_task(recorder.run())
        recorder_task.add_done_callback(_recorder_finished)
        await _record_event(
            {
                "type": "system",
                "message": "Recording the stream. Each chat spike will be saved as a moment.",
            }
        )
    monitor_task = asyncio.create_task(watcher.run())
    monitor_task.add_done_callback(_task_finished)
    return {"ok": True, "monitor": monitor_state}


@app.post("/api/monitor/stop")
async def stop_monitor(request: Request) -> dict[str, Any]:
    global monitor_task
    await _require_credentials(request)
    if monitor_task and not monitor_task.done():
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
    monitor_task = None
    await _stop_recorder()
    monitor_state.update(
        {"running": False, "target": None, "live": None, "stream_started_at": None}
    )
    await _record_event({"type": "system", "message": "Monitoring stopped."})
    return {"ok": True}


@app.post("/api/logout")
async def logout(request: Request) -> dict[str, bool]:
    global monitor_task
    if monitor_task and not monitor_task.done():
        monitor_task.cancel()
    monitor_task = None
    await _stop_recorder()
    token_store.clear()
    request.session.clear()
    monitor_state.update(
        {"running": False, "target": None, "live": None, "stream_started_at": None}
    )
    return {"ok": True}


DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Stream Content Studio</title>
  <style>
    :root { color-scheme: dark; --bg:#0d1117; --panel:#161b22; --line:#30363d; --text:#f0f6fc; --muted:#8b949e; --accent:#9147ff; --green:#3fb950; --red:#f85149; }
    * { box-sizing:border-box; } body { margin:0; background:radial-gradient(circle at top,#22163c 0,#0d1117 38%); color:var(--text); font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif; }
    main { max-width:1050px; margin:0 auto; padding:42px 20px 70px; } header { display:flex; justify-content:space-between; align-items:center; gap:20px; margin-bottom:28px; }
    h1 { margin:0; font-size:32px; letter-spacing:-.03em; } h2 { margin-top:0; } p { color:var(--muted); }
    .eyebrow { color:#c9a7ff; text-transform:uppercase; letter-spacing:.12em; font-size:12px; font-weight:700; } .grid { display:grid; grid-template-columns:1.1fr .9fr; gap:18px; }
    .panel { background:rgba(22,27,34,.9); border:1px solid var(--line); border-radius:14px; padding:22px; box-shadow:0 12px 35px #0003; } .wide { grid-column:1/-1; }
    label { display:block; color:var(--muted); font-size:13px; margin:14px 0 6px; } input { width:100%; padding:11px 12px; border-radius:8px; border:1px solid var(--line); background:#0d1117; color:var(--text); }
    .two { display:grid; grid-template-columns:1fr 1fr; gap:12px; } .actions { display:flex; gap:10px; flex-wrap:wrap; margin-top:18px; }
    button, .button { border:0; border-radius:8px; padding:10px 15px; color:white; background:var(--accent); font-weight:700; cursor:pointer; text-decoration:none; display:inline-block; } button.secondary { background:#30363d; } button.danger { background:#8e2b2b; }
    button:disabled { opacity:.45; cursor:not-allowed; } .status { display:flex; align-items:center; gap:9px; color:var(--muted); } .dot { width:10px; height:10px; background:var(--muted); border-radius:50%; } .dot.on { background:var(--green); box-shadow:0 0 12px var(--green); }
    .hidden { display:none !important; } .notice { border:1px solid #6345a3; background:#271a40; padding:14px; border-radius:10px; color:#decfff; } ul { padding:0; margin:0; list-style:none; } li { padding:9px 0; border-bottom:1px solid #21262d; color:var(--muted); } li strong { color:var(--text); }
    .check { display:flex; align-items:center; gap:9px; margin-top:14px; color:var(--text); } .check input { width:auto; } .small { font-size:12px; }
    .file-row { display:flex; gap:10px; align-items:end; flex-wrap:wrap; } .file-row input { flex:1; min-width:220px; }
    .vod-card { border:1px solid var(--line); border-radius:10px; padding:14px; margin-top:12px; background:#0d1117; }
    .vod-card header { margin:0 0 8px; align-items:center; } .vod-card h3 { margin:0; font-size:16px; }
    .muted { color:var(--muted); } .candidate-row { display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; }
    .candidate-row button { font-size:12px; padding:7px 10px; background:#30363d; }
    .render-form { border-top:1px solid var(--line); margin-top:14px; padding-top:12px; }
    .download-list { margin-top:10px; } .download-list a { color:#c9a7ff; margin-right:12px; font-size:13px; }
    @media (max-width:760px) { .grid { grid-template-columns:1fr; } .wide { grid-column:auto; } header { align-items:flex-start; flex-direction:column; } }
  </style>
</head>
<body><main>
  <header><div><div class="eyebrow">Private creator studio</div><h1>Stream Content Studio</h1><p>Turn your stream footage into social-ready clips.</p></div><div id="account"></div></header>
  <div id="connect" class="panel notice"><h2>Connect your Twitch account</h2><p>Sign in as <strong>__OWNER_LOGIN__</strong> to unlock your private dashboard. Your Twitch credentials never enter this page.</p><a class="button" href="/auth/login">Connect with Twitch</a></div>
  <section id="dashboard" class="hidden"><div class="grid">
    <div class="panel"><div class="status"><span id="dot" class="dot"></span><span id="statusText">Not monitoring</span></div><h2 style="margin-top:22px">Live chat signals</h2>
      <p class="small">Record busy chat moments while a stream is live. Those timestamps can guide suggestions when you upload the matching VOD afterward.</p>
      <label for="streamer">Streamer to monitor</label><input id="streamer" value="__OWNER_LOGIN__" placeholder="Enter a Twitch channel name">
      <div class="two"><div><label for="window">Spike window (seconds)</label><input id="window" type="number" value="30" min="5" max="300"></div><div><label for="minimum">Minimum messages</label><input id="minimum" type="number" value="10" min="1" max="1000"></div></div>
      <div class="two"><div><label for="multiplier">Spike multiplier</label><input id="multiplier" type="number" value="2.5" min="1" max="20" step=".1"></div><div><label for="cooldown">Clip cooldown (seconds)</label><input id="cooldown" type="number" value="120" min="0" max="3600"></div></div>
      <div class="two"><div><label for="duration">Clip duration (seconds)</label><input id="duration" type="number" value="30" min="5" max="60"></div><div><label for="baseline">Baseline window (seconds)</label><input id="baseline" type="number" value="300" min="30" max="3600"></div></div>
      <label class="check"><input id="clipping" type="checkbox"> Enable actual Twitch clip requests</label><p class="small">Leave this off while testing. Twitch clips must also be enabled for the target channel.</p>
      <label class="check"><input id="record" type="checkbox" checked> Record the stream and save each spike to VOD Studio</label><p class="small">Keeps the last few minutes of the live stream on disk and saves the video around every chat spike. Only record channels you own or have permission to clip.</p>
      <div class="two"><div><label for="before">Seconds before spike</label><input id="before" type="number" value="40" min="5" max="120"></div><div><label for="after">Seconds after spike</label><input id="after" type="number" value="15" min="5" max="60"></div></div>
      <div class="actions"><button id="start">Start monitoring</button><button id="stop" class="danger" disabled>Stop</button><button id="logout" class="secondary">Disconnect</button></div>
    </div>
    <div class="panel"><h2>Current activity</h2><p id="targetInfo">No channel selected.</p><ul id="activity"><li>No activity yet.</li></ul></div>
    <div class="panel wide"><h2>Free VOD Studio</h2><p>Upload a VOD, use recorded chat spikes when available, and render a social-ready clip locally with FFmpeg. Videos without chat data still receive basic fallback starting points.</p>
      <form id="uploadForm"><div class="file-row"><div style="flex:1"><label for="vodFile">Video file</label><input id="vodFile" type="file" accept="video/mp4,video/quicktime,video/webm,video/x-matroska,video/x-msvideo"></div><button type="submit">Upload VOD</button></div></form>
      <p id="uploadStatus" class="small"></p><div id="vodLibrary"><p class="muted">No videos uploaded yet.</p></div>
      <div id="editor" class="render-form hidden"><h3>Render a clip</h3><div class="two"><div><label for="clipStart">Start time (seconds)</label><input id="clipStart" type="number" min="0" step="0.1" value="0"></div><div><label for="clipLength">Length (5–60 seconds)</label><input id="clipLength" type="number" min="5" max="60" value="30"></div></div><div class="two"><div><label for="orientation">Format</label><select id="orientation" style="width:100%;padding:11px 12px;border-radius:8px;border:1px solid var(--line);background:#0d1117;color:var(--text)"><option value="vertical">Vertical 9:16</option><option value="landscape">Landscape 16:9</option></select></div><div><label for="caption">Caption overlay (optional)</label><input id="caption" maxlength="180" placeholder="Add a hook or caption"></div></div><div class="actions"><button id="renderClip" type="button">Render clip</button><button id="cancelEditor" type="button" class="secondary">Cancel</button></div><p id="renderStatus" class="small"></p></div>
    </div>
  </div></section>
</main>
<script>
const $ = id => document.getElementById(id);
function setVisible(id, visible) { $(id).classList.toggle('hidden', !visible); }
function eventText(item) { if (item.type === 'spike') return `Chat spike: ${item.recent_messages} messages`; if (item.type === 'clip') return `Clip requested: ${item.edit_url || item.clip_id}`; return item.message || item.type; }
let selectedVodId = null;
let libraryLoaded = false;
let lastMomentCount = 0;
function formatBytes(bytes) { if (!bytes) return '0 B'; const units=['B','KB','MB','GB']; const index=Math.min(Math.floor(Math.log(bytes)/Math.log(1024)), units.length-1); return `${(bytes/1024**index).toFixed(index ? 1 : 0)} ${units[index]}`; }
function renderVods(vods) {
  const library=$('vodLibrary'); library.replaceChildren();
  if (!vods.length) { library.innerHTML='<p class="muted">No videos uploaded yet.</p>'; return; }
  vods.forEach(vod => { const card=document.createElement('div'); card.className='vod-card'; const title=document.createElement('h3'); title.textContent=(vod.moment ? '⚡ ' : '') + vod.filename; const meta=document.createElement('p'); meta.className='small muted'; meta.textContent=`${formatBytes(vod.size_bytes)} · ${Math.round(vod.duration_seconds)} seconds`; const actions=document.createElement('div'); actions.className='actions'; const scan=document.createElement('button'); scan.className='secondary'; scan.textContent='Suggest moments'; scan.onclick=()=>scanVod(vod.id, card); const download=document.createElement('a'); download.className='button'; download.href=vod.download_url; download.textContent='Download source'; const remove=document.createElement('button'); remove.className='danger'; remove.textContent='Delete'; remove.onclick=()=>deleteVod(vod.id); actions.append(scan,download,remove); card.append(title,meta,actions); const downloads=document.createElement('div'); downloads.className='download-list'; (vod.renders||[]).forEach(rendered=>{ const link=document.createElement('a'); link.href=rendered.download_url; link.textContent=`Download ${rendered.orientation} clip`; downloads.append(link); }); card.append(downloads); library.append(card); });
}
async function refreshVods() { const response=await fetch('/api/vods'); if(response.ok) renderVods((await response.json()).vods); }
async function deleteVod(vodId) { if(!confirm('Delete this VOD and its rendered clips?')) return; const response=await fetch(`/api/vods/${vodId}`,{method:'DELETE'}); if(!response.ok){alert((await response.json()).detail||'Could not delete VOD.');return;} if(selectedVodId===vodId) cancelEditor(); await refreshVods(); }
async function scanVod(vodId, card) { const response=await fetch(`/api/vods/${vodId}/scan`,{method:'POST'}); if(!response.ok){alert((await response.json()).detail||'Could not scan video.');return;} const data=await response.json(); selectedVodId=vodId; const row=document.createElement('div'); row.className='candidate-row'; const note=document.createElement('p'); note.className='small muted'; note.textContent=data.message; card.append(note,row); data.candidates.forEach(candidate=>{ const button=document.createElement('button'); button.textContent=`${candidate.label} · ${candidate.start_seconds}s`; button.onclick=()=>{ $('clipStart').value=candidate.start_seconds; $('clipLength').value=candidate.duration_seconds; $('editor').classList.remove('hidden'); $('renderStatus').textContent=''; $('editor').scrollIntoView({behavior:'smooth',block:'nearest'}); }; row.append(button); }); }
function render(data) {
  setVisible('connect', !data.authenticated); setVisible('dashboard', data.authenticated);
  if (!data.authenticated) { libraryLoaded=false; return; }
  $('account').textContent = `Connected as @${data.user.login}`;
  const running = data.monitor.running; $('dot').classList.toggle('on', running); $('statusText').textContent = running ? `Monitoring ${data.monitor.target}` : 'Not monitoring';
  const rec = data.recorder; const recText = rec ? (rec.receiving ? ` · recording (${Math.round(rec.buffered_seconds)}s buffered)` : ' · waiting for stream video') : '';
  $('targetInfo').textContent = running ? `${data.monitor.target} · ${data.monitor.live ? 'live' : 'currently offline'}${recText}` : 'No channel selected.';
  const moments = data.activity.filter(item => item.type === 'moment').length; if (moments !== lastMomentCount) { lastMomentCount = moments; if (libraryLoaded) refreshVods(); }
  $('start').disabled = running; $('stop').disabled = !running;
  const activity = $('activity'); activity.replaceChildren();
  (data.activity.length ? data.activity : [{time:'',message:'No activity yet.'}]).forEach(item => { const li=document.createElement('li'); const strong=document.createElement('strong'); strong.textContent=item.time ? `${item.time} ` : ''; li.append(strong, document.createTextNode(eventText(item))); activity.appendChild(li); });
  if (!libraryLoaded) { libraryLoaded=true; refreshVods(); }
}
async function refresh() { const response = await fetch('/api/status'); render(await response.json()); }
async function uploadVod(event) { event.preventDefault(); const file=$('vodFile').files[0]; if(!file){$('uploadStatus').textContent='Choose a video first.';return;} const form=new FormData(); form.append('file',file); $('uploadStatus').textContent='Uploading and checking the video…'; const response=await fetch('/api/vods/upload',{method:'POST',body:form}); const data=await response.json(); if(!response.ok){$('uploadStatus').textContent=data.detail||'Upload failed.';return;} $('uploadStatus').textContent='Uploaded. Choose Suggest moments below.'; $('uploadForm').reset(); await refreshVods(); }
async function renderClip() { if(!selectedVodId){$('renderStatus').textContent='Choose a VOD first.';return;} $('renderStatus').textContent='Rendering with FFmpeg…'; const payload={start_seconds:Number($('clipStart').value),duration_seconds:Number($('clipLength').value),orientation:$('orientation').value,caption:$('caption').value}; const response=await fetch(`/api/vods/${selectedVodId}/render`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}); const data=await response.json(); if(!response.ok){$('renderStatus').textContent=data.detail||'Render failed.';return;} $('renderStatus').innerHTML=`Finished. <a href="${data.render.download_url}">Download your clip</a>`; if(data.warning) $('renderStatus').append(` Warning: ${data.warning}`); await refreshVods(); }
function cancelEditor() { selectedVodId=null; $('editor').classList.add('hidden'); $('renderStatus').textContent=''; }
async function start() { const payload={streamer:$('streamer').value,enable_clipping:$('clipping').checked,spike_window_seconds:Number($('window').value),baseline_window_seconds:Number($('baseline').value),spike_multiplier:Number($('multiplier').value),minimum_messages:Number($('minimum').value),cooldown_seconds:Number($('cooldown').value),clip_duration_seconds:Number($('duration').value),record_stream:$('record').checked,moment_before_seconds:Number($('before').value),moment_after_seconds:Number($('after').value)}; const response=await fetch('/api/monitor/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}); if(!response.ok) alert((await response.json()).detail || 'Could not start monitor.'); await refresh(); }
async function stop() { await fetch('/api/monitor/stop',{method:'POST'}); await refresh(); }
async function logout() { await fetch('/api/logout',{method:'POST'}); await refresh(); }
$('start').addEventListener('click', start); $('stop').addEventListener('click', stop); $('logout').addEventListener('click', logout); refresh(); setInterval(refresh, 5000);
$('uploadForm').addEventListener('submit', uploadVod); $('renderClip').addEventListener('click', renderClip); $('cancelEditor').addEventListener('click', cancelEditor);
</script></body></html>"""
