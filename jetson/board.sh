# shellcheck shell=bash
# board.sh - board detection, profiles (RAM tiers), the config file and the model
# catalog. Sourced by common.sh; it only sets variables, so it also runs on a Mac
# for dry runs (see profile.sh and the NC_SIM_* variables below).
#
# Order: nc_detect (what board is this?) -> nc_load_config (nano-chat.conf, then
# environment variables win) -> nc_apply_profile (fill everything still empty from
# the RAM tier) -> nc_resolve (model list, downloads, llama-server arguments).
#
# Written for bash 3.2 too (the macOS /bin/bash), so dry runs work on a Mac.

NC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Every setting that nano-chat.conf or the environment can set. See nano-chat.conf.example.
NC_KEYS="PROFILE BUILD MODELS DEFAULT_MODEL COMPACT_MODEL CTX_SIZE THREADS GPU_LAYERS
GPU_READ_MODELS CACHE_RAM IMAGE_MAX_TOKENS MODELS_MAX LLAMA_PORT NANO_PORT MODELS_DIR DISABLE_DESKTOP
TRIM_SERVICES POWER_MODE SWAP_GB ZRAM WIFI_POWERSAVE JOBS GGML_NATIVE LOWMEM CUDA_ARCH
EXTRA_LLAMA_ARGS WATCHDOG_SEC PANIC_REBOOT_SEC MEMGUARD MEMGUARD_MIN_MB MEMGUARD_SEC
MEMGUARD_REBOOT_AFTER NETWATCH NETWATCH_TARGET NETWATCH_RESTART_AFTER NETWATCH_REBOOT_AFTER
NETWATCH_APP_AFTER JOURNAL_MAX_MB"

# Where 03-build-llama.sh records which llama-server it installed ("cpu" or "cuda ...").
LLAMA_BUILD_STAMP="/usr/local/share/nano-chat/llama-build"

# Per-model llama-server settings for GPU_LAYERS=read (05-services.sh writes it).
LLAMA_PRESET_FILE="/usr/local/share/nano-chat/models-preset.ini"

# ---------------------------------------------------------------------------
# Model catalog. One line per file:
#   model name | path under MODELS_DIR | Hugging Face repo | commit | file in repo | bytes | sha256
# Files are pinned to a commit, so they cannot change under us; 04-models.sh checks
# size and SHA-256. Every URL was checked to exist (HEAD of
# https://huggingface.co/<repo>/resolve/<commit>/<file>: size and sha256 match).
# The router names a model after its folder (photo models: weights + mmproj file in
# one folder) or after the file without .gguf (text-only models).
# ---------------------------------------------------------------------------
MODEL_FILES=(
    "qwen3.5-0.8b|qwen3.5-0.8b/Qwen3.5-0.8B-Q4_K_M.gguf|unsloth/Qwen3.5-0.8B-GGUF|6ab461498e2023f6e3c1baea90a8f0fe38ab64d0|Qwen3.5-0.8B-Q4_K_M.gguf|532517120|bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517"
    "qwen3.5-0.8b|qwen3.5-0.8b/mmproj-F16.gguf|unsloth/Qwen3.5-0.8B-GGUF|6ab461498e2023f6e3c1baea90a8f0fe38ab64d0|mmproj-F16.gguf|204987232|56e4c6cfe73b0c82e3e82bc518d7591997e61d81f723fc41a586f4fa69ea2453"
    "lfm2.5-vl-450m|lfm2.5-vl-450m/LFM2.5-VL-450M-Q4_K_M.gguf|LiquidAI/LFM2.5-VL-450M-GGUF|1abed04b6fe71314d8c446a1371c03d7c332266d|LFM2.5-VL-450M-Q4_K_M.gguf|229313568|1093f1331319199bbcacdbd7ecc9aa6e5678db6b55073948d0f508be90c8ab68"
    "lfm2.5-vl-450m|lfm2.5-vl-450m/mmproj-LFM2.5-VL-450m-Q8_0.gguf|LiquidAI/LFM2.5-VL-450M-GGUF|1abed04b6fe71314d8c446a1371c03d7c332266d|mmproj-LFM2.5-VL-450m-Q8_0.gguf|102815168|ebfc428baa37efad8bae93864f914b2634a09009f91ad59f974fe1a1565d8561"
    "qwen3.5-2b-text|qwen3.5-2b-text.gguf|unsloth/Qwen3.5-2B-GGUF|f6d5376be1edb4d416d56da11e5397a961aca8ae|Qwen3.5-2B-Q4_K_M.gguf|1280835840|aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223"
    "lfm2.5-vl-1.6b|lfm2.5-vl-1.6b/LFM2.5-VL-1.6B-Q4_K_M.gguf|LiquidAI/LFM2.5-VL-1.6B-GGUF|36fc16bc95133424921bcc3da009e83b2f23ffb5|LFM2.5-VL-1.6B-Q4_K_M.gguf|730896256|aefc3c97c9eb30d9c0dd6af4c38250f5f5106b57c8cf92de7914c7d0a9c94da2"
    "lfm2.5-vl-1.6b|lfm2.5-vl-1.6b/mmproj-LFM2.5-VL-1.6b-Q8_0.gguf|LiquidAI/LFM2.5-VL-1.6B-GGUF|36fc16bc95133424921bcc3da009e83b2f23ffb5|mmproj-LFM2.5-VL-1.6b-Q8_0.gguf|583109888|2ce89e610c56f3198ece2b86cf61743a08b9307279c89125eb2412ebb908689d"
    "qwen3.5-4b|qwen3.5-4b/Qwen3.5-4B-Q4_K_M.gguf|unsloth/Qwen3.5-4B-GGUF|e87f176479d0855a907a41277aca2f8ee7a09523|Qwen3.5-4B-Q4_K_M.gguf|2740937888|00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4"
    "qwen3.5-4b|qwen3.5-4b/mmproj-F16.gguf|unsloth/Qwen3.5-4B-GGUF|e87f176479d0855a907a41277aca2f8ee7a09523|mmproj-F16.gguf|672423616|cd88edcf8d031894960bb0c9c5b9b7e1fea6ebee02b9f7ce925a00d12891f864"
    "qwen3.5-9b|qwen3.5-9b/Qwen3.5-9B-Q4_K_M.gguf|unsloth/Qwen3.5-9B-GGUF|3885219b6810b007914f3a7950a8d1b469d598a5|Qwen3.5-9B-Q4_K_M.gguf|5680522464|03b74727a860a56338e042c4420bb3f04b2fec5734175f4cb9fa853daf52b7e8"
    "qwen3.5-9b|qwen3.5-9b/mmproj-F16.gguf|unsloth/Qwen3.5-9B-GGUF|3885219b6810b007914f3a7950a8d1b469d598a5|mmproj-F16.gguf|918166080|f70dc3509053962b0d0d3ee8a7eacebf5d60aa560cad78254ae8698516ae029f"
    "qwen3.5-35b-a3b|qwen3.5-35b-a3b/Qwen3.5-35B-A3B-UD-IQ4_XS.gguf|unsloth/Qwen3.5-35B-A3B-GGUF|bc014a17be43adabd7066b7a86075ff935c6a4e2|Qwen3.5-35B-A3B-UD-IQ4_XS.gguf|17486174848|745def087c9ec34d12a94eb9b31eb52dba958b36def510b7e8f6f2e6bf1be123"
    "qwen3.5-35b-a3b|qwen3.5-35b-a3b/mmproj-F16.gguf|unsloth/Qwen3.5-35B-A3B-GGUF|bc014a17be43adabd7066b7a86075ff935c6a4e2|mmproj-F16.gguf|899283648|a516ab92e8240da4734d68352bdfba84c16e830ee40010b8fac80d69c77272ff"
)
# model name | photos | license | what it is (docs/MODELS.md has the details)
MODEL_INFO=(
    "qwen3.5-0.8b|yes|Apache-2.0|Qwen3.5 0.8B, Q4_K_M + vision projector F16"
    "lfm2.5-vl-450m|yes|LFM Open License v1.0|LiquidAI LFM2.5-VL 450M, Q4_K_M + vision projector Q8_0"
    "qwen3.5-2b-text|no|Apache-2.0|Qwen3.5 2B, Q4_K_M, text only"
    "lfm2.5-vl-1.6b|yes|LFM Open License v1.0|LiquidAI LFM2.5-VL 1.6B, Q4_K_M + vision projector Q8_0"
    "qwen3.5-4b|yes|Apache-2.0|Qwen3.5 4B, Q4_K_M + vision projector F16"
    "qwen3.5-9b|yes|Apache-2.0|Qwen3.5 9B, Q4_K_M + vision projector F16"
    "qwen3.5-35b-a3b|yes|Apache-2.0|Qwen3.5 35B-A3B (mixture of experts, 3B active), UD-IQ4_XS + vision projector F16"
)

