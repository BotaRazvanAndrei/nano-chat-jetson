#!/usr/bin/env bash
# 06-always-on.sh - keep the board answering 24/7, with nobody there to touch it
# (docs/SETUP.md step 7).
#
#   - hardware watchdog: systemd keeps /dev/watchdog fed; if the kernel or systemd
#     hangs, the chip resets the board. A reboot that hangs is cut off after 2 min.
#   - kernel panic or oops: reboot instead of sitting there frozen
#   - nano-memguard.service: when free RAM stays near zero, the kernel kills a model
#     process (llama-server reloads it) before the board thrashes into a livelock;
#     a reboot if that does not help
#   - nano-netwatch.timer: every minute, ping the router and ask the chat app; restart
#     Wi-Fi, NetworkManager or nano-chat when they stop answering, reboot as a last resort
#   - never suspend (the sleep targets are masked)
#   - a persistent journal, so a freeze can be read after the reboot:
#       journalctl -b -1 -t nano-memguard -t nano-netwatch
#
# Run as your normal user (it calls sudo), after 05-services.sh:  ./06-always-on.sh
# Safe to re-run; run it again after changing the settings below.
#   ./06-always-on.sh --dry-run     show what it would install, change nothing
#   ./06-always-on.sh --uninstall   remove all of it and restore what was there before
#
# Settings (nano-chat.conf or environment variables, see ./profile.sh): WATCHDOG_SEC,
# PANIC_REBOOT_SEC, MEMGUARD (on|off), MEMGUARD_MIN_MB, MEMGUARD_SEC, MEMGUARD_REBOOT_AFTER,
# NETWATCH (on|off), NETWATCH_TARGET, NETWATCH_RESTART_AFTER, NETWATCH_REBOOT_AFTER,
# NETWATCH_APP_AFTER, JOURNAL_MAX_MB.
set -euo pipefail

DRY_RUN=0
UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

BIN_SRC="$SCRIPT_DIR/bin"
BIN_DST="/usr/local/sbin"
HELPERS=(nano-memguard nano-netwatch)
UNIT_SRC="$SCRIPT_DIR/systemd"
UNIT_DST="/etc/systemd/system"
WD_CONF="/etc/systemd/system.conf.d/nano-chat-watchdog.conf"
SYSCTL_CONF="/etc/sysctl.d/90-nano-chat.conf"
JOURNAL_CONF="/etc/systemd/journald.conf.d/nano-chat.conf"
STATE_DIR="/var/lib/nano-chat"
BEFORE="$STATE_DIR/always-on.before"     # what was there before the first run
SLEEP_TARGETS=(sleep.target suspend.target hibernate.target hybrid-sleep.target)
SHUTDOWN_WATCHDOG="2min"

# ---------------------------------------------------------------------------
# The small config files, written to $1
# ---------------------------------------------------------------------------
write_watchdog_conf() {
    cat >"$1" <<EOF
# Written by nano-chat 06-always-on.sh (--uninstall removes it).
# systemd feeds the hardware watchdog (/dev/watchdog). If the kernel or systemd
# hangs for ${WATCHDOG_SEC} s, the watchdog chip resets the board. A reboot or
# shutdown that hangs is cut off after ${SHUTDOWN_WATCHDOG}.
[Manager]
RuntimeWatchdogSec=${WATCHDOG_SEC}
ShutdownWatchdogSec=${SHUTDOWN_WATCHDOG}
EOF
}

# The board may already reboot after a panic (L4T sets kernel.panic=5 on some
# images); then that value is kept and only panic_on_oops is added.
write_sysctl_conf() {   # write_sysctl_conf FILE PANIC_BEFORE
    {
        echo "# Written by nano-chat 06-always-on.sh (--uninstall removes it)."
        echo "# Reboot instead of hanging after a kernel panic, and treat an oops (a crash"
        echo "# inside the kernel, e.g. in a Wi-Fi driver) as a panic: the board is not"
        echo "# usable after one anyway."
        if [ "${2:-0}" -gt 0 ] 2>/dev/null; then
            echo "# kernel.panic was already ${2} (reboot ${2} s after a panic): kept."
        else
            echo "kernel.panic = ${PANIC_REBOOT_SEC}"
        fi
        echo "kernel.panic_on_oops = 1"
    } >"$1"
}

