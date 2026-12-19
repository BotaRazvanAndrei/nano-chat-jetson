#!/usr/bin/env bash
# 04-models.sh - download the models of this board's profile and test them
# (docs/SETUP.md step 6). On a Jetson Nano 2GB (profile 2gb):
#
#   ~/models/
#     qwen3.5-0.8b/            Qwen3.5-0.8B-Q4_K_M.gguf + mmproj-F16.gguf
#     lfm2.5-vl-450m/          LFM2.5-VL-450M-Q4_K_M.gguf + mmproj-LFM2.5-VL-450m-Q8_0.gguf
#     qwen3.5-2b-text.gguf
#
# Bigger boards get more models (./profile.sh shows the list; MODELS in
# nano-chat.conf changes it). Downloads resume after an interruption (.part
# files) and are checked for size and SHA-256. Files are pinned to a Hugging Face
# commit, so they cannot change under us. Then each model gets one question
# through the llama-server router (the running service if there is one, else a
# temporary router with the same settings) and the speed is printed and saved
# to ~/models/speeds.txt.
#
# Run as your normal user:  ./04-models.sh      Safe to re-run.
#   ./04-models.sh --dry-run    list the downloads, change nothing
#
# Options (environment variables):
#   SKIP_SMOKE=1      only download
#   SMOKE_IMAGE=0     skip the extra photo test of the photo models
#   VERIFY_SHA256=0   skip the SHA-256 check after a download
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

SKIP_SMOKE="${SKIP_SMOKE:-0}"
SMOKE_IMAGE="${SMOKE_IMAGE:-1}"
VERIFY_SHA256="${VERIFY_SHA256:-1}"
SPEEDS_FILE="$MODELS_DIR/speeds.txt"
SMOKE_QUESTION="In one sentence: why is the sky blue?"
SMOKE_TIMEOUT=900    # seconds per request; the first one also loads the model

# DOWNLOADS (from board.sh): path under MODELS_DIR | HF repo | commit | file in repo | bytes | sha256
total_bytes=0
for entry in "${DOWNLOADS[@]}"; do
    IFS='|' read -r _rel _repo _rev _file bytes _sha <<<"$entry"
    total_bytes=$((total_bytes + bytes))
done

if [ "$DRY_RUN" = 1 ]; then
    step "Dry run: models for profile $PROFILE into $MODELS_DIR ($(human_gb "$total_bytes") in total)"
    for entry in "${DOWNLOADS[@]}"; do
        IFS='|' read -r rel repo rev file bytes _sha <<<"$entry"
        printf '    %-52s %9s  https://huggingface.co/%s/resolve/%s/%s\n' "$rel" "$(human_gb "$bytes")" "$repo" "$rev" "$file"
    done
    info "router names: ${MODEL_NAMES[*]}"
    info "photo models: ${PHOTO_MODELS[*]+${PHOTO_MODELS[*]}}"
    exit 0
fi

require_normal_user
require_jetson
single_instance
command -v curl >/dev/null 2>&1 || die "curl is missing: run ./02-system.sh first."
command -v python3 >/dev/null 2>&1 || die "python3 is missing."
mkdir -p "$MODELS_DIR"

# ---------------------------------------------------------------------------
step "Disk space"
need=0
for entry in "${DOWNLOADS[@]}"; do
    IFS='|' read -r rel _repo _rev _file bytes _sha <<<"$entry"
    have="$(file_size "$MODELS_DIR/$rel")"
    [ "$have" -eq "$bytes" ] || need=$((need + bytes - $(file_size "$MODELS_DIR/$rel.part")))
done
avail="$(free_bytes_in "$MODELS_DIR")"
if [ "$need" -gt 0 ] && [ "$avail" -lt $((need + 1000000000)) ]; then
    die "Need $(human_gb "$need") (+1 GB margin) in $MODELS_DIR, have $(human_gb "$avail")."
fi
ok "to download: $(human_gb "$need"), free: $(human_gb "$avail")"

# ---------------------------------------------------------------------------
download() {
    local rel="$1" repo="$2" rev="$3" file="$4" bytes="$5" sha="$6"
    local dest="$MODELS_DIR/$rel" part="$MODELS_DIR/$rel.part"
    local url="https://huggingface.co/${repo}/resolve/${rev}/${file}"
    local have attempt rc got

    mkdir -p "$(dirname "$dest")"
    if [ -f "$dest" ]; then
        if [ "$(file_size "$dest")" -eq "$bytes" ]; then
            ok "$rel ($(human_gb "$bytes")) already there"
            return 0
        fi
        warn "$rel has the wrong size; downloading it again"
        rm -f "$dest"
    fi

    info "$rel <- $repo/$file"
    for attempt in 1 2 3 4 5 6 7 8; do
        have="$(file_size "$part")"
        if [ "$have" -eq "$bytes" ]; then
            break
        elif [ "$have" -gt "$bytes" ]; then
            rm -f "$part"
        fi
        # .part never ends in .gguf, so the router never picks up a half file.
        rc=0
        curl -fL --connect-timeout 30 --retry 3 --retry-delay 10 \
            --speed-limit 1024 --speed-time 120 -C - -o "$part" "$url" || rc=$?
        if [ "$rc" -eq 33 ] || [ "$rc" -eq 36 ]; then
            warn "server refused to resume; starting this file over"
            rm -f "$part"
        elif [ "$rc" -ne 0 ]; then
            warn "download interrupted (curl exit $rc), attempt $attempt of 8; resuming in 10 s"
            sleep 10
        fi
    done

    have="$(file_size "$part")"
    [ "$have" -eq "$bytes" ] || die "$rel: got $have bytes, expected $bytes. Run the script again to resume."
    if [ "$VERIFY_SHA256" = "1" ]; then
        info "checking SHA-256..."
        got="$(sha256sum "$part" | awk '{ print $1 }')"
        if [ "$got" != "$sha" ]; then
            rm -f "$part"
            die "$rel: SHA-256 mismatch (got $got). The partial file was deleted; run the script again."
        fi
    fi
    mv "$part" "$dest"
    ok "$rel ($(human_gb "$bytes"))"
}

