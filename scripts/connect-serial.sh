#!/bin/bash
# First boot without a screen: open the Jetson's setup wizard over the USB cable
# (docs/SETUP.md step 2). macOS or Linux.
#
#   1. Card (or SSD) in the Jetson. USB DATA cable from the Jetson's micro-USB port
#      (Nano, Xavier NX) or USB-C data port (Orin) to this computer.
#   2. Plug in the Jetson's power. Wait about a minute.
#   3. Run:  scripts/connect-serial.sh
#
# Inside the wizard: arrow keys + Enter (Tab to reach <Ok>).
# If the screen stays blank, press Enter once. If it looks garbled (letters instead
# of box lines), quit and run this again: screen needs -U (UTF-8), which this uses.
# To leave screen afterwards: Ctrl-A, then K, then Y.

set -u

case "$(uname -s)" in
  Darwin) PATTERN="/dev/cu.usbmodem*" ;;
  *)      PATTERN="/dev/ttyACM*" ;;
esac
command -v screen >/dev/null 2>&1 || { echo "Please install 'screen' first (Linux: sudo apt install screen)."; exit 1; }

echo "Looking for the Jetson on USB (up to 2 minutes) ..."
PORT=""
for i in $(seq 1 60); do
  # shellcheck disable=SC2086
  PORT="$(ls $PATTERN 2>/dev/null | head -1)"
  [ -n "$PORT" ] && break
  sleep 2
done

if [ -z "$PORT" ]; then
  echo
  echo "No Jetson found on USB. Check:"
  echo "  - the cable is a DATA cable (many micro-USB cables only charge)"
  echo "  - it is in the Jetson's data port (micro-USB on Nano/Xavier NX, USB-C on Orin),"
  echo "    not in the power input"
  echo "  - the green power LED on the Jetson is on"
  echo "  - wait another minute after power-on, then run this again"
  echo "  - Linux: your user may need to be in the 'dialout' group (or use sudo)"
  exit 1
fi

echo "Found it: $PORT"
echo "Opening the setup wizard. If the window stays blank, press Enter."
echo "(To quit later: Ctrl-A, then K, then Y)"
sleep 2
# -U: UTF-8 mode. Without it the wizard's boxes and lines come out as garbage.
exec screen -U "$PORT" 115200
