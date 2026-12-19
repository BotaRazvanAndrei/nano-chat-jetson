#!/usr/bin/env bash
# End-to-end test: runs nano_chat.py against tests/mock_llama.py with a throwaway
# NANO_HOME and exercises every endpoint with curl.
#   bash tests/smoke.sh            (needs python3 and curl; web search needs internet)
#   NANO_PYTHON=/path/to/python3.6 bash tests/smoke.sh   (server on another Python)
# Ports: MOCK_PORT (18080) and NANO_PORT (18000). Leaves nothing running.
set -u
APP="$(cd "$(dirname "$0")/.." && pwd)"
PY=${PYTHON:-python3}
NANO_PY=${NANO_PYTHON:-$PY}   # e.g. a real Python 3.6 for the server (the checks need 3.8+)
MOCK_PORT=${MOCK_PORT:-18080}
NANO_PORT=${NANO_PORT:-18000}
WORK=${WORK:-$(mktemp -d)}
mkdir -p "$WORK"
export NANO_HOME="$WORK/home"
export MOCK_LOG="$WORK/mock.jsonl"
BASE="http://127.0.0.1:$NANO_PORT"
MEM="$NANO_HOME/memory"
PASS=0; FAIL=0; MOCK_PID=; NANO_PID=; N=0

ok()  { echo "  ok    $1"; PASS=$((PASS+1)); }
bad() { echo "  FAIL  $1"; FAIL=$((FAIL+1)); }
check() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }
section() { echo; echo "== $1"; }

# Assertion helpers. The eval() calls below only evaluate the assertion expressions
# written in this script (trusted test code), never data from the servers.
# ev FILE EXPR: python expression over the NDJSON events in FILE
ev() {
  $PY - "$1" "$2" <<'EOF'
import json, sys
E = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
T = lambda t: [e for e in E if e.get("type") == t]
text = "".join(e["text"] for e in T("delta"))
done = (T("done") or [{}])[-1]
chat = (T("chat") or [{}])[-1]
phases = [e.get("phase") for e in T("status")]
sys.exit(0 if eval(sys.argv[2]) else 1)
EOF
}
# js FILE EXPR: python expression over a JSON file (d)
js() { $PY -c "import json,sys; d=json.load(open(sys.argv[1], encoding='utf-8')); sys.exit(0 if eval(sys.argv[2]) else 1)" "$1" "$2"; }
# mocklog EXPR: over the requests the mock received (R), disconnects (D) and its prompt-cache
# report per request (K: prefix/cache_len/full, see mock_llama.py)
mocklog() {
  $PY - "$MOCK_LOG" "$1" <<'EOF'
import json, sys
L = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
R = [x for x in L if x.get("event") == "request"]
D = [x for x in L if x.get("event") == "disconnect"]
C = [x for x in L if x.get("event") == "complete"]
K = [x for x in L if x.get("event") == "cache"]
def prefix_ok(a, b):   # request a's messages are a byte-identical prefix of request b's
    return b["messages"][:len(a["messages"])] == a["messages"]
def txt(m):
    c = m["content"]
    return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if p.get("type") == "text")
def has_img(m):
    return isinstance(m["content"], list) and any(p.get("type") == "image_url" for p in m["content"])
sys.exit(0 if eval(sys.argv[2]) else 1)
EOF
}
# chat OUT JSON [extra curl args]: post to /api/chat, save the NDJSON stream
chat() { local out="$1" body="$2"; shift 2; curl -sS -N -X POST "$BASE/api/chat" -H 'Content-Type: application/json' --data-binary "$body" "$@" > "$out" 2>/dev/null; }
cid_of() { $PY -c "import json,sys; E=[json.loads(l) for l in open(sys.argv[1]) if l.strip()]; print(([e['id'] for e in E if e.get('type')=='chat'] or [''])[-1])" "$1"; }

start_mock() {
  MOCK_PORT=$MOCK_PORT MOCK_LOAD_DELAY=2 MOCK_PHOTO_DELAY=1 MOCK_WPS=30 $PY "$APP/tests/mock_llama.py" 2>>"$WORK/mock.err" &
  MOCK_PID=$!
  wait_http "http://127.0.0.1:$MOCK_PORT/health"
}
start_nano() { # optional: extra env assignments
  env "$@" LLAMA_URL="http://127.0.0.1:$MOCK_PORT" NANO_PORT=$NANO_PORT $NANO_PY "$APP/nano_chat.py" 2>>"$WORK/nano.err" &
  NANO_PID=$!
  wait_http "$BASE/api/memory"
}
stop_nano() { [ -n "$NANO_PID" ] && kill "$NANO_PID" 2>/dev/null; wait "$NANO_PID" 2>/dev/null; NANO_PID=; }
stop_mock() { [ -n "$MOCK_PID" ] && kill "$MOCK_PID" 2>/dev/null; wait "$MOCK_PID" 2>/dev/null; MOCK_PID=; }
wait_http() { for _ in $(seq 1 80); do curl -s -o /dev/null "$1" && return 0; sleep 0.1; done; echo "server did not start: $1"; return 1; }
cleanup() { stop_nano; stop_mock; }
trap cleanup EXIT

for p in $MOCK_PORT $NANO_PORT; do
  if curl -s -o /dev/null "http://127.0.0.1:$p/"; then echo "port $p is busy, aborting"; exit 2; fi
done
echo "work dir: $WORK"
start_mock || exit 2
start_nano || exit 2

section "static checks"
check "nano_chat.py passes the Python 3.6 compatibility check" $PY "$APP/tests/check_py36.py" "$APP/nano_chat.py"
check "sysmon.py passes the Python 3.6 compatibility check" $PY "$APP/tests/check_py36.py" "$APP/sysmon.py"
check "recall.py and compact.py pass the Python 3.6 compatibility check" $PY "$APP/tests/check_py36.py" "$APP/recall.py" "$APP/compact.py"
check "page has the Recall chip, recall cards and the chat-notes browser" bash -c "grep -q 'id=\"recallBtn\"' '$APP/static/index.html' && grep -q \"case 'recall'\" '$APP/static/index.html' && grep -q 'id=\"segNotes\"' '$APP/static/index.html' && grep -q \"'api/notes\" '$APP/static/index.html'"
check "page has the 'How it works' button and view" bash -c "grep -q 'id=\"sysBtn\"' '$APP/static/index.html' && grep -q 'id=\"sysView\"' '$APP/static/index.html' && grep -q \"'api/system?since=' + seq\" '$APP/static/index.html'"
check "index.html loads nothing from the internet" bash -c "! grep -Eiq '(src|href)=\"https?:|@import|url\\(https?:' '$APP/static/index.html'"

