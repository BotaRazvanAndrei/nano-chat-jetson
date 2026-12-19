#!/usr/bin/env bash
# 05-services.sh - run everything as services on boot (docs/SETUP.md step 8).
#
#   llama-server.service   llama.cpp router on 127.0.0.1:LLAMA_PORT (settings: ./profile.sh)
#                          with GPU_LAYERS=read also /usr/local/share/nano-chat/models-preset.ini
#   nano-chat.service     python3 ~/nano-chat/nano_chat.py on 0.0.0.0:NANO_PORT
#   nano-compact.timer     python3 ~/nano-chat/compact.py every night at 03:00
#
# All three run as the user who runs this script (not root). The unit files
# come from ./systemd/*.in with your user name, home folder and the profile's
# settings filled in. The app must already be in ~/nano-chat/ (scripts/deploy.sh
# on your computer).
#
# Run as your normal user:  ./05-services.sh      Safe to re-run: unchanged
# units are left alone, changed ones are reinstalled and restarted. Run it again
# after changing nano-chat.conf.
#   ./05-services.sh --dry-run    print the unit files it would install, change nothing
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

UNIT_SRC="$SCRIPT_DIR/systemd"
UNIT_DST="/etc/systemd/system"
UNITS=(llama-server.service.in nano-chat.service.in nano-compact.service.in nano-compact.timer)

if [ "$DRY_RUN" = 1 ]; then
    WORK="$(mktemp -d)"
    add_cleanup "rm -rf '$WORK'"
    for u in "${UNITS[@]}"; do
        [ -f "$UNIT_SRC/$u" ] || die "Missing $UNIT_SRC/$u"
        name="$(basename "$u" .in)"
        render_unit "$UNIT_SRC/$u" "$WORK/$name"
        printf '\n===== %s/%s (profile %s, llama-server build: %s) =====\n' "$UNIT_DST" "$name" "$PROFILE" "$LLAMA_BUILD_KIND"
        cat "$WORK/$name"
    done
    if [ "$GPU_MODE" = read ]; then
        printf '\n===== %s (GPU_LAYERS=read) =====\n' "$LLAMA_PRESET_FILE"
        nc_models_preset
    fi
    exit 0
fi

require_normal_user
require_jetson
single_instance
sudo_init

# ---------------------------------------------------------------------------
step "Prerequisites"
[ -x "$LLAMA_BIN" ] || die "$LLAMA_BIN not found: run ./03-build-llama.sh first."
ok "$(first_line "$LLAMA_BIN" --version)"
ensure_packages python3 git curl
ok "$(first_line python3 --version), $(first_line git --version)"

missing_models=""
for entry in "${DOWNLOADS[@]}"; do
    f="${entry%%|*}"
    [ -f "$MODELS_DIR/$f" ] || missing_models="$missing_models $f"
done
if [ -n "$missing_models" ]; then
    warn "Missing in $MODELS_DIR:$missing_models (run ./04-models.sh)"
else
    ok "models present in $MODELS_DIR"
fi
case "$GPU_MODE" in
    layers) ok "llama-server is a CUDA build: --n-gpu-layers $GPU_LAYERS_EFFECTIVE" ;;
    read)   ok "llama-server is a CUDA build: the GPU reads prompts for ${GPU_READ_NAMES[*]+${GPU_READ_NAMES[*]}} (layers stay in RAM)" ;;
    *)      [ "$LLAMA_BUILD_KIND" != cuda ] || ok "llama-server is a CUDA build, GPU not used (GPU_LAYERS=$GPU_LAYERS)" ;;
esac

APP_OK=1
for f in nano_chat.py compact.py recall.py; do
    if [ ! -f "$NANO_HOME/$f" ]; then
        warn "$NANO_HOME/$f is missing. On your computer run: scripts/deploy.sh $NC_USER@$(hostname).local"
        APP_OK=0
    fi
done
[ "$APP_OK" -eq 0 ] || ok "app present in $NANO_HOME"
mkdir -p "$NANO_HOME/memory"   # never emptied or overwritten here

# ---------------------------------------------------------------------------
step "Install systemd units (User=$NC_USER)"
WORK="$(mktemp -d)"
add_cleanup "rm -rf '$WORK'"

CHANGED=" "
for u in "${UNITS[@]}"; do
    src="$UNIT_SRC/$u"
    [ -f "$src" ] || die "Missing $src (copy the whole jetson/ folder)."
    name="$(basename "$src" .in)"
    render_unit "$src" "$WORK/$name"
    if cmp -s "$WORK/$name" "$UNIT_DST/$name"; then
        ok "$name unchanged"
    else
        sudo install -m 0644 "$WORK/$name" "$UNIT_DST/$name"
        CHANGED="$CHANGED$name "
        ok "$name installed"
    fi
