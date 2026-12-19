#!/usr/bin/env bash
# profile.sh - show what this board is and which settings the setup scripts will use.
# Changes nothing. Run it on the Jetson before 02..06, and after editing nano-chat.conf.
#
#   ./profile.sh            readable summary and the llama-server command line
#   ./profile.sh --vars     KEY=value lines (for scripts and tests)
#
# Dry run on any computer (a Mac too), with a made-up board:
#   NC_SIM=orin-nano-8gb ./profile.sh
#   NC_SIM_MODEL="NVIDIA Jetson AGX Orin Developer Kit" NC_SIM_MEM_MB=30536 \
#     NC_SIM_L4T=R36.4.3 NC_SIM_UBUNTU=22.04 NC_SIM_CUDA=12.6 NC_SIM_CPUS=8 ./profile.sh
# Presets: nano-2gb nano-4gb xavier-nx-jp4 xavier-nx-8gb agx-xavier-32gb orin-nano-4gb
#          orin-nano-8gb orin-nx-16gb agx-orin-32gb agx-orin-64gb
# All NC_SIM_* variables are listed in board.sh. The other scripts take --dry-run
# with the same variables: 02 (system plan), 03 (CMake flags), 04 (downloads),
# 05 (the systemd units it would install), 06 (the always-on setup).
set -euo pipefail

MODE=summary
for arg in "$@"; do
    case "$arg" in
        --vars) MODE=vars ;;
        -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

total_bytes=0
for entry in "${DOWNLOADS[@]}"; do
    IFS='|' read -r _rel _repo _rev _file bytes _sha <<<"$entry"
    total_bytes=$((total_bytes + bytes))
done

if [ "$MODE" = vars ]; then
    q() { printf '%s=%q\n' "$1" "$2"; }
    q BOARD_MODEL "$BOARD_MODEL"; q BOARD_FAMILY "$BOARD_FAMILY"; q BOARD_SOC "$BOARD_SOC"
    q MEM_TOTAL_MB "$MEM_TOTAL_MB"; q L4T_VERSION "$L4T_VERSION"; q JETPACK "$JETPACK"
    q UBUNTU_VERSION "$UBUNTU_VERSION"; q PYTHON_VERSION "$PYTHON_VERSION"; q CUDA_VERSION "$CUDA_VERSION"
    q BOARD_CPUS "$BOARD_CPUS"; q BOARD_SIMULATED "$BOARD_SIMULATED"
    q PROFILE "$PROFILE"; q BUILD "$BUILD"; q CUDA_ARCH "$CUDA_ARCH"
    q MODELS "${MODEL_NAMES[*]}"; q PHOTO_MODELS "${PHOTO_MODELS[*]+${PHOTO_MODELS[*]}}"
    q DEFAULT_MODEL "$DEFAULT_MODEL"; q COMPACT_MODEL "$COMPACT_MODEL"
    q CTX_SIZE "$CTX_SIZE"; q THREADS "$THREADS"; q GPU_LAYERS "$GPU_LAYERS"
    q GPU_LAYERS_EFFECTIVE "$GPU_LAYERS_EFFECTIVE"; q GPU_MODE "$GPU_MODE"
    q GPU_READ_MODELS "${GPU_READ_NAMES[*]+${GPU_READ_NAMES[*]}}"; q LLAMA_ENVIRONMENT "$LLAMA_ENVIRONMENT"
    q CACHE_RAM "$CACHE_RAM"
    q IMAGE_MAX_TOKENS "$IMAGE_MAX_TOKENS"; q IMAGE_TOKENS "$IMAGE_TOKENS"; q MODELS_MAX "$MODELS_MAX"
    q LLAMA_PORT "$LLAMA_PORT"; q NANO_PORT "$NANO_PORT"; q MODELS_DIR "$MODELS_DIR"
    q DISABLE_DESKTOP "$DISABLE_DESKTOP"; q TRIM_SERVICES "$TRIM_SERVICES"; q POWER_MODE "$POWER_MODE"
    q SWAP_GB "$SWAP_GB"; q ZRAM "$ZRAM"; q WIFI_POWERSAVE "$WIFI_POWERSAVE"; q JOBS "$JOBS"
    q GGML_NATIVE "$GGML_NATIVE"; q LOWMEM "$LOWMEM"; q MIN_FREE_MB "$MIN_FREE_MB"
    q DOWNLOAD_BYTES "$total_bytes"; q LLAMA_ARGS "${LLAMA_ROUTER_ARGS[*]}"
    q CONF_FILE "$NC_CONF_FILE"; q CONF_USED "$NC_CONF_USED"
    q WATCHDOG_SEC "$WATCHDOG_SEC"; q PANIC_REBOOT_SEC "$PANIC_REBOOT_SEC"; q JOURNAL_MAX_MB "$JOURNAL_MAX_MB"
    q MEMGUARD "$MEMGUARD"; q MEMGUARD_MIN_MB "$MEMGUARD_MIN_MB"; q MEMGUARD_SEC "$MEMGUARD_SEC"
    q MEMGUARD_REBOOT_AFTER "$MEMGUARD_REBOOT_AFTER"; q NETWATCH "$NETWATCH"; q NETWATCH_TARGET "$NETWATCH_TARGET"
    q NETWATCH_RESTART_AFTER "$NETWATCH_RESTART_AFTER"; q NETWATCH_REBOOT_AFTER "$NETWATCH_REBOOT_AFTER"
    q NETWATCH_APP_AFTER "$NETWATCH_APP_AFTER"
    i=0
    for entry in "${DOWNLOADS[@]}"; do
        q "DOWNLOAD_$i" "$entry"
        i=$((i + 1))
    done
    exit 0
