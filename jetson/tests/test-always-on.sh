#!/usr/bin/env bash
# test-always-on.sh - check the decisions of nano-memguard and nano-netwatch
# (06-always-on.sh) without a board. Runs on a Mac (bash 3.2, python3) or Linux;
# changes nothing outside a temp folder.
#
#   bash jetson/tests/test-always-on.sh
#
# nano-memguard: recorded RAM sequences (normal use, short dips, slow drift, a
# sudden crunch with plenty of swap like the real freeze, low swap, cooldown,
# reboot escalation), then the live loop with a fake meminfo and a trigger file.
# nano-netwatch: stubbed ip/ping/nmcli/systemctl/curl; counters, the escalation
# ladder and the reboot guards. Also bash -n / py_compile, and shellcheck if installed.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
JET="$(cd "$HERE/.." && pwd)"
MG="$JET/bin/nano-memguard"
NW="$JET/bin/nano-netwatch"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/nc-always-on.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL: %s\n' "$*"; }
check() {   # check WHAT GOT WANT
    if [ "$2" = "$3" ]; then pass; else fail "$1: got '$2', expected '$3'"; fi
}
has() {     # has WHAT FILE TEXT: FILE contains TEXT
    if grep -qF -- "$3" "$2"; then pass; else fail "$1: '$3' not in $(basename "$2")"; fi
}
hasnt() {
    if grep -qF -- "$3" "$2"; then fail "$1: '$3' should not be in $(basename "$2")"; else pass; fi
}

# ===========================================================================
# nano-memguard
# ===========================================================================
if command -v python3 >/dev/null 2>&1; then
    PY=python3
else
    PY=""
    echo "(python3 not found: nano-memguard tests skipped)"
fi

# The real Nano 2GB: 1979 MB RAM, 1 GB zram + 8 GB swap file (9375 MB)
cat >"$TMP/meminfo" <<'EOF'
MemTotal:        2027460 kB
MemFree:          812000 kB
MemAvailable:    1740800 kB
Buffers:           20000 kB
Cached:           900000 kB
SwapCached:            0 kB
SwapTotal:       9600000 kB
SwapFree:        9400000 kB
EOF
sed 's/^SwapTotal:.*/SwapTotal:             0 kB/; s/^SwapFree:.*/SwapFree:              0 kB/' "$TMP/meminfo" >"$TMP/meminfo-noswap"

SEQ="$TMP/seq"
add() {   # add COUNT "AVAIL_MB SWAPFREE_MB [SWAPIN/s]": COUNT samples
    local i=0
    while [ "$i" -lt "$1" ]; do printf '%s\n' "$2" >>"$SEQ"; i=$((i + 1)); done
}
new_seq() { : >"$SEQ"; }
# replay [ENV=...]...: run the sequence, print the "actions:" line
replay() {
    env NANO_MEMGUARD_MEMINFO="$TMP/meminfo" "$@" "$PY" "$MG" --replay "$SEQ" >"$TMP/replay" 2>&1
    sed -n 's/^actions: //p' "$TMP/replay"
}

