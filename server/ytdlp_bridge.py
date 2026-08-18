"""Wraps yt-dlp for two jobs: list every quality a page offers, and pull
the chosen one down with parallel fragment workers."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

# (yt-dlp runtime name, executable to look for), highest priority first —
# the order yt-dlp itself picks in, see --js-runtimes in its options.py.
JS_RUNTIMES = (("deno", "deno"), ("node", "node"),
               ("quickjs", "qjs"), ("bun", "bun"))

_FORBIDDEN = re.compile(r"\b403\b|forbidden", re.I)
_NO_FORMAT = re.compile(r"requested format is not available", re.I)
_YOUTUBE = re.compile(r"(youtube\.com|youtu\.be)", re.I)

# YouTube hands each player client its own media URLs, and for some videos the
# default clients hand back a URL the CDN then refuses. These clients still
# serve those videos, so a 403 is worth re-asking rather than surrendering.
# Format ids belong to whichever client listed them, so a retry has to ask by
# quality instead of by id.
FALLBACK_CLIENTS = ("android", "ios", "tv_simply", "mweb")


class Cancelled(Exception):
    pass


def detect_js_runtimes(cfg: dict) -> dict[str, dict]:
    """Runtimes to hand yt-dlp, as its Python API wants them.

    The API takes {name: {"path": ...}} — not the CLI's "name:path" strings —
    and only enables deno by default, so anything else on the machine has to be
    named explicitly or YouTube's player signature never gets solved.
    """
    raw = (cfg.get("js_runtimes") or "").strip()
    if raw:
        out = {}
        for part in raw.replace(";", ",").split(","):
            name, _, path = part.strip().partition(":")
            if name:
                out[name.strip().lower()] = {"path": path.strip() or None}
        return out
    return {name: {"path": found}
            for name, exe in JS_RUNTIMES if (found := shutil.which(exe))}


def active_js_runtime(cfg: dict) -> str:
    """The one yt-dlp would actually use, or "" if it has nothing to run JS in."""
    found = detect_js_runtimes(cfg)
    return next((name for name, _ in JS_RUNTIMES if name in found), "")


def ffmpeg_path(cfg: dict) -> str:
    """Resolve ffmpeg the way yt-dlp will: configured location first, then PATH."""
    loc = (cfg.get("ffmpeg_location") or "").strip()
    if loc:
        p = Path(loc)
        found = shutil.which("ffmpeg", path=loc) if p.is_dir() else (
            str(p) if p.exists() else "")
        if found:
            return found
    return shutil.which("ffmpeg") or ""


def explain(msg: str, cfg: dict) -> str:
    """Raw yt-dlp error -> something the user can act on."""
    first = msg.replace("ERROR: ", "").strip().split("\n")[0][:300]
    if _FORBIDDEN.search(first):
        if not active_js_runtime(cfg):
            return (f"{first} — most likely yt-dlp could not solve the player "
                    "signature: no JavaScript runtime is installed. Install deno "
                    "(https://deno.com) or Node 22+, then retry.")
        return (f"{first} — the media URL was rejected. It usually expires within "
                "minutes, so reload the page and try again.")
    return first


def _base_opts(cfg: dict) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ignoreerrors": False,
    }
    if cfg.get("ffmpeg_location"):
        opts["ffmpeg_location"] = cfg["ffmpeg_location"]
    if cfg.get("cookies_from_browser"):
        opts["cookiesfrombrowser"] = (cfg["cookies_from_browser"],)
    runtimes = detect_js_runtimes(cfg)
    if runtimes:                 # leave yt-dlp's own default alone when empty
        opts["js_runtimes"] = runtimes
    return opts


def probe(url: str, cfg: dict) -> dict:
    """Return normalised format choices for a page URL."""
    with YoutubeDL({**_base_opts(cfg), "skip_download": True}) as ydl:
        info = ydl.extract_info(url, download=False)

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        return {
            "kind": "playlist",
            "title": info.get("title") or "Playlist",
            "count": len(entries),
            "items": [{"url": e.get("webpage_url") or e.get("url"),
                       "title": e.get("title")} for e in entries[:200]],
        }

    return {
        "kind": "stream",
        "title": info.get("title") or "video",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "extractor": info.get("extractor_key"),
        "webpage_url": info.get("webpage_url") or url,
        "formats": _build_choices(info),
    }


def _build_choices(info: dict) -> list[dict]:
    raw = [f for f in (info.get("formats") or []) if f.get("format_id")]
    audio = [f for f in raw if f.get("acodec") not in (None, "none")
             and f.get("vcodec") in (None, "none")]
    best_audio = max(audio, key=lambda f: f.get("abr") or f.get("tbr") or 0,
                     default=None)

    seen, out = set(), []

    # Video tracks, one row per height+codec family, best bitrate wins.
    video = [f for f in raw if f.get("vcodec") not in (None, "none")
             and (f.get("height") or 0) > 0]
    video.sort(key=lambda f: (f.get("height") or 0, f.get("fps") or 0,
                              f.get("tbr") or 0), reverse=True)

    for f in video:
        muxed = f.get("acodec") not in (None, "none")
        family = _codec_family(f.get("vcodec", ""))
        key = (f.get("height"), int(f.get("fps") or 0), family, muxed)
        if key in seen:
            continue
        seen.add(key)

        if muxed:
            selector, size = f["format_id"], f.get("filesize") or f.get("filesize_approx")
        elif best_audio:
            selector = f"{f['format_id']}+{best_audio['format_id']}"
            size = _sum_sizes(f, best_audio)
        else:
            selector, size = f["format_id"], f.get("filesize") or f.get("filesize_approx")

        out.append({
            "selector": selector,
            "label": _label(f),
            "height": f.get("height"),
            "fps": round(f.get("fps") or 0) or None,
            "ext": "mp4" if not muxed else (f.get("ext") or "mp4"),
            "vcodec": family,
            "acodec": "aac" if not muxed else _codec_family(f.get("acodec", "")),
            "filesize": size,
            "tbr": round(f.get("tbr") or 0) or None,
            "protocol": f.get("protocol"),
            "muxed": muxed,
            "type": "video",
        })

    for f in sorted(audio, key=lambda x: x.get("abr") or 0, reverse=True)[:3]:
        out.append({
            "selector": f["format_id"],
            "label": f"Audio · {round(f.get('abr') or 0)} kbps",
            "height": None, "fps": None,
            "ext": f.get("ext") or "m4a",
            "vcodec": None,
            "acodec": _codec_family(f.get("acodec", "")),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
            "tbr": round(f.get("abr") or 0) or None,
            "protocol": f.get("protocol"),
            "muxed": False,
            "type": "audio",
        })

    return out


def download(url, selector, outdir, cfg, hook, filename=None, audio_only=False,
             note=None):
    """Blocking. `hook` receives yt-dlp progress dicts; raise Cancelled from
    it to abort. Partial .part files survive, so resume just re-runs this.
    `note`, if given, is called with a short line when the plan changes."""
    outtmpl = str(Path(outdir) / (filename or "%(title).180B [%(id)s].%(ext)s"))

    opts = {
        **_base_opts(cfg),
        "outtmpl": outtmpl,
        "format": selector or "bv*+ba/b",
        "merge_output_format": "mp4",
        "concurrent_fragment_downloads": int(cfg.get("fragment_workers", 8)),
        "continuedl": True,
        "retries": 10,
        "fragment_retries": 20,
        "progress_hooks": [hook],
        "postprocessor_hooks": [hook],
        "http_headers": {"User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")},
    }
    if cfg.get("speed_limit_kbps"):
        opts["ratelimit"] = int(cfg["speed_limit_kbps"]) * 1024
    if audio_only:
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    plans = [(opts["format"], None)]
    if _YOUTUBE.search(url):
        plans.append((opts["format"], FALLBACK_CLIENTS))
        # last resort: whatever that client can actually serve, even if smaller
        plans.append(("bv*+ba/b", ("android",)))

    last = None
    for i, (fmt, clients) in enumerate(plans):
        plan = {**opts, "format": fmt}
        if clients:
            plan["extractor_args"] = {"youtube": {"player_client": list(clients)}}
        if i:
            note and note(f"retrying via the {clients[0]} player")
        try:
            return _one_pass(url, plan, cfg)
        except Cancelled:
            raise
        except DownloadError as e:
            last = e
            if not _worth_retrying(str(e)) or i == len(plans) - 1:
                raise
    raise last                                   # unreachable, kept for clarity


def _worth_retrying(msg: str) -> bool:
    """A different player client can fix a refused URL or a format that client
    never had. It cannot fix DRM, a private video, or one that is simply gone."""
    if re.search(r"drm|private video|video unavailable|sign in|members-only", msg, re.I):
        return False
    return bool(_FORBIDDEN.search(msg) or _NO_FORMAT.search(msg))


def _one_pass(url, opts, cfg):
    with YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(url, download=True)
        except DownloadError as e:
            if "Cancelled" in str(e):
                raise Cancelled() from e
            raise DownloadError(explain(str(e), cfg)) from e
    path = None
    if info:
        path = info.get("requested_downloads", [{}])[0].get("filepath") \
            or info.get("_filename")
    return path


def _sum_sizes(*fs):
    total = 0
    for f in fs:
        s = f.get("filesize") or f.get("filesize_approx")
        if not s:
            return None
        total += s
    return total


def _codec_family(codec: str) -> str:
    codec = (codec or "").lower()
    for needle, name in (("av01", "av1"), ("vp9", "vp9"), ("vp09", "vp9"),
                         ("avc", "h264"), ("h264", "h264"), ("hev", "h265"),
                         ("hvc", "h265"), ("opus", "opus"), ("mp4a", "aac"),
                         ("aac", "aac"), ("mp3", "mp3")):
        if needle in codec:
            return name
    return codec.split(".")[0] or "—"


def _label(f: dict) -> str:
    h = f.get("height")
    fps = round(f.get("fps") or 0)
    name = f"{h}p" if h else (f.get("format_note") or "video")
    if fps > 30:
        name += str(fps)
    if h and h >= 2160:
        name += " · 4K"
    elif h and h >= 1440:
        name += " · 2K"
    return name


def looks_like_direct_file(url: str) -> bool:
    return bool(re.search(r"\.(mp4|mkv|webm|mov|m4v|avi|flv|mp3|m4a|wav|zip|"
                          r"pdf|exe|dmg|iso|rar|7z|apk)(\?|$)", url, re.I))
