#!/usr/bin/env bash
# End-to-end test of web research (research.py inside nano_chat.py), no internet needed:
# nano_chat.py runs against tests/mock_llama_research.py (mock_llama + plan calls) and a mock
# web (DuckDuckGo/Bing/Wikipedia + pages, the servers of tests/test_research.py).
#   MOCK_PORT=18490 NANO_PORT=18410 bash tests/smoke_research.sh
#   NANO_PYTHON=/path/to/python3.6 ...   (server on another Python; the checks need 3.8+)
# Leaves nothing running.
set -u
APP="$(cd "$(dirname "$0")/.." && pwd)"
PY=${PYTHON:-python3}
NANO_PY=${NANO_PYTHON:-$PY}
MOCK_PORT=${MOCK_PORT:-18490}
NANO_PORT=${NANO_PORT:-18410}
WORK=${WORK:-$(mktemp -d)}
mkdir -p "$WORK"
export NANO_HOME="$WORK/home"
export MOCK_LOG="$WORK/mock.jsonl"
BASE="http://127.0.0.1:$NANO_PORT"
PASS=0; FAIL=0; MOCK_PID=; NANO_PID=; WEB_PID=

ok()  { echo "  ok    $1"; PASS=$((PASS+1)); }
bad() { echo "  FAIL  $1"; FAIL=$((FAIL+1)); }
check() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }
section() { echo; echo "== $1"; }

# Assertion helpers. The eval() calls below only evaluate the assertion expressions written
# in this script (trusted test code), never data from the servers (same as smoke.sh).
# ev FILE EXPR: python expression over the NDJSON events in FILE
ev() {
  $PY - "$1" "$2" <<'EOF'
import json, sys
E = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
T = lambda t: [e for e in E if e.get("type") == t]
text = "".join(e["text"] for e in T("delta"))
done = (T("done") or [{}])[-1]
phases = [e.get("phase") for e in T("status")]
stages = [e.get("stage") for e in T("research")]
src = (T("sources") or [{"items": []}])[-1]["items"]
sys.exit(0 if eval(sys.argv[2]) else 1)
EOF
}
js() { $PY -c "import json,sys; d=json.load(open(sys.argv[1], encoding='utf-8')); sys.exit(0 if eval(sys.argv[2]) else 1)" "$1" "$2"; }
# mocklog EXPR: R = requests to the mock (S = streamed answers, P = plan calls), K = cache lines
mocklog() {
  $PY - "$MOCK_LOG" "$1" <<'EOF'
import json, sys
L = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8") if l.strip()]
R = [x for x in L if x.get("event") == "request"]
S = [x for x in R if x.get("stream")]
P = [x for x in R if x.get("stream") is False]
K = [x for x in L if x.get("event") == "cache"]
def txt(m):
    c = m["content"]
    return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if p.get("type") == "text")
def has_img(m):
    return isinstance(m["content"], list) and any(p.get("type") == "image_url" for p in m["content"])
def prefix_ok(a, b):
    return b["messages"][:len(a["messages"])] == a["messages"]
sys.exit(0 if eval(sys.argv[2]) else 1)
EOF
}
chat() { local out="$1" body="$2"; shift 2; curl -sS -N -X POST "$BASE/api/chat" -H 'Content-Type: application/json' --data-binary "$body" "$@" > "$out" 2>/dev/null; }
cid_of() { $PY -c "import json,sys; E=[json.loads(l) for l in open(sys.argv[1]) if l.strip()]; print(([e['id'] for e in E if e.get('type')=='chat'] or [''])[-1])" "$1"; }
wait_http() { for _ in $(seq 1 80); do curl -s -o /dev/null "$1" && return 0; sleep 0.1; done; echo "server did not start: $1"; return 1; }