# ---------------------------------------------------------------------------
# Simulation (dry runs on a Mac or PC). Any of these makes detection use them
# instead of the real files:
#   NC_SIM=<preset>       a preset below (single values can still be overridden)
#   NC_SIM_MODEL          /proc/device-tree/model, e.g. "NVIDIA Jetson Orin Nano Developer Kit"
#   NC_SIM_SOC            tegra210 | tegra186 | tegra194 | tegra234 (else guessed from the model)
#   NC_SIM_MEM_MB         MemTotal in MB
#   NC_SIM_L4T            "R36.4.3" or the first line of /etc/nv_tegra_release
#   NC_SIM_UBUNTU         18.04 | 20.04 | 22.04
#   NC_SIM_PYTHON         python3 version, e.g. 3.10.12
#   NC_SIM_CUDA           CUDA version of /usr/local/cuda/bin/nvcc, or "none"
#   NC_SIM_CPUS           number of CPU cores
#   NC_SIM_LLAMA_BUILD    cpu | cuda | none: the llama-server that is "installed"
#   NC_SIM_USER, NC_SIM_HOME   user and home folder for rendered units (default jetson, /home/jetson)
# ---------------------------------------------------------------------------
NC_SIM_PRESETS="nano-2gb nano-4gb xavier-nx-jp4 xavier-nx-8gb agx-xavier-32gb orin-nano-4gb orin-nano-8gb orin-nx-16gb agx-orin-32gb agx-orin-64gb"

