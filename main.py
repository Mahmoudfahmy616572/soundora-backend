"""Soundora Audio Resolver backend.

Searches YouTube via yt-dlp with the full datacenter-IP pipeline (cookies,
deno JS runtime, ejs challenge solver), downloads the complete audio file to a
local cache and serves it from /audio/{video_id} with normal HTTP Range support.

The Flutter app never receives a googlevideo.com URL: those URLs are signed for
the resolving IP and, without a PO Token, only serve the first ~1MB of adaptive
audio (any other byte range returns an empty 403). /stream is kept for clients
still using the previous /resolve -> /stream flow.
"""

import base64
import hashlib
import os
import re
import shutil
import tempfile
import threading
import time

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from starlette.responses import FileResponse

app = FastAPI(title="Soundora Audio Resolver")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 15,
    "retries": 2,
    "format": "bestaudio/best",
    "remote_components": "ejs:github",
}

_COOKIE_MASTER: str | None = None
_COOKIE_FILE = os.environ.get("YT_COOKIES", "").strip()
# GitHub Codespaces secrets pass the cookie *contents* rather than a file path.
if _COOKIE_FILE and "Netscape HTTP Cookie File" in _COOKIE_FILE:
    _inline = os.path.join(tempfile.gettempdir(), "yt_cookies_inline.txt")
    with open(_inline, "w", encoding="utf-8") as _f:
        _f.write(_COOKIE_FILE if _COOKIE_FILE.endswith("\n") else _COOKIE_FILE + "\n")
    _COOKIE_MASTER = _inline
    _COOKIE_FILE = _inline
    _BASE_OPTS["cookiefile"] = _inline
elif _COOKIE_FILE and not os.path.exists(_COOKIE_FILE):
    # Treat any other non-path value as inline Netscape cookie text.
    _inline = os.path.join(tempfile.gettempdir(), "yt_cookies_inline.txt")
    with open(_inline, "w", encoding="utf-8") as _f:
        _f.write(_COOKIE_FILE if _COOKIE_FILE.endswith("\n") else _COOKIE_FILE + "\n")
    _COOKIE_MASTER = _inline
    _COOKIE_FILE = _inline
    _BASE_OPTS["cookiefile"] = _inline
if not _COOKIE_FILE:
    for _candidate in ("cookies.txt", os.path.join(os.path.dirname(__file__), "cookies.txt")):
        if os.path.exists(_candidate):
            _COOKIE_FILE = _candidate
            break
if _COOKIE_FILE:
    # yt-dlp writes back to the cookiefile it reads, which can shrink/corrupt
    # the master file. Keep a pristine master and let yt-dlp mutate a scratch
    # copy in /tmp instead.
    _COOKIE_MASTER = _COOKIE_FILE
    _scratch = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
    try:
        shutil.copyfile(_COOKIE_MASTER, _scratch)
        _COOKIE_FILE = _scratch
    except OSError:
        _COOKIE_MASTER = None
    _BASE_OPTS["cookiefile"] = _COOKIE_FILE


def _refresh_cookie_scratch() -> None:
    """Sync the working cookie copy from the master before each yt-dlp call."""
    if _COOKIE_MASTER and _COOKIE_FILE:
        try:
            shutil.copyfile(_COOKIE_MASTER, _COOKIE_FILE)
        except OSError:
            pass


# yt-dlp needs a JS runtime (deno) to solve YouTube signature/n challenges on
# datacenter IPs. Make sure a user-level deno install is visible no matter how
# uvicorn was started (e.g. Codespaces postStart).
for _deno_dir in (
    os.path.join(os.path.expanduser("~"), ".deno", "bin"),
    "/usr/local/bin",
):
    if os.path.isfile(os.path.join(_deno_dir, "deno")):
        if _deno_dir not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = _deno_dir + os.pathsep + os.environ.get("PATH", "")
        break