if [ -n "$PY" ]; then
    # normal use for an hour: 250..1700 MB available, swap-in bursts when a model loads
    new_seq
    i=0
    while [ "$i" -lt 1800 ]; do
        printf '%s 9000 %s\n' $((250 + (i * 37) % 1450)) $(( (i % 97 == 0) * 5000 )) >>"$SEQ"
        i=$((i + 1))
    done
    check "memguard: an hour of normal use" "$(replay)" "none"

    # short dips (8 s) never act; the counter starts again after a normal sample
    new_seq
    i=0
    while [ "$i" -lt 10 ]; do add 4 "60 9000"; add 1 "400 9000"; i=$((i + 1)); done
    check "memguard: short dips" "$(replay)" "none"

    # exactly at the threshold is not below it
    new_seq; add 100 "99 9000"
    check "memguard: at the threshold" "$(replay)" "none"
    new_seq; add 5 "98 9000"
    check "memguard: just below for 10 s" "$(replay)" "kill@8"

    # slow drift from 800 MB down to 40, then recovery: one kill, 10 s after crossing
    new_seq
    a=800
    while [ "$a" -ge 40 ]; do add 1 "$a 9000"; a=$((a - 10)); done
    add 3 "40 9000"; add 50 "600 9000"
    check "memguard: slow drift" "$(replay)" "kill@150"

    # the real freeze: RAM gone, swap nearly untouched, heavy swap-in -> after 2 samples
    new_seq; add 10 "1500 9000"; add 20 "45 8670 3000"; add 50 "900 8670"
    check "memguard: sudden crunch, plenty of swap, swapping in" "$(replay)" "kill@22 kill@52"
    # the same without the swap-in signal: after 10 s, then again after the cooldown
    new_seq; add 10 "1500 9000"; add 20 "45 8670"; add 50 "900 8670"
    check "memguard: sudden crunch, plenty of swap" "$(replay)" "kill@28 kill@58"
    # heavy swap-in while RAM is fine does nothing
    new_seq; add 200 "500 9000 8000"
    check "memguard: swap-in with RAM available" "$(replay)" "none"

    # swap almost full (< 10% free) and RAM low: after 2 samples
    new_seq; add 10 "800 600"; add 5 "80 600"
    check "memguard: low swap" "$(replay)" "kill@22"
    new_seq; add 200 "600 100"
    check "memguard: low swap, RAM fine" "$(replay)" "none"
    # no swap at all counts as low swap
    new_seq; add 3 "80"
    check "memguard: no swap" "$(replay NANO_MEMGUARD_MEMINFO="$TMP/meminfo-noswap")" "kill@2"

    # stuck low (pinned GPU memory): 30 s apart, then a reboot after 3 kills
    new_seq; add 200 "50 9000"
    got="$(replay)"
    check "memguard: cooldown and reboot" "$(printf '%s' "$got" | cut -d' ' -f1-4)" "kill@8 kill@38 kill@68 reboot@98"
    check "memguard: REBOOT_AFTER=0 never reboots" "$(replay NANO_MEMGUARD_REBOOT_AFTER=0 | grep -c reboot)" "0"
    check "memguard: COOLDOWN=60" "$(replay NANO_MEMGUARD_COOLDOWN=60 | cut -d' ' -f1-2)" "kill@8 kill@68"

    # settings
    new_seq; add 20 "80 9000"
    check "memguard: MIN_MB=50" "$(replay NANO_MEMGUARD_MIN_MB=50)" "none"
    check "memguard: SEC=20" "$(replay NANO_MEMGUARD_SEC=20)" "kill@18"
    check "memguard: bad setting falls back" "$(replay NANO_MEMGUARD_MIN_MB=lots)" "kill@8 kill@38"

    # --- the live loop: fake /proc files, a trigger file instead of /proc/sysrq-trigger
    mkdir -p "$TMP/mg-run" "$TMP/mg-state"
    sed 's/^MemAvailable:.*/MemAvailable:      51200 kB/' "$TMP/meminfo" >"$TMP/meminfo-low"
    printf 'nr_free_pages 1000\npswpin 123456\npswpout 234567\n' >"$TMP/vmstat"
    echo "5000.00 9000.00" >"$TMP/uptime"
    live() {   # live MEMINFO [ENV=...]...
        local mi="$1"
        shift
        : >"$TMP/trigger"
        env NANO_MEMGUARD_MEMINFO="$mi" NANO_MEMGUARD_VMSTAT="$TMP/vmstat" NANO_MEMGUARD_UPTIME="$TMP/uptime" \
            NANO_MEMGUARD_TRIGGER="$TMP/trigger" NANO_MEMGUARD_RUN_DIR="$TMP/mg-run" \
            NANO_MEMGUARD_STATE_DIR="$TMP/mg-state" NANO_MEMGUARD_INTERVAL=0.002 NANO_MEMGUARD_SEC=0.01 \
            NANO_MEMGUARD_MAX_SAMPLES=40 "$@" "$PY" "$MG" >"$TMP/live" 2>&1
    }
    live "$TMP/meminfo-low"
    check "memguard live: one sysrq f, then the cooldown" "$(cat "$TMP/trigger")" "f"
    has "memguard live" "$TMP/live" "asked the kernel to kill the biggest memory user (sysrq f): MemAvailable 50 MB < 99 MB"
    has "memguard live" "$TMP/live" "RAM low: MemAvailable 50 MB"
    has "memguard live status" "$TMP/mg-run/memguard.status" "lowest_available_mb=50"
    live "$TMP/meminfo"
    check "memguard live: normal RAM, no trigger" "$(cat "$TMP/trigger")" ""
    hasnt "memguard live: normal RAM" "$TMP/live" "RAM low"
    live "$TMP/meminfo-low" NANO_MEMGUARD_DRY=1
    check "memguard live dry run: nothing written" "$(cat "$TMP/trigger")" ""
    has "memguard live dry run" "$TMP/live" "dry run: would ask the kernel"
    # reboot guards (dry run: nothing happens, the decision is logged)
    live "$TMP/meminfo-low" NANO_MEMGUARD_DRY=1 NANO_MEMGUARD_COOLDOWN=0 NANO_MEMGUARD_REBOOT_AFTER=1
    has "memguard reboot allowed" "$TMP/live" "REBOOTING: MemAvailable 50 MB"
    has "memguard reboot allowed" "$TMP/live" "dry run: would reboot now"
    echo "600.00 900.00" >"$TMP/uptime"
    live "$TMP/meminfo-low" NANO_MEMGUARD_DRY=1 NANO_MEMGUARD_COOLDOWN=0 NANO_MEMGUARD_REBOOT_AFTER=1
    has "memguard no reboot right after boot" "$TMP/live" "but up only 10 min (needs 15): killing again instead"
    hasnt "memguard no reboot right after boot" "$TMP/live" "REBOOTING"
    echo "5000.00 9000.00" >"$TMP/uptime"
    echo $(( $(date +%s) - 1200 )) >"$TMP/mg-state/memguard-last-reboot"
    live "$TMP/meminfo-low" NANO_MEMGUARD_DRY=1 NANO_MEMGUARD_COOLDOWN=0 NANO_MEMGUARD_REBOOT_AFTER=1
    has "memguard once an hour" "$TMP/live" "memguard already rebooted 20 min ago"
    echo $(( $(date +%s) - 7200 )) >"$TMP/mg-state/memguard-last-reboot"
    live "$TMP/meminfo-low" NANO_MEMGUARD_DRY=1 NANO_MEMGUARD_COOLDOWN=0 NANO_MEMGUARD_REBOOT_AFTER=1
    has "memguard: last reboot 2 h ago" "$TMP/live" "dry run: would reboot now"

    # --report
    env NANO_MEMGUARD_MEMINFO="$TMP/meminfo" NANO_MEMGUARD_RUN_DIR="$TMP/mg-run" "$PY" "$MG" --report >"$TMP/report" 2>&1
    has "memguard --report" "$TMP/report" "MemTotal         1979 MB"
    has "memguard --report" "$TMP/report" "Threshold          99 MB (5.0% of RAM): act after 10 s"
    has "memguard --report" "$TMP/report" "lowest_available_mb=50"
    if "$PY" "$MG" --bogus >/dev/null 2>&1; then fail "memguard accepted --bogus"; else pass; fi

    # Python 3.6 (Ubuntu 18.04): the syntax, checked by a newer Python when it can
    "$PY" - "$MG" <<'EOF' >"$TMP/py" 2>&1 && pass || fail "nano-memguard is not Python 3.6 syntax: $(cat "$TMP/py")"