step "Download models into $MODELS_DIR ($(human_gb "$total_bytes") in total, profile $PROFILE)"
warn_if_not_in_tmux
for entry in "${DOWNLOADS[@]}"; do
    IFS='|' read -r rel repo rev file bytes sha <<<"$entry"
    download "$rel" "$repo" "$rev" "$file" "$bytes" "$sha"
done

# Anything else in ~/models also shows up as a model in the router.
extra=""
while IFS= read -r f; do
    [ -n "$f" ] || continue
    rel="${f#"$MODELS_DIR"/}"
    mine=0
    for entry in "${DOWNLOADS[@]}"; do
        if [ "${entry%%|*}" = "$rel" ]; then mine=1; fi
    done
    [ "$mine" = 1 ] || extra="$extra $rel"
done <<<"$(find "$MODELS_DIR" -maxdepth 2 -name '*.gguf' 2>/dev/null || true)"
if [ -n "$extra" ]; then
    warn "Other .gguf files in $MODELS_DIR (the router lists these too):"
    printf '      %s\n' $extra >&2
fi

if [ "$SKIP_SMOKE" = "1" ]; then
    printf '\nDownloads done (SKIP_SMOKE=1, no test). Next: ./05-services.sh\n'
    exit 0
fi

# ---------------------------------------------------------------------------
step "Router for the smoke test"
[ -x "$LLAMA_BIN" ] || die "$LLAMA_BIN not found: run ./03-build-llama.sh first."
TEMP_ROUTER_PID=""
ROUTER_LOG="$MODELS_DIR/.smoke-router.log"

stop_temp_router() {
    [ -n "$TEMP_ROUTER_PID" ] || return 0
    info "Stopping the temporary router (pid $TEMP_ROUTER_PID)"
    kill -TERM "$TEMP_ROUTER_PID" 2>/dev/null || true
    local i
    for i in $(seq 1 30); do
        pid_alive "$TEMP_ROUTER_PID" || break
        sleep 1
    done
    # It was started with setsid: this also reaches model processes it left behind.
    kill -KILL -- "-$TEMP_ROUTER_PID" 2>/dev/null || true
    wait "$TEMP_ROUTER_PID" 2>/dev/null || true
    TEMP_ROUTER_PID=""
}

if [ "$(http_code "$LLAMA_URL/health")" = "200" ]; then
    ok "a llama-server already answers on $LLAMA_URL (probably llama-server.service); using it"
else
    code="$(http_code "$LLAMA_URL/")"
    [ "$code" = "000" ] || die "Port $LLAMA_PORT is busy with something that is not a healthy llama-server (HTTP $code)."
    # GPU_LAYERS=read: the service's settings, with the preset file written here (05 installs it).
    smoke_args=("${LLAMA_ROUTER_ARGS[@]}")
    smoke_env=()
    if [ "$GPU_MODE" = read ]; then
        nc_models_preset >"$MODELS_DIR/.smoke-preset.ini"
        for i in "${!smoke_args[@]}"; do
            [ "${smoke_args[$i]}" != "$LLAMA_PRESET_FILE" ] || smoke_args[$i]="$MODELS_DIR/.smoke-preset.ini"
        done
        smoke_env=(GGML_CUDA_NO_PINNED=1)
    fi
    info "Starting a temporary router: ${smoke_env[*]+${smoke_env[*]} }$LLAMA_BIN ${smoke_args[*]}"
    setsid env ${smoke_env[@]+"${smoke_env[@]}"} "$LLAMA_BIN" "${smoke_args[@]}" >"$ROUTER_LOG" 2>&1 </dev/null 9>&- &
    TEMP_ROUTER_PID=$!
    add_cleanup stop_temp_router
    started=0
    for i in $(seq 1 60); do
        if [ "$(http_code "$LLAMA_URL/health")" = "200" ]; then
            started=1
            break
        fi
        pid_alive "$TEMP_ROUTER_PID" || break
        sleep 1
    done
    if [ "$started" -ne 1 ]; then
        tail -n 40 "$ROUTER_LOG" >&2 || true
        die "The router did not start (log: $ROUTER_LOG)."
    fi
    ok "temporary router up (log: $ROUTER_LOG)"
