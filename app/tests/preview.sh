#!/usr/bin/env bash
# Preview Nano Chat on a Mac/PC: the real nano_chat.py against tests/mock_llama.py
# (no Jetson, no models). Data goes to a throwaway NANO_HOME unless you set one.
#   bash tests/preview.sh                 then open http://<this machine's IP>:18300 on the phone
#   NANO_PORT=18300 MOCK_PORT=18380 MOCK_WPS=3 MOCK_PHOTO_DELAY=20 NANO_PYTHON=python3.6 bash tests/preview.sh
# Magic words for the mock: "long-test" (long answer), "think-test", "ctx-overflow".
# Ctrl-C stops both servers.
set -u
APP="$(cd "$(dirname "$0")/.." && pwd)"
PY=${PYTHON:-python3}
NANO_PY=${NANO_PYTHON:-$PY}
NANO_PORT=${NANO_PORT:-18300}
MOCK_PORT=${MOCK_PORT:-18380}
export NANO_HOME=${NANO_HOME:-$(mktemp -d)/home}
for p in $MOCK_PORT $NANO_PORT; do
  if curl -s -o /dev/null "http://127.0.0.1:$p/"; then echo "port $p is busy"; exit 2; fi
done
MOCK_PORT=$MOCK_PORT MOCK_LOAD_DELAY=${MOCK_LOAD_DELAY:-4} MOCK_PHOTO_DELAY=${MOCK_PHOTO_DELAY:-12} \
  MOCK_WPS=${MOCK_WPS:-4} $PY "$APP/tests/mock_llama.py" &
MOCK_PID=$!
LLAMA_URL="http://127.0.0.1:$MOCK_PORT" NANO_PORT=$NANO_PORT $NANO_PY "$APP/nano_chat.py" &
NANO_PID=$!
trap 'kill $NANO_PID $MOCK_PID 2>/dev/null; wait 2>/dev/null; echo; echo "stopped (data was in $NANO_HOME)"' EXIT INT TERM
sleep 1
echo
echo "Nano Chat preview: http://127.0.0.1:$NANO_PORT/  (data in $NANO_HOME)"
wait $NANO_PID