import ast, sys
src = open(sys.argv[1]).read()
if sys.version_info >= (3, 8):
    ast.parse(src, feature_version=(3, 6))
else:
    compile(src, sys.argv[1], "exec")
EOF
fi

# ===========================================================================
# nano-netwatch
# ===========================================================================
STUB="$TMP/stub"
mkdir -p "$STUB"
# Documentation addresses (TEST-NET-1), never a real network
GW=192.0.2.1
cat >"$STUB/ip" <<'EOF'
#!/bin/sh
cat "$STUB/route" 2>/dev/null
EOF
cat >"$STUB/ping" <<'EOF'
#!/bin/sh
for t in "$@"; do :; done
echo "ping $t" >>"$STUB/calls"
grep -qxF "$t" "$STUB/answers" 2>/dev/null
EOF
cat >"$STUB/nmcli" <<'EOF'
#!/bin/sh
echo "nmcli $*" >>"$STUB/calls"
case "$*" in
    "-t -f TYPE device") cat "$STUB/nm_types" ;;
    radio*) [ ! -e "$STUB/nm_fail" ] ;;
esac
EOF
cat >"$STUB/systemctl" <<'EOF'
#!/bin/sh
if [ "$1" = is-active ]; then
    [ -e "$STUB/app_active" ]
    exit