fi

yesno() { if [ "$1" = 1 ]; then echo "$2"; else echo "$3"; fi; }

printf '\nThis board%s\n' "$(yesno "$BOARD_SIMULATED" " (SIMULATED with NC_SIM_* variables)" "")"
printf '  %-14s %s\n' "Board" "${BOARD_MODEL:-unknown} (family $BOARD_FAMILY, SoC ${BOARD_SOC:-?}, CUDA arch ${CUDA_ARCH_DETECTED:-?})"
printf '  %-14s %s\n' "RAM" "${MEM_TOTAL_MB} MB total"
printf '  %-14s %s\n' "JetPack" "${JETPACK:-?} (L4T R${L4T_VERSION:-?}), Ubuntu ${UBUNTU_VERSION:-?}, Python $PYTHON_VERSION, CUDA $CUDA_VERSION"
printf '  %-14s %s\n' "CPU cores" "$BOARD_CPUS"
if [ "$IS_JETSON" != 1 ]; then
    printf '\n  This does not look like a Jetson (no /etc/nv_tegra_release).\n'
    printf '  For a dry run, pick a board: NC_SIM=orin-nano-8gb %s\n' "$0"
fi

printf '\nSettings (profile %s, %s)\n' "$PROFILE" "$PROFILE_REASON"
if [ "$NC_CONF_USED" = 1 ]; then
    printf '  %-14s %s\n' "Config file" "$NC_CONF_FILE (read)"
else
    printf '  %-14s %s\n' "Config file" "$NC_CONF_FILE (not there: board defaults)"
fi
printf '  %-14s %s\n' "llama.cpp" "$BUILD build ($BUILD_REASON)"
installed="$LLAMA_BUILD_KIND"
[ "$installed" != none ] || installed="not built yet"
printf '  %-14s %s\n' "Installed" "$installed"
printf '  %-14s %s\n' "Models" "$(human_gb "$total_bytes") to download into $MODELS_DIR"
for name in "${MODEL_NAMES[@]}"; do
    printf '  %-14s   %-16s %9s  photos: %-3s  %s\n' "" "$name" "$(human_gb "$(nc_model_bytes "$name")")" \
        "$(nc_model_field "$name" 2)" "$(nc_model_field "$name" 3)"
