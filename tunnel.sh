#!/usr/bin/env bash
# Publish the local daemon on a public https URL through a throwaway Cloudflare
# tunnel, and print a link that already carries the token.
#
# The tunnel is only ever as safe as that token, so this refuses to open one
# until it has watched the running daemon turn away an unauthenticated stranger.
set -euo pipefail

GRAB_HOME="${GRAB_HOME:-$HOME/.upsurge-grab}"
CONFIG="$GRAB_HOME/config.json"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# a request that looks relayed: config.FORWARDED_HEADERS makes the daemon drop
# the loopback exemption when it sees one, which is exactly what a real tunnel
# visitor triggers. Documentation address, never routed to anyone.
PROBE_HEADER="X-Forwarded-For: 203.0.113.7"

die() {
  printf '\n  ! %s\n' "$1" >&2
  shift
  for line in "$@"; do printf '    %s\n' "$line" >&2; done
  printf '\n' >&2
  exit 1
}

# the daemon's own venv is the interpreter most likely to exist on this machine;
# fall back to whatever python is around, and to sed if there is none at all
PY=""
for candidate in "$SCRIPT_DIR/server/.venv/bin/python" python3 python; do
  if command -v "$candidate" >/dev/null 2>&1; then PY="$candidate"; break; fi
done

cfg_get() {
  if [ -n "$PY" ]; then
    "$PY" - "$CONFIG" "$1" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        value = json.load(fh).get(sys.argv[2]) or ""
except Exception:
    value = ""
# trimmed, because the daemon trims what callers present: a token that is all
# whitespace is no token at all, and must not read as one here either
print(str(value).strip())
PYEOF
  else
    sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\{0,1\}\([^\",}]*\)\"\{0,1\}.*/\1/p" \
      "$CONFIG" | head -1 | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
  fi
}

http_code() {
  # url last so callers can pass -H flags; -o /dev/null keeps bodies out of the
  # terminal, since one of these responses is the token-bearing /jobs list.
  # curl writes its own 000 when it never got a reply, so take that and only
  # invent one if it printed nothing at all
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "$@" 2>/dev/null)" || true
  printf '%s' "${code:-000}"
}

# ---------------------------------------------------------------- the daemon

[ -f "$CONFIG" ] || die "no config at $CONFIG" \
  "Start the daemon once — ./start.sh — and it writes one, token included."

# checked before anything is read out of it: an unparseable config makes the
# daemon mint a fresh token on its next start, which would silently invalidate
# whichever link this script printed
if [ -n "$PY" ] && ! "$PY" -c \
    'import json,sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$CONFIG" 2>/dev/null; then
  die "$CONFIG is not valid JSON" \
    "The daemon replaces a config it cannot read — token and all." \
    "Fix the file, restart the daemon, then rerun this."
fi

PORT="$(cfg_get port)"
case "$PORT" in ''|*[!0-9]*) PORT=8899 ;; esac
BASE="http://127.0.0.1:$PORT"

TOKEN="$(cfg_get token)"
[ -n "$TOKEN" ] || die "$CONFIG has no token" \
  "The daemon mints one on first run. Start it once, then come back."

if [ "$(http_code "$BASE/health")" != "200" ]; then
  die "nothing is answering on $BASE" \
    "Start the daemon first:  $SCRIPT_DIR/start.sh" \
    "If it listens somewhere else, fix \"port\" in $CONFIG."
fi

# ---------------------------------------------------------------- the guarantee

# require_token is deliberately not settable through POST /config — the daemon
# only reads it from the file, so nothing reachable over the tunnel can talk it
# into disarming itself. That leaves editing the file.
enforce_require_token() {
  if [ -z "$PY" ]; then
    echo "not-set"
    return 0
  fi
  "$PY" - "$CONFIG" <<'PYEOF'
import json, os, sys, tempfile
path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
except (OSError, ValueError):
    print("unreadable"); raise SystemExit(0)
if cfg.get("require_token") is True:
    print("already-on"); raise SystemExit(0)
cfg["require_token"] = True
# write beside the target and rename: a half-written config.json is unparseable,
# and the daemon answers that by minting a brand new token on next start
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, path)
except BaseException:
    if os.path.exists(tmp):
        os.unlink(tmp)
    raise
print("turned-on")
PYEOF
}

case "$(enforce_require_token)" in
  turned-on)
    echo "  · set \"require_token\": true in $CONFIG (takes effect next restart)" ;;
  already-on)
    echo "  · \"require_token\": true — already the rule" ;;
  unreadable)
    die "$CONFIG is not valid JSON" "Fix it, restart the daemon, rerun this." ;;
  *)
    echo "  ! no python here to edit $CONFIG — add \"require_token\": true by hand" ;;
esac