nc_sim_preset() {
    local m soc mem l4t ub py cuda cpus
    case "$1" in
        nano-2gb)        m="NVIDIA Jetson Nano 2GB Developer Kit"; soc=tegra210; mem=1980;  l4t=R32.7.1; ub=18.04; py=3.6.9;   cuda=10.2; cpus=4 ;;
        nano-4gb)        m="NVIDIA Jetson Nano Developer Kit";     soc=tegra210; mem=3964;  l4t=R32.7.4; ub=18.04; py=3.6.9;   cuda=10.2; cpus=4 ;;
        xavier-nx-jp4)   m="NVIDIA Jetson Xavier NX Developer Kit"; soc=tegra194; mem=7765; l4t=R32.7.4; ub=18.04; py=3.6.9;   cuda=10.2; cpus=6 ;;
        xavier-nx-8gb)   m="NVIDIA Jetson Xavier NX Developer Kit"; soc=tegra194; mem=7765; l4t=R35.6.0; ub=20.04; py=3.8.10;  cuda=11.4; cpus=6 ;;
        agx-xavier-32gb) m="Jetson-AGX";                            soc=tegra194; mem=31001; l4t=R35.6.0; ub=20.04; py=3.8.10; cuda=11.4; cpus=8 ;;
        orin-nano-4gb)   m="NVIDIA Jetson Orin Nano Developer Kit"; soc=tegra234; mem=3450; l4t=R36.4.3; ub=22.04; py=3.10.12; cuda=12.6; cpus=6 ;;
        orin-nano-8gb)   m="NVIDIA Jetson Orin Nano Engineering Reference Developer Kit Super"; soc=tegra234; mem=7620; l4t=R36.4.3; ub=22.04; py=3.10.12; cuda=12.6; cpus=6 ;;
        orin-nx-16gb)    m="NVIDIA Jetson Orin NX Engineering Reference Developer Kit"; soc=tegra234; mem=15656; l4t=R36.4.3; ub=22.04; py=3.10.12; cuda=12.6; cpus=8 ;;
        agx-orin-32gb)   m="NVIDIA Jetson AGX Orin Developer Kit";  soc=tegra234; mem=30536; l4t=R36.4.3; ub=22.04; py=3.10.12; cuda=12.6; cpus=8 ;;
        agx-orin-64gb)   m="NVIDIA Jetson AGX Orin Developer Kit";  soc=tegra234; mem=62841; l4t=R36.4.3; ub=22.04; py=3.10.12; cuda=12.6; cpus=12 ;;
        *) return 1 ;;
    esac
    : "${NC_SIM_MODEL:=$m}" "${NC_SIM_SOC:=$soc}" "${NC_SIM_MEM_MB:=$mem}" "${NC_SIM_L4T:=$l4t}"
    : "${NC_SIM_UBUNTU:=$ub}" "${NC_SIM_PYTHON:=$py}" "${NC_SIM_CUDA:=$cuda}" "${NC_SIM_CPUS:=$cpus}"
    return 0
}