start_all() {
  rm -f "$WORK/web.json"
  MOCK_PORT=$MOCK_PORT MOCK_LOAD_DELAY=1 MOCK_PHOTO_DELAY=1 MOCK_WPS=40 MOCK_PLAN_DELAY=${PLAN_DELAY:-1} \
    $PY "$APP/tests/mock_llama_research.py" 2>>"$WORK/mock.err" &
  MOCK_PID=$!
  # mock web: 5 "sites" on random free ports; their base URLs go to web.json
  $PY - "$APP" "$WORK/web.json" 2>>"$WORK/web.err" <<'EOF' &
import json, sys, time
sys.path.insert(0, sys.argv[1] + "/tests"); sys.path.insert(0, sys.argv[1])
import test_research as T
srvs = [T.start_server() for _ in range(5)]
T.BASES[:] = ["http://127.0.0.1:%d" % s.server_address[1] for s in srvs]
json.dump(T.BASES, open(sys.argv[2] + ".tmp", "w"))
import os; os.rename(sys.argv[2] + ".tmp", sys.argv[2])
while True:
    time.sleep(3600)
EOF
  WEB_PID=$!
  for _ in $(seq 1 50); do [ -f "$WORK/web.json" ] && break; sleep 0.1; done
  W0=$($PY -c "import json; print(json.load(open('$WORK/web.json'))[0])")
  W2=$($PY -c "import json; print(json.load(open('$WORK/web.json'))[2])")
  wait_http "http://127.0.0.1:$MOCK_PORT/health"
  env RESEARCH_DDG_URL="$W0/ddg/html/" RESEARCH_BING_URL="$W0/bing" RESEARCH_WIKI_URL="$W0/wiki" \
    RESEARCH_ALLOW_PRIVATE=1 LLAMA_URL="http://127.0.0.1:$MOCK_PORT" NANO_PORT=$NANO_PORT \
    $NANO_PY "$APP/nano_chat.py" 2>>"$WORK/nano.err" &
  NANO_PID=$!
  wait_http "$BASE/api/memory"
}
stop_all() {
  for p in $NANO_PID $MOCK_PID $WEB_PID; do kill "$p" 2>/dev/null; wait "$p" 2>/dev/null; done
  NANO_PID=; MOCK_PID=; WEB_PID=
}
trap stop_all EXIT
start_all || { echo "could not start"; exit 1; }

IMG="data:image/jpeg;base64,$(printf 'fake-ski-photo-for-research-tests' | base64)"

section "photo + Search: plan call, multi-query search, pages, evidence"
A="$WORK/a"; chat "$A" "{\"text\":\"can you find these online? where can I buy them?\",\"model\":\"qwen3.5-0.8b\",\"image\":\"$IMG\",\"search\":true}"
ACID=$(cid_of "$A")
check "answer streamed, no error" ev "$A" 'text and not T("error") and not done.get("error")'
check "research stages in order" ev "$A" '[s for s in stages if s in ("planning","planned","searching","found","reading","read","evidence")] == ["planning","planned","searching","found","reading","read","evidence"]'
check "planned queries come from the photo plan" ev "$A" 'T("research")[1]["queries"] == ["Atomic Redster G9", "Atomic Redster G9 price"] and T("research")[1]["item"] == "Atomic Redster G9 skis"'
check "reading: 4 different sites, a page event each" ev "$A" 'len([e for e in T("research") if e["stage"]=="reading"][0]["domains"]) == 4 and len([s for s in stages if s=="page"]) == 4'
check "status lines: search phase with the queries" ev "$A" '"search" in phases and any("Atomic Redster G9" in e["text"] for e in T("status"))'
check "sources: numbered, read flags, a price, http links" ev "$A" '[s["n"] for s in src] == list(range(1, len(src)+1)) and any(s["read"] for s in src) and any(s.get("price") for s in src) and all(s["url"].startswith("http") for s in src)'
check "plan call: not streamed, photo in its last message, ~160 max tokens" mocklog 'P and has_img(P[-1]["messages"][-1]) and P[-1]["max_tokens"] <= 200 and "plan a web search" in txt(P[-1]["messages"][-1])'
check "answer request EXTENDS the plan request (byte-identical prefix)" mocklog 'prefix_ok(P[-1], S[-1])'
check "...then the plan reply, then the evidence message (no photo there)" mocklog 'S[-1]["messages"][-2]["role"]=="assistant" and "Atomic Redster G9 price" in S[-1]["messages"][-2]["content"] and not has_img(S[-1]["messages"][-1]) and "Web search results" in txt(S[-1]["messages"][-1]) and "[1]" in txt(S[-1]["messages"][-1])'
check "mock cache: answer reused the whole plan (full prefix)" mocklog 'K[-1]["full"]'
check "answer request: 'search is done' line and a grammar against repeating the plan" mocklog '"root ::=" in ((S[-1].get("extra") or {}).get("grammar") or "") and "The search is done" in txt(S[-1]["messages"][-1])'
check "evidence within the 0.8B budget (450 tokens)" mocklog 'len(txt(S[-1]["messages"][-1])) < 450*3.2 + 400'
check "server log: research line" grep -q "research: mode=pages" "$WORK/nano.err"

