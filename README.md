# Twitch Clipper

A local Python prototype that monitors a Twitch channel's chat through EventSub and detects sudden increases in chat activity. When clipping is enabled, it requests a Twitch clip at each detected spike.

## What is implemented

- Twitch user OAuth authorization with the scopes required for chat EventSub and clip creation
- Twitch streamer lookup and live-status check
- EventSub WebSocket connection with keepalive and reconnect handling
- Rolling chat-volume spike detection
- Cooldown protection so one busy moment does not create many clips
- Optional Twitch clip requests
- Private browser dashboard for one authorized Twitch account

The project does not yet download clips, send them to an AI editor, or upload them to Google Drive. Those are separate integrations that can be added after the Twitch capture loop is working reliably.

## Browser dashboard

The hosted dashboard is the easiest way to use the project. It is private by default: only the Twitch account named by `OWNER_TWITCH_LOGIN` can authorize it.

Run it locally with:

```bash
uvicorn web_app:app --reload
```

Then open <http://localhost:8000>, connect Twitch, and enter the streamer you want to monitor. The dashboard can start or stop monitoring, change spike thresholds, and enable clip requests without editing Python files.

For a hosted deployment, set `WEB_REDIRECT_URI` to the exact public callback URL, set the matching redirect URL in the Twitch Developer Console, and add `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, and `OWNER_TWITCH_LOGIN` as private service variables. Keep the SQLite database on persistent storage if the host supports it.

## Setup

1. Install Python 3.10 or newer.
2. Create a Twitch application at <https://dev.twitch.tv/console/apps>.
3. Set the application's OAuth redirect URL to exactly `http://localhost:3000`.
4. Copy `.env.example` to `.env`.
5. Add your Twitch client ID and client secret to `.env`.
6. Install dependencies:

   ```bash
   python -m pip install -r requirements.txt
   ```

7. Authorize the Twitch account that will read chat and create clips:

   ```bash
   python main.py --auth
   ```

8. Test chat monitoring without creating clips:

   ```bash
   python main.py --streamer CHANNEL_NAME
   ```

9. Enable Twitch clip requests only after the monitor is behaving as expected:

   ```bash
   python main.py --streamer CHANNEL_NAME --enable-clipping
   ```

The account being authorized must be allowed to create clips for the channel. Twitch creates clips asynchronously, so a successful API request means the clip was requested; it does not guarantee that the final clip has finished processing.

## Configuration

All settings can be placed in `.env`. The most important detection values are:

- `CHAT_SPIKE_WINDOW_SECONDS`: recent period used to measure activity.
- `CHAT_BASELINE_WINDOW_SECONDS`: older rolling period used as the baseline.
- `CHAT_SPIKE_MULTIPLIER`: how much higher recent activity must be than baseline.
- `MIN_MESSAGES_FOR_SPIKE`: minimum recent messages before a spike can trigger.
- `CLIP_COOLDOWN_SECONDS`: minimum time between clip requests.

Use `--log-level DEBUG` to see individual chat messages while testing.

## Twitch documentation

- [Getting OAuth access tokens](https://dev.twitch.tv/docs/authentication/getting-tokens-oauth)
- [Channel chat EventSub](https://dev.twitch.tv/docs/eventsub/reference/chat/)
- [Handling EventSub WebSocket events](https://dev.twitch.tv/docs/eventsub/handling-websocket-events/)
- [Create Clip API](https://dev.twitch.tv/docs/api/reference/#create-clip)