fi
echo "systemctl $*" >>"$STUB/calls"
EOF
cat >"$STUB/curl" <<'EOF'
#!/bin/sh
echo "curl" >>"$STUB/calls"
cat "$STUB/curl_code" 2>/dev/null || printf '000'
EOF
printf '#!/bin/sh\nexit 0\n' >"$STUB/sync"
printf '#!/bin/sh\nshift\nexec "$@"\n' >"$STUB/timeout"
chmod +x "$STUB"/*
export STUB

NOW=1800000000
nw_reset() {   # a healthy board: route, gateway answers, Wi-Fi, app up
    rm -rf "$TMP/nw-run" "$TMP/nw-lib"
    : >"$STUB/calls"
    : >"$TMP/nwlog"
    echo "default via $GW dev wlan0 proto dhcp metric 600" >"$STUB/route"
    echo "$GW" >"$STUB/answers"
    printf 'wifi\nethernet\nloopback\n' >"$STUB/nm_types"
    rm -f "$STUB/nm_fail"
    : >"$STUB/app_active"
    printf '204' >"$STUB/curl_code"
    echo "5000.00 9000.00" >"$STUB/uptime"
}
nw() {   # nw [ENV=...]...: one check
    env PATH="$STUB:$PATH" NANO_NETWATCH_RUN_DIR="$TMP/nw-run" NANO_NETWATCH_LIB_DIR="$TMP/nw-lib" \
        NANO_NETWATCH_UPTIME_FILE="$STUB/uptime" NANO_NETWATCH_NOW="$NOW" NANO_NETWATCH_SLEEP=0 \
        "$@" bash "$NW" >>"$TMP/nwlog" 2>&1
}
nw_times() {   # nw_times N [ENV=...]...
    local n="$1" i=0
    shift
    while [ "$i" -lt "$n" ]; do nw "$@"; i=$((i + 1)); done
}
fails() { cat "$TMP/nw-run/netwatch-net-fails" 2>/dev/null || echo none; }
calls() { grep -c -xF "$1" "$STUB/calls" || true; }

# healthy
nw_reset
nw_times 3
check "netwatch healthy: counter" "$(fails)" "0"
check "netwatch healthy: no actions" "$(grep -c -E 'radio|restart|reboot' "$STUB/calls")" "0"
[ -e "$TMP/nw-run/netwatch-seen" ] && pass || fail "netwatch healthy: seen flag not set"
check "netwatch healthy: app checked" "$(calls curl)" "3"
check "netwatch healthy: quiet log" "$(wc -l <"$TMP/nwlog" | tr -d ' ')" "0"

# the network worked, then the gateway stops answering (wedged Wi-Fi driver)
nw_reset
nw
: >"$STUB/answers"
nw_times 2
check "netwatch down 2: no action yet" "$(grep -c -E 'radio|restart|reboot' "$STUB/calls")" "0"
nw
check "netwatch down 3: Wi-Fi off" "$(calls 'nmcli radio wifi off')" "1"
check "netwatch down 3: Wi-Fi on" "$(calls 'nmcli radio wifi on')" "1"
check "netwatch down 3: no NM restart" "$(calls 'systemctl restart NetworkManager')" "0"
nw_times 3
check "netwatch down 6: NM restart" "$(calls 'systemctl restart NetworkManager')" "1"
nw_times 3
check "netwatch down 9: no reboot yet" "$(calls 'systemctl reboot')" "0"
nw
check "netwatch down 10: reboot" "$(calls 'systemctl reboot')" "1"
check "netwatch down 10: forced if still up" "$(calls 'systemctl reboot --force')" "1"
check "netwatch down 10: then without unmounting" "$(calls 'systemctl reboot --force --force')" "1"
check "netwatch down 10: reboot time saved" "$(cat "$TMP/nw-lib/netwatch-last-reboot" 2>/dev/null)" "$NOW"
has "netwatch down 10: logged" "$TMP/nwlog" "REBOOTING: network down for 10 checks in a row"
has "netwatch down: logged" "$TMP/nwlog" "network check failed: gateway $GW does not answer ping (3 in a row)"

# reboot guards
nw_reset; nw; : >"$STUB/answers"; echo "600.00 100.00" >"$STUB/uptime"
nw_times 10
check "netwatch: no reboot in the first 15 min" "$(calls 'systemctl reboot')" "0"
has "netwatch: no reboot in the first 15 min" "$TMP/nwlog" "not rebooting: up only 10 min (needs 15)"
nw_reset; nw; : >"$STUB/answers"
mkdir -p "$TMP/nw-lib"; echo $((NOW - 1800)) >"$TMP/nw-lib/netwatch-last-reboot"
nw_times 10
check "netwatch: once an hour" "$(calls 'systemctl reboot')" "0"
has "netwatch: once an hour" "$TMP/nwlog" "netwatch already rebooted 30 min ago"
nw_reset; nw; : >"$STUB/answers"
mkdir -p "$TMP/nw-lib"; echo $((NOW - 7200)) >"$TMP/nw-lib/netwatch-last-reboot"
nw_times 10
check "netwatch: last reboot 2 h ago" "$(calls 'systemctl reboot')" "1"
nw_reset; nw; : >"$STUB/answers"
nw_times 12 NANO_NETWATCH_REBOOT_AFTER=0
check "netwatch: REBOOT_AFTER=0" "$(calls 'systemctl reboot')" "0"
check "netwatch: REBOOT_AFTER=0 still soft restarts" "$(calls 'systemctl restart NetworkManager')" "1"

# no default route (NetworkManager gave up) counts, but without the network ever
# working since boot there is no reboot; soft restarts continue every 15 checks
nw_reset
: >"$STUB/route"
nw_times 10
check "netwatch no route: counted" "$(fails)" "10"
check "netwatch no route: Wi-Fi toggled at 3" "$(calls 'nmcli radio wifi off')" "1"
check "netwatch no route: NM restart at 6" "$(calls 'systemctl restart NetworkManager')" "1"
check "netwatch no route, never online: no reboot" "$(calls 'systemctl reboot')" "0"
has "netwatch no route, never online" "$TMP/nwlog" "not rebooting: the network has not worked once since this boot"
has "netwatch no route" "$TMP/nwlog" "network check failed: no default route (1 in a row)"
nw_times 20
check "netwatch no route 30: Wi-Fi again at 15" "$(calls 'nmcli radio wifi off')" "2"
check "netwatch no route 30: NM again at 30" "$(calls 'systemctl restart NetworkManager')" "2"
check "netwatch no route 30: 'not rebooting' logged once" "$(grep -c 'not rebooting' "$TMP/nwlog")" "1"

# a router that never answers ping: not counted, logged once
nw_reset
: >"$STUB/answers"
nw_times 5
check "netwatch no-ping router: not counted" "$(fails)" "none"
check "netwatch no-ping router: no actions" "$(grep -c -E 'radio|restart|reboot' "$STUB/calls")" "0"
check "netwatch no-ping router: logged once" "$(grep -c 'not counted as a failure' "$TMP/nwlog")" "1"

# recovery resets the counter
nw_reset; nw; : >"$STUB/answers"
nw_times 2
echo "$GW" >"$STUB/answers"
nw
check "netwatch recovery: counter" "$(fails)" "0"
has "netwatch recovery" "$TMP/nwlog" "network OK again (gateway $GW) after 2 failed checks"
: >"$STUB/answers"
nw_times 2
check "netwatch recovery: counts from 0 again" "$(grep -c -E 'radio|restart' "$STUB/calls")" "0"

# nmcli radio fails -> NetworkManager restart; no Wi-Fi -> NetworkManager restart
nw_reset; nw; : >"$STUB/answers"; : >"$STUB/nm_fail"
nw_times 3
check "netwatch nmcli fails: NM restart instead" "$(calls 'systemctl restart NetworkManager')" "1"
nw_reset; nw; : >"$STUB/answers"; printf 'ethernet\nloopback\n' >"$STUB/nm_types"
nw_times 3
check "netwatch Ethernet only: no radio" "$(grep -c 'nmcli radio' "$STUB/calls")" "0"
check "netwatch Ethernet only: NM restart" "$(calls 'systemctl restart NetworkManager')" "1"

# a default route without a gateway, and a custom target
nw_reset; echo "default dev ppp0 scope link" >"$STUB/route"; : >"$STUB/answers"
nw_times 4
check "netwatch route without gateway: OK" "$(fails)" "0"
nw_reset; : >"$STUB/route"; echo 192.0.2.50 >"$STUB/answers"
nw_times 4 NANO_NETWATCH_TARGET=192.0.2.50
check "netwatch custom target: OK without a route" "$(fails)" "0"
check "netwatch custom target: pinged" "$(calls 'ping 192.0.2.50')" "4"
# a bad setting falls back to its default
nw_reset; nw; : >"$STUB/answers"
nw_times 3 NANO_NETWATCH_RESTART_AFTER=abc
check "netwatch bad setting: default 3" "$(calls 'nmcli radio wifi off')" "1"

# the chat app: restarted after 3 checks without an answer, only while it is active
nw_reset
printf '000' >"$STUB/curl_code"
nw_times 2
check "netwatch app 2 failures: no restart" "$(calls 'systemctl restart nano-chat.service')" "0"
nw
check "netwatch app 3 failures: restart" "$(calls 'systemctl restart nano-chat.service')" "1"
check "netwatch app: counter reset" "$(cat "$TMP/nw-run/netwatch-app-fails")" "0"
nw_times 2
printf '204' >"$STUB/curl_code"
nw
check "netwatch app answers again: counter" "$(cat "$TMP/nw-run/netwatch-app-fails")" "0"
has "netwatch app answers again" "$TMP/nwlog" "chat app answers again (HTTP 204) after 2 failed checks"
nw_reset; printf '000' >"$STUB/curl_code"; rm -f "$STUB/app_active"
nw_times 5
check "netwatch app stopped: not restarted" "$(calls 'systemctl restart nano-chat.service')" "0"
check "netwatch app stopped: not asked" "$(calls curl)" "0"
nw_reset; printf '000' >"$STUB/curl_code"
nw_times 5 NANO_NETWATCH_APP_AFTER=0
check "netwatch APP_AFTER=0: not checked" "$(calls curl)" "0"
# the app is checked even while the network is down
nw_reset; nw; : >"$STUB/answers"; printf '000' >"$STUB/curl_code"
nw_times 3
check "netwatch app checked while the network is down" "$(calls 'systemctl restart nano-chat.service')" "1"

# ===========================================================================
# Syntax, and shellcheck if it is installed
# ===========================================================================
for f in "$NW" "$JET/06-always-on.sh" "$HERE/test-always-on.sh"; do
    if bash -n "$f" 2>"$TMP/err"; then pass; else fail "bash -n $f: $(cat "$TMP/err")"; fi
done
if [ -n "$PY" ]; then
    "$PY" -c 'import sys; compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' "$MG" 2>"$TMP/err" \
        && pass || fail "nano-memguard does not compile: $(cat "$TMP/err")"
fi
if command -v shellcheck >/dev/null 2>&1; then
    if shellcheck -x -S warning "$NW" "$JET/06-always-on.sh" "$HERE/test-always-on.sh"; then pass; else fail "shellcheck"; fi
else
    echo "(shellcheck is not installed: skipped)"
fi

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
