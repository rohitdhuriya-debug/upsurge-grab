"""Runtime config for the Upsurge Grab daemon."""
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
    "speed_limit_kbps": 0,       # 0 = unlimited
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(24)
        save(cfg)
    Path(cfg["download_dir"]).mkdir(parents=True, exist_ok=True)
    return cfg


def save(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


CFG = load()