_nc_lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# ---------------------------------------------------------------------------
# Detection. Sets NC_USER NC_GROUP NC_HOME BOARD_MODEL BOARD_FAMILY BOARD_SOC CUDA_ARCH_DETECTED MEM_TOTAL_MB
# L4T_MAJOR L4T_VERSION JETPACK UBUNTU_VERSION UBUNTU_CODENAME PYTHON_VERSION
# CUDA_VERSION NVCC BOARD_CPUS BOARD_SIMULATED IS_JETSON.
# ---------------------------------------------------------------------------
nc_detect() {
    local v raw re lm
    BOARD_SIMULATED=0
    if [ -n "${NC_SIM:-}" ]; then
        nc_sim_preset "$NC_SIM" || die "Unknown NC_SIM preset '$NC_SIM'. Presets: $NC_SIM_PRESETS"
    fi
    for v in NC_SIM_MODEL NC_SIM_SOC NC_SIM_MEM_MB NC_SIM_L4T NC_SIM_UBUNTU NC_SIM_PYTHON NC_SIM_CUDA NC_SIM_CPUS; do
        if [ -n "${!v:-}" ]; then BOARD_SIMULATED=1; fi
    done

    # Home folder and user the services run as (a simulation uses a made-up one)
    if [ "$BOARD_SIMULATED" = 1 ]; then
        NC_USER="${NC_SIM_USER:-jetson}"
        NC_GROUP="$NC_USER"
        NC_HOME="${NC_SIM_HOME:-/home/$NC_USER}"
    else
        NC_USER="$(id -un)"
        NC_GROUP="$(id -gn)"
        NC_HOME="$HOME"
    fi

    # Board name
    if [ "$BOARD_SIMULATED" = 1 ]; then
        BOARD_MODEL="${NC_SIM_MODEL:-unknown board}"
    elif [ -r /proc/device-tree/model ]; then
        BOARD_MODEL="$(tr -d '\000' </proc/device-tree/model 2>/dev/null || true)"
    else
        BOARD_MODEL=""
    fi

    # SoC, from the device tree "compatible" list (tegra210 = Nano, tegra194 = Xavier, ...)
    BOARD_SOC=""
    if [ "$BOARD_SIMULATED" = 1 ]; then
        BOARD_SOC="${NC_SIM_SOC:-}"
    elif [ -r /proc/device-tree/compatible ]; then
        raw="$(tr '\000' ' ' </proc/device-tree/compatible 2>/dev/null || true)"
        case "$raw" in
            *tegra234*) BOARD_SOC=tegra234 ;;
            *tegra194*) BOARD_SOC=tegra194 ;;
            *tegra186*) BOARD_SOC=tegra186 ;;
            *tegra210*) BOARD_SOC=tegra210 ;;
            *tegra264*) BOARD_SOC=tegra264 ;;
        esac
    fi

    # Family from the board name (the SoC fills in when the name is unusual)
    lm="$(_nc_lower "$BOARD_MODEL")"
    case "$lm" in
        *"orin nano"*) BOARD_FAMILY=orin-nano ;;
        *"orin nx"*) BOARD_FAMILY=orin-nx ;;
        *orin*) BOARD_FAMILY=agx-orin ;;
        *"xavier nx"*) BOARD_FAMILY=xavier-nx ;;
        *xavier*|*jetson-agx*) BOARD_FAMILY=agx-xavier ;;
        *"nano 2gb"*) BOARD_FAMILY=nano-2gb ;;
        *nano*) BOARD_FAMILY=nano ;;
        *tx2*|*quill*|*lanai*) BOARD_FAMILY=tx2 ;;
        *tx1*) BOARD_FAMILY=tx1 ;;
        *thor*) BOARD_FAMILY=thor ;;
        *)
            case "$BOARD_SOC" in
                tegra234) BOARD_FAMILY=orin ;;
                tegra194) BOARD_FAMILY=xavier ;;
                tegra210) BOARD_FAMILY=nano ;;
                tegra186) BOARD_FAMILY=tx2 ;;
                *) BOARD_FAMILY=unknown ;;
            esac ;;
    esac
    if [ -z "$BOARD_SOC" ]; then
        case "$BOARD_FAMILY" in
            orin*|agx-orin) BOARD_SOC=tegra234 ;;
            xavier*|agx-xavier) BOARD_SOC=tegra194 ;;
            nano*|tx1) BOARD_SOC=tegra210 ;;
            tx2) BOARD_SOC=tegra186 ;;
        esac
    fi
    case "$BOARD_SOC" in
        tegra210) CUDA_ARCH_DETECTED=53 ;;
        tegra186) CUDA_ARCH_DETECTED=62 ;;
        tegra194) CUDA_ARCH_DETECTED=72 ;;
        tegra234) CUDA_ARCH_DETECTED=87 ;;
        *) CUDA_ARCH_DETECTED="" ;;
    esac

    # RAM
    if [ "$BOARD_SIMULATED" = 1 ]; then
        MEM_TOTAL_MB="${NC_SIM_MEM_MB:-0}"
    elif [ -r /proc/meminfo ]; then
        MEM_TOTAL_MB="$(awk '/^MemTotal:/ { print int($2 / 1024) }' /proc/meminfo)"
    else
        MEM_TOTAL_MB=0
    fi
    case "$MEM_TOTAL_MB" in ''|*[!0-9]*) MEM_TOTAL_MB=0 ;; esac

    # L4T release: "# R32 (release), REVISION: 7.1, GCID: ..." -> 32 and 32.7.1
    L4T_MAJOR=""
    L4T_VERSION=""
    if [ "$BOARD_SIMULATED" = 1 ]; then
        raw="${NC_SIM_L4T:-}"
    elif [ -r /etc/nv_tegra_release ]; then
        raw="$(head -n 1 /etc/nv_tegra_release 2>/dev/null || true)"
    else
        raw=""
    fi
    re='R([0-9]+)[^0-9]*REVISION:[[:space:]]*([0-9.]+)'
    if [[ $raw =~ $re ]]; then
        L4T_MAJOR="${BASH_REMATCH[1]}"
        L4T_VERSION="${BASH_REMATCH[1]}.${BASH_REMATCH[2]%.}"
    else
        re='^R?([0-9]+)\.([0-9.]+)$'
        if [[ $raw =~ $re ]]; then
            L4T_MAJOR="${BASH_REMATCH[1]}"
            L4T_VERSION="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
        fi
    fi
    case "$L4T_MAJOR" in
        32) JETPACK=4 ;;
        34|35) JETPACK=5 ;;
        36) JETPACK=6 ;;
        38) JETPACK=7 ;;
        *) JETPACK="" ;;
    esac
    IS_JETSON=0
    if [ -n "$L4T_MAJOR" ]; then IS_JETSON=1; fi

    # Ubuntu
    UBUNTU_VERSION=""
    UBUNTU_CODENAME=""
    if [ "$BOARD_SIMULATED" = 1 ]; then
        UBUNTU_VERSION="${NC_SIM_UBUNTU:-}"
    elif [ -r /etc/os-release ]; then
        UBUNTU_VERSION="$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")"
        UBUNTU_CODENAME="$(. /etc/os-release && printf '%s' "${VERSION_CODENAME:-}")"
    fi
    if [ -z "$UBUNTU_CODENAME" ]; then
        case "$UBUNTU_VERSION" in
            18.04) UBUNTU_CODENAME=bionic ;;
            20.04) UBUNTU_CODENAME=focal ;;
            22.04) UBUNTU_CODENAME=jammy ;;
            24.04) UBUNTU_CODENAME=noble ;;
        esac
    fi

    # Python
    if [ "$BOARD_SIMULATED" = 1 ]; then
        PYTHON_VERSION="${NC_SIM_PYTHON:-unknown}"
    else
        PYTHON_VERSION="$(python3 -c 'import platform; print(platform.python_version())' 2>/dev/null || echo none)"
    fi

    # CUDA toolkit (nvcc). JetPack images put it in /usr/local/cuda.
    NVCC=""
    CUDA_VERSION=none
    if [ "$BOARD_SIMULATED" = 1 ]; then
        CUDA_VERSION="${NC_SIM_CUDA:-none}"
        [ "$CUDA_VERSION" = none ] || NVCC=/usr/local/cuda/bin/nvcc
    else
        for v in /usr/local/cuda/bin/nvcc "$(command -v nvcc 2>/dev/null || true)"; do
            if [ -n "$v" ] && [ -x "$v" ]; then
                NVCC="$v"
                break
            fi
        done
        if [ -n "$NVCC" ]; then
            raw="$("$NVCC" --version 2>/dev/null || true)"
            re='release ([0-9]+\.[0-9]+)'
            if [[ $raw =~ $re ]]; then
                CUDA_VERSION="${BASH_REMATCH[1]}"
            else
                CUDA_VERSION=unknown
            fi
        fi
    fi

    # CPU cores (all present cores, also those a low power mode switched off)
    if [ "$BOARD_SIMULATED" = 1 ]; then
        BOARD_CPUS="${NC_SIM_CPUS:-4}"
    elif [ -r /sys/devices/system/cpu/present ]; then
        BOARD_CPUS="$(awk -F, '{ n = 0; for (i = 1; i <= NF; i++) { split($i, r, "-"); n += (r[2] == "" ? 1 : r[2] - r[1] + 1) } print n }' /sys/devices/system/cpu/present)"
    else
        BOARD_CPUS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)"
    fi
    case "$BOARD_CPUS" in ''|*[!0-9]*|0) BOARD_CPUS=4 ;; esac
}