fi

ids="$(router_model_ids reload || true)"
for name in "${MODEL_NAMES[@]}"; do
    if grep -qxF "$name" <<<"$ids"; then
        ok "router lists $name"
    else
        die "Router does not list '$name'. It lists: $(echo $ids). Check the folder layout in $MODELS_DIR."
    fi
done

# ---------------------------------------------------------------------------
WORK="$(mktemp -d)"
add_cleanup "rm -rf '$WORK'"

# A 256x256 PNG, left half red and right half blue (Python standard library only).
python3 - "$WORK/test.png" <<'PY'
import struct, sys, zlib
w = h = 256
row = b"\x00" + b"\xff\x00\x00" * (w // 2) + b"\x00\x00\xff" * (w - w // 2)
def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
       + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b""))
open(sys.argv[1], "wb").write(png)
PY

# smoke MODEL "question" [image.png] -> prints one result line, returns non-zero on failure
smoke() {
    local model="$1" question="$2" image="${3:-}"
    local req="$WORK/req.json" resp="$WORK/resp.json" secs
    python3 - "$model" "$question" "$image" >"$req" <<'PY'
import base64, json, sys
model, question, image = sys.argv[1], sys.argv[2], sys.argv[3]
content = question
if image:
    data = base64.b64encode(open(image, "rb").read()).decode("ascii")
    content = [{"type": "text", "text": question},
               {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}}]
print(json.dumps({"model": model, "messages": [{"role": "user", "content": content}],
                  "max_tokens": 80, "temperature": 0.3, "stream": False}))
PY
    secs="$(curl -sS -o "$resp" -w '%{time_total}' --max-time "$SMOKE_TIMEOUT" \
        -H 'Content-Type: application/json' --data-binary "@$req" \
        "$LLAMA_URL/v1/chat/completions" 2>"$WORK/curl.err")" || {
        printf '%-16s FAILED: %s\n' "$model" "$(cat "$WORK/curl.err")"
        return 1
    }
    python3 - "$resp" "$secs" "$model" <<'PY'
import io, json, sys
path, secs, model = sys.argv[1], float(sys.argv[2]), sys.argv[3]
raw = io.open(path, encoding="utf-8", errors="replace").read()
try:
    d = json.loads(raw)
except Exception:
    print("%-16s FAILED: not JSON: %s" % (model, raw[:300].replace("\n", " "))); sys.exit(1)
if "error" in d or not d.get("choices"):
    print("%-16s FAILED: %s" % (model, json.dumps(d.get("error", d))[:300])); sys.exit(1)
text = (d["choices"][0].get("message", {}).get("content") or "").strip().replace("\n", " ")
t = d.get("timings", {})
gen = float(t.get("predicted_per_second") or 0)
pp = float(t.get("prompt_per_second") or 0)
print("%-16s %6.1f s total | prompt %6.1f tok/s | gen %5.2f tok/s (~%.1f words/s) | %s"
      % (model, secs, pp, gen, gen * 0.75, text[:110]))
sys.exit(0 if text else 1)
PY
}

step "Smoke test: one question per model (first answer includes loading the model)"
info "Question: $SMOKE_QUESTION"
results="$WORK/results.txt"
: >"$results"
failed=0
for name in "${MODEL_NAMES[@]}"; do
    if line="$(smoke "$name" "$SMOKE_QUESTION")"; then
        printf '    %s\n' "$line"
    else
        printf '    %s\n' "$line"
        failed=1
    fi
    printf '%s\n' "$line" >>"$results"
done

if [ "$SMOKE_IMAGE" = "1" ]; then
    step "Photo test (extra, does not fail the phase): 256x256 image, red left, blue right"
    for name in ${PHOTO_MODELS[@]+"${PHOTO_MODELS[@]}"}; do
        if line="$(smoke "$name" "Which two colors are in this picture? Answer in a few words." "$WORK/test.png")"; then
            printf '    %s\n' "$line"
        else
            printf '    %s\n' "$line"
            warn "photo test failed for $name"
        fi
        printf 'photo: %s\n' "$line" >>"$results"
    done
fi

{
    printf '\n# %s  llama.cpp %s\n' "$(date '+%Y-%m-%d %H:%M')" "$(first_line "$LLAMA_BIN" --version)"
    cat "$results"
} >>"$SPEEDS_FILE"

# ---------------------------------------------------------------------------
step "Done when: all ${#MODEL_NAMES[@]} models answer, real speeds recorded"
for name in "${MODEL_NAMES[@]}"; do
    if grep -q "^${name} .* s total" "$results"; then
        check_pass "$name answered"
    else
        check_fail "$name did not answer"
    fi
done
info "Speeds saved to $SPEEDS_FILE (docs/MODELS.md has the numbers of other boards)."
if [ "$failed" -ne 0 ] || [ "$CHECK_FAILED" -ne 0 ]; then
    [ -z "$TEMP_ROUTER_PID" ] || info "Router log: $ROUTER_LOG"
    die "This step is not complete (see above)."
fi
printf '\nModels done. Next: ./05-services.sh\n'
