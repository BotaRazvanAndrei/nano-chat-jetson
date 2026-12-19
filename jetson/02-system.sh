#!/usr/bin/env bash
# 02-system.sh - base system tuning (docs/SETUP.md step 4).
#
#   - boot to the text console (multi-user.target), not the desktop
#     (DISABLE_DESKTOP=1, the default on boards with less than 16 GB)
#   - max performance power mode: the MAXN mode of nvpmodel (mode 0 on the Nano)
#   - a swap file on the card/SSD (for compiling), below the stock zram swap in
#     priority: compressed RAM is used first, the card only as overflow
#   - switch off services a headless chat server does not need (TRIM_SERVICES=1)
#   - Wi-Fi power saving off (steadier SSH over a USB Wi-Fi dongle)
#
# Run as your normal user (it calls sudo):  ./02-system.sh
# Then reboot and run it again: the second run changes nothing and shows
# the "Done when" check with the real free memory. Safe to re-run.
#   ./02-system.sh --dry-run    show what it would do, change nothing
#
# Settings (nano-chat.conf or environment variables; defaults depend on the board,
# see ./profile.sh): DISABLE_DESKTOP, TRIM_SERVICES, POWER_MODE (max | keep | <id>),
# SWAP_GB, ZRAM (keep | off), WIFI_POWERSAVE (off | keep).
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

SWAPFILE="/swapfile"
SWAP_PRIO=1          # stock zram devices use priority 5, so zram stays first

BASE_PACKAGES=(curl ca-certificates git rsync tmux psmisc)

# Services a headless chat server does not need. Only those present and
# enabled are touched; re-enable any with: sudo systemctl enable --now NAME
UNNEEDED_UNITS=(
    nvargus-daemon.service                              # CSI camera daemon
    docker.service docker.socket containerd.service     # Docker, ships with JetPack
    whoopsie.service apport.service kerneloops.service  # crash reporting
    cups.service cups-browsed.service cups.socket cups.path  # printing
    ModemManager.service                                # 3G/4G modems
    bluetooth.service
)

if [ "$DRY_RUN" = 1 ]; then
    step "Dry run: what 02-system.sh would do on this board (profile $PROFILE)"
    info "packages: ${BASE_PACKAGES[*]}"
    if [ "$DISABLE_DESKTOP" = 1 ]; then
        info "desktop: boot to the text console (systemctl set-default multi-user.target)"
    else
        info "desktop: left as it is (DISABLE_DESKTOP=0)"
    fi
    case "$POWER_MODE" in
        max) info "power mode: the MAXN mode from /etc/nvpmodel.conf, if the board has one" ;;
        keep) info "power mode: left as it is" ;;
        *) info "power mode: nvpmodel -m $POWER_MODE" ;;
    esac
    info "swap file: $SWAPFILE, ${SWAP_GB} GiB, priority $SWAP_PRIO; zram: $ZRAM"
    if [ "$TRIM_SERVICES" = 1 ]; then
        info "switch off if enabled: ${UNNEEDED_UNITS[*]}"
    else
        info "services: left as they are (TRIM_SERVICES=0)"
    fi
    info "Wi-Fi power saving: $WIFI_POWERSAVE"
    info "done-when check: RAM available >= ${MIN_FREE_MB} MB after a reboot"
    exit 0
fi

REBOOT_NEEDED=0

require_normal_user
require_jetson
single_instance
sudo_init

# ---------------------------------------------------------------------------
step "Base packages"
ensure_packages "${BASE_PACKAGES[@]}"

# ---------------------------------------------------------------------------
step "Desktop: DISABLE_DESKTOP=$DISABLE_DESKTOP"
current_target="$(systemctl get-default)"
if [ "$DISABLE_DESKTOP" = 1 ]; then
    if [ "$current_target" = "multi-user.target" ]; then
        ok "default target is already multi-user.target (text console)"
    else
        info "default target was $current_target"
        sudo systemctl set-default multi-user.target
        ok "default target set to multi-user.target (undo: sudo systemctl set-default graphical.target)"
    fi
    if systemctl is-active --quiet graphical.target; then
        info "The desktop is still running in this boot; it goes away after a reboot."
        REBOOT_NEEDED=1
    fi
else
    ok "left as it is: default target $current_target"
fi

# ---------------------------------------------------------------------------
step "Power mode: POWER_MODE=$POWER_MODE"
if [ "$POWER_MODE" = keep ]; then
    info "left as it is"
