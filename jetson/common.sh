# shellcheck shell=bash
# common.sh - settings and helpers shared by 02..06 and profile.sh. Sourced, not run.
#
# The settings themselves (models, context size, threads, ports, ...) come from the
# board profile and nano-chat.conf: see board.sh and nano-chat.conf.example.
# Contract with the chat app (app/nano_chat.py, app/compact.py): the systemd units
# pass LLAMA_URL, NANO_PORT, NANO_HOME and the NANO_* model settings to it.

# Python 3.6 falls back to ASCII when the SSH session has no UTF-8 locale.
export PYTHONIOENCODING=utf-8
# Parsing below needs "1.5", not "1,5", whatever locale the first-boot wizard chose.
export LC_NUMERIC=C

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
step() { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
ok()   { printf '    OK: %s\n' "$*"; }
warn() { printf '    WARNING: %s\n' "$*" >&2; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# Done-when checklist helpers. check_fail makes the script exit non-zero.
CHECK_FAILED=0
check_pass() { printf '    [PASS] %s\n' "$*"; }
check_warn() { printf '    [WARN] %s\n' "$*"; }
check_fail() { printf '    [FAIL] %s\n' "$*"; CHECK_FAILED=1; }

# ---------------------------------------------------------------------------
# Errors and cleanup
# ---------------------------------------------------------------------------
set -o errtrace
_on_err() {
    # Failures inside $(...) are reported by the parent, if it does not handle them.
    [ "${BASH_SUBSHELL:-0}" -eq 0 ] || return 0
    printf '\nERROR: command failed (line %s): %s\n' "$1" "$2" >&2
    printf 'Fix the cause above and run the script again; it is safe to re-run.\n' >&2
}
trap '_on_err "$LINENO" "$BASH_COMMAND"' ERR

_CLEANUP=()
add_cleanup() { _CLEANUP+=("$1"); }
_run_cleanup() {
    local c
    for c in ${_CLEANUP[@]+"${_CLEANUP[@]}"}; do
        eval "$c" || true
    done
}
trap _run_cleanup EXIT
# Turn Ctrl-C, kill and a dropped SSH session into a normal exit, so cleanup runs.
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# ---------------------------------------------------------------------------
# Preconditions
# ---------------------------------------------------------------------------
require_normal_user() {
    if [ "$(id -u)" -eq 0 ]; then
        die "Run this as your normal user, not as root or with sudo. It calls sudo itself."
    fi
    command -v sudo >/dev/null 2>&1 || die "sudo is not installed."
    case "$HOME" in
        *" "*) die "Your home folder path contains a space ($HOME); the systemd units do not support that." ;;
    esac
}

# Refuse to run twice at the same time (e.g. a second SSH window).
single_instance() {
    command -v flock >/dev/null 2>&1 || return 0
    exec 9>"/tmp/nano-chat-$(basename "$0").lock"
    flock -n 9 || die "$(basename "$0") is already running (in another SSH window or tmux pane?)."
}

require_jetson() {
    [ "$(uname -m)" = "aarch64" ] || die "This must run on the Jetson (aarch64), not on $(uname -m). For a dry run on another computer, see ./profile.sh --help."
    if [ "$IS_JETSON" != 1 ]; then
        warn "/etc/nv_tegra_release not found or not readable: is this really a Jetson?"
        return 0
    fi
    case "$L4T_MAJOR" in
        32|35|36) : ;;
        *) warn "L4T R${L4T_VERSION} (JetPack ${JETPACK:-?}) is not one this project knows (R32, R35, R36). Trying anyway." ;;
    esac
}

# Ask for the sudo password once. With "keepalive", refresh the sudo timestamp
# in the background so a long build does not stop at a password prompt.
sudo_init() {
    info "sudo may ask for your password once."
    sudo -v || die "sudo failed."
    if [ "${1:-}" = "keepalive" ]; then
        ( while kill -0 "$$" 2>/dev/null; do sudo -n true 2>/dev/null || exit 0; sleep 50; done ) &
        add_cleanup "kill $! 2>/dev/null"
    fi
}

warn_if_not_in_tmux() {
    if [ -z "${TMUX:-}" ] && [ -z "${STY:-}" ] && [ -n "${SSH_CONNECTION:-}" ]; then
        warn "You are not inside tmux/screen. If the SSH connection drops, this step stops."
        warn "Safer: press Ctrl-C, run 'tmux', then run this script again inside it."
        sleep 5
    fi
}

# ---------------------------------------------------------------------------
# apt (Ubuntu 18.04 apt has no lock timeout option, so wait by hand)
# ---------------------------------------------------------------------------
wait_for_apt() {
    command -v fuser >/dev/null 2>&1 || return 0
    local n=0
    while sudo fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1; do
        if [ "$n" -eq 0 ]; then
            info "Another apt/dpkg process is running (often the automatic daily update). Waiting..."
        fi
        n=$((n + 1))
        [ "$n" -le 180 ] || die "apt is still busy after 30 minutes."
        sleep 10
    done
}

apt_get() {
    local i
    for i in 1 2 3; do
        wait_for_apt
        if sudo env DEBIAN_FRONTEND=noninteractive apt-get "$@"; then
            return 0
        fi
        warn "apt-get $1 failed (attempt $i of 3)."
        sleep 15
    done
    return 1
}

pkg_installed() {
    local s
    s="$(dpkg-query -W -f='${Status}' "$1" 2>/dev/null || true)"
    [ "$s" = "install ok installed" ]
}

