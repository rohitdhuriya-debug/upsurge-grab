"""Upsurge Grab — local download daemon.

Binds to loopback by default, but can be published through a tunnel, so every
route past /health is behind the config token. The browser extension and the
dashboard both talk to this over plain HTTP on 127.0.0.1.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlparse, unquote

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent))

import config                      # noqa: E402
import segmented                   # noqa: E402
import ytdlp_bridge as ytb         # noqa: E402
from jobs import MANAGER           # noqa: E402

CFG = config.CFG
UI_DIR = Path(__file__).parent.parent / "ui"

app = FastAPI(title="Upsurge Grab", version="1.0")

# ---------------------------------------------------------------- auth

# open to anyone: liveness, and the dashboard shell that asks for the token.
# Nothing here reports config, jobs or paths to an unauthenticated caller.
PUBLIC_PATHS = {"/health", "/", "/favicon.ico", "/ui"}

AUTH_FAIL_DELAY = 0.4        # flat toll on every rejection, so guessing costs


def _presented_token(request: Request) -> str | None:
    """Header first, query last: a ?token= URL lands in history, logs and
    Referer, so it exists only to open the dashboard from a tunnel link once."""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        # an empty value is a client with nothing to say, not a carrier that
        # answered — "Bearer" alone already falls through, so "Bearer " must too
        if bearer := auth[7:].strip():
            return bearer
    header = request.headers.get("x-grab-token", "").strip()
    if header:
        return header
    return (request.query_params.get("token") or "").strip() or None


def _is_local(request: Request) -> bool:
    """Loopback peer, and nothing saying a proxy relayed the request.

    cloudflared runs on this same Mac, so a stranger's request arrives from
    127.0.0.1 exactly like the user's own — the peer alone cannot separate them.
    Forwarded headers are read only to take the loopback exemption away; they
    can never hand one out, so a spoofed header buys an attacker nothing.
    """
    if any(h in request.headers for h in config.FORWARDED_HEADERS):
        return False
    return config.is_loopback(request.client.host if request.client else None)


def _host_is_local(request: Request) -> bool:
    """Whether the client believes it is talking to this machine.

    DNS rebinding gives an attacker's page a loopback peer, but it cannot
    rewrite the Host header the browser sends — that still says evil.com.
    """
    host = request.headers.get("host", "")
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return config.is_loopback(name.strip("[]") or None)


def _authorized(request: Request) -> bool:
    # /pair exists so the extension can learn the token over loopback; making it
    # present that token first is a deadlock. Its guard is locality, not secrecy.
    if request.url.path == "/pair" and _is_local(request) and _host_is_local(request):
        return True

    if not config.token_required(CFG, _is_local(request)):
        return True
    return config.token_ok(CFG, _presented_token(request))


def loopback_only(request: Request):
    """For routes that act on the desktop itself. A valid token is not enough:
    these have no business being reachable from the far end of a tunnel."""
    if not _is_local(request):
        raise HTTPException(403, "Loopback only")


@app.middleware("http")
async def token_gate(request: Request, call_next):
    path = request.url.path
    public = path in PUBLIC_PATHS or path.startswith("/ui/")
    # preflight carries no Authorization header by design; CORS answers it
    if public or request.method == "OPTIONS" or _authorized(request):
        return await call_next(request)
    await asyncio.sleep(AUTH_FAIL_DELAY)
    return JSONResponse(status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                        content={"detail": "Token required", "auth": "token"})


# added last so it wraps the guard: a 401 still needs CORS headers or the
# extension reads a network error instead of the reason it was refused
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(chrome-extension|moz-extension)://.*|^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------- models

class ProbeIn(BaseModel):
    url: str
    headers: dict | None = None


class DownloadIn(BaseModel):
    url: str
    kind: str | None = None          # "direct" | "stream"; inferred when absent
    selector: str | None = None      # yt-dlp format selector
    title: str | None = None
    filename: str | None = None
    headers: dict | None = None
    audio_only: bool = False


class ConfigIn(BaseModel):
    download_dir: str | None = None
    connections: int | None = None
    fragment_workers: int | None = None
    max_active_jobs: int | None = None
    cookies_from_browser: str | None = None
    speed_limit_kbps: int | None = None
    ffmpeg_location: str | None = None
    js_runtimes: str | None = None


# ---------------------------------------------------------------- routes

@app.get("/health")
def health(request: Request):
    """The one route a stranger may call, so it stays a bare liveness probe
    until the caller proves it may see the machine's paths and tools."""
    if not _authorized(request):
        return {"ok": True, "version": "1.0", "auth": "token"}
    ffmpeg = ytb.ffmpeg_path(CFG)
    # "local" tells the dashboard whether the desktop-only routes are open to it,
    # so a tunnelled page can hide a Reveal button that would only ever 403
    return {"ok": True, "version": "1.0", "download_dir": CFG["download_dir"],
            "ffmpeg": bool(ffmpeg), "ffmpeg_path": ffmpeg,
            "js_runtime": ytb.active_js_runtime(CFG), "local": _is_local(request)}