write_journal_conf() {
    cat >"$1" <<EOF
# Written by nano-chat 06-always-on.sh (--uninstall removes it).
# Keep the journal on disk, so the log of a freeze can be read after the reboot
# (journalctl -b -1). Capped at ${JOURNAL_MAX_MB} MB to spare the SD card.
[Journal]
Storage=persistent
SystemMaxUse=${JOURNAL_MAX_MB}M
EOF
}

UNITS=()
[ "$MEMGUARD" = off ] || UNITS+=(nano-memguard.service.in)
[ "$NETWATCH" = off ] || UNITS+=(nano-netwatch.service.in nano-netwatch.timer)

# ---------------------------------------------------------------------------
if [ "$DRY_RUN" = 1 ]; then
    WORK="$(mktemp -d)"
    add_cleanup "rm -rf '$WORK'"
    if [ "$UNINSTALL" = 1 ]; then
        step "Dry run: what 06-always-on.sh --uninstall would remove"
        info "stop, disable and remove: nano-memguard.service nano-netwatch.timer nano-netwatch.service"
        info "remove: $BIN_DST/nano-memguard $BIN_DST/nano-netwatch $WD_CONF $SYSCTL_CONF $JOURNAL_CONF"
        info "restore kernel.panic, kernel.panic_on_oops and the sleep targets from $BEFORE"
        info "remove /var/log/journal if this script created it"
        exit 0
    fi
    step "Dry run: what 06-always-on.sh would do on this board (profile $PROFILE)"
    info "helpers to $BIN_DST: ${HELPERS[*]}"
    if [ "$WATCHDOG_SEC" -gt 0 ]; then
        info "hardware watchdog: $WD_CONF (if /dev/watchdog exists), then systemctl daemon-reexec"
    else
        info "hardware watchdog: off (WATCHDOG_SEC=0)"
    fi
    if [ "$PANIC_REBOOT_SEC" -gt 0 ]; then
        info "kernel: $SYSCTL_CONF, then sysctl -p"
    else
        info "kernel: reboot after panic off (PANIC_REBOOT_SEC=0)"
    fi
    info "memory guard: MEMGUARD=$MEMGUARD; network watch: NETWATCH=$NETWATCH"
    info "never sleep: systemctl mask ${SLEEP_TARGETS[*]}"
    info "journal: $JOURNAL_CONF, /var/log/journal, restart systemd-journald"
    for u in ${UNITS[@]+"${UNITS[@]}"}; do
        [ -f "$UNIT_SRC/$u" ] || die "Missing $UNIT_SRC/$u"
        name="$(basename "$u" .in)"
        render_unit "$UNIT_SRC/$u" "$WORK/$name"
        printf '\n===== %s/%s =====\n' "$UNIT_DST" "$name"
        cat "$WORK/$name"
    done
    if [ "$WATCHDOG_SEC" -gt 0 ]; then
        write_watchdog_conf "$WORK/wd"
        printf '\n===== %s =====\n' "$WD_CONF"
        cat "$WORK/wd"
    fi
    if [ "$PANIC_REBOOT_SEC" -gt 0 ]; then
        write_sysctl_conf "$WORK/sysctl" 0
        printf '\n===== %s (if kernel.panic was 0) =====\n' "$SYSCTL_CONF"
        cat "$WORK/sysctl"
    fi
    write_journal_conf "$WORK/journal"
    printf '\n===== %s =====\n' "$JOURNAL_CONF"
    cat "$WORK/journal"
    exit 0
fi

require_normal_user
require_jetson
single_instance
sudo_init

WORK="$(mktemp -d)"
add_cleanup "rm -rf '$WORK'"

# put_file SRC DST MODE: install SRC as DST unless it is already identical.
# Sets PUT_CHANGED=1 when it wrote the file.
put_file() {
    PUT_CHANGED=0
    if cmp -s "$1" "$2"; then
        ok "$2 unchanged"
    else
        sudo mkdir -p "$(dirname "$2")"
        sudo install -m "$3" "$1" "$2"
        PUT_CHANGED=1
        ok "$2 installed"
    fi
}

