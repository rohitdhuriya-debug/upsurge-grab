#!/usr/bin/env bash
# Sites rewrite their players often. Run this when one stops working.
set -e
cd "$(dirname "$0")/server"

# start.sh is what builds the venv; without it the activate below fails with a
# bare "No such file or directory" that says nothing about the real problem
if [ ! -f .venv/bin/activate ]; then
  echo "No environment yet — run ./start.sh once first." >&2
  exit 1
fi

. .venv/bin/activate
python -m pip install --upgrade yt-dlp
echo
echo "yt-dlp updated. Restart the daemon (./start.sh) to pick it up."