elif command -v nvpmodel >/dev/null 2>&1; then
    q="$(sudo nvpmodel -q 2>/dev/null || true)"
    mode_id="$(printf '%s\n' "$q" | awk '/^[[:space:]]*[0-9]+[[:space:]]*$/ { m = $1 } END { print m }')"
    mode_name="$(printf '%s\n' "$q" | sed -n 's/^NV Power Mode:[[:space:]]*//p')"
    want_id="$POWER_MODE"
    if [ "$POWER_MODE" = max ]; then
        # The first mode named MAXN... (mode 0 on the Nano, Xavier AGX and most Orins;
        # MAXN_SUPER on an Orin Nano with the "super" configuration).
        conf="$(cat /var/lib/nvpmodel/conf_file_path 2>/dev/null || true)"
        [ -r "$conf" ] || conf=/etc/nvpmodel.conf
        want_id="$(sed -n 's/^<[[:space:]]*POWER_MODEL[[:space:]]*ID=\([0-9]*\)[[:space:]]*NAME=MAXN[^>]*>.*/\1/p' "$conf" 2>/dev/null | head -n 1 || true)"
        if [ -z "$want_id" ]; then
            info "This board has no MAXN mode; leaving mode ${mode_id:-?} (${mode_name:-unknown})."
            info "Modes: $(sed -n 's/^<[[:space:]]*POWER_MODEL[[:space:]]*ID=\([0-9]*\)[[:space:]]*NAME=\([^[:space:]>]*\).*/\1=\2/p' "$conf" 2>/dev/null | tr '\n' ' ')"
            info "Pick one with POWER_MODE=<id> in nano-chat.conf and run this again."
        fi
    fi
    if [ -n "$want_id" ]; then
        if [ "$mode_id" = "$want_id" ]; then
            ok "already in mode $want_id (${mode_name:-MAXN})"
        else
            info "current mode: ${mode_id:-unknown} ${mode_name}"
            # Some boards ask "reboot now?" when the mode needs one: answer no, the
            # reboot at the end of this phase applies it.
            printf 'no\n' | sudo nvpmodel -m "$want_id" || warn "nvpmodel -m $want_id failed"
            ok "mode $want_id set (it is kept across reboots; some modes apply after a reboot)"
        fi
    fi
else
    warn "nvpmodel not found; skipping (is this L4T?)"
fi

# ---------------------------------------------------------------------------
step "Swap file: $SWAPFILE, ${SWAP_GB} GiB"
want_bytes=$((SWAP_GB * 1024 * 1024 * 1024))
cur_bytes="$(file_size "$SWAPFILE")"
if [ "$cur_bytes" -eq "$want_bytes" ] && swap_is_active "$SWAPFILE"; then
    ok "$SWAPFILE is the right size and active"
else
    if [ "$cur_bytes" -ne "$want_bytes" ]; then
        avail="$(free_bytes_in /)"
        need=$((want_bytes - cur_bytes + 2 * 1024 * 1024 * 1024))
        if [ "$avail" -lt "$need" ]; then
            df -h /
            die "Not enough free space on / for the swap file (need $(human_gb "$need"), have $(human_gb "$avail")). Was the partition size set to the maximum in the first-boot wizard?"
        fi
        if swap_is_active "$SWAPFILE"; then
            info "Turning off the old $(human_gb "$cur_bytes") swap file (can take a minute)..."
            sudo swapoff "$SWAPFILE"
        fi
        sudo rm -f "$SWAPFILE"
        info "Allocating $(human_gb "$want_bytes")..."
        if ! sudo fallocate -l "$want_bytes" "$SWAPFILE"; then
            warn "fallocate failed; writing zeros with dd instead (slow)"
            sudo rm -f "$SWAPFILE"
            sudo dd if=/dev/zero of="$SWAPFILE" bs=1M count=$((SWAP_GB * 1024)) status=progress
        fi
    fi
    sudo chmod 600 "$SWAPFILE"
    sudo mkswap "$SWAPFILE" >/dev/null
    sudo swapon -p "$SWAP_PRIO" "$SWAPFILE"
    ok "$SWAPFILE created and active"
fi

# /etc/fstab: exactly one line for the swap file (replaces any older one,
# e.g. one written by the first-boot wizard).
fstab_tmp="$(mktemp)"
add_cleanup "rm -f '$fstab_tmp'"
awk -v f="$SWAPFILE" '$1 != f' /etc/fstab >"$fstab_tmp"
printf '%s none swap sw,pri=%s 0 0\n' "$SWAPFILE" "$SWAP_PRIO" >>"$fstab_tmp"
if cmp -s "$fstab_tmp" /etc/fstab; then
    ok "/etc/fstab already has the swap file"
else
    [ -e /etc/fstab.before-nano-chat ] || sudo cp /etc/fstab /etc/fstab.before-nano-chat
    sudo install -m 0644 "$fstab_tmp" /etc/fstab
    ok "/etc/fstab updated (backup: /etc/fstab.before-nano-chat)"
fi