# remove_file PATH: delete it if it is there. Sets RM_CHANGED=1 when it did.
remove_file() {
    RM_CHANGED=0
    if [ -e "$1" ]; then
        sudo rm -f "$1"
        RM_CHANGED=1
        ok "removed $1"
    fi
}

before_get() { sed -n "s/^$1=//p" "$BEFORE" 2>/dev/null | head -n 1 || true; }

# The watchdog timeout systemd uses now ("20s"; "0" = none). systemd may round it
# to what the watchdog chip supports, so any value other than 0 means it is on.
wd_now() { systemctl show -p RuntimeWatchdogUSec --value 2>/dev/null || true; }
wd_active() { case "$(wd_now)" in ''|0) return 1 ;; esac; }

is_masked() { [ "$(systemctl is-enabled "$1" 2>/dev/null || true)" = masked ]; }

# ---------------------------------------------------------------------------
# --uninstall
# ---------------------------------------------------------------------------
if [ "$UNINSTALL" = 1 ]; then
    step "Stop and remove nano-memguard and nano-netwatch"
    for u in nano-netwatch.timer nano-netwatch.service nano-memguard.service; do
        if [ -e "$UNIT_DST/$u" ]; then
            sudo systemctl disable --now "$u" >/dev/null 2>&1 || true
            remove_file "$UNIT_DST/$u"
        fi
    done
    sudo systemctl daemon-reload
    for h in "${HELPERS[@]}"; do remove_file "$BIN_DST/$h"; done
    sudo rm -f /run/nano-chat/netwatch-* /run/nano-chat/memguard.status \
        "$STATE_DIR/netwatch-last-reboot" "$STATE_DIR/memguard-last-reboot"
    ok "services and helpers removed"

    step "Hardware watchdog"
    remove_file "$WD_CONF"
    if [ "$RM_CHANGED" = 1 ]; then
        # No daemon-reexec here: closing the watchdog device on a kernel built with
        # "nowayout" would reset the board a few seconds later. It is fed until the
        # next reboot, and off after it.
        info "systemd keeps feeding the watchdog until the next reboot; it is off after that"
    else
        ok "nothing to remove"
    fi

    step "Kernel panic settings"
    remove_file "$SYSCTL_CONF"
    p="$(before_get kernel.panic)"
    o="$(before_get kernel.panic_on_oops)"
    if [ -n "$p" ] && [ -n "$o" ]; then
        sudo sysctl -q -w "kernel.panic=$p" "kernel.panic_on_oops=$o" >/dev/null
        ok "back to kernel.panic=$p, kernel.panic_on_oops=$o"
    else
        # No record of the old values: apply the system's own sysctl files again.
        sudo sysctl -q --system >/dev/null 2>&1 || true
        info "no saved values; now kernel.panic=$(sysctl -n kernel.panic), kernel.panic_on_oops=$(sysctl -n kernel.panic_on_oops)"
    fi

    step "Sleep targets"
    was_masked=" $(before_get masked) "
    for t in "${SLEEP_TARGETS[@]}"; do
        if [ ! -f "$BEFORE" ] || [[ "$was_masked" != *" $t "* ]]; then
            if is_masked "$t"; then
                sudo systemctl unmask "$t" >/dev/null
                ok "unmasked $t"
            fi
        else
            info "$t was masked before 06-always-on.sh: left masked"
        fi
    done

    step "Journal"
    remove_file "$JOURNAL_CONF"
    if [ "$(before_get journal_dir)" = 0 ] && [ -d /var/log/journal ]; then
        sudo rm -rf /var/log/journal
        ok "removed /var/log/journal (it was not there before; the logs kept on disk are gone)"
    elif [ -d /var/log/journal ]; then
        info "/var/log/journal was there before: kept"
    fi
    sudo systemctl restart systemd-journald
    ok "journald restarted with its previous settings"

    sudo rm -f "$BEFORE"
    sudo rmdir "$STATE_DIR" 2>/dev/null || true
    printf '\nAlways-on removed. llama-server and nano-chat keep Restart=always (that is in\n'
    printf '05-services.sh). To turn single parts off instead, see "Always on" in nano-chat.conf.example.\n'
    exit 0
fi

