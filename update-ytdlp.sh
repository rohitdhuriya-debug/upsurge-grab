#!/usr/bin/env bash
# Sites rewrite their players often. Run this when one stops working.
set -e
cd "$(dirname "$0")/server"
. .venv/bin/activate
python -m pip install --upgrade yt-dlp
echo
echo "yt-dlp updated. Restart the daemon (./start.sh) to pick it up."
