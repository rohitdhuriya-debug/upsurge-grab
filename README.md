# Upsurge Grab

A download manager built the way IDM is built: a **browser extension** that watches
for media, a **local daemon** that does the actual transferring, and a **queue
dashboard**. The extension never downloads anything itself — it just tells the
daemon what it found.

```
┌────────────────────┐   POST /probe      ┌──────────────────────┐
│  Chrome extension  │ ─────────────────► │   Daemon (FastAPI)   │
│  · sniffs traffic  │   POST /download   │   127.0.0.1:8899     │
│  · floating tab    │ ◄───────────────── │                      │
│  · quality picker  │      job state     │  ┌────────────────┐  │
└────────────────────┘                    │  │ segmented.py   │  │ direct files
                                          │  │ 8× HTTP Range  │  │ → 8 connections
┌────────────────────┐   GET /jobs        │  ├────────────────┤  │
│  Dashboard  :8899  │ ◄───────────────── │  │ yt-dlp bridge  │  │ HLS/DASH pages
│  live lane meters  │                    │  │ + ffmpeg merge │  │ → parallel frags
└────────────────────┘                    │  └────────────────┘  │
                                          └──────────────────────┘
```

Two engines, picked automatically:

| Link type | Engine | How it goes fast |
|---|---|---|
| Direct file (`.mp4`, `.zip`, anything with a size) | `segmented.py` | Splits the file into 8 byte ranges, writes them into one pre-allocated sparse file — no merge pass. Falls back to a single connection when the server won't serve ranges, or the file is under 2 MB |
| A page with a player (HLS `.m3u8`, DASH `.mpd`) | yt-dlp | 8 fragment workers, then ffmpeg muxes the chosen video track with the best audio |

The daemon binds to `127.0.0.1`, so nothing is reachable from outside the
machine. That bind is the whole security boundary: no route asks for
credentials, and `POST /config` can point `download_dir` anywhere you can
write. `host` in the config can change the bind; don't — putting this on a LAN
address or behind a tunnel hands anyone who finds it a file writer on your
machine.

---

## Requirements

Three things. At startup the daemon names the JS runtime it found, and warns
when ffmpeg is missing. `GET /health` reports both.