# ---------------------------------------------------------------------------
step "Prerequisites"
for c in python3 ip ping nmcli curl; do
    command -v "$c" >/dev/null 2>&1 || die "$c is missing (it is part of Ubuntu on JetPack; run ./02-system.sh)."
done
ok "$(first_line python3 --version), $(first_line nmcli --version)"
for f in "${HELPERS[@]}"; do
    [ -f "$BIN_SRC/$f" ] || die "Missing $BIN_SRC/$f (copy the whole jetson/ folder)."
done
python3 -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' "$BIN_SRC/nano-memguard" \
    || die "$BIN_SRC/nano-memguard does not compile with $(first_line python3 --version)"

# Before the first change: remember what we are about to change, for --uninstall.
if [ ! -f "$BEFORE" ]; then
    masked=""
    for t in "${SLEEP_TARGETS[@]}"; do
        if is_masked "$t"; then masked="$masked $t"; fi
    done
    jd=0
    [ -d /var/log/journal ] && jd=1
    {
        echo "# Written by 06-always-on.sh before its first change; --uninstall restores from it."
        echo "kernel.panic=$(sysctl -n kernel.panic)"
        echo "kernel.panic_on_oops=$(sysctl -n kernel.panic_on_oops)"
        echo "masked=${masked# }"
        echo "journal_dir=$jd"
    } >"$WORK/before"
    sudo mkdir -p "$STATE_DIR"
    sudo install -m 0644 "$WORK/before" "$BEFORE"
    ok "previous state saved in $BEFORE"
fi

# ---------------------------------------------------------------------------
step "Helpers in $BIN_DST"
HELPERS_CHANGED=0
for h in "${HELPERS[@]}"; do
    put_file "$BIN_SRC/$h" "$BIN_DST/$h" 0755
    [ "$PUT_CHANGED" = 0 ] || HELPERS_CHANGED=1
done

# ---------------------------------------------------------------------------
step "Hardware watchdog: WATCHDOG_SEC=$WATCHDOG_SEC"
WD_STATE=off
if [ "$WATCHDOG_SEC" -eq 0 ]; then
    remove_file "$WD_CONF"
    if [ "$RM_CHANGED" = 1 ]; then
        info "off (WATCHDOG_SEC=0) after the next reboot; systemd keeps feeding it until then"
    else
        info "off (WATCHDOG_SEC=0)"
    fi
elif [ ! -e /dev/watchdog ]; then
    warn "This board has no /dev/watchdog: skipped. The other parts still work."
    WD_STATE=none
elif pgrep -x watchdog >/dev/null 2>&1 || pgrep -x wd_keepalive >/dev/null 2>&1; then
    warn "Another watchdog daemon (the 'watchdog' package) holds /dev/watchdog: skipped."
    WD_STATE=none
else
    write_watchdog_conf "$WORK/wd"
    put_file "$WORK/wd" "$WD_CONF" 0644
    if [ "$PUT_CHANGED" = 1 ] || ! wd_active; then
        # Re-executes systemd itself (PID 1) to read the new setting; services keep running.
        sudo systemctl daemon-reexec
        ok "systemd re-executed: it now feeds the watchdog"
    fi
    WD_STATE=on
fi

# ---------------------------------------------------------------------------
step "Reboot after a kernel panic: PANIC_REBOOT_SEC=$PANIC_REBOOT_SEC"
if [ "$PANIC_REBOOT_SEC" -gt 0 ]; then
    panic_before="$(before_get kernel.panic)"
    write_sysctl_conf "$WORK/sysctl" "${panic_before:-0}"
    put_file "$WORK/sysctl" "$SYSCTL_CONF" 0644
    sudo sysctl -q -p "$SYSCTL_CONF" >/dev/null
    ok "kernel.panic=$(sysctl -n kernel.panic), kernel.panic_on_oops=$(sysctl -n kernel.panic_on_oops)"
else
    remove_file "$SYSCTL_CONF"
    if [ "$RM_CHANGED" = 1 ] && [ -n "$(before_get kernel.panic)" ]; then
        sudo sysctl -q -w "kernel.panic=$(before_get kernel.panic)" \
            "kernel.panic_on_oops=$(before_get kernel.panic_on_oops)" >/dev/null || true
    fi
    info "off (PANIC_REBOOT_SEC=0): kernel.panic=$(sysctl -n kernel.panic)"
