#!/bin/bash
# Flash a Jetson SD card image to a microSD card (macOS). docs/SETUP.md step 1.
#
#   scripts/flash-sd.sh                            list the disks that could be the SD card
#   sudo scripts/flash-sd.sh diskN [IMAGE]         erase diskN and write IMAGE to it
#
# IMAGE is NVIDIA's SD card image for your board, as downloaded (.zip) or unpacked
# (.img). Default: image/jetson-nano-2gb-jp461-sd-card-image.zip in this project
# (the Jetson Nano 2GB, JetPack 4.6.1). A .zip is streamed straight out of the zip,
# so it never has to be unpacked on this Mac (unpacked it is far bigger).
# Everything on the target disk is destroyed. On Linux or Windows, use balenaEtcher
# or NVIDIA's instructions instead (docs/HARDWARE.md).

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
DEFAULT_IMAGE="$HERE/../image/jetson-nano-2gb-jp461-sd-card-image.zip"
DEFAULT_IMAGE_BYTES=6561174717   # size NVIDIA serves for the default; a mismatch means a broken download
MIN_CARD_BYTES=30000000000       # refuse anything smaller than ~30 GB
MAX_CARD_BYTES=1100000000000     # refuse anything bigger than ~1.1 TB (not an SD card)

die() { echo "ERROR: $*" >&2; exit 1; }

info() { diskutil info -plist "$1" | plutil -extract "$2" raw -o - - 2>/dev/null || true; }

[ "$(uname -s)" = Darwin ] || die "this script is for macOS. Use balenaEtcher (any system) or 'dd' on Linux."

DISK="${1:-}"
IMAGE="${2:-$DEFAULT_IMAGE}"
CONFIRM=""
if [ "${2:-}" = "--confirm" ]; then IMAGE="$DEFAULT_IMAGE"; CONFIRM="${3:-}"; fi
if [ "${3:-}" = "--confirm" ]; then CONFIRM="${4:-}"; fi

if [ -z "$DISK" ]; then
  echo "External / removable disks on this Mac:"
  echo
  diskutil list external physical || true
  echo
  echo "Find the SD card above (check the size and name), then run:"
  echo "  sudo $0 diskN [path/to/sd-card-image.zip]"
  exit 0
fi

# ---- the target must look like an SD card -------------------------------
[[ "$DISK" =~ ^disk[0-9]+$ ]] || die "give a whole disk like 'disk4', not '$DISK'"
diskutil info "/dev/$DISK" >/dev/null 2>&1 || die "/dev/$DISK does not exist"

[ "$(info "/dev/$DISK" WholeDisk)" = "true" ] || die "$DISK is not a whole disk"
[ "$(info "/dev/$DISK" VirtualOrPhysical)" = "Physical" ] || die "$DISK is not a physical disk"
[ "$(info "/dev/$DISK" RemovableMediaOrExternalDevice)" = "true" ] \
  || die "$DISK is not removable or external. Refusing."

BOOT_PARENT="$(info / ParentWholeDisk)"
BOOT_STORE="$(info / APFSPhysicalStores.0.APFSPhysicalStore | sed -E 's/s[0-9]+$//')"
[ "$DISK" != "$BOOT_PARENT" ] || die "$DISK is the startup disk. Refusing."
[ "$DISK" != "$BOOT_STORE" ] || die "$DISK holds the startup disk. Refusing."

CARD_BYTES="$(info "/dev/$DISK" Size)"
[[ "$CARD_BYTES" =~ ^[0-9]+$ ]] || die "could not read the size of $DISK"
[ "$CARD_BYTES" -ge "$MIN_CARD_BYTES" ] || die "$DISK is only $((CARD_BYTES / 1000000000)) GB. JetPack needs at least a 32 GB card (64 GB or more recommended)."
[ "$CARD_BYTES" -le "$MAX_CARD_BYTES" ] || die "$DISK is $((CARD_BYTES / 1000000000)) GB. Too big to be an SD card. Refusing."

