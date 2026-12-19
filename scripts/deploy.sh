#!/bin/bash
# deploy.sh - copy the Jetson scripts and the chat app from this computer to the Jetson.
#
#   jetson/  ->  ~/nano-chat-setup/   (02..06 scripts, profile.sh, nano-chat.conf if you
#                                      made one, systemd unit templates)
#   app/     ->  ~/nano-chat/         (nano_chat.py, sysmon.py, compact.py, recall.py, static/)
#
# ~/nano-chat/memory/ on the Jetson is never touched: a local app/memory/ is
# not sent, and files are only added or replaced, never deleted.
# Uses ssh + tar (present on macOS and on the Jetson; rsync may not be).
#
# Usage:  scripts/deploy.sh USER@HOST [--restart]
#   --restart   also restart nano-chat.service afterwards (once 05-services.sh has run)
#
# Works on macOS (system bash 3.2, nothing from Homebrew) and Linux.
set -euo pipefail

usage() {
    echo "Usage: $0 USER@HOST [--restart]" >&2
    echo "  e.g. $0 <user>@<board>.local   (the user and host name you chose on first boot)" >&2
    exit 2
}

[ $# -ge 1 ] || usage
TARGET="$1"
shift
RESTART=0
while [ $# -gt 0 ]; do
    case "$1" in
        --restart) RESTART=1 ;;
        *) usage ;;
    esac
    shift
done
case "$TARGET" in
    -*|"") usage ;;
    *@*) ;;
    *) usage ;;
esac

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -d "$ROOT/jetson" ] || { echo "ERROR: $ROOT/jetson not found" >&2; exit 1; }
[ -d "$ROOT/app" ] || { echo "ERROR: $ROOT/app not found" >&2; exit 1; }
if [ ! -f "$ROOT/app/nano_chat.py" ]; then
    echo "WARNING: app/nano_chat.py does not exist yet; copying app/ as it is." >&2
fi

# Staging copy with the final layout, minus things that must not be sent.
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/nano-deploy.XXXXXX")"
# One SSH connection for every step (one password prompt at most).
CTL="/tmp/nano-deploy-$$.sock"   # short path: macOS limits socket paths to 104 chars
SSH_OPTS="-o ConnectTimeout=15 -o ControlMaster=auto -o ControlPath=$CTL -o ControlPersist=60"
cleanup() {
    rm -rf "$STAGE"
    # shellcheck disable=SC2086
    ssh $SSH_OPTS -O exit "$TARGET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

mkdir -p "$STAGE/nano-chat-setup" "$STAGE/nano-chat"
cp -R "$ROOT/jetson/." "$STAGE/nano-chat-setup/"
cp -R "$ROOT/app/." "$STAGE/nano-chat/"
rm -rf "$STAGE/nano-chat/memory" "$STAGE/nano-chat/chats" "$STAGE/nano-chat/photos" "$STAGE/nano-chat-setup/tests"
find "$STAGE" \( -name '.DS_Store' -o -name '._*' -o -name '__pycache__' -o -name '*.pyc' -o -name '.git' \) \
    -prune -exec rm -rf {} +
chmod 755 "$STAGE"/nano-chat-setup/*.sh

echo "==> Sending to $TARGET:"
(cd "$STAGE" && find . -type f | sed 's|^\./|    ~/|' | sort)

# ustar format: no macOS extended attributes, so GNU tar on the Jetson has nothing
# to warn about; COPYFILE_DISABLE stops macOS tar from adding ._ files.
# shellcheck disable=SC2086
COPYFILE_DISABLE=1 tar --format ustar -C "$STAGE" -cf - nano-chat-setup nano-chat \
    | ssh $SSH_OPTS "$TARGET" '
        set -e
        umask 022
        tar -xf - -C "$HOME" --no-same-owner
        echo "==> Unpacked into $HOME/nano-chat-setup and $HOME/nano-chat"
        if [ -d "$HOME/nano-chat/memory" ]; then
            echo "    ~/nano-chat/memory/ left untouched"
        fi'

if [ "$RESTART" -eq 1 ]; then
    echo "==> Restarting nano-chat.service (sudo may ask for the Jetson password)"
    # shellcheck disable=SC2086
    ssh -t $SSH_OPTS "$TARGET" '
        if systemctl cat nano-chat.service >/dev/null 2>&1; then
            sudo systemctl restart nano-chat.service && echo "    restarted"
        else
            echo "    nano-chat.service is not installed yet: run ~/nano-chat-setup/05-services.sh"
        fi'
fi

cat <<EOF

Done. Next, on the Jetson (docs/SETUP.md):
    ssh $TARGET
    tmux                        # keeps long steps alive if SSH drops
    cd ~/nano-chat-setup
    ./profile.sh                # what was detected and what will be installed
    ./02-system.sh              # then: sudo reboot, and run it once more
    ./03-build-llama.sh         # 40 min to 1-2 hours
    ./04-models.sh
    ./05-services.sh
EOF