@app.get("/pair", dependencies=[Depends(loopback_only)])
def pair():
    """Hands the token to something already on this machine, so the extension
    can pair itself without the user copying anything."""
    return {"token": CFG["token"], "download_dir": CFG["download_dir"]}


@app.post("/probe")
def probe(body: ProbeIn):
    url = body.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Needs an http or https URL")

    # Direct media file -> just HEAD it, no extractor needed.
    if ytb.looks_like_direct_file(url) and not _is_known_site(url):
        try:
            sd = segmented.SegmentedDownload(url, Path(CFG["download_dir"]) / "probe.tmp",
                                             headers=body.headers)
            meta = sd.probe()
            return {
                "kind": "direct",
                "title": meta["filename"],
                "formats": [{
                    "selector": "direct",
                    "label": _guess_quality_label(meta["filename"]) or "Original file",
                    "ext": Path(meta["filename"]).suffix.lstrip(".") or "bin",
                    "filesize": meta["total"],
                    "protocol": "https",
                    "resumable": meta["resumable"],
                    "type": "file",
                }],
            }
        except Exception as e:                      # noqa: BLE001
            raise HTTPException(502, f"Could not read that file: {e}") from e

    try:
        return ytb.probe(url, CFG)
    except Exception as e:                          # noqa: BLE001
        msg = str(e)
        if "DRM" in msg or "drm" in msg:
            raise HTTPException(
                422, "That stream is DRM-protected, so it can't be saved.") from e
        # No extractor matched. It may still be a plain file behind an
        # extensionless URL, so try the direct engine before giving up.
        if "Unsupported URL" in msg or "no suitable InfoExtractor" in msg:
            direct = _probe_direct(url, body.headers)
            if direct:
                return direct
        raise HTTPException(502, _friendly(msg)) from e


def _probe_direct(url: str, headers: dict | None):
    try:
        sd = segmented.SegmentedDownload(url, Path(CFG["download_dir"]) / "probe.tmp",
                                         headers=headers)
        meta = sd.probe()
        if not meta["total"]:
            return None
        return {
            "kind": "direct",
            "title": meta["filename"],
            "formats": [{
                "selector": "direct",
                "label": _guess_quality_label(meta["filename"]) or "Original file",
                "ext": Path(meta["filename"]).suffix.lstrip(".") or "bin",
                "filesize": meta["total"],
                "protocol": "https",
                "resumable": meta["resumable"],
                "type": "file",
            }],
        }
    except Exception:                               # noqa: BLE001
        return None


@app.post("/download")
def download(body: DownloadIn):
    url = body.url.strip()
    # /probe has always checked this; the guard belongs on both doors, not one
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Needs an http or https URL")
    kind = body.kind or ("direct" if (ytb.looks_like_direct_file(url)
                                      and not _is_known_site(url)) else "stream")
    filename = body.filename
    if kind == "direct" and not filename:
        filename = _safe_name(unquote(urlparse(url).path.rsplit("/", 1)[-1])) or None

    job = MANAGER.add(
        url=url, kind=kind, selector=body.selector,
        title=body.title or filename or url,
        filename=_safe_name(filename) if filename else None,
        headers=body.headers, audio_only=body.audio_only,
    )
    return job.snapshot()


@app.post("/download/batch")
def download_batch(items: list[DownloadIn]):
    return [download(i) for i in items]


@app.get("/jobs")
def list_jobs():
    return {"jobs": MANAGER.list(), "download_dir": CFG["download_dir"]}


@app.post("/jobs/{jid}/{action}")
def job_action(jid: str, action: str):
    if not MANAGER.get(jid):
        raise HTTPException(404, "No such job")
    match action:
        case "pause":   MANAGER.pause(jid)
        case "resume":  MANAGER.resume(jid)
        case "cancel":  MANAGER.cancel(jid)
        case "remove":  MANAGER.remove(jid)
        case "delete":  MANAGER.remove(jid, delete_file=True)
        case _:         raise HTTPException(400, "Unknown action")
    return {"ok": True}


@app.post("/jobs/clear-finished")
def clear_finished():
    MANAGER.clear_finished()
    return {"ok": True}


