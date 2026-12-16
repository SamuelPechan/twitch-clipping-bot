"""Private web dashboard for the Twitch clipper."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from chat_watcher import ChatSpikeDetector, ChatWatcher
from get_streamer import TwitchAPI, TwitchAPIError
from get_token import DEFAULT_SCOPES, OAuthClient, TokenError


load_dotenv()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "")
OWNER_TWITCH_LOGIN = os.getenv("OWNER_TWITCH_LOGIN", "roboticsam").lower()
WEB_REDIRECT_URI = os.getenv(
    "WEB_REDIRECT_URI", "http://localhost:8000/auth/callback"
)
DATABASE_PATH = Path(
    os.getenv("DATABASE_PATH", "data/twitch_clipper.db")
)
APP_SECRET = os.getenv("APP_SECRET_KEY") or CLIENT_SECRET or "development-only-secret"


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


class MonitorRequest(BaseModel):
    streamer: str = Field(min_length=1, max_length=100)
    enable_clipping: bool = False
    spike_window_seconds: int = Field(default=30, ge=5, le=300)
    baseline_window_seconds: int = Field(default=300, ge=30, le=3600)
    spike_multiplier: float = Field(default=2.5, ge=1.0, le=20.0)
    minimum_messages: int = Field(default=10, ge=1, le=1000)
    cooldown_seconds: int = Field(default=120, ge=0, le=3600)
    clip_duration_seconds: float = Field(default=30, ge=5, le=60)


app = FastAPI(title="Private Twitch Clipper")
app.add_middleware(SessionMiddleware, secret_key=APP_SECRET, same_site="lax")
token_store = TokenStore(DATABASE_PATH, APP_SECRET)
oauth_states: set[str] = set()
monitor_task: asyncio.Task[Any] | None = None
monitor_state: dict[str, Any] = {
    "running": False,
    "target": None,
    "live": None,
    "started_at": None,
    "last_error": None,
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
    activity_log.appendleft(event)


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


@app.get("/", response_class=HTMLResponse)
async def homepage() -> str:
    return DASHBOARD_HTML


@app.get("/auth/login")
async def auth_login(request: Request) -> Response:
    try:
        oauth = _oauth_client()
    except TokenError as exc:
        return HTMLResponse(f"<h1>Configuration needed</h1><p>{exc}</p>", status_code=500)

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
            f"<h1>Twitch authorization was not completed</h1><p>{params.get('error_description', params.get('error'))}</p>",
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
        return HTMLResponse(f"<h1>Twitch connection failed</h1><p>{exc}</p>", status_code=502)

    if user["login"].lower() != OWNER_TWITCH_LOGIN:
        return HTMLResponse(
            f"<h1>Private dashboard</h1><p>This dashboard is reserved for @{OWNER_TWITCH_LOGIN}.</p>",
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
        "activity": list(activity_log),
    }


@app.post("/api/monitor/start")
async def start_monitor(request: Request, settings: MonitorRequest) -> dict[str, Any]:
    global monitor_task
    credentials = await _require_credentials(request)
    if monitor_task and not monitor_task.done():
        raise HTTPException(status_code=409, detail="A monitor is already running.")
    if settings.baseline_window_seconds <= settings.spike_window_seconds:
        raise HTTPException(
            status_code=400,
            detail="The baseline window must be longer than the spike window.",
        )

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
            "started_at": int(time.time()),
            "last_error": None,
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
    monitor_state.update({"running": False, "target": None, "live": None})
    await _record_event({"type": "system", "message": "Monitoring stopped."})
    return {"ok": True}


@app.post("/api/logout")
async def logout(request: Request) -> dict[str, bool]:
    global monitor_task
    if monitor_task and not monitor_task.done():
        monitor_task.cancel()
    monitor_task = None
    token_store.clear()
    request.session.clear()
    monitor_state.update({"running": False, "target": None, "live": None})
    return {"ok": True}


DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Twitch Clipper</title>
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
    @media (max-width:760px) { .grid { grid-template-columns:1fr; } .wide { grid-column:auto; } header { align-items:flex-start; flex-direction:column; } }
  </style>
</head>
<body><main>
  <header><div><div class="eyebrow">Private dashboard</div><h1>Twitch Clipper</h1><p>Monitor chat activity and capture high-energy moments.</p></div><div id="account"></div></header>
  <div id="connect" class="panel notice"><h2>Connect your Twitch account</h2><p>Sign in as <strong>roboticsam</strong> to unlock your private dashboard. Your Twitch credentials never enter this page.</p><a class="button" href="/auth/login">Connect with Twitch</a></div>
  <section id="dashboard" class="hidden"><div class="grid">
    <div class="panel"><div class="status"><span id="dot" class="dot"></span><span id="statusText">Not monitoring</span></div><h2 style="margin-top:22px">Monitor settings</h2>
      <label for="streamer">Streamer to monitor</label><input id="streamer" value="xqc" placeholder="Enter a Twitch channel name">
      <div class="two"><div><label for="window">Spike window (seconds)</label><input id="window" type="number" value="30" min="5" max="300"></div><div><label for="minimum">Minimum messages</label><input id="minimum" type="number" value="10" min="1" max="1000"></div></div>
      <div class="two"><div><label for="multiplier">Spike multiplier</label><input id="multiplier" type="number" value="2.5" min="1" max="20" step=".1"></div><div><label for="cooldown">Clip cooldown (seconds)</label><input id="cooldown" type="number" value="120" min="0" max="3600"></div></div>
      <div class="two"><div><label for="duration">Clip duration (seconds)</label><input id="duration" type="number" value="30" min="5" max="60"></div><div><label for="baseline">Baseline window (seconds)</label><input id="baseline" type="number" value="300" min="30" max="3600"></div></div>
      <label class="check"><input id="clipping" type="checkbox"> Enable actual Twitch clip requests</label><p class="small">Leave this off while testing. Twitch clips must also be enabled for the target channel.</p>
      <div class="actions"><button id="start">Start monitoring</button><button id="stop" class="danger" disabled>Stop</button><button id="logout" class="secondary">Disconnect</button></div>
    </div>
    <div class="panel"><h2>Current activity</h2><p id="targetInfo">No channel selected.</p><ul id="activity"><li>No activity yet.</li></ul></div>
  </div></section>
</main>
<script>
const $ = id => document.getElementById(id);
function setVisible(id, visible) { $(id).classList.toggle('hidden', !visible); }
function eventText(item) { if (item.type === 'spike') return `Chat spike: ${item.recent_messages} messages`; if (item.type === 'clip') return `Clip requested: ${item.edit_url || item.clip_id}`; return item.message || item.type; }
function render(data) {
  setVisible('connect', !data.authenticated); setVisible('dashboard', data.authenticated);
  if (!data.authenticated) return;
  $('account').textContent = `Connected as @${data.user.login}`;
  const running = data.monitor.running; $('dot').classList.toggle('on', running); $('statusText').textContent = running ? `Monitoring ${data.monitor.target}` : 'Not monitoring';
  $('targetInfo').textContent = running ? `${data.monitor.target} · ${data.monitor.live ? 'live' : 'currently offline'}` : 'No channel selected.';
  $('start').disabled = running; $('stop').disabled = !running;
  const activity = $('activity'); activity.replaceChildren();
  (data.activity.length ? data.activity : [{time:'',message:'No activity yet.'}]).forEach(item => { const li=document.createElement('li'); const strong=document.createElement('strong'); strong.textContent=item.time ? `${item.time} ` : ''; li.append(strong, document.createTextNode(eventText(item))); activity.appendChild(li); });
}
async function refresh() { const response = await fetch('/api/status'); render(await response.json()); }
async function start() { const payload={streamer:$('streamer').value,enable_clipping:$('clipping').checked,spike_window_seconds:Number($('window').value),baseline_window_seconds:Number($('baseline').value),spike_multiplier:Number($('multiplier').value),minimum_messages:Number($('minimum').value),cooldown_seconds:Number($('cooldown').value),clip_duration_seconds:Number($('duration').value)}; const response=await fetch('/api/monitor/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}); if(!response.ok) alert((await response.json()).detail || 'Could not start monitor.'); await refresh(); }
async function stop() { await fetch('/api/monitor/stop',{method:'POST'}); await refresh(); }
async function logout() { await fetch('/api/logout',{method:'POST'}); await refresh(); }
$('start').addEventListener('click', start); $('stop').addEventListener('click', stop); $('logout').addEventListener('click', logout); refresh(); setInterval(refresh, 5000);
</script></body></html>"""
