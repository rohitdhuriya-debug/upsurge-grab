#!/usr/bin/env bash
# Upsurge Grab / Shorts — bulk-download the public Shorts from a channel.
# Separate tool, separate port (5070), separate venv from the main daemon.
set -e
cd "$(dirname "$0")/shorts"

PORT=5070

# The pydantic model uses `str | None`, which is evaluated at runtime, so 3.9
# cannot even import this file. Same floor as the main daemon.
pick_python() {
  for c in python3.13 python3.12 python3.11 python3.10 python3 python; do
    if command -v "$c" >/dev/null 2>&1 &&
       "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      echo "$c"; return 0
    fi
  done
  return 1
}

if [ ! -d .venv ]; then
  if PY="$(pick_python)"; then
    "$PY" -m venv .venv
  elif command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 .venv        # uv fetches an interpreter if none is installed
  else
    echo "  ! Upsurge Grab / Shorts needs Python 3.10 or newer." >&2
    echo "    Install one (brew install python@3.12) and run this again." >&2
    exit 1
  fi

  . .venv/bin/activate
  if python -m pip --version >/dev/null 2>&1; then
    python -m pip install -q --upgrade pip
    python -m pip install -q -r requirements.txt
  else
    uv pip install -r requirements.txt   # venv came from uv, no pip in it
  fi
else
  . .venv/bin/activate
fi

# The daemon shells out to the yt-dlp *binary* instead of importing it, so it
# has to be on PATH. Activating the venv is what puts this copy there.
python - <<'PY' || { echo "    delete shorts/.venv and run this again" >&2; exit 1; }
import importlib.util, shutil, sys
missing = [m for m in ("fastapi", "uvicorn") if importlib.util.find_spec(m) is None]
if not shutil.which("yt-dlp"):
    missing.append("yt-dlp")
if missing:
    print("  ! missing dependencies:", ", ".join(missing), file=sys.stderr)
    sys.exit(1)
PY

command -v ffmpeg >/dev/null 2>&1 || cat >&2 <<'MSG'
  ! ffmpeg is not on PATH. Scanning still works, but the video+audio merge
    will fail. Install it with:  brew install ffmpeg
MSG

# Port 5070 is deliberate, so a clash means another tool took it. Say which one
# rather than letting uvicorn print a traceback about an address in use.
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "  ! port $PORT is already taken by:" >&2
  lsof -nP -iTCP:$PORT -sTCP:LISTEN | tail -n +2 | awk '{print "      " $1 "  (pid " $2 ")"}' >&2
  echo "    free it, then run this again" >&2
  exit 1
fi

# -u so the banner and the per-video log appear immediately even when this is
# piped to a file or a log viewer; python block-buffers stdout otherwise
exec python -u upsurge_grab_yt.py