@app.post("/reveal", dependencies=[Depends(loopback_only)])
def reveal(body: dict):
    """Open the containing folder in the OS file browser. Loopback only —
    this pops a window on the user's desktop, wherever the caller is sitting."""
    p = Path(body.get("path", CFG["download_dir"]))
    folder = str(p.parent if p.is_file() else p)
    try:
        if sys.platform == "win32":
            os.startfile(folder)                    # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder])      # noqa: S603,S607
        else:
            subprocess.Popen(["xdg-open", folder])  # noqa: S603,S607
    except OSError as e:
        raise HTTPException(500, str(e)) from e
    return {"ok": True}


# ffmpeg_location and js_runtimes are handed to yt-dlp as binaries to run;
# download_dir is where bytes land. All three stay local-only.
EXECUTABLE_KEYS = {"ffmpeg_location", "js_runtimes", "download_dir"}


@app.get("/config")
def get_config():
    return {k: v for k, v in CFG.items() if k != "token"}


@app.post("/config")
def set_config(body: ConfigIn, request: Request):
    wanted = body.model_dump(exclude_none=True)
    # these three are executed or written to by the daemon, so a remote caller
    # holding the token could turn a download manager into a shell
    reach = sorted(set(wanted) & EXECUTABLE_KEYS)
    if reach and not _is_local(request):
        raise HTTPException(
            403, f"{', '.join(reach)} can only be changed from this machine")
    for k, v in wanted.items():
        CFG[k] = v
    config.save(CFG)
    Path(CFG["download_dir"]).mkdir(parents=True, exist_ok=True)
    return {k: v for k, v in CFG.items() if k != "token"}


@app.get("/")
def index():
    return FileResponse(UI_DIR / "index.html")


if UI_DIR.exists():
    app.mount("/ui", StaticFiles(directory=UI_DIR), name="ui")


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content={"detail": str(exc)})


# ---------------------------------------------------------------- helpers

_KNOWN = re.compile(
    r"(youtube\.com|youtu\.be|vimeo\.com|instagram\.com|facebook\.com|twitter\.com|"
    r"x\.com|tiktok\.com|dailymotion\.com|twitch\.tv|reddit\.com|linkedin\.com)", re.I)


def _is_known_site(url: str) -> bool:
    return bool(_KNOWN.search(url))


def _safe_name(name: str | None) -> str | None:
    if not name:
        return None
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ")
    return name[:180] or None


def _guess_quality_label(name: str) -> str | None:
    m = re.search(r"(\d{3,4})p", name or "")
    return m.group(0) if m else None


def _friendly(msg: str) -> str:
    if "Unsupported URL" in msg:
        return "No extractor matches that site. If it's a direct file link, it will still download."
    if "Private video" in msg or "login" in msg.lower():
        return ("That video needs a signed-in session. Set cookies_from_browser "
                "to chrome in settings and try again.")
    if "Video unavailable" in msg:
        return "The site says that video is unavailable."
    return ytb.explain(msg, CFG)


def run():
    host, port, token = CFG["host"], CFG["port"], str(CFG.get("token") or "")
    mode = config.auth_mode(CFG)
    # binding wide with nothing to check would publish the whole API to the LAN
    if not config.is_loopback(host) and not token.strip():
        raise SystemExit(f"  ! refusing to start on {host}: config token is empty")

    print(f"  Upsurge Grab  →  http://{host}:{port}", flush=True)
    print(f"  Saving to     →  {CFG['download_dir']}")
    if mode is not False:
        print(f"  Token         →  {token}")
        print(f"  Dashboard     →  http://{host}:{port}/?token={quote(token, safe='')}")
        print("                   same ?token=… opens it through the tunnel URL")
        if mode == "auto":
            print("                   (loopback is exempt; set require_token: true "
                  "to ask even here)")
    sys.stdout.flush()          # nohup pipes this to a file; block buffering
                                # would hide the token until the daemon exits
    rt = ytb.active_js_runtime(CFG)
    print(f"  JS runtime    →  {rt or 'none — YouTube will fail with HTTP 403'}")
    if not ytb.ffmpeg_path(CFG):
        print("\n  ! ffmpeg not found. Separate video+audio tracks cannot be merged\n"
              "    and mp3 extraction will fail. Install ffmpeg, or point\n"
              "    ffmpeg_location in config.json at a copy you already have.")
    print()
    # proxy_headers would let uvicorn rewrite client.host from X-Forwarded-For,
    # and cloudflared connects from 127.0.0.1 — a stranger could then claim to
    # be loopback and walk straight into /reveal
    uvicorn.run(app, host=host, port=port, proxy_headers=False,
                log_level="warning")


if __name__ == "__main__":
    run()