# ---------------------------------------------------------------------------
# Config: nano-chat.conf next to these scripts (or the file in NC_CONF), then
# environment variables, which win over the file.
# ---------------------------------------------------------------------------
nc_load_config() {
    local k f v
    NC_CONF_FILE="${NC_CONF:-$NC_DIR/nano-chat.conf}"
    NC_CONF_USED=0
    # remember what the environment set
    for k in $NC_KEYS; do
        if [ -n "${!k+x}" ]; then
            printf -v "_NC_ENV_$k" '%s' 1
            printf -v "_NC_VAL_$k" '%s' "${!k}"
        else
            printf -v "_NC_ENV_$k" '%s' 0
        fi
    done
    if [ -f "$NC_CONF_FILE" ]; then
        # shellcheck disable=SC1090
        . "$NC_CONF_FILE" || die "Could not read $NC_CONF_FILE"
        NC_CONF_USED=1
    fi
    for k in $NC_KEYS; do
        f="_NC_ENV_$k"
        if [ "${!f}" = 1 ]; then
            v="_NC_VAL_$k"
            printf -v "$k" '%s' "${!v}"
        fi
    done
}

# Which tier a RAM size falls in. MemTotal is below the label (a 2 GB board shows ~1980 MB).
nc_tier_for_mb() {
    local mb="$1"
    if [ "$mb" -lt 3000 ]; then echo 2gb
    elif [ "$mb" -lt 6000 ]; then echo 4gb
    elif [ "$mb" -lt 12000 ]; then echo 8gb
    elif [ "$mb" -lt 24000 ]; then echo 16gb
    else echo 32gb
    fi
}

# What llama-server is installed: cpu | cuda | none
nc_llama_build_kind() {
    local out
    if [ -n "${NC_SIM_LLAMA_BUILD:-}" ]; then
        echo "$NC_SIM_LLAMA_BUILD"
    elif [ "${BOARD_SIMULATED:-0}" = 1 ]; then
        echo none
    elif [ -r "$LLAMA_BUILD_STAMP" ]; then
        out="$(head -n 1 "$LLAMA_BUILD_STAMP" 2>/dev/null || true)"
        echo "${out%% *}"
    elif [ -x "${LLAMA_BIN:-/usr/local/bin/llama-server}" ]; then
        out="$(ldd "${LLAMA_BIN:-/usr/local/bin/llama-server}" 2>/dev/null || true)"
        case "$out" in
            *libcuda*|*libcudart*) echo cuda ;;
            *) echo cpu ;;
        esac
    else
        echo none
    fi
}

_nc_int() {   # _nc_int NAME VALUE: die unless VALUE is a whole number
    case "$2" in
        ''|*[!0-9]*) die "$1 must be a whole number, got '$2' (check nano-chat.conf and the environment)." ;;
    esac
}
_nc_bool() {
    case "$2" in
        0|1) : ;;
        *) die "$1 must be 0 or 1, got '$2'." ;;
    esac
}
_nc_onoff() {
    case "$2" in
        on|off) : ;;
        *) die "$1 must be on or off, got '$2'." ;;
    esac
}
_nc_in_list() {   # _nc_in_list WORD LIST
    case " $2 " in *" $1 "*) return 0 ;; esac
    return 1
}

# Catalog lookups
nc_catalog_names() {
    local line out=""
    for line in "${MODEL_INFO[@]}"; do
        out="$out ${line%%|*}"
    done
    printf '%s' "${out# }"
}
nc_model_field() {   # nc_model_field NAME FIELD(2=photos 3=license 4=about)
    local line
    for line in "${MODEL_INFO[@]}"; do
        if [ "${line%%|*}" = "$1" ]; then
            printf '%s' "$line" | cut -d'|' -f"$2"
            return 0
        fi
    done
    return 1
}
nc_model_bytes() {
    local line total=0 name rest bytes
    for line in "${MODEL_FILES[@]}"; do
        name="${line%%|*}"
        [ "$name" = "$1" ] || continue
        rest="${line#*|*|*|*|*|}"
        bytes="${rest%%|*}"
        total=$((total + bytes))
    done
    echo "$total"
}