done
# The per-model settings of GPU_LAYERS=read. The router reads them when it starts, so a
# change restarts llama-server.service like a changed unit does.
if [ "$GPU_MODE" = read ]; then
    nc_models_preset >"$WORK/models-preset.ini"
    if cmp -s "$WORK/models-preset.ini" "$LLAMA_PRESET_FILE"; then
        ok "$LLAMA_PRESET_FILE unchanged"
    else
        sudo install -D -m 0644 "$WORK/models-preset.ini" "$LLAMA_PRESET_FILE"
        CHANGED="${CHANGED}llama-server.service "
        ok "$LLAMA_PRESET_FILE installed (GPU reads prompts for ${GPU_READ_NAMES[*]+${GPU_READ_NAMES[*]}})"
    fi
elif [ -e "$LLAMA_PRESET_FILE" ]; then
    sudo rm -f "$LLAMA_PRESET_FILE"
    ok "$LLAMA_PRESET_FILE removed (GPU_LAYERS is not read)"
fi
sudo systemctl daemon-reload

# start_unit NAME: start it, or restart it if its unit file just changed
start_unit() {
    if [[ "$CHANGED" == *" $1 "* ]] && systemctl is-active --quiet "$1"; then
        sudo systemctl restart "$1"
        info "restarted $1"
    elif ! systemctl is-active --quiet "$1"; then
        sudo systemctl start "$1"
        info "started $1"
    fi
}

step "Enable and start"
sudo systemctl enable llama-server.service nano-compact.timer
start_unit llama-server.service
start_unit nano-compact.timer
ok "llama-server.service and nano-compact.timer enabled"
if [ "$APP_OK" -eq 1 ]; then
    sudo systemctl enable nano-chat.service
    start_unit nano-chat.service
    ok "nano-chat.service enabled"
else
    warn "nano-chat.service installed but not started: the app is missing."
fi

# ---------------------------------------------------------------------------
step "Done when: chatting, photos and web search work from the phone"
for unit in llama-server.service nano-chat.service nano-compact.service; do
    u="$(systemctl show -p User --value "$unit" 2>/dev/null || true)"
    if [ "$u" = "$NC_USER" ]; then
        check_pass "$unit runs as $NC_USER"
    else
        check_fail "$unit runs as '${u:-root}', expected $NC_USER"
    fi
done

if systemctl is-active --quiet llama-server.service && wait_for_http "$LLAMA_URL/health" 60; then
    check_pass "llama-server.service is up on $LLAMA_URL"
    ids="$(router_model_ids || true)"
    for name in "${MODEL_NAMES[@]}"; do
        if grep -qxF "$name" <<<"$ids"; then
            check_pass "router lists $name"
        else
            check_fail "router does not list $name (run ./04-models.sh)"
        fi
    done
else
    check_fail "llama-server.service is not answering: journalctl -u llama-server -n 50"
fi

if [ "$APP_OK" -eq 1 ] && systemctl is-active --quiet nano-chat.service \
        && wait_for_http "http://127.0.0.1:${NANO_PORT}/" 60; then
    check_pass "nano-chat.service answers on port $NANO_PORT"
else
    check_fail "nano-chat.service is not answering on port $NANO_PORT: journalctl -u nano-chat -n 50"
fi

if systemctl is-active --quiet nano-compact.timer; then
    next="$(systemctl show -p NextElapseUSecRealtime --value nano-compact.timer 2>/dev/null || true)"
    check_pass "nano-compact.timer active, next run: ${next:-see systemctl list-timers}"
else
    check_fail "nano-compact.timer is not active"
fi

ip_addr="$(hostname -I 2>/dev/null | awk '{ print $1 }' || true)"
cat <<EOF

    Now check by hand, from the phone on the home Wi-Fi:
      http://$(hostname).local:${NANO_PORT}   (or http://${ip_addr:-<jetson-ip>}:${NANO_PORT})
      [ ] a chat answers            [ ] a photo is described
      [ ] web search shows sources  [ ] the model picker switches models
    Logs: journalctl -u nano-chat -f    journalctl -u llama-server -f
    Compaction by hand: sudo systemctl start nano-compact.service; journalctl -u nano-compact -f
EOF

if [ "$CHECK_FAILED" -ne 0 ]; then
    die "This step is not complete (see [FAIL] above)."
fi
printf '\nServices are up (profile %s).\n' "$PROFILE"