# ---- the image must be complete -----------------------------------------
[ -f "$IMAGE" ] || die "image not found: $IMAGE
Download the SD card image for your board from NVIDIA (docs/HARDWARE.md), then:
  sudo $0 $DISK path/to/the-image.zip"
case "$IMAGE" in
  *.zip)
    if [ "$(cd "$(dirname "$IMAGE")" && pwd)/$(basename "$IMAGE")" = "$(cd "$(dirname "$DEFAULT_IMAGE")" 2>/dev/null && pwd)/$(basename "$DEFAULT_IMAGE")" ]; then
      GOT_BYTES="$(stat -f %z "$IMAGE")"
      [ "$GOT_BYTES" = "$DEFAULT_IMAGE_BYTES" ] || die "image zip is $GOT_BYTES bytes, expected $DEFAULT_IMAGE_BYTES (download not finished?)"
    fi
    IMG="$(unzip -Z1 "$IMAGE" | grep -E '\.img$' || true)"
    [ "$(printf '%s\n' "$IMG" | grep -c .)" = "1" ] || die "expected exactly one .img inside the zip, found: ${IMG:-none}"
    IMG_BYTES="$(unzip -l "$IMAGE" "$IMG" | awk -v f="$IMG" '$NF == f { print $1 }')"
    read_image() { unzip -p "$IMAGE" "$IMG"; }
    ;;
  *.img)
    IMG="$(basename "$IMAGE")"
    IMG_BYTES="$(stat -f %z "$IMAGE")"
    read_image() { cat "$IMAGE"; }
    ;;
  *) die "the image must be a .zip or an .img file: $IMAGE" ;;
esac
[[ "$IMG_BYTES" =~ ^[0-9]+$ ]] || die "could not read the image size"
[ "$IMG_BYTES" -le "$CARD_BYTES" ] || die "image ($IMG_BYTES bytes) does not fit on $DISK ($CARD_BYTES bytes)"

# ---- last look before erasing -------------------------------------------
echo "About to ERASE this disk and write the Jetson image to it."
echo "Anything on it now (an old install, photos, ...) will be gone:"
echo
diskutil list "/dev/$DISK"
echo
echo "  Name:   $(info "/dev/$DISK" MediaName)"
echo "  Size:   $((CARD_BYTES / 1000000000)) GB"
echo "  Image:  $IMG ($((IMG_BYTES / 1000000000)) GB unpacked)"
echo

[ "$(id -u)" = "0" ] || die "needs admin rights. Run: sudo $0 $DISK${2:+ $2}"

if [ -z "$CONFIRM" ]; then
  read -r -p "Type '$DISK' to erase it and continue: " CONFIRM
fi
[ "$CONFIRM" = "$DISK" ] || die "confirmation did not match. Nothing was written."

# ---- write --------------------------------------------------------------
echo "Unmounting $DISK ..."
diskutil unmountDisk "/dev/$DISK"

echo "Writing (10 to 30 minutes, depending on the card reader) ..."
read_image | dd of="/dev/r$DISK" bs=4m status=progress
sync
echo

# ---- read it back and compare with the image ----------------------------
echo "Verifying (reads the card back, a few more minutes) ..."
diskutil unmountDisk "/dev/$DISK" >/dev/null 2>&1 || true
if cmp <(read_image) <(dd if="/dev/r$DISK" bs=4m 2>/dev/null | head -c "$IMG_BYTES"); then
  echo "Verified: the card matches the image."
else
  die "the card does NOT match the image. Flash again, or try another card/reader."
fi

diskutil eject "/dev/$DISK" || true
echo
echo "Done. Take the card out and put it in the Jetson's microSD slot"
echo "(on the Nano and Orin Nano developer kits: under the module)."
echo "If macOS says 'The disk you inserted was not readable', click Ignore or Eject."
echo "Never click Initialize: that would wipe the card again."