fi

# ---------------------------------------------------------------------------
step "Memory guard and network watch: MEMGUARD=$MEMGUARD, NETWATCH=$NETWATCH"
CHANGED=" "
for u in ${UNITS[@]+"${UNITS[@]}"}; do
    src="$UNIT_SRC/$u"
    [ -f "$src" ] || die "Missing $src (copy the whole jetson/ folder)."
    name="$(basename "$src" .in)"
    render_unit "$src" "$WORK/$name"
    put_file "$WORK/$name" "$UNIT_DST/$name" 0644
    [ "$PUT_CHANGED" = 0 ] || CHANGED="$CHANGED$name "
done
# What is switched off in the settings goes away.
OFF_UNITS=()
[ "$MEMGUARD" = on ] || OFF_UNITS+=(nano-memguard.service)
[ "$NETWATCH" = on ] || OFF_UNITS+=(nano-netwatch.timer nano-netwatch.service)
for u in ${OFF_UNITS[@]+"${OFF_UNITS[@]}"}; do
    if [ -e "$UNIT_DST/$u" ]; then
        sudo systemctl disable --now "$u" >/dev/null 2>&1 || true
        remove_file "$UNIT_DST/$u"
    fi
done
sudo systemctl daemon-reload

if [ "$MEMGUARD" = on ]; then
    sudo systemctl enable nano-memguard.service >/dev/null 2>&1
    if [[ "$CHANGED" == *" nano-memguard.service "* ]] || [ "$HELPERS_CHANGED" = 1 ]; then
        sudo systemctl restart nano-memguard.service
    else
        sudo systemctl start nano-memguard.service
    fi
    ok "nano-memguard.service enabled and running"
fi
if [ "$NETWATCH" = on ]; then
    sudo systemctl enable nano-netwatch.timer >/dev/null 2>&1
    if [[ "$CHANGED" == *" nano-netwatch.timer "* ]]; then
        sudo systemctl restart nano-netwatch.timer
    else
        sudo systemctl start nano-netwatch.timer
    fi
    ok "nano-netwatch.timer enabled (every minute)"
fi

# ---------------------------------------------------------------------------
step "Never sleep"
to_mask=()
for t in "${SLEEP_TARGETS[@]}"; do
    is_masked "$t" || to_mask+=("$t")
done
if [ "${#to_mask[@]}" -eq 0 ]; then
    ok "already masked: ${SLEEP_TARGETS[*]}"
else
    sudo systemctl mask "${to_mask[@]}" >/dev/null 2>&1
    ok "masked: ${to_mask[*]}"
fi

# ---------------------------------------------------------------------------
step "Persistent journal: up to ${JOURNAL_MAX_MB} MB in /var/log/journal"
write_journal_conf "$WORK/journal"
put_file "$WORK/journal" "$JOURNAL_CONF" 0644
J_CHANGED="$PUT_CHANGED"
if [ ! -d /var/log/journal ]; then
    sudo mkdir -p /var/log/journal
    sudo systemd-tmpfiles --create --prefix /var/log/journal >/dev/null 2>&1 || true
    J_CHANGED=1
fi
if [ "$J_CHANGED" = 1 ]; then
    # systemd 237 keeps the services' log connections across a journald restart.
    sudo systemctl restart systemd-journald
    sudo journalctl --flush >/dev/null 2>&1 || true
    ok "journald restarted; the journal is now kept across reboots"
fi

# ---------------------------------------------------------------------------
step "Done when: the board can get itself out of a freeze"
for u in llama-server nano-chat; do
    f="$UNIT_DST/$u.service"
    if [ ! -f "$f" ]; then
        check_fail "$u.service is not installed: run ./05-services.sh first"
    elif grep -qx 'Restart=always' "$f" && grep -qx 'StartLimitIntervalSec=0' "$f"; then
        check_pass "$u.service restarts always"
    else
        check_fail "$u.service still has the old restart policy: run ./05-services.sh again (it installs the new units)"
    fi
done

