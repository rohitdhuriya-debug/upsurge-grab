# syntax=docker/dockerfile:1
#
# A hosted copy of the daemon, built to have what a laptop often does not:
# ffmpeg for the merge pass, and deno so yt-dlp can solve YouTube's player
# signature instead of collecting HTTP 403s.
#
# This image binds 0.0.0.0 — it has to, a published port cannot reach a
# loopback listener. config.auth_mode() reads that bind and forces
# require_token on, so every route past /health needs the token here. The
# entrypoint pins require_token: true as well, belt and braces.

ARG PYTHON_VERSION=3.12
ARG DENO_VERSION=v2.5.3

# deno ships as one zip per architecture. Unpacking it in a throwaway stage
# keeps curl and unzip out of the image that faces the network.
FROM python:${PYTHON_VERSION}-slim AS deno
ARG DENO_VERSION
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl unzip; \
    rm -rf /var/lib/apt/lists/*; \
    case "$(dpkg --print-architecture)" in \
      amd64) target=x86_64-unknown-linux-gnu ;; \
      arm64) target=aarch64-unknown-linux-gnu ;; \
      *) echo "deno publishes no linux build for $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/deno.zip \
      "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-${target}.zip"; \
    unzip -q /tmp/deno.zip -d /usr/local/bin; \
    rm /tmp/deno.zip; \
    chmod 0755 /usr/local/bin/deno; \
    /usr/local/bin/deno --version


FROM python:${PYTHON_VERSION}-slim

# ffmpeg muxes the separate video and audio tracks yt-dlp pulls for anything
# above 720p, and does the mp3 extraction. Without it both fail at the last step.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg; \
    rm -rf /var/lib/apt/lists/*

COPY --from=deno /usr/local/bin/deno /usr/local/bin/deno

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GRAB_HOME=/config \
    GRAB_PORT=8899 \
    GRAB_DOWNLOAD_DIR=/downloads

# requirements on their own first: yt-dlp moves weekly and the app code moves
# hourly, so the wheel layer must not depend on server/*.py
COPY server/requirements.txt /app/server/requirements.txt
RUN pip install --no-cache-dir -r /app/server/requirements.txt

COPY server/ /app/server/
COPY ui/ /app/ui/

# config.py reads GRAB_HOME and nothing else, so GRAB_TOKEN from the compose
# environment has nowhere to land unless something writes it to the file first.
# This runs before the daemon imports config, and touches no file in server/.
COPY <<'ENTRYPOINT' /usr/local/bin/grab-entrypoint
#!/usr/local/bin/python
import json
import os
import sys
from pathlib import Path

home = Path(os.environ.get("GRAB_HOME") or "/config")
path = home / "config.json"

cfg = {}
if path.exists():
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}          # a corrupt file would only mint a surprise token

# a container has one interface that matters and a published port in front of
# it, so loopback would answer nobody. That bind is also what makes the daemon
# demand a token — see config.auth_mode().
cfg["host"] = "0.0.0.0"
cfg["port"] = int(os.environ.get("GRAB_PORT") or cfg.get("port") or 8899)
cfg["download_dir"] = os.environ.get("GRAB_DOWNLOAD_DIR") or cfg.get("download_dir") or "/downloads"
cfg["require_token"] = True

token = (os.environ.get("GRAB_TOKEN") or "").strip()
if token:
    cfg["token"] = token
elif not (cfg.get("token") or "").strip():
    print("  ! GRAB_TOKEN is unset — the daemon will mint one and print it below.\n"
          "    Set your own so it survives a fresh config volume.", file=sys.stderr)

home.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

argv = sys.argv[1:] or ["python", "main.py"]
os.execvp(argv[0], argv)
ENTRYPOINT
RUN chmod 0755 /usr/local/bin/grab-entrypoint

# non-root: this process fetches whatever URL it is handed and writes the result
# to disk. /config and /downloads are chowned in the image so a fresh named
# volume inherits the ownership when Docker seeds it.
RUN set -eux; \
    useradd --create-home --uid 10001 grab; \
    mkdir -p /config /downloads; \
    chown -R grab:grab /config /downloads /app
USER grab
WORKDIR /app/server

EXPOSE ${GRAB_PORT}

# /health is the one route that answers without a token, which is exactly what
# a health probe should be allowed to know. No curl in the image; python is here.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:'+os.environ.get('GRAB_PORT','8899')+'/health', timeout=4).read()" || exit 1

ENTRYPOINT ["/usr/local/bin/grab-entrypoint"]
CMD ["python", "main.py"]