section "page and models"
curl -sS -D "$WORK/h1" "$BASE/" -o "$WORK/page.html"
check "GET / serves the page" grep -q '<title>Nano Chat</title>' "$WORK/page.html"
check "GET / is text/html utf-8" grep -qi 'content-type: text/html; charset=utf-8' "$WORK/h1"
curl -sS "$BASE/api/models" -o "$WORK/models.json"
check "GET /api/models: online, 5 models from the server" js "$WORK/models.json" 'd["online"] and len(d["models"])==5'
check "models: table order, default, labels" js "$WORK/models.json" '[m["id"] for m in d["models"]][:3]==["qwen3.5-0.8b","lfm2.5-vl-450m","qwen3.5-2b-text"] and d["default"]=="qwen3.5-0.8b" and d["models"][0]["name"]=="Qwen 0.8B"'
check "models: photo flags (unknown model = text only)" js "$WORK/models.json" '[m["photos"] for m in d["models"]][:4]==[True,True,False,False] and d["models"][3]["name"]=="mystery-model" and d["models"][3]["note"]==""'
check "models: unknown model with --mmproj = photos, generic name" js "$WORK/models.json" 'd["models"][4]["id"]=="pixel-vision-2b-Q4_K_M" and d["models"][4]["photos"] and d["models"][4]["name"]=="pixel-vision-2b" and d["models"][4]["note"]=="photos"'
check "models: picker notes unchanged for the 2GB models" js "$WORK/models.json" '[m["note"] for m in d["models"]][:3]==["photos, best all-rounder","photos, fastest","text only, smartest"]'
check "models: board name (Mac/PC fallback or NANO_BOARD_NAME)" js "$WORK/models.json" 'd["board"]=={"name":"Jetson Nano 2GB","family":"Jetson Nano","nick":"Nano"} and d["ctx"]==4096'
check "models: router status passed through" js "$WORK/models.json" 'all(m["status"]=="unloaded" for m in d["models"])'

section "memory files"
printf '# Memory\n\n## Remembered\n## About me\n## Preferences\n## Ongoing projects\n## Recent things\n' > "$WORK/skeleton.md"
check "core.md created with the exact skeleton" cmp -s "$WORK/skeleton.md" "$MEM/core.md"
check "chats/ created, archive/ left alone" bash -c "[ -d '$MEM/chats' ] && [ ! -e '$MEM/archive' ]"
if command -v git >/dev/null; then
  check "memory/ is a git repo with a local identity and a first commit" bash -c "git -C '$MEM' log --oneline | grep -q . && git -C '$MEM' config user.email | grep -q ."
fi

section "streaming chat + transcript"
O1="$WORK/o1"; chat "$O1" '{"text":"hello there","model":"qwen3.5-0.8b"}'
CID=$(cid_of "$O1")
check "new chat id like chats/YYYY-MM-DD_HHMM" bash -c "[[ '$CID' =~ ^chats/[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{4}(_[0-9]+)?$ ]]"
check "events: gen, chat, load status (model not loaded), deltas, done" ev "$O1" 'T("gen") and chat.get("new") and "load" in phases and text.startswith("Hello from qwen3.5-0.8b") and done.get("turn")==0'
check "done has words/s and words" ev "$O1" 'done.get("wps") and done["wps"]>0 and done.get("words")>10 and done.get("wait") is not None'
check "model status now 'loaded'" bash -c "curl -s $BASE/api/models | grep -q '\"status\": \"loaded\"'"
F1="$MEM/$CID.md"
check "transcript exact format" $PY -c "
import re,sys; s=open('$F1',encoding='utf-8').read()
sys.exit(0 if re.match(r'\A# Chat \d{4}-\d\d-\d\d \d\d:\d\d\nmodel: qwen3\.5-0\.8b\n\n## User\nhello there\n\n## Assistant\nHello from qwen3\.5-0\.8b .+\n\n\Z', s, re.S) else 1)"
check "request to llama: stream, max_tokens, model, thinking off" mocklog 'R[-1]["stream"] and 128<=R[-1]["max_tokens"]<=700 and R[-1]["extra"]["chat_template_kwargs"]=={"enable_thinking":False}'
check "system prompt: identity, then core.md as the user's notes" mocklog 'txt(R[-1]["messages"][0]).startswith("You are Nano") and "the user, not you:\n# Memory\n(Nothing saved yet.)" in txt(R[-1]["messages"][0])'
check "date/time goes in the user message, not the system prompt" mocklog 'txt(R[-1]["messages"][-1]).startswith("(Now: ") and "(Now:" not in txt(R[-1]["messages"][0])'

O2="$WORK/o2"; chat "$O2" "{\"text\":\"and a second question\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$CID\"}"
check "second message continues the same transcript" ev "$O2" "chat.get('id')=='$CID' and not chat.get('new') and done.get('turn')==1 and 'load' not in phases"
check "transcript has 2 turns" bash -c "[ \$(grep -c '^## User$' '$F1') = 2 ] && [ \$(grep -c '^## Assistant$' '$F1') = 2 ]"
check "history sent: system, user, assistant, user" mocklog '[m["role"] for m in R[-1]["messages"]]==["system","user","assistant","user"]'
check "system prompt byte-identical across the chat" mocklog 'R[-1]["messages"][0]==R[-2]["messages"][0]'
check "previous user turn re-sent exactly as before (prompt cache)" mocklog 'R[-1]["messages"][1]==R[-2]["messages"][-1]'
check "follow-up: previous request is a byte-identical prefix" mocklog 'prefix_ok(R[-2], R[-1])'
check "Qwen3.5: past answer sent with the empty think block, as generated" mocklog 'R[-1]["messages"][2]["content"].startswith("<think>\n\n</think>\n\nHello from") and R[-1]["messages"][2]["reasoning_content"]==" "'
check "follow-up: whole cached prompt+answer reused (template-rendered)" mocklog 'K[-1]["full"] and K[-1]["prefix"]==K[-1]["cache_len"]'
check "done reports cached/new prompt sizes from llama-server" ev "$O2" 'done.get("cached")>0 and done.get("prompt")<200'

O3="$WORK/o3"; chat "$O3" "{\"text\":\"think-test please\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$CID\"}"
check "<think>...</think> stripped (split across chunks)" ev "$O3" '"secret" not in text and "think>" not in text and text.startswith("Hello")'
check "<think> not saved in the transcript" bash -c "! grep -q secret '$F1'"

section "photos"
IMG="data:image/jpeg;base64,$(printf 'fakejpegbytes-for-testing-only' | base64)"
O4="$WORK/o4"; chat "$O4" "{\"text\":\"what is this\",\"model\":\"qwen3.5-0.8b\",\"image\":\"$IMG\"}"
PCID=$(cid_of "$O4")
check "photo: 'looking at the photo' status, answer mentions the photo" ev "$O4" '"photo" in phases and "see a photo" in text'
check "photo: image sent first, then text" mocklog 'has_img(R[-1]["messages"][-1]) and R[-1]["messages"][-1]["content"][0]["type"]=="image_url" and R[-1]["messages"][-1]["content"][1]["type"]=="text"'
check "photo: transcript says [photo]" grep -q '^\[photo\] what is this$' "$MEM/$PCID.md"
O5="$WORK/o5"; chat "$O5" "{\"text\":\"what colour is it\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$PCID\"}"
check "photo follow-up: last photo re-attached in history, identical turn" mocklog 'has_img(R[-1]["messages"][1]) and R[-1]["messages"][1]==R[-2]["messages"][-1] and not has_img(R[-1]["messages"][-1])'
check "photo follow-up: prompt cache fully reused (photo not moved or re-sent differently)" mocklog 'prefix_ok(R[-2], R[-1]) and K[-1]["full"]'
for q in "third question" "fourth question" "fifth question"; do
  chat "$WORK/o5b" "{\"text\":\"$q\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$PCID\"}"
