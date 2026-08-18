# Contributing

## Layout

```
server/
  config.py         defaults, ~/.upsurge-grab/config.json, GRAB_HOME
  main.py           FastAPI routes, the startup banner, entry point
  jobs.py           queue, scheduler, job lifecycle
  segmented.py      multi-connection range downloader for direct files
  ytdlp_bridge.py   yt-dlp: listing formats, pulling streams
  requirements.txt  runtime deps; requirements-dev.txt adds pytest and httpx
  tests/            pytest; conftest.py holds the loopback fixtures
ui/index.html       the dashboard — one file, no build step
extension/          Chrome MV3 extension — loaded unpacked, no build step
start.sh start.bat  launchers
update-ytdlp.sh/.bat  upgrade yt-dlp inside the venv
```

Nothing is compiled. Edit the file, then reload the page or the extension.

The dashboard and the extension have a deliberate design. Fix bugs in them,
but leave the styling alone unless that is the change being asked for.

## Running the daemon

```bash
./start.sh
```

First run builds `server/.venv` from `server/requirements.txt`.

If you already have a daemon running on 8899, give the one you are working on
its own home and port instead of stopping the other:

```bash
mkdir -p /tmp/grab-dev
echo '{"port": 8900}' > /tmp/grab-dev/config.json
GRAB_HOME=/tmp/grab-dev server/.venv/bin/python server/main.py
```

`GRAB_HOME` moves `config.json` and the token, so your real settings and the
running daemon are left alone. It does not move the downloads — those still go
to `~/Downloads/UpsurgeGrab` until you set `download_dir` in that same config.

## Running the tests

```bash
cd server && .venv/bin/python -m pytest -q
```

Test dependencies are separate from the runtime ones. Install them once, from
the same `server/` directory:

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
```

CI runs the same suite on Python 3.10, 3.11 and 3.12 across Linux and macOS, so
keep new code inside 3.10.

Tests stay offline. `tests/conftest.py` redirects `GRAB_HOME` to a temp
directory at import time — before the daemon modules read it — and the `serve`
fixture gives you throwaway loopback servers on ephemeral ports:

| Fixture | Serves |
|---|---|
| `serve.file()` | a real ranged file; takes `accept_ranges`, `announce_length`, `slow` |
| `serve.status(403)` | an error page that still carries a `Content-Length` |
| `serve.flaky(500)` | probes fine, then fails every range request |
| `serve.truncating()` | an unknown-length body cut off mid-stream |
| `serve.dropper()` | accepts the connection, then hangs up without answering |

Anything new should reuse those rather than reach the network.

## Code style

- Comments say why, not what. Lowercase, a line or two, only where the reason
  isn't already obvious from the code.
- Module docstrings yes; a docstring on every function no. Write one when the
  contract or a non-obvious constraint needs stating.
- Handle failures that actually happen. Don't add layers for ones that don't.
- Python: 4 spaces, `from __future__ import annotations`, `X | Y` annotations,
  standard library imports first. Target 3.10+.
- Errors that reach a user should say what to do about them. `ytdlp_bridge.explain`
  and `segmented.status_text` are where raw messages get translated — extend
  them rather than scattering new phrasing through the call sites.
