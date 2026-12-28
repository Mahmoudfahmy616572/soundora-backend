# Soundora Audio Resolver

Small backend that searches YouTube with `yt-dlp`, downloads the full-length
audio to a local cache and serves it over plain HTTP with `Range` support.

The Flutter app never receives a `googlevideo.com` URL: those URLs are signed
for the resolving IP and, without a PO Token, only serve the first ~1MB of
adaptive audio (any other byte range returns an empty `403`). Serving a
complete cached file from this backend makes both full-song streaming and
offline downloads work reliably.

## Endpoints

- `GET /health` → `{"status": "ok"}`
- `GET /resolve?title=<title>&artist=<artist>` →
  ```json
  {
    "videoId": "YQHsXMglC9A",
    "title": "Adele - Hello (Official Music Video)",
    "uploader": "Adele",
    "duration": 367,
    "url": "https://<host>/audio/YQHsXMglC9A",
    "headers": {}
  }
  ```
  Fast search only (~2–6s). 404 if nothing usable is found.
- `GET /audio/{video_id}` and `HEAD /audio/{video_id}` →
  Downloads the full audio on first request (cached afterwards in
  `SOUNDORA_CACHE_DIR`, default `/tmp/yt_stream`), then serves it with
  `Accept-Ranges: bytes` and `206 Partial Content` for `Range` requests.
  504 if the download times out.
- `GET /stream?url=...` → kept for older app builds; serves the cached file by
  googlevideo URL or this server's own `/audio/{video_id}` URL.

## Run locally

```sh
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
# try it:
curl "http://localhost:8000/resolve?title=كل+حاجة+بتعدي&artist=كايروكي"
curl -H "Range: bytes=1000000-1001023" "http://localhost:8000/audio/y2pF0GocpuQ"
```

## Deploy (free)

- **Render**: create a new Web Service → connect the repo, root directory
  `backend`, runtime `Python`, build `pip install -r requirements.txt`, start
  `uvicorn main:app --host 0.0.0.0 --port $PORT` (the `Procfile` already does).
- **Railway / Koyeb**: same start command.

The Flutter app already defaults to the deployed Render service:
`https://soundora-resolver.onrender.com` (service name `SoundoraResolver`,
defined in `lib/core/services/youtube_resolver.dart`). To point it elsewhere:

```bash
flutter build apk --release --dart-define=RESOLVER_URL=https://your-app.onrender.com
```

For local development you can use `start-backend-tunnel.bat` (ngrok static
domain `https://overplant-gutter-bleak.ngrok-free.dev`) and pass that URL via
`RESOLVER_URL`. Make sure the script's working directory points to this
`backend/` folder so it serves the current `main.py`.

## Configuration (optional env vars)

| Variable | Default | Purpose |
|---|---|---|
| `SOUNDORA_CACHE_DIR` | `backend/audio_cache` | Where full audio files are cached |
| `SOUNDORA_MAX_CACHE_MB` | `500` | Max total size of cached audio |
| `SOUNDORA_MAX_CACHE_FILES` | `200` | Max number of cached files |
| `SOUNDORA_DL_TIMEOUT` | `180` | Seconds before `/audio/{id}` returns 504 |
| `YT_PO_TOKEN` | empty | Optional `CLIENT.CONTEXT+TOKEN` if YouTube requires a PO Token |
| `YT_VISITOR_DATA` | empty | Optional visitor data paired with `YT_PO_TOKEN` |
| `YT_COOKIES` | empty | Path to a YouTube `cookies.txt` for datacenter-IP bot checks (a scratch copy is used at runtime so the master stays intact) |

The backend also auto-detects `cookies.txt` next to `main.py` and adds `deno`
from `~/.deno/bin` or `/usr/local/bin` to `PATH` so `yt-dlp` can solve YouTube's
JS challenges on datacenter IPs (GitHub Codespaces devcontainer installs deno).

If YouTube tightens its anti-bot checks on a datacenter IP, install a
`yt-dlp` PO Token provider plugin (e.g. `bgutil-ytdlp-pot-provider`) in the
backend environment — `yt-dlp` picks it up automatically, no code change needed.

## Notes

- Cached files are only pruned by age/size; no user accounts or cookies are stored.
- Age-restricted/region-locked videos may still fail; that's a YouTube policy issue.
- Runs a full `yt-dlp` download on the first `/audio/{video_id}` request (~2–15s
  per track), subsequent requests are served straight from disk.