done
check "photo stays in its turn after 4 follow-ups; every turn a byte-identical prefix of the next" mocklog 'has_img(R[-1]["messages"][1]) and all(prefix_ok(R[-k-1], R[-k]) and K[-k]["full"] for k in (1,2,3))'
IMG2="data:image/jpeg;base64,$(printf 'second-fake-photo' | base64)"
chat "$WORK/o5c" "{\"text\":\"and this one\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$PCID\",\"image\":\"$IMG2\"}"
chat "$WORK/o5d" "{\"text\":\"compare them\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$PCID\"}"
check "second photo: first one stays where it was, prefix kept" mocklog 'has_img(R[-2]["messages"][1]) and has_img(R[-2]["messages"][-1]) and prefix_ok(R[-3], R[-2]) and K[-2]["full"]'
check "after the second photo: both in their turns, prefix kept" mocklog 'has_img(R[-1]["messages"][1]) and has_img(R[-1]["messages"][-3]) and prefix_ok(R[-2], R[-1]) and K[-1]["full"]'
PNAME=${PCID#chats/}
check "photo stored outside memory/ as photos/<chat>/<turn>.jpg (original bytes)" bash -c "[ \"\$(cat '$NANO_HOME/photos/$PNAME/0.jpg')\" = 'fakejpegbytes-for-testing-only' ] && [ \"\$(cat '$NANO_HOME/photos/$PNAME/5.jpg')\" = 'second-fake-photo' ] && ! ls -R '$MEM' | grep -q jpg"
check "transcript format unchanged: [photo] marker only" bash -c "grep -c '^\[photo\]' '$MEM/$PCID.md' | grep -qx 2 && ! grep -q 'api/photos' '$MEM/$PCID.md'"
curl -sS "$BASE/api/chats/$($PY -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$PCID")" -o "$WORK/pc.json"
check "GET /api/chats/<id>: photo URL on photo turns only" js "$WORK/pc.json" 'd["messages"][0]["photo"].startswith("api/photos/") and "/0.jpg?v=" in d["messages"][0]["photo"] and "photo" not in d["messages"][2] and "/5.jpg" in d["messages"][10]["photo"]'
PURL=$($PY -c "import json;print(json.load(open('$WORK/pc.json'))['messages'][0]['photo'])")
curl -sS -D "$WORK/ph.h" "$BASE/$PURL" -o "$WORK/ph.bin"
check "GET the photo: bytes and image/jpeg" bash -c "[ \"\$(cat '$WORK/ph.bin')\" = 'fakejpegbytes-for-testing-only' ] && grep -qi 'content-type: image/jpeg' '$WORK/ph.h'"
for bad in "api/photos/..%2F..%2Fmemory/core.md" "api/photos/$PNAME/../../memory/core.md" "api/photos/$PNAME/0.md" "api/photos/.hidden/0.jpg" "api/photos/$PNAME/x/0.jpg"; do
  code=$(curl -sS --path-as-is -o /dev/null -w '%{http_code}' "$BASE/$bad")
  check "photo path rejected: $bad" bash -c "[ $code = 404 ]"
done
curl -sS -o "$WORK/p400.json" -w '%{http_code}' -X POST "$BASE/api/chat" -H 'Content-Type: application/json' \
  --data-binary "{\"text\":\"x\",\"model\":\"qwen3.5-2b-text\",\"image\":\"$IMG\"}" > "$WORK/p400.code"
check "photo to the text model: HTTP 400 with a reason" bash -c "[ \$(cat '$WORK/p400.code') = 400 ] && grep -q \"can't see photos\" '$WORK/p400.json'"
check "...naming the photo models the engine has" js "$WORK/p400.json" 'd["error"]=="Qwen 2B can\x27t see photos. Pick Qwen 0.8B, LFM 450M or pixel-vision-2b."'
O7="$WORK/o7"; chat "$O7" "{\"text\":\"\",\"model\":\"lfm2.5-vl-450m\",\"image\":\"$IMG\"}"
P7=$(cid_of "$O7")
check "photo with no text: transcript line is [photo]" bash -c "grep -q '^\[photo\]$' '$MEM/$P7.md'"
check "model switch: 'load' status first" ev "$O7" '"load" in phases'
check "photo with no text: default question sent" mocklog 'txt(R[-1]["messages"][-1]).endswith("What is in this photo?")'

section "web search (live internet)"
O8="$WORK/o8"; chat "$O8" '{"text":"Jetson Nano developer kit","model":"lfm2.5-vl-450m","search":true}'
if ev "$O8" 'bool(T("sources"))'; then
  ok "search returned sources (engine: $($PY -c "import json;E=[json.loads(l) for l in open('$O8')];print([e['engine'] for e in E if e.get('type')=='sources'][0])"))"
  check "sources numbered with title + url" ev "$O8" 'all(s["n"]==i+1 and s["url"].startswith("http") and s["title"] for i,s in enumerate(T("sources")[0]["items"]))'
  check "snippets in the prompt, capped" mocklog '"Web search results" in txt(R[-1]["messages"][-1]) and "[1]" in txt(R[-1]["messages"][-1]) and len(txt(R[-1]["messages"][-1]))<2400'
  check "search status shown before answering" ev "$O8" '"search" in phases and text'
else
  bad "search returned no sources (no internet here?): $(cat "$O8" | head -c 300)"
fi
O9="$WORK/o9"; chat "$O9" '{"text":"no search this time","model":"lfm2.5-vl-450m","search":false}'
check "search off: no search, no sources" ev "$O9" '"search" not in phases and not T("sources")'
check "search off: no results in the prompt" mocklog '"Web search results" not in txt(R[-1]["messages"][-1])'

section "remember / forget"
NREQ=$(grep -c '"event": "request"' "$MOCK_LOG")
O10="$WORK/o10"; chat "$O10" "{\"text\":\"remember that I like green tea\",\"chat_id\":\"$CID\",\"model\":\"qwen3.5-0.8b\"}"
check "remember: confirmed in the chat by the server" ev "$O10" 'T("memory") and "green tea" in T("memory")[0]["text"] and done.get("memory")'
check "remember: '- I like green tea' under ## Remembered" $PY -c "import sys; s=open('$MEM/core.md').read(); sys.exit(0 if '## Remembered\n- I like green tea\n## About me' in s else 1)"
check "remember: handled by the server, not sent to the model" bash -c "[ \$(grep -c '\"event\": \"request\"' '$MOCK_LOG') = $NREQ ]"
if command -v git >/dev/null; then
  check "remember: committed to git" bash -c "git -C '$MEM' log -1 --format=%s | grep -q 'Remember: I like green tea'"
