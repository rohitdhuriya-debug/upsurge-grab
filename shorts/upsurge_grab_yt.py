#!/usr/bin/env python3
"""
Upsurge Grab - YT Shorts Edition
================================
Bulk-download the PUBLIC Shorts from a YouTube channel you own.

Architecture mirrors the main Upsurge Grab build:
  FastAPI daemon  ->  SQLite job table  ->  segmented download engine  ->  browser console

Public-only guarantee
---------------------
Every yt-dlp call runs with --no-cookies. Logged out, YouTube's /shorts tab
only serves publicly visible Shorts, so unlisted and private uploads are
never enumerated in the first place. The scan itself is the visibility filter.

Run:
    pip install fastapi uvicorn yt-dlp
    python upsurge_grab_yt.py
    open http://127.0.0.1:5070

Needs ffmpeg on PATH for the 1080x1920 video+audio merge.
"""

import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

PORT = 5070
BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "upsurge_grab_yt.db"
DEFAULT_OUT = BASE / "Shorts"

YTDLP = shutil.which("yt-dlp") or "yt-dlp"

# stdout markers - keeps parsing deterministic instead of scraping yt-dlp prose
P_PROG = "UGPROG"
P_FILE = "UGFILE"
P_META = "UGMETA"

DEFAULTS = {
    "channel": "",
    "outdir": str(DEFAULT_OUT),
    "parallel": "3",       # videos downloading at once
    "fragments": "8",      # concurrent fragments per video (the segmented part)
    "format": "bv*+ba/b",  # best video + best audio, fall back to pre-merged
    "write_json": "1",     # keep title/description/tags for cross-posting
    "write_thumb": "1",
}

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

_lock = threading.RLock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row