# ---------------------------------------------------------------------------
# Profile defaults per RAM tier. Only fills settings that are still empty.
# The 2gb tier is exactly the configuration of the tested Jetson Nano 2GB.
# ---------------------------------------------------------------------------
nc_apply_profile() {
    local base="qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text"
    local d_models d_default d_compact d_ctx d_img d_cache d_desktop d_swap d_jobs d_lowmem d_threads d_gpu_read

    PROFILE="${PROFILE:-auto}"
    PROFILE_REASON="set in the config"
    if [ "$PROFILE" = auto ]; then
        if [ "$MEM_TOTAL_MB" -gt 0 ]; then
            PROFILE="$(nc_tier_for_mb "$MEM_TOTAL_MB")"
            PROFILE_REASON="auto: ${MEM_TOTAL_MB} MB RAM"
        else
            PROFILE=2gb
            PROFILE_REASON="auto: RAM size unknown, smallest tier"
        fi
    fi
    d_threads="$BOARD_CPUS"
    case "$PROFILE" in
        2gb)  d_models="$base"; d_default=qwen3.5-0.8b; d_compact=qwen3.5-2b-text
              d_ctx=4096; d_img=384; d_cache=0; d_desktop=1; d_swap=8; d_jobs=2; d_lowmem=1; d_threads=4 ;;
        4gb)  d_models="$base lfm2.5-vl-1.6b"; d_default=qwen3.5-0.8b; d_compact=qwen3.5-2b-text
              d_ctx=4096; d_img=384; d_cache=0; d_desktop=1; d_swap=8; d_jobs=2; d_lowmem=1 ;;
        8gb)  d_models="$base lfm2.5-vl-1.6b qwen3.5-4b"; d_default=qwen3.5-4b; d_compact=qwen3.5-4b
              d_ctx=8192; d_img=768; d_cache=0; d_desktop=1; d_swap=8; d_jobs=4; d_lowmem=0 ;;
        16gb) d_models="$base qwen3.5-4b qwen3.5-9b"; d_default=qwen3.5-9b; d_compact=qwen3.5-9b
              d_ctx=16384; d_img=768; d_cache=1024; d_desktop=0; d_swap=4; d_jobs=6; d_lowmem=0 ;;
        32gb) d_models="$base qwen3.5-9b qwen3.5-35b-a3b"; d_default=qwen3.5-35b-a3b; d_compact=qwen3.5-9b
              d_ctx=32768; d_img=768; d_cache=4096; d_desktop=0; d_swap=4; d_jobs=8; d_lowmem=0 ;;
        *) die "PROFILE must be auto, 2gb, 4gb, 8gb, 16gb or 32gb, got '$PROFILE'." ;;
    esac
    [ "$d_jobs" -le "$BOARD_CPUS" ] || d_jobs="$BOARD_CPUS"
    # GPU_LAYERS=read: the models whose prompts the GPU reads. On the Nano 2GB the GPU code
    # adds ~0.5 GB per model process: tested with these two; the 2B does not fit next to it.
    case "$PROFILE" in
        2gb|4gb) d_gpu_read="lfm2.5-vl-450m qwen3.5-0.8b" ;;
        *)       d_gpu_read="$d_models" ;;
    esac

    # Build: CPU on JetPack 4 (CUDA 10.2 is too old for current llama.cpp), CUDA on
    # JetPack 5/6 when nvcc is there (with an automatic CPU fallback in 03-build-llama.sh).
    BUILD="${BUILD:-auto}"
    BUILD_REASON="set in the config"
    case "$BUILD" in
        auto)
            if [ -n "$JETPACK" ] && [ "$JETPACK" -ge 5 ] 2>/dev/null; then
                if [ -n "$NVCC" ] && [ -n "${CUDA_ARCH:-$CUDA_ARCH_DETECTED}" ]; then
                    BUILD=cuda
                    BUILD_REASON="JetPack $JETPACK with CUDA $CUDA_VERSION: GPU build, CPU build if it fails"
                else
                    BUILD=cpu
                    BUILD_REASON="JetPack $JETPACK but no CUDA toolkit (nvcc) found: CPU build (sudo apt install nvidia-jetpack, then BUILD=auto)"
                fi
            elif [ "$JETPACK" = 4 ]; then
                BUILD=cpu
                BUILD_REASON="JetPack 4 has CUDA ${CUDA_VERSION}, too old for current llama.cpp: CPU build"
            else
                BUILD=cpu
                BUILD_REASON="JetPack version unknown: CPU build"
            fi ;;
        cpu|cuda) : ;;
        *) die "BUILD must be auto, cpu or cuda, got '$BUILD'." ;;
    esac
    CUDA_ARCH="${CUDA_ARCH:-$CUDA_ARCH_DETECTED}"

    : "${MODELS:=$d_models}"
    : "${DEFAULT_MODEL:=$d_default}"
    : "${COMPACT_MODEL:=$d_compact}"
    : "${CTX_SIZE:=$d_ctx}"
    : "${THREADS:=$d_threads}"
    : "${GPU_LAYERS:=auto}"
    : "${GPU_READ_MODELS:=$d_gpu_read}"
    : "${CACHE_RAM:=$d_cache}"
    : "${IMAGE_MAX_TOKENS:=$d_img}"
    : "${MODELS_MAX:=1}"
    : "${LLAMA_PORT:=8080}"
    : "${NANO_PORT:=8000}"
    : "${MODELS_DIR:=$NC_HOME/models}"
    : "${DISABLE_DESKTOP:=$d_desktop}"
    : "${TRIM_SERVICES:=$DISABLE_DESKTOP}"
    : "${POWER_MODE:=max}"
    : "${SWAP_GB:=$d_swap}"
    : "${ZRAM:=keep}"
    : "${WIFI_POWERSAVE:=off}"
    : "${JOBS:=$d_jobs}"
    : "${GGML_NATIVE:=ON}"
    : "${LOWMEM:=$d_lowmem}"
    : "${EXTRA_LLAMA_ARGS:=}"

    # Always on (06-always-on.sh). The memory guard acts when MemAvailable stays below
    # ~5% of RAM (99 MB on the Nano 2GB): model files are mmapped page cache and count
    # as available, so normal use stays far above it (idle ~1.7 GB, chatting several
    # hundred MB); a board that is thrashing sits at 40-60 MB.
    local d_memguard=99
    if [ "$MEM_TOTAL_MB" -gt 0 ]; then d_memguard=$((MEM_TOTAL_MB * 5 / 100)); fi
    [ "$d_memguard" -ge 64 ] || d_memguard=64
    [ "$d_memguard" -le 512 ] || d_memguard=512
    : "${WATCHDOG_SEC:=20}"
    : "${PANIC_REBOOT_SEC:=10}"
    : "${MEMGUARD:=on}"
    : "${MEMGUARD_MIN_MB:=$d_memguard}"
    : "${MEMGUARD_SEC:=10}"
    : "${MEMGUARD_REBOOT_AFTER:=3}"
    : "${NETWATCH:=on}"
    : "${NETWATCH_TARGET:=gateway}"
    : "${NETWATCH_RESTART_AFTER:=3}"
    : "${NETWATCH_REBOOT_AFTER:=10}"
    : "${NETWATCH_APP_AFTER:=3}"
    : "${JOURNAL_MAX_MB:=64}"

    _nc_int CTX_SIZE "$CTX_SIZE"
    _nc_int THREADS "$THREADS"
    _nc_int CACHE_RAM "$CACHE_RAM"
    _nc_int IMAGE_MAX_TOKENS "$IMAGE_MAX_TOKENS"
    _nc_int MODELS_MAX "$MODELS_MAX"
    _nc_int LLAMA_PORT "$LLAMA_PORT"
    _nc_int NANO_PORT "$NANO_PORT"
    _nc_int SWAP_GB "$SWAP_GB"
    _nc_int JOBS "$JOBS"
    _nc_bool DISABLE_DESKTOP "$DISABLE_DESKTOP"
    _nc_bool TRIM_SERVICES "$TRIM_SERVICES"
    _nc_bool LOWMEM "$LOWMEM"
    case "$GPU_LAYERS" in
        auto|read) : ;;
        ''|*[!0-9]*) die "GPU_LAYERS must be auto, read or a number of layers, got '$GPU_LAYERS'." ;;
    esac
    case "$POWER_MODE" in max|keep) : ;; *) _nc_int POWER_MODE "$POWER_MODE" ;; esac
    case "$GGML_NATIVE" in ON|OFF) : ;; *) die "GGML_NATIVE must be ON or OFF, got '$GGML_NATIVE'." ;; esac
    [ "$THREADS" -ge 1 ] || die "THREADS must be at least 1."
    [ "$JOBS" -ge 1 ] || die "JOBS must be at least 1."
    case "$MODELS_DIR" in /*) : ;; *) die "MODELS_DIR must be an absolute path, got '$MODELS_DIR'." ;; esac
    case "$MODELS_DIR" in *" "*) die "MODELS_DIR must not contain spaces." ;; esac
    local k
    for k in WATCHDOG_SEC PANIC_REBOOT_SEC MEMGUARD_MIN_MB MEMGUARD_SEC MEMGUARD_REBOOT_AFTER \
             NETWATCH_RESTART_AFTER NETWATCH_REBOOT_AFTER NETWATCH_APP_AFTER JOURNAL_MAX_MB; do
        _nc_int "$k" "${!k}"
    done
    _nc_onoff MEMGUARD "$MEMGUARD"
    _nc_onoff NETWATCH "$NETWATCH"
    [ "$WATCHDOG_SEC" -eq 0 ] || [ "$WATCHDOG_SEC" -ge 5 ] || die "WATCHDOG_SEC must be 0 (off) or at least 5."
    [ "$MEMGUARD_SEC" -ge 2 ] || die "MEMGUARD_SEC must be at least 2 (one sample every 2 s)."
    [ "$JOURNAL_MAX_MB" -ge 16 ] || die "JOURNAL_MAX_MB must be at least 16."
    case "$NETWATCH_TARGET" in
        ''|*[!A-Za-z0-9.:-]*) die "NETWATCH_TARGET must be gateway, an IP address or a host name, got '$NETWATCH_TARGET'." ;;
    esac
}

# ---------------------------------------------------------------------------
# Derived values: MODEL_NAMES PHOTO_MODELS DOWNLOADS LLAMA_ROUTER_ARGS ...
# ---------------------------------------------------------------------------
nc_resolve() {
    local name line known kind
    known="$(nc_catalog_names)"
    MODEL_NAMES=()
    PHOTO_MODELS=()
    DOWNLOADS=()
    # shellcheck disable=SC2086
    for name in $MODELS; do
        _nc_in_list "$name" "$known" || die "Unknown model '$name' in MODELS. Known: $known.
    Other GGUF files can be copied into $MODELS_DIR by hand (docs/MODELS.md)."
        if _nc_in_list "$name" "${MODEL_NAMES[*]+${MODEL_NAMES[*]}}"; then
            continue
        fi
        MODEL_NAMES+=("$name")
        if [ "$(nc_model_field "$name" 2)" = yes ]; then PHOTO_MODELS+=("$name"); fi
        for line in "${MODEL_FILES[@]}"; do
            if [ "${line%%|*}" = "$name" ]; then DOWNLOADS+=("${line#*|}"); fi
        done
    done
    [ "${#MODEL_NAMES[@]}" -gt 0 ] || die "MODELS is empty."

    if ! _nc_in_list "$DEFAULT_MODEL" "${MODEL_NAMES[*]}"; then
        warn "DEFAULT_MODEL '$DEFAULT_MODEL' is not in MODELS; using ${MODEL_NAMES[0]}."
        DEFAULT_MODEL="${MODEL_NAMES[0]}"
    fi
    if ! _nc_in_list "$COMPACT_MODEL" "${MODEL_NAMES[*]}"; then
        if _nc_in_list qwen3.5-2b-text "${MODEL_NAMES[*]}"; then
            warn "COMPACT_MODEL '$COMPACT_MODEL' is not in MODELS; using qwen3.5-2b-text."
            COMPACT_MODEL=qwen3.5-2b-text
        else
            warn "COMPACT_MODEL '$COMPACT_MODEL' is not in MODELS; using ${MODEL_NAMES[0]}."
            COMPACT_MODEL="${MODEL_NAMES[0]}"
        fi
    fi

    LLAMA_HOST="127.0.0.1"
    LLAMA_URL="http://${LLAMA_HOST}:${LLAMA_PORT}"

    # GPU use (GPU_MODE off | layers | read). With a CUDA build, GPU_LAYERS=auto puts all
    # layers on the GPU, except on JetPack 4: there the GPU only reads the prompts ("read")
    # and the weights stay in CPU RAM. The Nano's GPU shares its 2 GB with the CPU, so a
    # model on the GPU would not fit, while reading prompts is where a chat waits longest.
    LLAMA_BUILD_KIND="$(nc_llama_build_kind)"
    kind="$LLAMA_BUILD_KIND"
    if [ "$kind" = none ]; then kind="$BUILD"; fi    # nothing built yet: what 03 will build
    GPU_MODE=off
    GPU_LAYERS_EFFECTIVE=0
    case "$GPU_LAYERS" in
        auto)
            if [ "$kind" = cuda ]; then
                if [ "$JETPACK" = 4 ]; then
                    GPU_MODE=read
                else
                    GPU_MODE=layers
                    GPU_LAYERS_EFFECTIVE=999
                fi
            fi ;;
        read)
            if [ "$kind" = cuda ]; then
                GPU_MODE=read
            else
                warn "GPU_LAYERS=read needs a CUDA build of llama-server (this one: $kind): CPU only."
            fi ;;
        *)
            GPU_LAYERS_EFFECTIVE="$GPU_LAYERS"
            [ "$GPU_LAYERS_EFFECTIVE" -eq 0 ] || GPU_MODE=layers ;;
    esac
    # The models whose prompts the GPU reads (GPU_MODE=read): GPU_READ_MODELS that are in MODELS.
    GPU_READ_NAMES=()
    if [ "$GPU_MODE" = read ]; then
        # shellcheck disable=SC2086
        for name in $GPU_READ_MODELS; do
            if _nc_in_list "$name" "${MODEL_NAMES[*]}"; then
                GPU_READ_NAMES+=("$name")
            else
                warn "GPU_READ_MODELS: '$name' is not in MODELS; ignored."
            fi
        done
    fi

    # llama-server router settings (docs/MODELS.md "Settings"), checked against
    # llama.cpp v1.2.0 tools/server/README.md and common/arg.cpp. 04-models.sh runs its
    # smoke test with them and 05-services.sh writes them into the systemd unit.
    LLAMA_ROUTER_ARGS=(
        --host "$LLAMA_HOST"
        --port "$LLAMA_PORT"            # upstream default is now 9931, so always set it
        --models-dir "$MODELS_DIR"      # router mode: no -m, models come from this folder
        --models-max "$MODELS_MAX"      # models in RAM at a time, LRU unload (default 4)
        --ctx-size "$CTX_SIZE"
        --parallel 1                    # one chat slot (default -1 = auto)
        --threads "$THREADS"
        --cache-ram "$CACHE_RAM"        # prompt RAM cache in MiB (default 8192 would swap on small boards)
        --reasoning off                 # thinking off in the chat template...
        --reasoning-budget 0            # ...and cut it short if a model starts anyway
        --image-max-tokens "$IMAGE_MAX_TOKENS"
        --no-ui                         # built without the bundled web UI; Nano Chat is the UI
    )
    if [ "$GPU_LAYERS_EFFECTIVE" -gt 0 ]; then
        LLAMA_ROUTER_ARGS+=(--n-gpu-layers "$GPU_LAYERS_EFFECTIVE")
    fi
    # The line llama-server.service gets for its environment (render_unit @LLAMA_ENVIRONMENT@).
    LLAMA_ENVIRONMENT="# no extra environment (GPU_LAYERS=read would add GGML_CUDA_NO_PINNED=1)"
    if [ "$GPU_MODE" = read ]; then
        # Per-model settings (nc_models_preset). They must not be router options: the router
        # lays its own options over every model's, so a --device here would win everywhere.
        LLAMA_ROUTER_ARGS+=(--models-preset "$LLAMA_PRESET_FILE")
        # llama.cpp puts CPU-side buffers in pinned memory when a CUDA device exists; Tegra
        # boards before Xavier (sm_72) map it uncached for the CPU, which halves the writing.
        LLAMA_ENVIRONMENT="Environment=GGML_CUDA_NO_PINNED=1"
    fi
    if [ -n "$EXTRA_LLAMA_ARGS" ]; then
        # shellcheck disable=SC2206
        LLAMA_ROUTER_ARGS+=($EXTRA_LLAMA_ARGS)
    fi

    # What the chat app budgets for one photo (llama-server caps it at IMAGE_MAX_TOKENS).
    IMAGE_TOKENS=$((IMAGE_MAX_TOKENS + 36))

    if [ "$PROFILE" = 2gb ]; then
        MIN_FREE_MB=1450      # PLAN.md target "about 1.6 GB free"; warn below this
    else
        MIN_FREE_MB=$((MEM_TOTAL_MB * 65 / 100))
    fi
}

# The --models-preset file for GPU_LAYERS=read (05-services.sh installs it as LLAMA_PRESET_FILE).
# [*] keeps every model off the GPU, also one added to MODELS_DIR by hand: the GPU code alone
# takes ~0.5 GB of the Nano's shared RAM. The GPU_READ_MODELS keep their layers in CPU RAM
# (n-gpu-layers 0, file-backed: no-host and load-mode mmap) and llama.cpp sends prompt batches
# of 32+ tokens to the GPU. Tested on the Jetson Nano 2GB with llama.cpp v1.2.0.
nc_models_preset() {
    local name
    printf '# Written by 05-services.sh for GPU_LAYERS=read. Change nano-chat.conf, not this file.\n'
    printf '[*]\ndevice = none\n'
    for name in ${GPU_READ_NAMES[@]+"${GPU_READ_NAMES[@]}"}; do
        printf '\n[%s]\ndevice = CUDA0\nn-gpu-layers = 0\nno-host = 1\nload-mode = mmap\n' "$name"
    done
}

nc_setup() {
    nc_detect
    nc_load_config
    nc_apply_profile
    nc_resolve
}