fi
O11="$WORK/o11"; chat "$O11" "{\"text\":\"what do I like?\",\"chat_id\":\"$CID\",\"model\":\"qwen3.5-0.8b\"}"
check "same chat: system prefix unchanged, fact passed as a note after it" mocklog 'R[-1]["messages"][0]==R[0]["messages"][0] and "Noted during this chat: I like green tea" in txt(R[-1]["messages"][-1])'
check "command turn saved in the transcript (for compact.py)" $PY -c "import sys; s=open('$F1',encoding='utf-8').read(); sys.exit(0 if '## User\nremember that I like green tea\n\n## Assistant\nGot it, I\'ll remember that:\n\n> I like green tea\n\n' in s else 1)"
check "command turn not sent to the model as history" mocklog 'not any("remember that" in txt(m) for m in R[-1]["messages"])'
O12="$WORK/o12"; chat "$O12" '{"text":"new chat now","model":"qwen3.5-0.8b"}'
check "new chat: core.md (with the fact) in the system prompt" mocklog '"the user, not you:\n# Memory\n## Remembered\n- The user likes green tea" in txt(R[-1]["messages"][0])'
O13="$WORK/o13"; chat "$O13" '{"text":"Remember: I like green tea"}'
check "remember twice: 'already'" ev "$O13" '"already" in T("memory")[0]["text"]'
O14="$WORK/o14"; chat "$O14" '{"text":"forget about unicorns"}'
check "forget with no match: says so, file unchanged" ev "$O14" '"Nothing in memory matched" in T("memory")[0]["text"]'
O15="$WORK/o15"; chat "$O15" "{\"text\":\"forget green tea\",\"chat_id\":\"$CID\"}"
check "forget: reports the removed line" ev "$O15" '"Forgot 1 note" in T("memory")[0]["text"] and "I like green tea" in T("memory")[0]["text"]'
check "forget: line gone from core.md" bash -c "! grep -q 'green tea' '$MEM/core.md'"
O16="$WORK/o16"; chat "$O16" "{\"text\":\"and now?\",\"chat_id\":\"$CID\",\"model\":\"qwen3.5-0.8b\"}"
check "forget applies to the open chat at once (prompt has no trace of it)" mocklog '"green tea" not in json.dumps(R[-1], ensure_ascii=False)'
check "forget turn saved in the transcript as typed" grep -q '^forget green tea$' "$F1"
check "command in a new chat starts a transcript and returns its id" ev "$O13" 'chat.get("new") and done.get("id")==chat.get("id") and done.get("turn")==0'

section "memory tab API"
curl -sS "$BASE/api/memory" -o "$WORK/m1.json"
check "GET /api/memory: text, hash, words, git" js "$WORK/m1.json" '"## Remembered" in d["text"] and len(d["hash"])==40 and "words" in d and "git" in d'
H=$($PY -c "import json;print(json.load(open('$WORK/m1.json'))['hash'])")
code=$(curl -sS -o "$WORK/m2.json" -w '%{http_code}' -X PUT "$BASE/api/memory" -H 'Content-Type: application/json' --data-binary '{"text":"# Memory\n","hash":"0000"}')
check "PUT with a stale hash: 409 + current text" bash -c "[ $code = 409 ] && grep -q Remembered '$WORK/m2.json'"
NEWMEM='# Memory\n\n## Remembered\n- My name is Sam\n## About me\n- Lives in Lisbon\n## Preferences\n## Ongoing projects\n- Nano Chat\n## Recent things\n'
code=$(curl -sS -o "$WORK/m3.json" -w '%{http_code}' -X PUT "$BASE/api/memory" -H 'Content-Type: application/json' --data-binary "{\"text\":\"$NEWMEM\",\"hash\":\"$H\"}")
check "PUT with the right hash: saved" bash -c "[ $code = 200 ] && grep -q 'Lives in Lisbon' '$MEM/core.md'"
if command -v git >/dev/null; then
  check "manual edit committed to git" bash -c "git -C '$MEM' log -1 --format=%s | grep -q 'edited by hand'"
fi
code=$(curl -sS -o /dev/null -w '%{http_code}' -X POST "$BASE/api/memory" --data-binary '{"text":"x"}')
check "writes need application/json (no cross-site form posts): 415" bash -c "[ $code = 415 ]"
O17="$WORK/o17"; chat "$O17" "{\"text\":\"after edit\",\"chat_id\":\"$CID\",\"model\":\"qwen3.5-0.8b\"}"
check "manual edit used by the open chat" mocklog '"Lives in Lisbon" in txt(R[-1]["messages"][0])'