_ID_RE = re.compile(r"^[\w-]{11}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)

_CACHE_DIR = os.getenv("SOUNDORA_CACHE_DIR", os.path.join(tempfile.gettempdir(), "yt_stream"))
_URL_FILES: dict[str, tuple[str, float]] = {}
_CACHE_TTL = 15 * 60
_DOWNLOAD_TIMEOUT = float(os.getenv("SOUNDORA_DL_TIMEOUT", "180"))
_locks_guard = threading.Lock()
_video_locks: dict[str, threading.Lock] = {}

_MEDIA_TYPES = {
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "opus": "audio/opus",
    "webm": "audio/webm",
    "ogg": "audio/ogg",
    "mpeg": "audio/mpeg",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
}


def _media_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    return _MEDIA_TYPES.get(ext, "audio/mpeg")


def _video_lock(video_id: str) -> threading.Lock:
    with _locks_guard:
        return _video_locks.setdefault(video_id, threading.Lock())


def _search(query: str, limit: int = 8) -> list:
    opts = {
        **_BASE_OPTS,
        "skip_download": True,
        "extract_flat": "in_playlist",
    }
    _refresh_cookie_scratch()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        return info.get("entries") or []


def _clean(text: str) -> str:
    """Normalise a title/artist for searching: drop separators and junk tokens."""
    t = re.sub(r"\s*-\s*", " ", text)
    t = re.sub(r"\b(RoL|FM|HD|Official|Lyrics|Audio|Video|Song)\b", " ", t,
               flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", t).strip()


def _query_variants(title: str, artist: str) -> list:
    raw = f"{title} {artist}".strip()
    clean_title = _clean(title)
    clean_artist = _clean(artist)
    variants = [
        raw,
        title,
        clean_title,
        f"{clean_title} أغنية",
        f"{clean_title} song",
    ]
    if clean_artist:
        variants.insert(3, f"{clean_title} {clean_artist}")
    seen, out = set(), []
    for v in variants:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _pick_entry(candidates: list) -> dict | None:
    for entry in candidates:
        if not entry:
            continue
        duration = entry.get("duration") or 0
        if duration and (duration < 45 or duration > 3600):
            continue
        if entry.get("live_status") in ("is_live", "is_upcoming", "post_live"):
            continue
        return entry
    return None


def _resolve(video_id: str) -> dict:
    opts = {**_BASE_OPTS, "skip_download": True}
    opts.pop("format", None)
    _refresh_cookie_scratch()
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(video_id, download=False)


def _pick_audio_url(info: dict) -> str | None:
    def is_direct(u: str | None) -> bool:
        return bool(u) and "manifest.googlevideo.com" not in u and not u.endswith(".m3u8")

    url = info.get("url")
    if is_direct(url):
        return url
    formats = info.get("formats") or []
    best_combined = best_audio = None
    for f in formats:
        acodec = f.get("acodec") or ""
        fu = f.get("url") or ""
        proto = f.get("protocol") or ""
        if acodec == "none" or not is_direct(fu) or "m3u8" in proto:
            continue
        bitrate = f.get("tbr") or f.get("abr") or 0
        combined = (f.get("vcodec") or "") != "none"
        slot = best_combined if combined else best_audio
        if slot is None or bitrate > slot[0]:
            slot = (bitrate, fu)
            if combined:
                best_combined = slot
            else:
                best_audio = slot
    winner = best_combined or best_audio
    return winner[1] if winner else None


def _sweep_cache(keep_seconds: int = 3600, max_files: int = 50) -> None:
    try:
        files = [
            os.path.join(_CACHE_DIR, f)
            for f in os.listdir(_CACHE_DIR)
            if os.path.isfile(os.path.join(_CACHE_DIR, f))
        ]
    except OSError:
        return
    files.sort(key=os.path.getmtime)
    now = time.time()
    removed = 0
    for p in files:
        stale = now - os.path.getmtime(p) > keep_seconds
        overflow = len(files) - removed > max_files
        if stale or overflow:
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass


def _cached_song(video_id: str) -> str | None:
    try:
        matches = [
            os.path.join(_CACHE_DIR, f)
            for f in os.listdir(_CACHE_DIR)
            if f.startswith(video_id + ".") and os.path.getsize(os.path.join(_CACHE_DIR, f)) > 32 * 1024
        ]
    except OSError:
        return None
    if not matches:
        return None
    return max(matches, key=lambda p: (os.path.getmtime(p), os.path.getsize(p)))


def _download_song(video_id: str) -> str:
    """Download a song by video id through the full yt-dlp pipeline.

    Raw googlevideo URL relays/generic downloads get 403 for real songs (n-sig /
    pot are validated at request time). Downloading by video id lets yt-dlp run
    its full extractor (cookies + JS runtime) and produce a playable local file,
    which /audio then serves with full Range support.
    """
    cached = _cached_song(video_id)
    if cached:
        return cached

    with _video_lock(video_id):
        cached = _cached_song(video_id)
        if cached:
            return cached
        os.makedirs(_CACHE_DIR, exist_ok=True)
        template = os.path.join(_CACHE_DIR, f"{video_id}.%(ext)s")
        opts = {
            **_BASE_OPTS,
            "outtmpl": template,
            "noprogress": True,
            "overwrites": True,
        }
        _refresh_cookie_scratch()
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_id])
        path = _cached_song(video_id)
        if not path:
            raise RuntimeError("download produced no file")
        _sweep_cache()
        return path


