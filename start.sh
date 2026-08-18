#!/usr/bin/env bash
set -e
cd "$(dirname "$0")/server"

# The daemon needs 3.10+ — main.py uses match statements and `X | Y`
# annotations that pydantic evaluates at runtime. macOS ships 3.9.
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
    echo "Upsurge Grab needs Python 3.10 or newer." >&2
    echo "Install one (brew install python@3.12) and run this again." >&2
    exit 1
  fi

  . .venv/bin/activate
  if python -m pip --version >/dev/null 2>&1; then
    python -m pip install -q --upgrade pip
    python -m pip install -r requirements.txt
  else
    uv pip install pip -r requirements.txt   # venv came from uv, no pip in it
  fi
else
  . .venv/bin/activate
fi

python main.py