# ---------------------------------------------------------------------------
step "zram (compressed swap in RAM, stock on JetPack): ZRAM=$ZRAM"
if systemctl cat nvzramconfig.service >/dev/null 2>&1; then
    if [ "$ZRAM" = "off" ]; then
        if [ "$(systemctl is-enabled nvzramconfig.service 2>/dev/null || true)" = "enabled" ]; then
            sudo systemctl disable nvzramconfig.service
        fi
        for dev in $(awk '$1 ~ /^\/dev\/zram/ { print $1 }' /proc/swaps); do
            info "swapoff $dev"
            sudo swapoff "$dev"
        done
        ok "zram swap disabled"
    else
        # It takes no RAM until something is swapped out, and compressing is far
        # faster than the SD card, so it is used first; the swap file is overflow.
        ok "kept (priority 5, before the swap file at priority $SWAP_PRIO)"
    fi
else
    info "nvzramconfig.service not present; nothing to do"
fi

# ---------------------------------------------------------------------------
step "Switch off services a headless server does not need: TRIM_SERVICES=$TRIM_SERVICES"
[ "$TRIM_SERVICES" = 1 ] || UNNEEDED_UNITS=()
for unit in ${UNNEEDED_UNITS[@]+"${UNNEEDED_UNITS[@]}"}; do
    state="$(systemctl is-enabled "$unit" 2>/dev/null || true)"
    if [ -z "$state" ]; then
        continue    # not installed
    fi
    if [ "$state" = "enabled" ]; then
        if sudo systemctl disable "$unit" >/dev/null 2>&1; then
            info "disabled $unit"
        else
            warn "could not disable $unit"
        fi
    fi
    if systemctl is-active --quiet "$unit"; then
        sudo systemctl stop "$unit" || warn "could not stop $unit"
        info "stopped $unit"
    fi
done
if [ "$TRIM_SERVICES" = 1 ]; then
    ok "done (avahi-daemon is kept: it makes $(hostname).local work)"
else
    info "left as they are"
fi

# ---------------------------------------------------------------------------
step "Wi-Fi power saving: WIFI_POWERSAVE=$WIFI_POWERSAVE"
nm_conf="/etc/NetworkManager/conf.d/zz-nano-chat-wifi-powersave.conf"  # zz: read after default-wifi-powersave-on.conf
if [ "$WIFI_POWERSAVE" = "off" ] && [ -d /etc/NetworkManager/conf.d ]; then
    nm_tmp="$(mktemp)"
    add_cleanup "rm -f '$nm_tmp'"
    printf '[connection]\n# 2 = disable. Written by nano-chat 02-system.sh\nwifi.powersave = 2\n' >"$nm_tmp"
    if cmp -s "$nm_tmp" "$nm_conf"; then
        ok "already off"
    else
        sudo install -m 0644 "$nm_tmp" "$nm_conf"
        ok "set to off; takes effect after the reboot (not restarting Wi-Fi under your SSH session)"
        REBOOT_NEEDED=1
    fi
else
    info "left unchanged"
fi

# ---------------------------------------------------------------------------
step "Memory and swap now"
free -h
echo
cat /proc/swaps

# ---------------------------------------------------------------------------
step "Done when: swap active, enough RAM free (desktop off if DISABLE_DESKTOP=1)"
if [ "$DISABLE_DESKTOP" = 0 ]; then
    check_pass "desktop kept (DISABLE_DESKTOP=0); default target $(systemctl get-default)"
elif [ "$(systemctl get-default)" = "multi-user.target" ]; then
    check_pass "boots to multi-user.target (no desktop)"
else
    check_fail "default target is $(systemctl get-default)"
fi
if swap_is_active "$SWAPFILE" && [ "$(file_size "$SWAPFILE")" -eq "$want_bytes" ]; then
    check_pass "$SWAPFILE active, ${SWAP_GB} GiB (total swap $(swap_total_mb) MB)"
else
    check_fail "$SWAPFILE is not active"
fi
avail_mb="$(mem_available_mb)"
if [ "$REBOOT_NEEDED" -eq 1 ]; then
    check_warn "RAM available now: ${avail_mb} MB (desktop still running, so not meaningful yet)"
elif [ "$avail_mb" -ge "$MIN_FREE_MB" ]; then
    check_pass "RAM available: ${avail_mb} MB"
else
    check_warn "RAM available: ${avail_mb} MB, below the ~${MIN_FREE_MB} MB expected. Check 'ps aux --sort=-rss | head' for big processes."
fi

if [ "$CHECK_FAILED" -ne 0 ]; then
    die "This step is not complete (see [FAIL] above)."
fi
if [ "$REBOOT_NEEDED" -eq 1 ]; then
    printf '\nREBOOT NEEDED: run "sudo reboot", log in again, then run ./02-system.sh once more to confirm.\n'
else
    printf '\nSystem step done. Next: ./03-build-llama.sh (inside tmux).\n'
fi