# The check that decides whether a tunnel may open. Both probes carry the
# forwarded header so the daemon treats them as what they stand in for — a
# stranger arriving through cloudflared — and not as the local shell they are.
# Without it, auto mode waves a loopback request through and proves nothing.
probe="$(http_code -H "$PROBE_HEADER" "$BASE/jobs")"
if [ "$probe" != "401" ]; then
  die "the running daemon answered an unauthenticated stranger with HTTP $probe" \
    "Every route would be wide open the moment this URL is public." \
    "\"require_token\": true is now in $CONFIG — restart the daemon and rerun this."
fi
echo "  · stranger with no token → 401"

# and the same request holding the token has to succeed, or the link below is a
# dead end: an edit to config.json after startup leaves file and daemon out of
# step, and that only shows up at the far end where it is hardest to debug
probe="$(http_code -H "$PROBE_HEADER" -H "X-Grab-Token: $TOKEN" "$BASE/jobs")"
if [ "$probe" != "200" ]; then
  die "the running daemon answers HTTP $probe to the token in $CONFIG" \
    "The file has drifted from the process — it was edited after startup." \
    "Restart the daemon so it loads this token, then rerun this."
fi
echo "  · stranger holding the config token → 200"

# ---------------------------------------------------------------- cloudflared

CF="${CLOUDFLARED:-}"
if [ -z "$CF" ]; then
  for candidate in cloudflared /opt/homebrew/bin/cloudflared /usr/local/bin/cloudflared; do
    if command -v "$candidate" >/dev/null 2>&1; then CF="$candidate"; break; fi
  done
fi
if [ -z "$CF" ]; then
  case "$(uname -s)" in
    Darwin) hint="brew install cloudflared" ;;
    Linux)
      case "$(uname -m)" in
        aarch64|arm64) pkg="cloudflared-linux-arm64.deb" ;;
        *)             pkg="cloudflared-linux-amd64.deb" ;;
      esac
      hint="curl -fsSL -o cf.deb https://github.com/cloudflare/cloudflared/releases/latest/download/$pkg && sudo dpkg -i cf.deb" ;;
    MINGW*|MSYS*|CYGWIN*) hint="winget install --id Cloudflare.cloudflared" ;;
    *) hint="grab a binary from https://github.com/cloudflare/cloudflared/releases/latest" ;;
  esac
  die "cloudflared is not installed" "Install it with:" "  $hint" \
    "Docs: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
fi

LOG="$(mktemp -t grab-tunnel.XXXXXX)"
CF_PID=""
cleanup() {
  [ -n "$CF_PID" ] && kill "$CF_PID" 2>/dev/null
  rm -f "$LOG"
  return 0
}
trap cleanup EXIT INT TERM

echo "  · starting cloudflared → $BASE"
"$CF" tunnel --url "$BASE" --no-autoupdate >"$LOG" 2>&1 &
CF_PID=$!

# cloudflared prints the hostname it was handed a second or two in, boxed in
# ascii art, so the address has to be fished out of the log rather than read
HOSTNAME_URL=""
for _ in $(seq 1 60); do
  HOSTNAME_URL="$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" | head -1 || true)"
  if [ -n "$HOSTNAME_URL" ]; then break; fi
  if ! kill -0 "$CF_PID" 2>/dev/null; then break; fi
  sleep 0.5
done

if [ -z "$HOSTNAME_URL" ]; then
  echo "" >&2
  echo "  ! cloudflared never printed a trycloudflare.com address. Its output:" >&2
  sed 's/^/      /' "$LOG" | tail -20 >&2
  exit 1
fi

# tokens are URL-safe by construction (secrets.token_urlsafe), but a hand-edited
# one need not be, and this link is the whole point of the script
ENCODED="$TOKEN"
if [ -n "$PY" ]; then
  ENCODED="$("$PY" -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$TOKEN")"
fi

cat <<BANNER

  ────────────────────────────────────────────────────────────────
   Upsurge Grab is public.

   Dashboard   $HOSTNAME_URL/?token=$ENCODED
   Bare URL    $HOSTNAME_URL

   Open the first link. The page keeps the token and strips it back
   out of the address bar, so it stops riding along in history and
   Referer headers.
  ────────────────────────────────────────────────────────────────

   This address is a throwaway. It exists only while this process
   runs — Ctrl-C, a closed laptop or a dropped connection kills it,
   and the next run gets a different random hostname. Nothing to
   revoke, but nothing to bookmark either.

   That link is a password. Anyone holding it can queue downloads
   onto this Mac and read where they land. Do not paste it anywhere
   public. To lock everyone out, stop this process — or change
   "token" in $CONFIG and restart the daemon.

   Two things stay local on purpose:
     · "Reveal in Finder" answers 403 through the tunnel — it opens
       a window on this desktop, so it is loopback-only whatever
       token you hold.
     · The browser extension keeps talking to 127.0.0.1. CORS only
       allows loopback origins, so pointing it at this hostname
       would just be blocked.

   Ctrl-C to close the tunnel.

BANNER

wait "$CF_PID" || true
CF_PID=""
printf '\n  tunnel closed. %s is gone for good.\n\n' "$HOSTNAME_URL"
