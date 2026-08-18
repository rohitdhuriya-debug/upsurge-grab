# Contributing

## Layout

```
server/
  config.py         defaults, ~/.upsurge-grab/config.json, GRAB_HOME
  main.py           FastAPI routes, the startup banner, entry point
  jobs.py           queue, scheduler, job lifecycle
  segmented.py      multi-connection range downloader for direct files
  ytdlp_bridge.py   yt-dlp: listing formats, pulling streams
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

`GRAB_HOME` moves `config.json`, `state.json` and the token; `download_dir` in
that config moves the files. Nothing leaks into your real setup.

## Running the tests

```bash
cd server && .venv/bin/python -m pytest -q
```

Test dependencies are separate from the runtime ones. Install them once:

```bash
server/.venv/bin/python -m pip install -r server/requirements-dev.txt
```

Tests stay offline. `tests/conftest.py` redirects `GRAB_HOME` to a temp
directory at import time — before the daemon modules read it — and gives you
throwaway loopback servers on ephemeral ports: `serve.file()` for a real ranged
file, `serve.status(403)` for an error page that still carries a
`Content-Length`, `serve.dropper()` for a connection that hangs up mid-answer.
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