done
printf '  %-14s %s\n' "Chat default" "$DEFAULT_MODEL (the model picker has all of them)"
printf '  %-14s %s\n' "Nightly job" "$COMPACT_MODEL writes the memory at 03:00"
case "$GPU_MODE" in
    layers) gpu_note="$GPU_LAYERS_EFFECTIVE layers on the GPU" ;;
    read)   gpu_note="reads the prompts of ${GPU_READ_NAMES[*]:-no model}, layers stay in RAM (GPU_LAYERS=read)" ;;
    *)      gpu_note="not used" ;;
esac
if [ "$GPU_LAYERS" = auto ] && [ "$LLAMA_BUILD_KIND" = none ] && [ "$BUILD" = cuda ]; then
    gpu_note="$gpu_note (if the CUDA build works, else not used)"
fi
printf '  %-14s %s\n' "Context" "$CTX_SIZE tokens, $THREADS threads, prompt cache $CACHE_RAM MiB, photo up to $IMAGE_MAX_TOKENS tokens"
printf '  %-14s %s\n' "GPU" "$gpu_note"
printf '  %-14s %s\n' "Desktop" "$(yesno "$DISABLE_DESKTOP" "switched off (text console only; DISABLE_DESKTOP=1)" "kept (DISABLE_DESKTOP=0)")"
printf '  %-14s %s\n' "System" "power mode $POWER_MODE, swap file ${SWAP_GB} GiB, zram $ZRAM, unneeded services $(yesno "$TRIM_SERVICES" "off" "kept")"
printf '  %-14s %s\n' "Build" "$JOBS jobs, GGML_NATIVE=$GGML_NATIVE, LOWMEM=$LOWMEM"
printf '  %-14s %s\n' "Ports" "chat page $NANO_PORT (all interfaces), llama-server $LLAMA_PORT (127.0.0.1 only)"
if [ "$WATCHDOG_SEC" -gt 0 ]; then aon="hardware watchdog ${WATCHDOG_SEC} s"; else aon="no hardware watchdog"; fi
if [ "$PANIC_REBOOT_SEC" -gt 0 ]; then aon="$aon, reboot ${PANIC_REBOOT_SEC} s after a kernel panic"; fi
printf '  %-14s %s\n' "Always on" "$aon, journal kept (up to ${JOURNAL_MAX_MB} MB)"
if [ "$MEMGUARD" = on ]; then
    printf '  %-14s %s\n' "" "memory guard: free RAM below ${MEMGUARD_MIN_MB} MB for ${MEMGUARD_SEC} s -> kill a model process"
else
    printf '  %-14s %s\n' "" "memory guard off (MEMGUARD=off)"
fi
if [ "$NETWATCH" = on ]; then
    nw="network watch ($NETWATCH_TARGET): restart Wi-Fi after $NETWATCH_RESTART_AFTER min down"
    if [ "$NETWATCH_REBOOT_AFTER" -gt 0 ]; then nw="$nw, reboot after $NETWATCH_REBOOT_AFTER min"; fi
    printf '  %-14s %s\n' "" "$nw"
else
    printf '  %-14s %s\n' "" "network watch off (NETWATCH=off)"
fi
printf '\nllama-server command (llama-server.service):\n  %s %s\n\n' "$LLAMA_BIN" "${LLAMA_ROUTER_ARGS[*]}"
if [ "$GPU_MODE" = read ]; then
    printf 'with %s and %s:\n' "${LLAMA_ENVIRONMENT#Environment=}" "$LLAMA_PRESET_FILE"
    nc_models_preset | sed 's/^/  /'
    printf '\n'
fi
if [ "$PROFILE" != 2gb ]; then
    printf 'Only the Jetson Nano 2GB has been tested on real hardware. This profile should work,\n'
    printf 'but it is untested: please report how it goes (docs/HARDWARE.md).\n\n'
fi