def _range_response(path: str, range_header: str | None) -> Response:
    size = os.path.getsize(path)
    content_type = _media_type(path)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": content_type,
        "Cache-Control": "public, max-age=3600",
    }

    start, end = 0, size - 1
    partial = False
    if range_header:
        match = _RANGE_RE.match(range_header.strip())
        if match is None:
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{size}"},
            )
        start_s, end_s = match.group(1), match.group(2)
        if not start_s and not end_s:
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{size}"},
            )
        if not start_s:  # suffix range: bytes=-N
            suffix = int(end_s)
            if suffix <= 0:
                return Response(
                    status_code=416,
                    headers={**headers, "Content-Range": f"bytes */{size}"},
                )
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_s)
            end = min(int(end_s), size - 1) if end_s else size - 1
        if start >= size or start > end:
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{size}"},
            )
        partial = True

    length = end - start + 1
    headers["Content-Length"] = str(length)
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def chunks():
        remaining = length
        with open(path, "rb") as f:
            f.seek(start)
            while remaining > 0:
                data = f.read(min(65536, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    return StreamingResponse(chunks(), status_code=206 if partial else 200, headers=headers)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.api_route("/audio/{video_id}", methods=["GET", "HEAD"])
async def audio(video_id: str, request: Request):
    """Serve the complete cached audio file for [video_id] with Range support."""
    if not _ID_RE.match(video_id):
        raise HTTPException(status_code=400, detail="invalid video id")
    try:
        import asyncio
        path = await asyncio.wait_for(
            asyncio.to_thread(_download_song, video_id),
            timeout=_DOWNLOAD_TIMEOUT,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="audio download timed out")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300])

    if request.method == "HEAD":
        return Response(
            status_code=200,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Type": _media_type(path),
                "Content-Length": str(os.path.getsize(path)),
                "Cache-Control": "public, max-age=3600",
            },
        )
    return _range_response(path, request.headers.get("range"))


@app.get("/stream")
async def stream(request: Request, url: str | None = Query(default=None),
                 u: str | None = Query(default=None)):
    """Legacy endpoint: serve a previously downloaded full song as a local file.

    Accepts either the googlevideo URL returned by older /resolve versions
    (looked up in _URL_FILES) or this server's own /audio/{videoId} URL.
    """
    if u is not None:
        try:
            padding = "=" * (-len(u) % 4)
            url = base64.urlsafe_b64decode(u + padding).decode("utf-8")
        except Exception:
            raise HTTPException(status_code=400, detail="bad encoding")
    if not url:
        raise HTTPException(status_code=400, detail="missing url")

    host = httpx.URL(url).host or ""
    if "googlevideo.com" in host:
        h = hashlib.sha256(url.encode()).hexdigest()[:20]
        entry = _URL_FILES.get(h)
        if not entry or not os.path.exists(entry[0]) or time.time() - entry[1] > _CACHE_TTL:
            raise HTTPException(
                status_code=502,
                detail="no cached audio for this url; please resolve again",
            )
        return FileResponse(entry[0], media_type=_media_type(entry[0]))

    match = re.search(r"/audio/([\w-]{11})(?:\?|$)", url)
    if match and host == (httpx.URL(str(request.base_url)).host or ""):
        import asyncio
        try:
            path = await asyncio.wait_for(
                asyncio.to_thread(_download_song, match.group(1)),
                timeout=_DOWNLOAD_TIMEOUT,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)[:300])
        return FileResponse(path, media_type=_media_type(path))

    raise HTTPException(status_code=400, detail="unsupported host")


@app.get("/resolve")
def resolve(request: Request, title: str = Query(...), artist: str = ""):
    query = f"{title} {artist}".strip()
    if not query:
        raise HTTPException(status_code=400, detail="empty query")

    candidates = []
    last_error = None
    for variant in _query_variants(title, artist):
        try:
            for entry in _search(variant):
                if entry and entry not in candidates:
                    candidates.append(entry)
        except Exception as e:
            last_error = str(e)
            continue
        if len(candidates) >= 6:
            break
    if not candidates:
        raise HTTPException(status_code=404, detail=f"no result ({last_error})")


    for entry in candidates:
        if _pick_entry([entry]) is None:
            continue
        video_id = entry.get("id")
        if not video_id or not _ID_RE.match(video_id):
            continue
        info = None
        audio_url = None
        try:
            info = _resolve(video_id)
            audio_url = _pick_audio_url(info)
        except Exception as e:
            last_error = str(e)
        try:
            path = _download_song(video_id)
        except Exception as e:
            last_error = str(e)
            continue
        if audio_url:
            _URL_FILES[hashlib.sha256(audio_url.encode()).hexdigest()[:20]] = (path, time.time())
        base = str(request.base_url).rstrip("/")
        return {
            "videoId": video_id,
            "title": (info or {}).get("title") or entry.get("title"),
            "uploader": (info or {}).get("uploader") or entry.get("uploader"),
            "duration": (info or {}).get("duration") or entry.get("duration"),
            # The app streams/downloads this complete cached file with Range
            # support instead of touching the POT-gated googlevideo URL.
            "url": f"{base}/audio/{video_id}",
            "headers": {},
        }
    raise HTTPException(status_code=500, detail=f"no audio url ({last_error})")
