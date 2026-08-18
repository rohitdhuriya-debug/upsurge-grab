"""Runtime config for the Upsurge Grab daemon."""
import ipaddress
import json
import os
import secrets
from pathlib import Path

APP_DIR = Path(os.environ.get("GRAB_HOME") or (Path.home() / ".upsurge-grab"))
APP_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_PATH = APP_DIR / "config.json"
STATE_PATH = APP_DIR / "state.json"

DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8899,
    "download_dir": str(Path.home() / "Downloads" / "UpsurgeGrab"),
    "connections": 8,            # parallel range requests per direct file
    "fragment_workers": 8,       # parallel HLS/DASH fragments for streams
    "max_active_jobs": 3,
    "ffmpeg_location": "",       # leave blank to use PATH
    "js_runtimes": "",           # "" = auto-detect; else "deno,node:/opt/bin/node"
    "cookies_from_browser": "",  # "chrome" | "edge" | "firefox" | "" to disable
    "token": "",
    "require_token": "auto",     # true | false | "auto" = required off loopback
    "speed_limit_kbps": 0,       # 0 = unlimited
}

# a proxy relays traffic it did not originate, so any of these means the socket
# peer is a relay and not the real caller. Read only to *withdraw* the loopback
# exemption — never to grant one, since the caller can write them at will.
FORWARDED_HEADERS = (
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded",
    "x-real-ip", "cf-connecting-ip", "cf-ray", "via",
)


def load() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    # blank, whitespace or a non-string token would silently disable auth
    tok = cfg.get("token")
    if not isinstance(tok, str) or not tok.strip():
        cfg["token"] = secrets.token_urlsafe(24)
        save(cfg)
    Path(cfg["download_dir"]).mkdir(parents=True, exist_ok=True)
    return cfg


def save(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- auth

def is_loopback(host: str | None) -> bool:
    """Is this address this machine? Callers pass the socket peer, never a header."""
    if not host:
        return False
    h = str(host).strip().strip("[]").split("%", 1)[0]   # [::1], fe80::1%en0
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped                              # ::ffff:127.0.0.1
    return ip.is_loopback


def auth_mode(cfg: dict) -> bool | str:
    """True, False or "auto". Binding anywhere but loopback forces True: once the
    daemon answers on a routable interface the bind is no longer a boundary."""
    if not is_loopback(cfg.get("host")):
        return True
    v = cfg.get("require_token", "auto")
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return "auto"                                        # unreadable stays safe


def token_required(cfg: dict, local: bool) -> bool:
    mode = auth_mode(cfg)
    return not local if mode == "auto" else bool(mode)


def token_ok(cfg: dict, presented: str | None) -> bool:
    """== would leak the token a character at a time to a patient guesser."""
    want = cfg.get("token")
    if not isinstance(want, str) or not want or not presented:
        return False
    return secrets.compare_digest(presented.encode("utf-8"), want.encode("utf-8"))


CFG = load()