section "follow-up in the same chat: history re-sent byte for byte"
B="$WORK/b"; chat "$B" "{\"text\":\"which one is cheapest?\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$ACID\"}"
check "answered" ev "$B" 'text and not T("error")'
check "previous answer request is a prefix (plan exchange kept, photo on the plan)" mocklog 'prefix_ok(S[-2], S[-1]) and has_img(S[-1]["messages"][-5]) and not has_img(S[-1]["messages"][-3])'
check "mock cache: full prefix reuse" mocklog 'K[-1]["full"]'
check "no new plan call without Search" mocklog 'len(P) == 1'

section "deictic follow-up with Search: text-only plan call"
C="$WORK/c"; chat "$C" "{\"text\":\"any reviews of those?\",\"model\":\"qwen3.5-0.8b\",\"chat_id\":\"$ACID\",\"search\":true}"
check "plan call without a photo" mocklog 'len(P) == 2 and not any(has_img(m) for m in P[-1]["messages"][-1:])'
check "plan request extends the cached chat" mocklog 'prefix_ok(S[-2], P[-1])'
check "answer extends the plan" mocklog 'prefix_ok(P[-1], S[-1]) and K[-1]["full"]'
check "sources sent" ev "$C" 'src and text'

section "plain keyword search: no plan call (code-built queries)"
D="$WORK/d"; chat "$D" '{"text":"atomic redster g9 review","model":"lfm2.5-vl-450m","search":true}'
check "planned by code, no model plan call" ev "$D" '"planning" not in stages and T("research")[0]["source"] == "code"'
check "no non-streamed request" mocklog 'len(P) == 2'
check "evidence in the only user message (LFM budget)" mocklog '"Web search results" in txt(S[-1]["messages"][-1]) and len(txt(S[-1]["messages"][-1])) < 600*3.2 + 400'

section "pasted link, Search off: the page is read"
E="$WORK/e"; chat "$E" "{\"text\":\"what does this say? $W2/article\",\"model\":\"lfm2.5-vl-450m\"}"
check "reading event for the link's site" ev "$E" '"reading" in stages and src and src[0]["link"] and src[0]["read"]'
check "linked page in the prompt" mocklog '"Linked page" in txt(S[-1]["messages"][-1]) and "holds an edge on ice" in txt(S[-1]["messages"][-1])'
F="$WORK/f"; chat "$F" '{"text":"no links, no search","model":"lfm2.5-vl-450m"}'
check "no link, no Search: no research at all" ev "$F" 'not T("research") and not T("sources") and "search" not in phases'