def init_db():
    with _lock:
        _conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS shorts (
                id           TEXT PRIMARY KEY,
                title        TEXT,
                duration     INTEGER,
                view_count   INTEGER,
                upload_date  TEXT,
                thumb        TEXT,
                availability TEXT,
                status       TEXT DEFAULT 'pending',
                progress     REAL DEFAULT 0,
                phase        TEXT DEFAULT '',
                speed        TEXT DEFAULT '',
                eta          TEXT DEFAULT '',
                size         TEXT DEFAULT '',
                filepath     TEXT DEFAULT '',
                error        TEXT DEFAULT '',
                seen_at      TEXT,
                done_at      TEXT
            );
            CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
            """
        )
        for k, v in DEFAULTS.items():
            _conn.execute("INSERT OR IGNORE INTO settings VALUES (?,?)", (k, v))
        _conn.commit()


def get_settings() -> dict:
    with _lock:
        rows = _conn.execute("SELECT k, v FROM settings").fetchall()
    s = dict(DEFAULTS)
    s.update({r["k"]: r["v"] for r in rows})
    return s


def save_settings(patch: dict):
    with _lock:
        for k, v in patch.items():
            if k in DEFAULTS:
                _conn.execute(
                    "INSERT INTO settings VALUES (?,?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (k, str(v)),
                )
        _conn.commit()


def upd(vid: str, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        _conn.execute(f"UPDATE shorts SET {cols} WHERE id=?", (*fields.values(), vid))
        _conn.commit()


def all_rows():
    with _lock:
        return [dict(r) for r in _conn.execute(
            "SELECT * FROM shorts ORDER BY "
            "CASE WHEN upload_date IS NULL OR upload_date='' THEN 1 ELSE 0 END, "
            "upload_date DESC, seen_at DESC"
        ).fetchall()]


# --------------------------------------------------------------------------
# Run state
# --------------------------------------------------------------------------

RUN = {
    "scanning": False,
    "downloading": False,
    "stop": False,
    "log": [],
    "procs": {},  # vid -> Popen
}


def log(msg: str):
    line = f"{datetime.now():%H:%M:%S}  {msg}"
    RUN["log"].append(line)
    del RUN["log"][:-200]
    print(line, flush=True)


# --------------------------------------------------------------------------
# yt-dlp helpers
# --------------------------------------------------------------------------

def shorts_url(raw: str) -> str:
    """Accept @handle, bare handle, channel URL, or a /shorts URL. Return the shorts tab."""
    u = (raw or "").strip().rstrip("/")
    if not u:
        raise ValueError("Channel is empty.")
    if not u.startswith("http"):
        u = "https://www.youtube.com/" + (u if u.startswith("@") else "@" + u)
    for tab in ("/shorts", "/videos", "/streams", "/featured", "/podcasts"):
        if u.endswith(tab):
            u = u[: -len(tab)]
            break
    return u + "/shorts"


def scan(channel: str) -> int:
    """Enumerate public Shorts. --no-cookies is what keeps this public-only."""
    url = shorts_url(channel)
    log(f"Scanning {url}")
    cmd = [
        YTDLP,
        "--flat-playlist",
        "--dump-json",
        "--no-cookies",
        "--no-warnings",
        "--ignore-errors",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RuntimeError((proc.stderr or "yt-dlp failed").strip().splitlines()[-1])

    found = 0
    now = datetime.now().isoformat(timespec="seconds")
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        vid = e.get("id")
        if not vid:
            continue
        thumbs = e.get("thumbnails") or []
        thumb = thumbs[-1].get("url", "") if thumbs else ""
        with _lock:
            _conn.execute(
                """INSERT INTO shorts (id,title,duration,view_count,thumb,seen_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     title=excluded.title,
                     duration=excluded.duration,
                     view_count=excluded.view_count,
                     thumb=excluded.thumb""",
                (vid, e.get("title") or vid, e.get("duration"),
                 e.get("view_count"), thumb, now),
            )
            _conn.commit()
        found += 1

    log(f"Scan complete - {found} public Shorts listed")
    return found


def human_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return ""


def human_speed(n) -> str:
    s = human_bytes(n)
    return f"{s}/s" if s else ""


def download_one(vid: str, opts: dict):
    if RUN["stop"]:
        return
    outdir = Path(opts["outdir"])
    outdir.mkdir(parents=True, exist_ok=True)
    frags = max(1, int(opts["fragments"]))

    tmpl = str(outdir / "%(upload_date)s_%(title).80B_[%(id)s].%(ext)s")
    prog_tmpl = (
        f"download:{P_PROG} %(info.format_id)s %(progress.downloaded_bytes)s "
        "%(progress.total_bytes)s %(progress.total_bytes_estimate)s "
        "%(progress.speed)s %(progress.eta)s"
    )

    cmd = [
        YTDLP,
        f"https://www.youtube.com/shorts/{vid}",
        "--no-cookies",          # public-only, again, at fetch time
        "--no-playlist",
        "--no-warnings",
        "--no-simulate",         # --print implies simulate; cancel it
        "--progress",            # --print implies quiet; force progress through
        "--newline",
        "--retries", "5",
        "--fragment-retries", "10",
        "-f", opts["format"],
        "--merge-output-format", "mp4",
        "-N", str(frags),
        "-o", tmpl,
        "--progress-template", prog_tmpl,
        "--print", f"before_dl:{P_META} %(availability)s %(upload_date)s",
        "--print", f"after_move:{P_FILE} %(filepath)s",
    ]
    if opts.get("write_json") == "1":
        cmd.append("--write-info-json")
    if opts.get("write_thumb") == "1":
        cmd.append("--write-thumbnail")

    upd(vid, status="downloading", progress=0, phase="starting",
        speed="", eta="", error="")

    streams, tail = [], []
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        RUN["procs"][vid] = proc

        for raw in proc.stdout:
            raw = raw.strip()
            if not raw:
                continue

            if raw.startswith(P_PROG):
                parts = raw.split()
                if len(parts) < 7:
                    continue
                _, fmt_id, dl, total, est, spd, eta = parts[:7]
                if fmt_id not in streams:
                    streams.append(fmt_id)
                idx = streams.index(fmt_id)

                try:
                    dl_n = float(dl)
                    tot_n = float(total if total not in ("NA", "None") else est)
                    frac = min(1.0, dl_n / tot_n) if tot_n > 0 else 0.0
                except (TypeError, ValueError):
                    frac, dl_n = 0.0, 0

                # stream 1 = video (0-90%), stream 2 = audio (90-98%)
                if idx == 0:
                    pct, phase = frac * 90, "video"
                else:
                    pct, phase = 90 + frac * 8, "audio"

                upd(vid,
                    progress=round(pct, 1),
                    phase=phase,
                    speed=human_speed(spd),
                    eta=("" if eta in ("NA", "None") else f"{eta}s"),
                    size=human_bytes(dl_n))

            elif raw.startswith(P_META):
                parts = raw.split()
                avail = parts[1] if len(parts) > 1 else ""
                udate = parts[2] if len(parts) > 2 else ""
                fields = {}
                if avail and avail not in ("NA", "None"):
                    fields["availability"] = avail
                if udate and udate not in ("NA", "None"):
                    fields["upload_date"] = udate
                if fields:
                    upd(vid, **fields)

            elif raw.startswith(P_FILE):
                path = raw[len(P_FILE):].strip()
                upd(vid, filepath=path, progress=99, phase="merging")

            else:
                tail.append(raw)
                del tail[:-6]

        rc = proc.wait()
        RUN["procs"].pop(vid, None)

        if RUN["stop"] and rc != 0:
            upd(vid, status="pending", progress=0, phase="", speed="", eta="")
            return

        if rc == 0:
            upd(vid, status="done", progress=100, phase="", speed="", eta="",
                done_at=datetime.now().isoformat(timespec="seconds"))
            log(f"Done  {vid}")
        else:
            msg = tail[-1] if tail else f"yt-dlp exited {rc}"
            upd(vid, status="error", phase="", speed="", eta="", error=msg[:300])
            log(f"Fail  {vid}  {msg[:120]}")

    except Exception as exc:  # noqa: BLE001
        RUN["procs"].pop(vid, None)
        upd(vid, status="error", phase="", speed="", eta="", error=str(exc)[:300])
        log(f"Fail  {vid}  {exc}")


def run_batch(ids: list, opts: dict):
    RUN["downloading"] = True
    RUN["stop"] = False
    parallel = max(1, int(opts["parallel"]))
    for v in ids:
        upd(v, status="queued", progress=0, phase="", speed="", eta="", error="")
    log(f"Queued {len(ids)} - {parallel} at a time x {opts['fragments']} fragments")
    try:
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            for v in ids:
                pool.submit(download_one, v, opts)
    finally:
        RUN["downloading"] = False
        with _lock:
            _conn.execute(
                "UPDATE shorts SET status='pending', progress=0, phase='' "
                "WHERE status IN ('queued','downloading')"
            )
            _conn.commit()
        log("Batch finished" if not RUN["stop"] else "Batch stopped")


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

app = FastAPI(title="Upsurge Grab - YT Shorts")


class ScanReq(BaseModel):
    channel: str


class DownloadReq(BaseModel):
    ids: list


class SettingsReq(BaseModel):
    outdir: str | None = None
    parallel: str | None = None
    fragments: str | None = None
    format: str | None = None
    write_json: str | None = None
    write_thumb: str | None = None


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML


@app.get("/api/state")
def state():
    return {
        "settings": get_settings(),
        "rows": all_rows(),
        "scanning": RUN["scanning"],
        "downloading": RUN["downloading"],
        "log": RUN["log"][-40:],
    }


@app.post("/api/scan")
def api_scan(req: ScanReq):
    if RUN["scanning"]:
        return JSONResponse({"error": "A scan is already running."}, 409)
    save_settings({"channel": req.channel})

    def work():
        RUN["scanning"] = True
        try:
            scan(req.channel)
        except Exception as exc:  # noqa: BLE001
            log(f"Scan failed - {exc}")
        finally:
            RUN["scanning"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"ok": True}


@app.post("/api/download")
def api_download(req: DownloadReq):
    if RUN["downloading"]:
        return JSONResponse({"error": "A batch is already running."}, 409)
    if not req.ids:
        return JSONResponse({"error": "Nothing selected."}, 400)
    opts = get_settings()
    threading.Thread(target=run_batch, args=(list(req.ids), opts), daemon=True).start()
    return {"ok": True, "queued": len(req.ids)}


@app.post("/api/stop")
def api_stop():
    RUN["stop"] = True
    for vid, proc in list(RUN["procs"].items()):
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        RUN["procs"].pop(vid, None)
    log("Stop requested")
    return {"ok": True}


@app.post("/api/settings")
def api_settings(req: SettingsReq):
    save_settings({k: v for k, v in req.model_dump().items() if v is not None})
    return {"ok": True, "settings": get_settings()}


@app.post("/api/reset")
def api_reset():
    with _lock:
        _conn.execute("DELETE FROM shorts")
        _conn.commit()
    log("List cleared")
    return {"ok": True}


@app.post("/api/open")
def api_open():
    d = Path(get_settings()["outdir"])
    d.mkdir(parents=True, exist_ok=True)
    sysname = platform.system()
    try:
        if sysname == "Darwin":
            subprocess.Popen(["open", str(d)])
        elif sysname == "Windows":
            os.startfile(str(d))  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", str(d)])
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, 500)
    return {"ok": True}


# --------------------------------------------------------------------------
# Console
# --------------------------------------------------------------------------

HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upsurge Grab &middot; Shorts</title>
<style>
  :root{
    --ink:#0E1116; --panel:#161A20; --panel-2:#1B2028; --line:#232932;
    --text:#E4E9EE; --muted:#7F8B98; --dim:#5A6472;
    --amber:#E9A13B; --teal:#38B48B; --red:#DB5C50;
    --sans:ui-sans-serif,-apple-system,"Segoe UI",Inter,system-ui,sans-serif;
    --mono:ui-monospace,"SF Mono","JetBrains Mono",Menlo,Consolas,monospace;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--ink);color:var(--text);font-family:var(--sans);font-size:14px}
  .mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
  a{color:var(--amber)}

  header{padding:22px 26px 16px;border-bottom:1px solid var(--line)}
  h1{margin:0;font-size:20px;font-weight:650;letter-spacing:-.01em}
  h1 span{color:var(--dim);font-weight:400}
  .sub{margin:5px 0 0;color:var(--muted);font-size:12.5px}
  .sub b{color:var(--teal);font-weight:600}

  .bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;
       padding:14px 26px;border-bottom:1px solid var(--line);background:var(--panel)}
  input,select{background:var(--ink);border:1px solid var(--line);color:var(--text);
       border-radius:7px;padding:8px 11px;font-family:var(--mono);font-size:13px;outline:none}
  input:focus,select:focus{border-color:var(--amber)}
  input#channel{flex:1;min-width:260px;font-family:var(--sans)}
  label{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.07em;
       display:flex;flex-direction:column;gap:5px}
  label input,label select{width:96px}
  label input.wide{width:230px;font-family:var(--sans)}

  button{background:var(--panel-2);border:1px solid var(--line);color:var(--text);
       border-radius:7px;padding:8px 15px;font:inherit;font-size:13px;cursor:pointer}
  button:hover:not(:disabled){border-color:var(--dim)}
  button:disabled{opacity:.4;cursor:not-allowed}
  button.go{background:var(--amber);border-color:var(--amber);color:#17130A;font-weight:600}
  button.stop{border-color:var(--red);color:var(--red)}
  button:focus-visible{outline:2px solid var(--amber);outline-offset:2px}

  .toolbar{display:flex;gap:9px;align-items:center;flex-wrap:wrap;
       padding:11px 26px;border-bottom:1px solid var(--line)}
  .count{margin-left:auto;color:var(--muted);font-size:12px}
  .count b{color:var(--text)}

  table{width:100%;border-collapse:collapse}
  th{text-align:left;font-size:10.5px;letter-spacing:.09em;text-transform:uppercase;
     color:var(--dim);font-weight:600;padding:9px 12px;border-bottom:1px solid var(--line);
     position:sticky;top:0;background:var(--ink);z-index:2}
  td{padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:middle}
  tr:hover td{background:#12161C}
  td.n{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums;color:var(--muted)}
  .thumb{width:44px;height:60px;object-fit:cover;border-radius:4px;background:var(--panel-2);display:block}
  .title{max-width:520px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .err{color:var(--red);font-size:11.5px;font-family:var(--mono);margin-top:3px}

  /* signature: segmented meter, one block per concurrent fragment */
  .seg{display:flex;gap:2px;width:150px}
  .seg i{flex:1;height:9px;border-radius:1.5px;background:#1E242C;position:relative;overflow:hidden}
  .seg i b{position:absolute;inset:0;width:0;background:var(--amber);display:block}
  .seg.done i b{background:var(--teal)}
  .seg.err  i b{background:var(--red)}
  .meta{font-family:var(--mono);font-size:11px;color:var(--muted);margin-top:4px;
        display:flex;gap:9px;min-height:14px}

  .pill{font-size:10.5px;font-family:var(--mono);letter-spacing:.05em;text-transform:uppercase;
        padding:2px 7px;border-radius:20px;border:1px solid var(--line);color:var(--dim)}
  .pill.downloading{color:var(--amber);border-color:#4A3A1C}
  .pill.queued{color:var(--muted)}
  .pill.done{color:var(--teal);border-color:#1D3D31}
  .pill.error{color:var(--red);border-color:#472521}

  #log{font-family:var(--mono);font-size:11.5px;color:var(--muted);background:var(--panel);
       border-top:1px solid var(--line);padding:11px 26px;max-height:132px;overflow:auto;
       white-space:pre-wrap;line-height:1.65}
  .empty{padding:70px 26px;text-align:center;color:var(--dim)}
  .empty p{margin:0 0 6px}
  @media (prefers-reduced-motion:reduce){*{transition:none!important}}
  .seg i b{transition:width .25s linear}
</style>
</head>
<body>

<header>
  <h1>Upsurge Grab <span>/ shorts</span></h1>
  <p class="sub">Runs cookie-less, so the scan returns <b>public Shorts only</b> &mdash; unlisted and private uploads are never listed.</p>
</header>

<div class="bar">
  <input id="channel" placeholder="@YourChannel  or  https://www.youtube.com/@YourChannel">
  <button class="go" id="scanBtn">Scan channel</button>
  <label>Save to<input class="wide" id="outdir"></label>
  <label>Parallel<select id="parallel"></select></label>
  <label>Fragments<select id="fragments"></select></label>
  <label>Format<input id="format" style="width:150px"></label>
</div>

<div class="toolbar">
  <button id="selAll">Select all</button>
  <button id="selPending">Select not-downloaded</button>
  <button id="selNone">Clear selection</button>
  <button class="go" id="dlBtn">Download selected</button>
  <button class="stop" id="stopBtn">Stop</button>
  <button id="openBtn">Open folder</button>
  <button id="resetBtn">Clear list</button>
  <span class="count" id="count"></span>
</div>

<table>
  <thead><tr>
    <th style="width:34px"><input type="checkbox" id="master"></th>
    <th style="width:56px"></th>
    <th>Short</th>
    <th style="width:170px">Progress</th>
    <th style="width:96px">Status</th>
    <th style="width:66px">Length</th>
    <th style="width:82px">Views</th>
    <th style="width:88px">Uploaded</th>
  </tr></thead>
  <tbody id="rows"></tbody>
</table>

<div class="empty" id="empty">
  <p>No Shorts listed yet.</p>
  <p>Paste your channel handle above and scan.</p>
</div>

<pre id="log"></pre>

<script>
const $ = s => document.querySelector(s);
const sel = new Set();
let rows = [], busy = false, frags = 8;

for (const id of ['parallel','fragments']) {
  const max = id === 'parallel' ? 6 : 16;
  $('#'+id).innerHTML = Array.from({length:max},(_,i)=>`<option>${i+1}</option>`).join('');
}

const fmtDur = s => s==null ? '—' :
  `${Math.floor(s/60)}:${String(Math.floor(s%60)).padStart(2,'0')}`;
const fmtViews = v => v==null ? '—' :
  v>=1e5 ? (v/1e5).toFixed(1)+'L' : v>=1000 ? (v/1000).toFixed(1)+'K' : v;
const fmtDate = d => d && d.length===8 ? `${d.slice(6)}/${d.slice(4,6)}/${d.slice(2,4)}` : '—';

function segments(pct, status){
  const cls = status==='done' ? 'done' : status==='error' ? 'err' : '';
  const each = 100/frags;
  let html = '';
  for (let i=0;i<frags;i++){
    const w = Math.max(0, Math.min(1,(pct - i*each)/each))*100;
    html += `<i><b style="width:${w}%"></b></i>`;
  }
  return `<div class="seg ${cls}">${html}</div>`;
}

function render(){
  $('#empty').style.display = rows.length ? 'none' : 'block';
  $('#rows').innerHTML = rows.map(r => {
    const p = r.status==='done' ? 100 : (r.progress||0);
    const meta = r.status==='downloading'
      ? `<span>${r.phase||''}</span><span>${r.size||''}</span><span>${r.speed||''}</span><span>${r.eta?'ETA '+r.eta:''}</span>`
      : r.status==='done' ? `<span>saved</span>` : '';
    return `<tr>
      <td><input type="checkbox" data-id="${r.id}" ${sel.has(r.id)?'checked':''}></td>
      <td>${r.thumb?`<img class="thumb" src="${r.thumb}" alt="" loading="lazy">`:'<div class="thumb"></div>'}</td>
      <td><div class="title" title="${esc(r.title)}">${esc(r.title)}</div>
          ${r.error?`<div class="err">${esc(r.error)}</div>`:''}</td>
      <td>${segments(p, r.status)}<div class="meta">${meta}</div></td>
      <td><span class="pill ${r.status}">${r.status}</span></td>
      <td class="n">${fmtDur(r.duration)}</td>
      <td class="n">${fmtViews(r.view_count)}</td>
      <td class="n">${fmtDate(r.upload_date)}</td>
    </tr>`;
  }).join('');

  const done = rows.filter(r=>r.status==='done').length;
  $('#count').innerHTML = `<b>${sel.size}</b> selected &middot; <b>${done}</b>/<b>${rows.length}</b> downloaded`;
  $('#dlBtn').disabled  = busy || sel.size===0;
  $('#scanBtn').disabled = busy;
  $('#stopBtn').disabled = !busy;
}
const esc = s => (s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

$('#rows').addEventListener('change', e => {
  const id = e.target.dataset.id;
  if (!id) return;
  e.target.checked ? sel.add(id) : sel.delete(id);
  render();
});
$('#master').addEventListener('change', e => {
  sel.clear();
  if (e.target.checked) rows.forEach(r => sel.add(r.id));
  render();
});
$('#selAll').onclick     = () => { rows.forEach(r=>sel.add(r.id)); render(); };
$('#selPending').onclick = () => { sel.clear(); rows.filter(r=>r.status!=='done').forEach(r=>sel.add(r.id)); render(); };
$('#selNone').onclick    = () => { sel.clear(); render(); };

const post = (url, body) => fetch(url, {
  method:'POST', headers:{'Content-Type':'application/json'},
  body: JSON.stringify(body||{})
}).then(async r => { const j = await r.json(); if (j.error) alert(j.error); return j; });

$('#scanBtn').onclick  = () => post('/api/scan', {channel: $('#channel').value});
$('#dlBtn').onclick    = () => post('/api/download', {ids:[...sel]});
$('#stopBtn').onclick  = () => post('/api/stop');
$('#openBtn').onclick  = () => post('/api/open');
$('#resetBtn').onclick = () => { if (confirm('Clear the scanned list? Files on disk stay.')) { sel.clear(); post('/api/reset'); } };

for (const id of ['outdir','parallel','fragments','format']) {
  $('#'+id).addEventListener('change', () => {
    post('/api/settings', {[id]: $('#'+id).value});
    if (id==='fragments') { frags = +$('#fragments').value; render(); }
  });
}

let touched = false;
async function poll(){
  try{
    const s = await (await fetch('/api/state')).json();
    rows = s.rows;
    busy = s.scanning || s.downloading;
    if (!touched){
      touched = true;
      $('#channel').value = s.settings.channel;
      $('#outdir').value  = s.settings.outdir;
      $('#format').value  = s.settings.format;
      $('#parallel').value  = s.settings.parallel;
      $('#fragments').value = s.settings.fragments;
      frags = +s.settings.fragments;
    }
    $('#log').textContent = s.log.join('\n');
    $('#log').scrollTop = 1e6;
    render();
  }catch(e){ /* daemon restarting */ }
}
poll();
setInterval(poll, 1000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------

def main():
    if not shutil.which("yt-dlp"):
        print("yt-dlp not found on PATH.  pip install -U yt-dlp", file=sys.stderr)
        sys.exit(1)
    if not shutil.which("ffmpeg"):
        print("Warning: ffmpeg not found - 1080x1920 merges will fail.", file=sys.stderr)
    init_db()
    Path(get_settings()["outdir"]).mkdir(parents=True, exist_ok=True)
    print(f"\n  Upsurge Grab / Shorts   ->   http://127.0.0.1:{PORT}\n")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
