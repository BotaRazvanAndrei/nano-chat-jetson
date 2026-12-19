#!/usr/bin/env bash
# Take the README screenshots from the current app/ with fictional demo data.
#
#   scripts/screenshots.sh [OUT_DIR]          (default: assets/screenshots)
#
# Runs on a Mac (or Linux) with python3 and Google Chrome; nothing is installed.
# What it does, all in a temporary folder that is deleted at the end:
#   1. copies app/ and fills a throwaway NANO_HOME with made-up chats, notes and a
#      core.md for "Sam" (scripts/screenshots/seed_demo.py), plus a drawn plant photo
#   2. starts a stand-in for llama-server with scripted answers at Nano 2GB speed
#      (scripts/screenshots/demo_llama.py) and the real app on free local ports
#   3. drives the page in headless Chrome (scripts/screenshots/shoot.py): asks three
#      questions like a person would, then saves each view at desktop (1440x900) and
#      phone (390x844 at 2x) size, dark and light
#   4. last, on the phone, a question with Search on against a made-up web of .example
#      shops (scripts/screenshots/demo_web.py, the app's http_proxy): the search in
#      progress and the answer with its source cards.
# The "How it works" screen shows demo values on a computer that is not a Jetson.
# Env: CHROME (path to the Chrome binary), DEMO_SPEED (4 = answers stream 4x faster).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/assets/screenshots}"
HERE="$ROOT/scripts/screenshots"
PY="${PYTHON:-python3}"

if [ -z "${CHROME:-}" ]; then
  for c in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
           "$(command -v google-chrome 2>/dev/null || true)" "$(command -v chromium 2>/dev/null || true)"; do
    if [ -n "$c" ] && [ -x "$c" ]; then CHROME="$c"; break; fi
  done
fi
if [ -z "${CHROME:-}" ] || [ ! -x "$CHROME" ]; then
  echo "Google Chrome not found. Set CHROME=/path/to/chrome." >&2
  exit 1
fi
export CHROME

WORK="$(mktemp -d "${TMPDIR:-/tmp}/nano-chat-shots.XXXXXX")"
PIDS=()
cleanup() {
  for p in "${PIDS[@]+"${PIDS[@]}"}"; do kill "$p" 2>/dev/null || true; done
  wait 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

# Free ports, never one of the usual dev ports.
PORTS="$("$PY" -c '
import socket
avoid = set([3000, 8000, 8080, 18000, 18080, 18081, 18400, 18480, 18765, 18790])
socks, ports = [], []
while len(ports) < 4:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    socks.append(s)
    if s.getsockname()[1] not in avoid:
        ports.append(s.getsockname()[1])
print(" ".join(str(p) for p in ports))
')"
read -r LLAMA_PORT APP_PORT DEBUG_PORT WEB_PORT <<< "$PORTS"

echo "Copying app/ and seeding fictional demo data in $WORK"
mkdir -p "$WORK/app" "$WORK/home"
(cd "$ROOT/app" && tar cf - --exclude __pycache__ --exclude '*.pyc' .) | (cd "$WORK/app" && tar xf -)
"$PY" "$HERE/seed_demo.py" "$WORK/home" "$WORK/plant.png"
NANO_HOME="$WORK/home" "$PY" "$WORK/app/recall.py" --index-md >/dev/null

echo "Starting the demo engine on :$LLAMA_PORT and the app on :$APP_PORT"
MOCK_PORT="$LLAMA_PORT" "$PY" "$HERE/demo_llama.py" "$WORK/app" 2>"$WORK/llama.log" &
PIDS+=($!)
"$PY" "$HERE/demo_web.py" "$WEB_PORT" 2>"$WORK/web.log" &
PIDS+=($!)
# Web search goes to the made-up web: every http:// request through demo_web.py as a proxy,
# the search engine at an http:// address (research.py's test hook).
NANO_HOME="$WORK/home" LLAMA_URL="http://127.0.0.1:$LLAMA_PORT" NANO_PORT="$APP_PORT" \
  http_proxy="http://127.0.0.1:$WEB_PORT" HTTP_PROXY="http://127.0.0.1:$WEB_PORT" \
  https_proxy="http://127.0.0.1:9" HTTPS_PROXY="http://127.0.0.1:9" no_proxy= NO_PROXY= \
  RESEARCH_DDG_URL="http://ddg.example/html/" RESEARCH_BING_URL="http://bing.example/search" \
  RESEARCH_WIKI_URL="http://wiki.example/w/api.php" \
  "$PY" "$WORK/app/nano_chat.py" 2>"$WORK/app.log" &
PIDS+=($!)
for _ in $(seq 1 50); do
  if curl -fs "http://127.0.0.1:$APP_PORT/api/models" >/dev/null 2>&1; then break; fi
  sleep 0.2
done
if ! curl -fs "http://127.0.0.1:$APP_PORT/api/models" >/dev/null 2>&1; then
  echo "The app did not start:" >&2
  tail -20 "$WORK/app.log" >&2
  exit 1
fi

mkdir -p "$OUT"
echo "Taking screenshots (the four demo answers stream at Nano speed: a few minutes)"
if ! "$PY" "$HERE/shoot.py" "$APP_PORT" "$OUT" "$WORK/plant.png" "$DEBUG_PORT" "$WORK/chrome"; then
  echo "Screenshots failed. Last lines of the app log:" >&2
  tail -20 "$WORK/app.log" >&2
  exit 1
fi
echo "Done: $OUT"