section "page reloaded mid-research: progress comes back"
stop_all; PLAN_DELAY=4 start_all
G="$WORK/g"; chat "$G" "{\"text\":\"find these online\",\"model\":\"qwen3.5-0.8b\",\"image\":\"$IMG\",\"search\":true}" &
CHAT_PID=$!
for _ in $(seq 1 40); do GCID=$(cid_of "$G" 2>/dev/null); [ -n "$GCID" ] && break; sleep 0.1; done
sleep 1.5
curl -sS "$BASE/api/chats/$GCID" -o "$WORK/g-mid.json"
check "GET chat while planning: busy + research stage planning" js "$WORK/g-mid.json" 'd["busy"] and d["research"]["stage"] == "planning" and "plan" in d["status"].lower()'
check "GET chat while planning: the photo is already there" js "$WORK/g-mid.json" '(d.get("pending_photo") or "").startswith("api/photos/")'
wait $CHAT_PID
curl -sS "$BASE/api/chats/$GCID" -o "$WORK/g-end.json"
check "after it: not busy, answer saved" js "$WORK/g-end.json" 'not d["busy"] and d["messages"][-1]["role"] == "assistant"'

section "Stop during the plan call"
H="$WORK/h"; chat "$H" "{\"text\":\"where can I buy these?\",\"model\":\"qwen3.5-0.8b\",\"image\":\"$IMG\",\"search\":true}" &
CHAT_PID=$!
for _ in $(seq 1 40); do GEN=$($PY -c "import json; E=[json.loads(l) for l in open('$H') if l.strip()]; print(([e['gen'] for e in E if e.get('type')=='gen'] or [''])[0])" 2>/dev/null); [ -n "$GEN" ] && break; sleep 0.1; done
sleep 1
T0=$(date +%s)
curl -sS -X POST "$BASE/api/stop" -H 'Content-Type: application/json' --data-binary "{\"gen\":\"$GEN\"}" -o /dev/null
wait $CHAT_PID
T1=$(date +%s)
check "stopped quickly, nothing answered" ev "$H" 'done.get("stopped") and not text'
check "within 5 s of Stop" test $((T1 - T0)) -le 5
HCID=$(cid_of "$H")
check "the discarded turn left no photo behind" test -z "$(ls "$NANO_HOME/photos/${HCID##*/}" 2>/dev/null)"

section "plan reply is junk: code queries; LFM answers in a fresh request (it repeats plans)"
stop_all; MOCK_PLAN_REPLY="I can't do JSON" start_all
I="$WORK/i"; chat "$I" "{\"text\":\"where can I buy these Atomic Redster G9 skis?\",\"model\":\"lfm2.5-vl-450m\",\"image\":\"$IMG\",\"search\":true}"
check "planned by code after a bad plan reply" ev "$I" '[e for e in T("research") if e["stage"]=="planned"][0]["source"] == "code" and src'
check "LFM answer: fresh text-only request, no plan exchange, no grammar" mocklog 'not prefix_ok(P[-1], S[-1]) and not any(has_img(m) for m in S[-1]["messages"]) and not any(m["role"] == "assistant" and "queries" in txt(m) for m in S[-1]["messages"]) and "Web search results" in txt(S[-1]["messages"][-1]) and not (S[-1].get("extra") or {}).get("grammar")'

section "no internet: research falls back cleanly"
stop_all
MOCK_PORT=$MOCK_PORT MOCK_LOAD_DELAY=1 MOCK_WPS=40 $PY "$APP/tests/mock_llama_research.py" 2>>"$WORK/mock.err" &
MOCK_PID=$!
wait_http "http://127.0.0.1:$MOCK_PORT/health"
env https_proxy=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 \
  LLAMA_URL="http://127.0.0.1:$MOCK_PORT" NANO_PORT=$NANO_PORT $NANO_PY "$APP/nano_chat.py" 2>>"$WORK/nano.err" &
NANO_PID=$!
wait_http "$BASE/api/memory"
J="$WORK/j"; chat "$J" '{"text":"latest news about skis","model":"lfm2.5-vl-450m","search":true}'
check "notice, then a normal answer" ev "$J" 'T("notice") and "Web search didn\x27t work" in T("notice")[0]["text"] and text and not T("error")'

echo
echo "passed: $PASS   failed: $FAIL"
[ "$FAIL" = 0 ]
