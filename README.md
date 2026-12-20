# Stream Content Studio

A free-first Python prototype for turning streamer footage into social-ready clips. The private dashboard now includes a small VOD Studio powered by local FFmpeg, alongside the original Twitch chat-spike monitor.

## What is implemented

- Twitch user OAuth authorization with the scopes required for chat EventSub and clip creation
- Twitch streamer lookup and live-status check
- EventSub WebSocket connection with keepalive and reconnect handling
- Rolling chat-volume spike detection
- Cooldown protection so one busy moment does not create many clips
- Optional Twitch clip requests for channels where the authorized account has permission
- Private browser dashboard for one authorized Twitch account
- VOD upload catalog stored in SQLite
- Chat-aware moment suggestions using recorded live chat spikes, with a free fallback
- Vertical 9:16 or landscape 16:9 FFmpeg rendering
- Optional caption/hook overlay
- Downloadable rendered clips
- Automatic moments: while monitoring, the live stream is buffered with Streamlink and the video around every chat spike is saved to VOD Studio, ready to render

The first VOD Studio intentionally does not call a paid AI service. Its moment suggestions are evenly distributed starting points, and its caption field is a simple overlay. This gives us a working free media pipeline before adding a local or hosted highlight model, automatic transcription, Google Drive export, billing, or mobile support.

## Browser dashboard

The hosted dashboard is the easiest way to use the project. It is private by default: only the Twitch account named by `OWNER_TWITCH_LOGIN` can authorize it.

Run it locally with:

```bash
uvicorn web_app:app --reload
```

Then open <http://localhost:8000>, connect Twitch, and use either section:

- VOD Studio: upload a video, choose a suggested moment, render a vertical clip, and download it.
- Twitch monitor: start or stop chat monitoring, change spike thresholds, and optionally request Twitch clips.

For chat-aware suggestions, start monitoring the same live stream before or near
the beginning of the broadcast. The app stores timestamped chat spikes, then
uses them to place VOD candidates around the busiest chat moments when the
matching recording is uploaded. Videos without matching chat data receive
evenly distributed starting points until additional local media signals are
added.

The upload limit defaults to 500 MB so it remains practical on free hosting. Longer videos should be trimmed locally first during this prototype stage.

For a hosted deployment, set `WEB_REDIRECT_URI` to the exact public callback URL, set the matching redirect URL in the Twitch Developer Console, and add `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, `OWNER_TWITCH_LOGIN`, and `APP_SECRET_KEY` as private service variables. The dashboard refuses to start without `OWNER_TWITCH_LOGIN` and an `APP_SECRET_KEY` of at least 32 random characters; changing `APP_SECRET_KEY` later means reconnecting Twitch, because stored tokens are encrypted with it. Set `DATABASE_PATH` and `MEDIA_ROOT` to a persistent volume if the host supports one; otherwise uploaded videos and tokens can disappear when the service is redeployed.

## Automatic moments

Tick **Record the stream and save each spike to VOD Studio** before starting the monitor. While the channel is live, the app keeps the last few minutes of video on disk (`RECORD_BUFFER_SECONDS`, default 300) using Streamlink. When chat spikes, it saves the video from `Seconds before spike` to `Seconds after spike` as a new item in VOD Studio, marked with ⚡. Choose **Suggest moments** on it to get an edit window centred on the reaction, then render as usual.

- Recording needs no Twitch permission beyond a public stream, but only record channels you own or have permission to clip.
- FFmpeg converts saved moments to MP4. Without FFmpeg they are kept as `.ts` files, which still download and play in VLC.
- The buffer is deleted when monitoring stops. At 720p60 a 5-minute buffer uses roughly 200-300 MB of disk.

## Setup

1. Install Python 3.10 or newer and FFmpeg.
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

## Free-first VOD workflow

1. Connect the authorized Twitch account.
2. Upload an MP4, MOV, WebM, MKV, AVI, or M4V file under the current size limit.
3. Select `Suggest moments` to receive chat-aware candidates when recorded chat
   spikes match the VOD; otherwise the app provides free fallback starting points.
4. Choose a moment and render it as vertical or landscape.
5. Add an optional hook/caption overlay and download the finished MP4.

The next planned layer is replaceable highlight scoring and transcription. Keep that layer separate from FFmpeg so the project can use a local model first and add a paid provider only if the results justify it.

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