**Python 3.10 or newer.** The server uses `match` statements and `X | Y`
annotations that pydantic evaluates at runtime. macOS ships 3.9, which will not
run it — `start.sh` scans `python3.13` down to `python3.10`, then plain
`python3` and `python`, taking the first that reports 3.10 or newer. If none
does, it builds the venv with [uv](https://docs.astral.sh/uv/) when you have it,
and otherwise stops and tells you to install a newer Python.

**ffmpeg.** yt-dlp downloads video and audio as separate tracks for most
quality levels above 360p; ffmpeg is what merges them into one file. It is also
what makes mp3 for audio-only jobs. Without it those jobs fail — everything else
still works.

**deno.** yt-dlp has to run YouTube's player JavaScript to solve the signature
that authorises the media URL, and it needs a JavaScript runtime to do that.
With none installed, YouTube downloads fail with **HTTP 403**. deno is the
runtime yt-dlp prefers, and it is the one to install if you are installing
anything. node (22 or newer), quickjs and bun are also detected and offered to
yt-dlp, in that order of preference after deno — if you already have a current
node, YouTube will work without installing anything else.

### macOS

```bash
brew install python@3.12 ffmpeg deno
```

### Linux (Debian/Ubuntu)

```bash
sudo apt install python3 python3-venv ffmpeg
curl -fsSL https://deno.land/install.sh | sh     # apt has no deno package
```

### Windows

```
winget install Python.Python.3.12
winget install Gyan.FFmpeg
winget install DenoLand.Deno
```

or with Chocolatey:

```
choco install python ffmpeg deno
```

Check that all three landed on PATH — one command at a time, and `python`
rather than `python3` on Windows:

```
python3 --version
ffmpeg -version
deno --version
```

---

## Quickstart

### 1. Start the daemon

```
./start.sh         (macOS / Linux)
start.bat          (Windows — double-click it)
```

First run builds `server/.venv` and installs dependencies, which takes a minute.
After that it starts in a second or two. When it's up:

```
  Upsurge Grab  →  http://127.0.0.1:8899
  Saving to     →  /Users/you/Downloads/UpsurgeGrab
  JS runtime    →  deno
```

If that last line reads `none — YouTube will fail with HTTP 403`, or a warning
about ffmpeg follows it, go back to Requirements. Everything except YouTube and
track merging still works in the meantime.

Leave the window open. Open <http://127.0.0.1:8899> for the queue.

`start.bat` uses whatever `python` is first on PATH and does not check its
version — if that is 3.9 or older, the daemon exits with a syntax error.

### 2. Load the extension

1. `chrome://extensions` → turn on **Developer mode**
2. **Load unpacked** → pick the `extension` folder
3. Same steps work in Edge (`edge://extensions`), Brave, Opera and Arc.

Firefox is not supported: the extension is Manifest V3 with a background service
worker, which Firefox does not load.

### 3. Keep the daemon running at login (Windows, optional)

`Win+R` → `shell:startup` → drop a shortcut to `start.bat` in that folder. Add
`/min` to the shortcut target to keep it out of the way.

---

## Using it

**Floating tab.** Every page gets a small draggable **Grab** pill on the right
edge. Drag it by the grip — the position sticks. It turns amber with a count
when media is detected on the page. Click it for the panel:

- The **Analyze** button reads every quality the page publishes
- Anything the sniffer caught is listed underneath, biggest first
- Click a quality → it lands in the queue

`✕` hides the pill; bring it back with **Show the floating tab here** in the
toolbar popup.

**Right-click** any link, video, audio element or page → *Download with Upsurge
Grab*.

**Dashboard** at `127.0.0.1:8899` — paste any link, or hit **Best quality** to
skip the picker and take the top track. Playlist and channel URLs queue every
video in one go.

**The lane meters.** Each queued row shows one lane per open connection, filling
independently. That's not decoration — it's the real chunk state from the
engine. Uneven lanes mean one range is on a slower CDN node; all eight moving
together means you're saturating the link.

---

## Settings

`GET`/`POST` `http://127.0.0.1:8899/config`, or edit
`~/.upsurge-grab/config.json` and restart. Set `GRAB_HOME` to move that whole
directory somewhere else.

| Key | Default | What it does |
|---|---|---|
| `host` | `127.0.0.1` | Interface to bind. Leave it on loopback. File only |
| `port` | `8899` | Daemon port. File only, and the extension has it hardcoded — see below |
| `download_dir` | `~/Downloads/UpsurgeGrab` | Where files land |
| `connections` | `8` | Parallel ranges per direct file |
| `fragment_workers` | `8` | Parallel HLS/DASH fragments |
| `max_active_jobs` | `3` | Concurrent downloads |
| `speed_limit_kbps` | `0` | `0` is unlimited |
| `cookies_from_browser` | `""` | Set to `chrome`, `edge` or `firefox` to reach content that needs your signed-in session |
| `ffmpeg_location` | `""` | A folder or a full path. Only needed if ffmpeg isn't on PATH |
| `js_runtimes` | `""` | Empty auto-detects deno, node, quickjs, bun. Override with e.g. `deno` or `node:/opt/bin/node` |

`host` and `port` are read once at startup and `POST /config` ignores them — set
them in `config.json` and restart. Changing `port` also means editing
`const DAEMON` at the top of `extension/background.js` and reloading the
extension, which reads the port from that constant rather than from the daemon.

A `token` is generated into `config.json` on first run and handed out by
`GET /pair`; `GET /config` never returns it. It is not an authenticator — no
route checks it today, so treat every endpoint as reachable by anything running
on this machine.

Curl example:

```bash
curl -X POST http://127.0.0.1:8899/config \
  -H "Content-Type: application/json" \
  -d '{"connections":16,"download_dir":"/Volumes/Media","cookies_from_browser":"chrome"}'
```

---

## API

Useful if you want to wire this into your existing pipelines.

| Route | Does |
|---|---|
| `GET /health` | Liveness, resolved ffmpeg path, active JS runtime |
| `GET /pair` | Hands the token to callers already on loopback |
| `POST /probe` `{url, headers}` | Lists every available quality. Playlist and channel URLs come back as a list of items instead |
| `POST /download` `{url, kind, selector, title, filename, headers, audio_only}` | Queues one job |
| `POST /download/batch` `[{...}]` | Queues many |
| `GET /jobs` | Full queue state including per-chunk offsets |
| `POST /jobs/{id}/{action}` | `pause`, `resume`, `cancel`, `remove`, or `delete` — which removes the file too |
| `POST /jobs/clear-finished` | Drops finished and canceled rows from the queue |
| `GET`/`POST` `/config` | Read or patch settings |
| `POST /reveal` `{path}` | Opens the containing folder |

Batch a whole list of URLs into the queue:

```bash
curl -X POST http://127.0.0.1:8899/download/batch \
  -H "Content-Type: application/json" \
  -d '[{"url":"https://..."},{"url":"https://..."}]'
```

---

## Resume

The queue itself lives in memory. Restarting the daemon empties it — the rows
are gone, but the bytes on disk are not, and that is what resume works from.

Direct downloads journal their chunk offsets to a `.grab` file next to the
target, and delete it once the file is whole. Kill the daemon mid-transfer,
start it again, re-add the same URL — it picks up from the recorded offsets
instead of starting over, as long as the file still reports the same total size
and still has the same name. Servers that refuse range requests can't be resumed
at all; those download on a single connection and start over.

yt-dlp jobs resume from their own `.part` files, which is why **Pause** on a
stream job stops and restarts rather than truly suspending the socket.

---

## Running the tests

```bash
cd server && .venv/bin/python -m pytest -q
```

The venv is the one `start.sh` built. Test dependencies are not installed with
the runtime ones, so if that reports no module named pytest, install them from
the same `server/` directory and run it again:

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
```

The tests don't touch the network or your real config — `tests/conftest.py`
points `GRAB_HOME` at a temporary directory and serves every fixture from
throwaway loopback servers on ephemeral ports. They will not disturb a daemon
you already have running.

---

## Troubleshooting

**YouTube fails with HTTP 403.** yt-dlp could not solve the player signature
because no JavaScript runtime is installed. Check what the daemon found:

```bash
curl -s http://127.0.0.1:8899/health
```

`"js_runtime": ""` in that response, or `JS runtime → none` in the startup
banner, confirms it. Install deno (see Requirements) and restart the daemon. If
deno is installed somewhere the daemon can't see, point at it directly with
`js_runtimes` set to `deno:/full/path/to/deno`.

A 403 with a runtime present is a different problem. On YouTube the daemon
already retries a refused job through the android, ios, tv_simply and mweb
player clients — the row shows `retrying via the android player` while it does.
A 403 that outlives all of those usually means the media URL expired, which
takes minutes, so reload the page and try again.

**"Daemon offline"** in the extension — `start.sh`/`start.bat` isn't running, or
something else took port 8899.

**Upsurge Grab needs Python 3.10 or newer** from `start.sh` — no interpreter on
the machine is new enough. `brew install python@3.12` (macOS) or
`sudo apt install python3` (Linux), then run it again.

**A site suddenly stops working.** Sites rewrite their players constantly. Run
`./update-ytdlp.sh` (`update-ytdlp.bat` on Windows), then restart the daemon.
This fixes it the overwhelming majority of the time. Both scripts need the venv
to exist already, so start the daemon once before using them.

**"needs a signed-in session"** — set `cookies_from_browser` to `chrome`, and
close Chrome first; it locks its cookie database while running.

**Merging fails / audio missing** — ffmpeg isn't being found. Install it, or set
`ffmpeg_location` to the folder holding the binary. `GET /health` reports the
path the daemon resolved.

**Nothing gets sniffed on a page.** Some players fetch media inside a
cross-origin iframe. Paste the page URL into **Analyze** instead — the extractor
usually reaches it even when the sniffer can't see the request.

---

## What it won't do

DRM-protected streams — Netflix, Prime Video, Hotstar paid tiers, and anything
else behind Widevine — will not download, and there's no setting that changes
that. The daemon detects the DRM case and says so plainly rather than failing
with a confusing error. This tool reads what a player could already fetch in the
clear; it doesn't break encryption.

Beyond that, whether you're allowed to keep a given file is a licensing question,
not a technical one. Downloading your own uploads, Creative Commons material, or
anything you've licensed is straightforward. Re-uploading someone else's footage
generally isn't, regardless of how it was obtained.

---

## License

MIT. See [LICENSE](LICENSE). Contributing notes are in
[CONTRIBUTING.md](CONTRIBUTING.md).