case "$WD_STATE" in
    on)
        if wd_active; then
            hw="$(sudo journalctl -b -o cat _PID=1 2>/dev/null | grep -i 'hardware watchdog' | tail -n 1 || true)"
            check_pass "hardware watchdog: $(wd_now), shutdown ${SHUTDOWN_WATCHDOG}${hw:+ ($hw)}"
        else
            check_fail "systemd did not take RuntimeWatchdogSec=${WATCHDOG_SEC}: sudo journalctl -b _PID=1 | grep -i watchdog"
        fi ;;
    none) check_warn "no hardware watchdog (see the warning above)" ;;
    off) check_pass "hardware watchdog off (WATCHDOG_SEC=0)" ;;
esac

if [ "$PANIC_REBOOT_SEC" -gt 0 ]; then
    p="$(sysctl -n kernel.panic)"
    if [ "$p" -gt 0 ] && [ "$(sysctl -n kernel.panic_on_oops)" = 1 ]; then
        check_pass "kernel panic or oops: reboot after $p s"
    else
        check_fail "kernel.panic=$p, kernel.panic_on_oops=$(sysctl -n kernel.panic_on_oops)"
    fi
fi

if [ "$MEMGUARD" = on ]; then
    sleep 1
    pid="$(systemctl show -p MainPID --value nano-memguard.service 2>/dev/null || echo 0)"
    if systemctl is-active --quiet nano-memguard.service && [ "${pid:-0}" -gt 0 ] \
            && [ "$(cat "/proc/$pid/oom_score_adj" 2>/dev/null || true)" = -1000 ]; then
        check_pass "nano-memguard.service running, never killed itself (oom_score_adj -1000)"
    else
        check_fail "nano-memguard.service is not running: journalctl -u nano-memguard -n 30"
    fi
fi

if [ "$NETWATCH" = on ]; then
    if sudo systemctl start nano-netwatch.service \
            && [ "$(systemctl show -p Result --value nano-netwatch.service 2>/dev/null || true)" = success ]; then
        check_pass "nano-netwatch ran once; then every minute (journalctl -t nano-netwatch)"
    else
        check_fail "nano-netwatch failed: journalctl -u nano-netwatch -n 30"
    fi
    if [ "$NETWATCH_TARGET" = gateway ]; then
        gw="$(ip -4 route show default 2>/dev/null | awk '$1 == "default" { for (i = 2; i < NF; i++) if ($i == "via") { print $(i + 1); exit } }' || true)"
    else
        gw="$NETWATCH_TARGET"
    fi
    if [ -z "$gw" ]; then
        check_warn "no default route right now (no network?), so no ping test"
    elif ping -c 2 -W 2 -q "$gw" >/dev/null 2>&1; then
        check_pass "$gw answers ping"
    else
        check_warn "$gw does not answer ping: nano-netwatch only notices a lost route. Set NETWATCH_TARGET in nano-chat.conf to something that answers."
    fi
fi

masked_all=1
for t in "${SLEEP_TARGETS[@]}"; do is_masked "$t" || masked_all=0; done
if [ "$masked_all" = 1 ]; then check_pass "never sleeps (sleep targets masked)"; else check_fail "some sleep targets are not masked"; fi

if [ -d /var/log/journal ] && [ -n "$(sudo find /var/log/journal -name '*.journal' -print -quit 2>/dev/null || true)" ]; then
    check_pass "journal kept on disk: $(sudo journalctl --disk-usage 2>/dev/null | sed 's/^Archived and active journals take up //')"
else
    check_fail "no journal files in /var/log/journal: sudo systemctl restart systemd-journald"
fi

if [ "$MEMGUARD" = on ]; then
    printf '\n    Memory now and the guard thresholds (nano-memguard --report):\n'
    "$BIN_DST/nano-memguard" --report 2>&1 | sed 's/^/      /' || true
fi
cat <<'EOF'

    After a freeze, the previous boot's log:
      journalctl -b -1 -t nano-memguard -t nano-netwatch
      journalctl -b -1 -k | grep -iE 'killed process|out of memory|oops|panic'
    Live: journalctl -f -t nano-memguard -t nano-netwatch
EOF

if [ "$CHECK_FAILED" -ne 0 ]; then
    die "This step is not complete (see [FAIL] above)."
fi
printf '\nAlways on: the board now recovers from freezes, lost Wi-Fi and a stuck app by itself.\n'