section "chat list"
curl -sS "$BASE/api/chats" -o "$WORK/c1.json"
check "GET /api/chats lists chats with titles" js "$WORK/c1.json" "any(c['id']=='$CID' and c['title']=='hello there' and not c['archived'] for c in d['chats'])"
check "photo-only chat titled 'Photo'" js "$WORK/c1.json" "any(c['id']=='$P7' and c['title']=='Photo' for c in d['chats'])"
check "same-minute chats get _2, _3 suffixes" bash -c "ls '$MEM/chats' | grep -Eq '_[0-9]{4}_[0-9]+\.md$'"
ENC=$($PY -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$CID")
curl -sS "$BASE/api/chats/$ENC" -o "$WORK/c2.json"
check "GET /api/chats/<id>: messages in order" js "$WORK/c2.json" "d['messages'][0]=={'role':'user','text':'hello there'} and d['messages'][1]['role']=='assistant' and not d['busy']"
code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/api/chats/chats%2F..%2F..%2Fcore")
check "path traversal rejected" bash -c "[ $code = 400 ]"

section "stop mid-stream"
O18="$WORK/o18"
chat "$O18" '{"text":"long-test go","model":"qwen3.5-0.8b"}' &
CURL=$!
for _ in $(seq 1 50); do grep -q '"delta"' "$O18" 2>/dev/null && break; sleep 0.1; done
sleep 0.5
GEN=$($PY -c "import json;print([json.loads(l)['gen'] for l in open('$O18') if '\"gen\"' in l][0])")
SCID=$(cid_of "$O18")
curl -sS -X POST "$BASE/api/stop" -H 'Content-Type: application/json' --data-binary "{\"gen\":\"$GEN\"}" -o "$WORK/stop.json"
wait $CURL
check "POST /api/stop: stopped" js "$WORK/stop.json" 'd["stopped"]'
check "stream ends with done.stopped and a partial answer" ev "$O18" 'done.get("stopped") and 3 < len(text.split()) < 150'
sleep 0.5
check "llama-server request cancelled (mock saw the disconnect)" mocklog 'len(D)>=1'
check "partial answer saved with (stopped)" bash -c "tail -n 3 '$MEM/$SCID.md' | grep -q '(stopped)'"

section "browser goes away mid-answer (phone locked)"
O19="$WORK/o19"
chat "$O19" "{\"text\":\"long-test again\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$SCID\"}" --max-time 2
curl -sS "$BASE/api/chats/$($PY -c "import urllib.parse;print(urllib.parse.quote('$SCID',safe=''))")" -o "$WORK/busy.json"
check "chat reports busy + pending message while the answer continues" js "$WORK/busy.json" 'd["busy"] and d["pending"]=="long-test again"'
check "busy chat: gen id, elapsed since the message arrived, answer so far" js "$WORK/busy.json" 'd["gen"] and d["elapsed"]>=1.5 and not d["queued"] and len(d["partial"].split())>5 and d["partial"].startswith("This is a long answer")'
curl -sS "$BASE/api/chats" -o "$WORK/lbusy.json"
check "chat list marks it busy (and only it)" js "$WORK/lbusy.json" "[c['id'] for c in d['chats'] if c['busy']]==['$SCID'] and d['active']==1"
code=$(curl -sS -o "$WORK/d409.json" -w '%{http_code}' -X DELETE "$BASE/api/chats/$($PY -c "import urllib.parse;print(urllib.parse.quote('$SCID',safe=''))")" -H 'Content-Type: application/json' -d '{}')
check "busy chat can't be deleted: 409" bash -c "[ $code = 409 ] && [ -e '$MEM/$SCID.md' ]"
for _ in $(seq 1 100); do [ "$(grep -c '^## User$' "$MEM/$SCID.md")" = 2 ] && break; sleep 0.1; done
check "full answer saved after the browser left" bash -c "[ \$(grep -c '^## Assistant$' '$MEM/$SCID.md') = 2 ] && [ \$(grep -o 'long answer' '$MEM/$SCID.md' | wc -l) -ge 20 ] && ! tail -n 3 '$MEM/$SCID.md' | grep -q stopped"
sleep 0.3
curl -sS "$BASE/api/chats" -o "$WORK/lidle.json"
check "chat list: nothing busy once it is saved" js "$WORK/lidle.json" 'not any(c["busy"] for c in d["chats"]) and d["active"]==0'

section "queue: one answer at a time"
O20="$WORK/o20"; O21="$WORK/o21"
chat "$O20" '{"text":"long-test first","model":"qwen3.5-0.8b"}' &
C1=$!
sleep 0.4
chat "$O21" '{"text":"second in line","model":"qwen3.5-0.8b"}' &
C2=$!
sleep 1
curl -sS -X POST "$BASE/api/stop" -H 'Content-Type: application/json' --data-binary '{}' -o /dev/null
wait $C1 $C2
check "second request waited (queue status), then answered" ev "$O21" '"queue" in phases and text.startswith("Hello")'

section "queue: the page leaves while its message waits"
Q0="$WORK/q0"; chat "$Q0" '{"text":"queue base","model":"qwen3.5-0.8b"}'
QCID=$(cid_of "$Q0"); QENC=$($PY -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$QCID")
chat "$WORK/q1" '{"text":"long-test running","model":"qwen3.5-0.8b"}' &
C1=$!
sleep 0.5
chat "$WORK/q2" "{\"text\":\"queued then left\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$QCID\"}" --max-time 1.5
check "queued: page got the queue status before leaving" ev "$WORK/q2" '"queue" in phases and not T("chat")'
curl -sS "$BASE/api/chats/$QENC" -o "$WORK/qb.json"
check "queued chat shows busy + queued + its waiting message" js "$WORK/qb.json" 'd["busy"] and d["queued"] and d["pending"]=="queued then left" and "Waiting" in d["status"] and d["partial"]==""'
curl -sS "$BASE/api/chats" -o "$WORK/ql.json"
check "list: running and waiting chats busy, 2 active" js "$WORK/ql.json" "any(c['id']=='$QCID' and c['busy'] for c in d['chats']) and d['active']==2"
wait $C1
for _ in $(seq 1 150); do [ "$(grep -c '^## Assistant$' "$MEM/$QCID.md")" = 2 ] && break; sleep 0.1; done
check "waiting message answered and saved although the page left" bash -c "grep -q '^queued then left$' '$MEM/$QCID.md' && [ \$(grep -c '^## Assistant$' '$MEM/$QCID.md') = 2 ]"
check "the running answer was not affected" ev "$WORK/q1" 'not done.get("stopped") and len(text.split())>150'
chat "$WORK/q3" '{"text":"long-test running again","model":"qwen3.5-0.8b"}' &
C1=$!
sleep 0.5
chat "$WORK/q4" "{\"text\":\"queued then stopped\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$QCID\"}" --max-time 1
QGEN=$($PY -c "import json;print([json.loads(l)['gen'] for l in open('$WORK/q4') if '\"gen\"' in l][0])")
curl -sS -X POST "$BASE/api/stop" -H 'Content-Type: application/json' --data-binary "{\"gen\":\"$QGEN\"}" -o "$WORK/qstop.json"
wait $C1
sleep 0.5
check "stopping a waiting message by its gen: nothing saved, running answer untouched" bash -c "grep -q '\"stopped\": true' '$WORK/qstop.json' && ! grep -q 'queued then stopped' '$MEM/$QCID.md'" 
check "...and the running one finished normally" ev "$WORK/q3" 'not done.get("stopped") and len(text.split())>150'

section "errors"
O22="$WORK/o22"; chat "$O22" '{"text":"ctx-overflow please","model":"qwen3.5-0.8b"}'
check "context overflow: friendly error, empty new chat discarded" ev "$O22" 'T("error") and "Start a new chat" in T("error")[0]["text"] and done.get("discarded")'
check "discarded transcript removed" bash -c "[ ! -e '$MEM/$(cid_of "$O22").md' ]"
LONG=$($PY -c "print('word ' * 5000)")
O23="$WORK/o23"; chat "$O23" "{\"text\":\"$LONG\",\"model\":\"qwen3.5-0.8b\"}"
check "too-long message: budget error before calling the model" ev "$O23" 'T("error") and "too long" in T("error")[0]["text"]'
O24="$WORK/o24"; chat "$O24" '{"text":"hi","model":"nonexistent-model"}'
check "unknown model: error from llama-server shown" ev "$O24" 'T("error") and "nonexistent-model" in T("error")[0]["text"]'
code=$(curl -sS -o /dev/null -w '%{http_code}' -X POST "$BASE/api/chat" -H 'Content-Type: application/json' --data-binary '{"text":"   "}')
check "empty message: 400" bash -c "[ $code = 400 ]"

section "mock llama-server down"
stop_mock
curl -sS "$BASE/api/models" -o "$WORK/models_off.json"
sleep 1.6   # past the 1.5 s model-list cache of /api/system
curl -sS "$BASE/api/system" -o "$WORK/sys_off.json"
check "/api/system: AI engine offline, with the reason" js "$WORK/sys_off.json" 'not d["ai"]["online"] and d["ai"]["state"]=="offline" and d["ai"]["error"]'
check "models: online=false, fallback to the table" js "$WORK/models_off.json" 'not d["online"] and [m["id"] for m in d["models"]]==["qwen3.5-0.8b","lfm2.5-vl-450m","qwen3.5-2b-text"] and d["error"]'
NCHATS=$(ls "$MEM/chats" | wc -l)
O25="$WORK/o25"; chat "$O25" '{"text":"anyone there?","model":"qwen3.5-0.8b"}'
check "chat: clear 'can't reach the AI engine' error" ev "$O25" 'T("error") and "Can\x27t reach the AI engine" in T("error")[0]["text"] and done.get("discarded")'
check "no empty transcript left behind" bash -c "[ \$(ls '$MEM/chats' | wc -l) = $NCHATS ]"
O26="$WORK/o26"; chat "$O26" '{"text":"remember that memory works offline"}'
check "remember works with the engine down" ev "$O26" 'T("memory") and "remember" in T("memory")[0]["text"]'
start_mock

section "compaction moved a transcript to archive/"
mkdir -p "$MEM/archive"
mv "$MEM/$CID.md" "$MEM/archive/"
ACID="archive/${CID#chats/}"
curl -sS "$BASE/api/chats" -o "$WORK/c3.json"
check "list shows it as archived" js "$WORK/c3.json" "any(c['id']=='$ACID' and c['archived'] for c in d['chats']) and not any(c['id']=='$CID' for c in d['chats'])"
code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/api/chats/$ENC")
check "old id: 404, not a crash" bash -c "[ $code = 404 ]"
O27="$WORK/o27"; chat "$O27" "{\"text\":\"continuing after compaction\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$CID\"}"
check "continuing it starts a new transcript in chats/" ev "$O27" "chat.get('new') and chat.get('id')!='$CID' and chat.get('id','').startswith('chats/') and text"
check "history carried over from the archived transcript" mocklog 'txt(R[-1]["messages"][1]).endswith("hello there")'
P7NAME=${P7#chats/}
mv "$MEM/$P7.md" "$MEM/archive/"
curl -sS "$BASE/api/chats/archive%2F$P7NAME" -o "$WORK/pa.json"
check "archived chat still finds its photo" js "$WORK/pa.json" '"/0.jpg" in d["messages"][0]["photo"] and d["archived"]'
code=$(curl -sS -o "$WORK/d403.json" -w '%{http_code}' -X DELETE "$BASE/api/chats/$($PY -c "import urllib.parse;print(urllib.parse.quote('$ACID',safe=''))")" -H 'Content-Type: application/json' -d '{}')
check "archived chats can't be deleted (archive/ is compact.py's)" bash -c "[ $code = 403 ] && [ -e '$MEM/$ACID.md' ]"

section "delete"
DENC=$($PY -c "import urllib.parse;print(urllib.parse.quote('$PCID',safe=''))")
curl -sS -X DELETE "$BASE/api/chats/$DENC" -H 'Content-Type: application/json' -d '{}' -o "$WORK/del.json"
check "DELETE /api/chats/<id>: file removed" bash -c "grep -q '\"ok\": true' '$WORK/del.json' && [ ! -e '$MEM/$PCID.md' ]"
check "...and its photos" bash -c "[ ! -e '$NANO_HOME/photos/$PNAME' ] && [ -e '$NANO_HOME/photos/$P7NAME/0.jpg' ]"
code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/api/chats/$DENC")
check "deleted chat: 404" bash -c "[ $code = 404 ]"
curl -sS -X DELETE "$BASE/api/chats/$DENC" -H 'Content-Type: application/json' -d '{}' -o "$WORK/del2.json"
check "deleting again is harmless" grep -q 'already_gone": true' "$WORK/del2.json"

section "recall: earlier chats"
enc() { $PY -c "import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=''))" "$1"; }
items() { echo "[i['id'] for i in T('recall')[0]['items']]"; }   # ids of the chats a recall used
curl -sS "$BASE/api/system" -o "$WORK/rsys0.json"
RSEQ=$($PY -c 'import json,sys; print(json.load(open(sys.argv[1]))["seq"])' "$WORK/rsys0.json")
check "start-up built memory/recall.sqlite" test -s "$MEM/recall.sqlite"
if command -v git >/dev/null; then
  check "the index and its helper files are git-ignored, not committed" bash -c "grep -qxF 'recall.sqlite*' '$MEM/.gitignore' && grep -qxF '.recall.lock' '$MEM/.gitignore' && ! git -C '$MEM' ls-files | grep -q recall"
fi
R1="$WORK/r1"; chat "$R1" '{"text":"My sourdough starter is called Bubbles and lives in the fridge","model":"qwen3.5-0.8b"}'
BCID=$(cid_of "$R1")
check "an ordinary message: no recall" ev "$R1" 'not T("recall") and text'
R2="$WORK/r2"; chat "$R2" '{"text":"What did we talk about my sourdough starter in the other chat?","model":"qwen3.5-0.8b"}'
RCID=$(cid_of "$R2")
check "asking about an earlier chat: recall event naming that chat" ev "$R2" "T('recall') and T('recall')[0]['reason']=='phrase' and $(items)[:1]==['$BCID'] and T('recall')[0]['searched']>=3 and text"
check "recall card data: title, date, snippet, live chat without a note" ev "$R2" 'all(T("recall")[0]["items"][0][k] for k in ("title","when","date","snippet")) and not T("recall")[0]["items"][0]["archived"] and not T("recall")[0]["items"][0]["note"]'
check "recall event comes before the answer, with a reading status" ev "$R2" '[e["type"] for e in E].index("recall") < [e["type"] for e in E].index("delta") and any(e["text"]=="Reading notes from an earlier chat\u2026" for e in T("status"))'
check "recalled block in the newest user message only (not the system prompt)" mocklog '"Notes from earlier chats" in txt(R[-1]["messages"][-1]) and "Bubbles" in txt(R[-1]["messages"][-1]) and not any("Bubbles" in txt(m) for m in R[-1]["messages"][:-1])'
R3="$WORK/r3"; chat "$R3" "{\"text\":\"and what should I feed it?\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$RCID\"}"
check "follow-up: earlier request (recalled block included) is a byte-identical prefix" mocklog 'prefix_ok(R[-2], R[-1]) and K[-1]["full"] and K[-1]["prefix"]==K[-1]["cache_len"]'
R5="$WORK/r5"; chat "$R5" '{"text":"Bubbles fridge temperature","model":"qwen3.5-0.8b","recall":true}'
check "Recall chip (recall: true): reason manual, finds the chat" ev "$R5" "T('recall') and T('recall')[0]['reason']=='manual' and $(items)==['$BCID']"
R4="$WORK/r4"; chat "$R4" '{"text":"Bubbles fridge temperature","model":"qwen3.5-0.8b"}'
check "same words without the Recall chip: no recall" ev "$R4" 'not T("recall")'
R6="$WORK/r6"; chat "$R6" '{"text":"long-test about Bubbles","model":"qwen3.5-0.8b","recall":true}' --max-time 2
R6CID=$(cid_of "$R6")
curl -sS "$BASE/api/chats/$(enc "$R6CID")" -o "$WORK/rbusy.json"
check "busy chat carries its recall card (for a page that comes back)" js "$WORK/rbusy.json" "d['busy'] and d['recall']['reason']=='manual' and d['recall']['items'] and d['recall']==[json.loads(l) for l in open('$R6') if '\"recall\"' in l][0]"
curl -sS -X POST "$BASE/api/stop" -H 'Content-Type: application/json' -d '{}' -o /dev/null
for _ in $(seq 1 50); do [ "$(grep -c '^## Assistant$' "$MEM/$R6CID.md" 2>/dev/null)" = 1 ] && break; sleep 0.1; done
# an archived chat with a note from the nightly job (written here by hand)
AST=2026-11-02_0900
printf '# Chat 2026-11-02 09:00\nmodel: qwen3.5-0.8b\n\n## User\nWhich ryokan should we book in Kyoto?\n\n## Assistant\nHoshinoya Kyoto, by the river in Arashiyama.\n\n' > "$MEM/archive/$AST.md"
mkdir -p "$MEM/notes"
printf -- '---\nid: %s\ndate: 2026-11-02\ntitle: Choosing a ryokan in Kyoto\nmodel: qwen3.5-0.8b\ntopics: kyoto, ryokan, hoshinoya\nsource: qwen3.5-2b-text\n---\n## Summary\n- Compared ryokans for two nights in Kyoto.\n## Facts & decisions\n- Booked Hoshinoya Kyoto for 14-16 April\n- Dinner included, no tattoos rule checked\n' "$AST" > "$MEM/notes/$AST.md"
check "recall.py --sync picks up the new note (on the server's Python)" $NANO_PY "$APP/recall.py" --sync
check "recall.py --index-md writes index.md with a link to it" bash -c "$NANO_PY '$APP/recall.py' --index-md && grep -q '\[\[$AST\]\]' '$MEM/index.md'"
R7="$WORK/r7"; chat "$R7" '{"text":"What did we decide about the ryokan in Kyoto last time?","model":"qwen3.5-0.8b"}'
check "recall uses the archived chat's note" ev "$R7" "T('recall') and $(items)[:1]==['archive/$AST'] and T('recall')[0]['items'][0]['archived'] and T('recall')[0]['items'][0]['note'] and T('recall')[0]['items'][0]['title']=='Choosing a ryokan in Kyoto'"
check "...and its facts reach the model" mocklog '"Booked Hoshinoya Kyoto for 14-16 April" in txt(R[-1]["messages"][-1])'
curl -sS "$BASE/api/notes" -o "$WORK/notes.json"
check "GET /api/notes: notes newest first, with index.md" js "$WORK/notes.json" "d['available'] and d['notes'][0]['chat']=='$AST' and d['notes'][0]['id']=='archive/$AST' and d['notes'][0]['topics']==['kyoto','ryokan','hoshinoya'] and '[[$AST]]' in d['index']"
curl -sS "$BASE/api/notes/$AST" -o "$WORK/note.json"
check "GET /api/notes/<chat>: parsed note + file text" js "$WORK/note.json" "d['title']=='Choosing a ryokan in Kyoto' and 'Booked Hoshinoya Kyoto for 14-16 April' in d['facts'] and d['chat_id']=='archive/$AST' and d['when'] and d['text'].startswith('---')"
code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/api/notes/..%2Fcore"); code2=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/api/notes/2020-01-01_0000")
check "bad or missing note: 404" bash -c "[ $code = 404 ] && [ $code2 = 404 ]"
R8="$WORK/r8"; chat "$R8" '{"text":"forget Hoshinoya"}'
check "forget: removed from the notes of earlier chats, and says so" ev "$R8" '"removed it from the notes of 1 earlier chat" in T("memory")[0]["text"] and "Hoshinoya" in T("memory")[0]["text"]'
check "forget: note file and index.md no longer mention it" bash -c "! grep -qi hoshinoya '$MEM/notes/$AST.md' && ! grep -qi hoshinoya '$MEM/index.md' && grep -q 'Dinner included' '$MEM/notes/$AST.md'"
check "forget: transcripts stay as they were" grep -q Hoshinoya "$MEM/archive/$AST.md"
if command -v git >/dev/null; then
  check "forget: notes and index.md committed to git" bash -c "git -C '$MEM' log -1 --format=%s | grep -q 'Forget in chat notes: Hoshinoya' && git -C '$MEM' show --name-only --format= HEAD | grep -qx 'notes/$AST.md' && [ -z \"\$(git -C '$MEM' status --porcelain -- notes index.md)\" ]"
fi
R9="$WORK/r9"; chat "$R9" '{"text":"What did we decide about the ryokan in Kyoto last time?","model":"qwen3.5-0.8b"}'
check "after forget: the chat is still recalled" ev "$R9" "T('recall') and $(items)[:1]==['archive/$AST'] and 'oshinoya' not in json.dumps(T('recall'))"
check "...but the forgotten word is nowhere in the prompt" mocklog '"hoshinoya" not in json.dumps(R[-1], ensure_ascii=False).lower()'
curl -sS -X DELETE "$BASE/api/chats/$(enc "$BCID")" -H 'Content-Type: application/json' -d '{}' -o /dev/null
R10="$WORK/r10"; chat "$R10" '{"text":"What did we talk about my sourdough starter in the other chat?","model":"qwen3.5-0.8b"}'
check "deleted chat: no longer recalled" ev "$R10" "T('recall') and '$BCID' not in $(items) and 'Bubbles' not in json.dumps(T('recall'))"
curl -sS "$BASE/api/system?since=$RSEQ" -o "$WORK/rsys.json"
check "How it works feed: recall index searched and updated" js "$WORK/rsys.json" 'any(e["text"]=="Recall index searched" for e in d["events"]) and any(e["text"].startswith("Recall index updated") for e in d["events"])'
check "...note read, notes listed, index.md read in the Memory tab" js "$WORK/rsys.json" "any(e['text']=='Note $AST.md read' for e in d['events']) and any(e['text'].startswith('Chat notes listed') for e in d['events']) and any(e['text']=='Notes index read' for e in d['events'])"
check "...forget: note and index.md updated by the chat" js "$WORK/rsys.json" "any(e['text'].startswith('Note $AST.md updated') for e in d['events']) and any(e['text'].startswith('Notes index updated') for e in d['events'])"

section "How it works: GET /api/system"
DEMO=$($PY -c 'import os; print(not os.path.exists("/proc/stat"))')
curl -sS -D "$WORK/hs" "$BASE/api/system" -o "$WORK/sys.json"
check "200 JSON, no-store" bash -c "grep -qi 'content-type: application/json' '$WORK/hs' && grep -qi 'cache-control: no-store' '$WORK/hs'"
check "all sections there" js "$WORK/sys.json" 'all(k in d for k in ("cpu","mem","gpu","temps","fan","procs","ai","tree","events","seq","cost","uptime"))'
check "demo flag: $DEMO (demo only where /proc is missing)" js "$WORK/sys.json" "d['demo']==$DEMO"
check "cores, RAM, CPU/GPU temperatures" js "$WORK/sys.json" 'len(d["cpu"]["cores"])>=1 and d["mem"]["total"]>0 and set(t["id"] for t in d["temps"])>={"CPU-therm","GPU-therm"}'
check "AI: online with the mock's 5 models" js "$WORK/sys.json" 'd["ai"]["online"] and len(d["ai"]["models"])==5 and d["ai"]["state"] in ("idle","writing","reading","nightly")'
check "AI: last answer speed from llama-server's timings" js "$WORK/sys.json" 'd["ai"]["last"] and d["ai"]["last"]["words"]>0'
check "file tree: memory/ with core.md" js "$WORK/sys.json" 'd["tree"]["children"][0]["path"]=="memory" and any(c["path"]=="memory/core.md" and c["exists"] for c in d["tree"]["children"][0]["children"])'
check "cost reported per poll, small" js "$WORK/sys.json" 'd["cost"]["cpu_ms"] < 50'
SEQ=$($PY -c 'import json,sys; print(json.load(open(sys.argv[1]))["seq"])' "$WORK/sys.json")
curl -sS "$BASE/api/system?since=$SEQ" -o "$WORK/sys2.json"
check "?since=<seq>: no app events seen twice" js "$WORK/sys2.json" "all(e['seq']>$SEQ for e in d['events']) and not any(e.get('app') for e in d['events'])"
# what the app does with its files shows up as events
O30="$WORK/o30"; chat "$O30" '{"text":"monitor me","model":"qwen3.5-0.8b"}'
SCID=$(cid_of "$O30")
O31="$WORK/o31"; chat "$O31" "{\"text\":\"again\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$SCID\"}"
O32="$WORK/o32"; chat "$O32" "{\"text\":\"and this?\",\"model\":\"qwen3.5-0.8b\",\"image\":\"$IMG\"}"
SPCID=$(cid_of "$O32")
O33="$WORK/o33"; chat "$O33" '{"text":"remember that the monitor is calm"}'
curl -sS "$BASE/api/memory" -o "$WORK/sm.json"
H=$($PY -c "import json;print(json.load(open('$WORK/sm.json'))['hash'])")
curl -sS -o /dev/null -X PUT "$BASE/api/memory" -H 'Content-Type: application/json' --data-binary "{\"text\":\"$NEWMEM\",\"hash\":\"$H\"}"
curl -sS -o /dev/null -X DELETE "$BASE/api/chats/$($PY -c "import urllib.parse;print(urllib.parse.quote('$SPCID',safe=''))")" -H 'Content-Type: application/json' -d '{}'
curl -sS "$BASE/api/system?since=$SEQ" -o "$WORK/sys3.json"
A="(lambda A: %s)(set((e['path'],e['action'],e['by']) for e in d['events'] if e.get('app')))"
check "new chat: transcript created, core.md read into the prompt, turn appended" js "$WORK/sys3.json" "$(printf "$A" "('memory/$SCID.md','created','chat') in A and ('memory/core.md','read','chat') in A and ('memory/$SCID.md','appended','chat') in A")"
check "follow-up: chat history read for the prompt" js "$WORK/sys3.json" "$(printf "$A" "('memory/$SCID.md','read','chat') in A")"
check "photo saved under photos/" js "$WORK/sys3.json" "$(printf "$A" "any(p.startswith('photos/') and a=='created' and b=='photos' for p,a,b in A)")"
check "remember: core.md updated by the chat; Memory tab: by the editor" js "$WORK/sys3.json" "$(printf "$A" "('memory/core.md','updated','chat') in A and ('memory/core.md','updated','memory') in A")"
check "delete: transcript and its photos removed" js "$WORK/sys3.json" "$(printf "$A" "('memory/$SPCID.md','removed','chat') in A and any(p.startswith('photos/') and a=='removed' for p,a,b in A)")"
check "events in plain words" js "$WORK/sys3.json" 'any(e["text"]=="core.md read into the prompt" for e in d["events"]) and any(e["text"].startswith("Transcript ") and "appended (+" in e["text"] for e in d["events"]) and any(e["text"]=="core.md updated in the Memory editor" for e in d["events"])'
check "events newest last, seq increasing" js "$WORK/sys3.json" '[e["seq"] for e in d["events"]]==sorted(e["seq"] for e in d["events"])'
O34="$WORK/o34"; chat "$O34" '{"text":"long-test","model":"qwen3.5-0.8b"}' &
CPID=$!
for _ in $(seq 1 40); do grep -q '"delta"' "$O34" 2>/dev/null && break; sleep 0.1; done
curl -sS "$BASE/api/system" -o "$WORK/sys4.json"
check "while answering: writing, model, elapsed, pieces (no raw timestamps)" js "$WORK/sys4.json" 'd["ai"]["state"]=="writing" and d["ai"]["gen"]["model"]=="qwen3.5-0.8b" and d["ai"]["gen"]["elapsed"]>=0 and d["ai"]["gen"]["pieces"]>0 and "first" not in d["ai"]["gen"]'
curl -sS -X POST "$BASE/api/stop" -H 'Content-Type: application/json' -d '{}' -o /dev/null
wait $CPID
curl -sS "$BASE/api/system" -o "$WORK/sys5.json"
check "after it: no answer running (demo mode simulates its own)" js "$WORK/sys5.json" 'd["demo"] or d["ai"]["gen"] is None'
check "successful polls are not logged (every 2 s)" bash -c "! grep -q '/api/system' '$WORK/nano.err'"
curl -sS "$BASE/api/system?since=abc" -o "$WORK/sys6.json"
check "bad ?since is harmless" js "$WORK/sys6.json" '"events" in d'

section "no internet (search falls back cleanly)"
stop_nano
start_nano https_proxy=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9
O28="$WORK/o28"; chat "$O28" '{"text":"latest news","model":"qwen3.5-0.8b","search":true}'
check "search failure: notice, then a normal answer" ev "$O28" 'T("notice") and "Web search didn\x27t work" in T("notice")[0]["text"] and text.startswith("Hello") and not T("error")'

echo
echo "passed: $PASS   failed: $FAIL"
[ "$FAIL" = 0 ]