# Install the packages that are missing; skip apt entirely if none are.
ensure_packages() {
    local missing=() p
    for p in "$@"; do
        pkg_installed "$p" || missing+=("$p")
    done
    if [ "${#missing[@]}" -eq 0 ]; then
        ok "already installed: $*"
        return 0
    fi
    info "Installing: ${missing[*]}"
    apt_get update || warn "apt-get update reported errors (see above); trying the install anyway."
    apt_get install -y --no-install-recommends "${missing[@]}" || die "Could not install: ${missing[*]}"
}

# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------
mem_available_mb() { awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo; }
swap_total_mb()    { awk '/^SwapTotal:/    { print int($2 / 1024) }' /proc/meminfo; }

# Is this file/device an active swap area? (reads /proc/swaps, no pipes)
swap_is_active() { awk -v f="$1" '$1 == f { found = 1 } END { exit !found }' /proc/swaps; }

file_size() { stat -c %s "$1" 2>/dev/null || echo 0; }

free_bytes_in() { df -P -B1 "$1" | awk 'NR == 2 { print $4 }'; }

human_gb() { awk -v b="$1" 'BEGIN { printf "%.2f GB", b / 1e9 }'; }

# First line of a command's output, without the SIGPIPE trap of "cmd | head -1".
first_line() {
    local out
    out="$("$@" 2>&1 || true)"
    printf '%s\n' "${out%%$'\n'*}"
}

# HTTP status code of a GET, "000" if nothing answers.
http_code() { curl -s -o /dev/null -w '%{http_code}' --max-time "${2:-5}" "$1" 2>/dev/null || true; }

# Wait until a URL answers with 2xx/3xx. Usage: wait_for_http URL SECONDS
wait_for_http() {
    local url="$1" secs="$2" i code
    for ((i = 0; i < secs; i++)); do
        code="$(http_code "$url" 3)"
        case "$code" in 2??|3??) return 0 ;; esac
        sleep 1
    done
    return 1
}

# Model ids the router lists at /v1/models, one per line.
# With "reload", the router first rescans ~/models (finds newly downloaded models).
router_model_ids() {
    local body query=""
    [ "${1:-}" = "reload" ] && query="?reload=1"
    body="$(curl -sf --max-time 30 "${LLAMA_URL}/v1/models${query}" 2>/dev/null)" || return 1
    printf '%s' "$body" | python3 -c '
import json, sys
for m in json.load(sys.stdin).get("data", []):
    print(m.get("id", ""))
'
}

# Is the process alive (and not a zombie)?
pid_alive() {
    local st
    [ -r "/proc/$1/stat" ] || return 1
    st="$(sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f1 || true)"
    [ -n "$st" ] && [ "$st" != "Z" ]
}

# ---------------------------------------------------------------------------
# systemd unit templates: render TEMPLATE OUTPUT (fills the @...@ values)
# ---------------------------------------------------------------------------
render_unit() {
    local s
    s="$(cat "$1")"
    s="${s//@USER@/$NC_USER}"
    s="${s//@GROUP@/$NC_GROUP}"
    s="${s//@HOME@/$NC_HOME}"
    s="${s//@NANO_HOME@/$NANO_HOME}"
    s="${s//@NANO_PORT@/$NANO_PORT}"
    s="${s//@LLAMA_URL@/$LLAMA_URL}"
    s="${s//@LLAMA_BIN@/$LLAMA_BIN}"
    s="${s//@LLAMA_ARGS@/${LLAMA_ROUTER_ARGS[*]}}"
    s="${s//@LLAMA_ENVIRONMENT@/$LLAMA_ENVIRONMENT}"
    s="${s//@MODELS_DIR@/$MODELS_DIR}"
    s="${s//@CTX_SIZE@/$CTX_SIZE}"
    s="${s//@DEFAULT_MODEL@/$DEFAULT_MODEL}"
    s="${s//@COMPACT_MODEL@/$COMPACT_MODEL}"
    s="${s//@IMAGE_TOKENS@/$IMAGE_TOKENS}"
    s="${s//@MEMGUARD_MIN_MB@/$MEMGUARD_MIN_MB}"
    s="${s//@MEMGUARD_SEC@/$MEMGUARD_SEC}"
    s="${s//@MEMGUARD_REBOOT_AFTER@/$MEMGUARD_REBOOT_AFTER}"
    s="${s//@NETWATCH_TARGET@/$NETWATCH_TARGET}"
    s="${s//@NETWATCH_RESTART_AFTER@/$NETWATCH_RESTART_AFTER}"
    s="${s//@NETWATCH_REBOOT_AFTER@/$NETWATCH_REBOOT_AFTER}"
    s="${s//@NETWATCH_APP_AFTER@/$NETWATCH_APP_AFTER}"
    if [[ "$s" =~ @[A-Z_]+@ ]]; then
        die "Unfilled placeholder ${BASH_REMATCH[0]} in $1"
    fi
    printf '%s\n' "$s" >"$2"
}

# ---------------------------------------------------------------------------
# Board, config and profile (board.sh): sets MODEL_NAMES, DOWNLOADS,
# LLAMA_ROUTER_ARGS, CTX_SIZE, ... for the scripts that source this file.
# ---------------------------------------------------------------------------
LLAMA_BIN="/usr/local/bin/llama-server"
# shellcheck source=board.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/board.sh"
nc_setup
NANO_HOME="${NC_HOME}/nano-chat"
