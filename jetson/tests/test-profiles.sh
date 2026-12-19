#!/usr/bin/env bash
# test-profiles.sh - check board detection and profile selection without a Jetson.
# Runs on a Mac (bash 3.2) or Linux; changes nothing outside a temp folder.
#
#   bash jetson/tests/test-profiles.sh
#
# For every simulated board (NC_SIM presets) it checks the chosen tier, build and
# models, runs the --dry-run of 02..06, and checks that the Jetson Nano 2GB still
# gets exactly the tested configuration. Then overrides, the config file and bad
# values. Also bash -n on every script, and shellcheck when it is installed.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
JET="$(cd "$HERE/.." && pwd)"
ROOT="$(cd "$JET/.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/nc-profiles.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL: %s\n' "$*"; }

# vars PRESET [ENV=...]... : profile.sh --vars for a simulated board, into $TMP/vars
vars() {
    local preset="$1"
    shift
    env NC_CONF="$TMP/none.conf" NC_SIM="$preset" "$@" bash "$JET/profile.sh" --vars >"$TMP/vars" 2>"$TMP/err"
}
get() { (set +u; . "$TMP/vars"; eval "printf '%s' \"\${$1}\""); }
expect() {   # expect WHAT KEY VALUE
    local got
    got="$(get "$2")"
    if [ "$got" = "$3" ]; then pass; else fail "$1: $2 is '$got', expected '$3'"; fi
}

# ---------------------------------------------------------------------------
# preset | tier | build | cuda arch | default model | ctx | desktop off | models
CASES="
nano-2gb|2gb|cpu|53|qwen3.5-0.8b|4096|1|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text
nano-4gb|4gb|cpu|53|qwen3.5-0.8b|4096|1|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text lfm2.5-vl-1.6b
xavier-nx-jp4|8gb|cpu|72|qwen3.5-4b|8192|1|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text lfm2.5-vl-1.6b qwen3.5-4b
xavier-nx-8gb|8gb|cuda|72|qwen3.5-4b|8192|1|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text lfm2.5-vl-1.6b qwen3.5-4b
agx-xavier-32gb|32gb|cuda|72|qwen3.5-35b-a3b|32768|0|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text qwen3.5-9b qwen3.5-35b-a3b
orin-nano-4gb|4gb|cuda|87|qwen3.5-0.8b|4096|1|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text lfm2.5-vl-1.6b
orin-nano-8gb|8gb|cuda|87|qwen3.5-4b|8192|1|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text lfm2.5-vl-1.6b qwen3.5-4b
orin-nx-16gb|16gb|cuda|87|qwen3.5-9b|16384|0|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text qwen3.5-4b qwen3.5-9b
agx-orin-32gb|32gb|cuda|87|qwen3.5-35b-a3b|32768|0|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text qwen3.5-9b qwen3.5-35b-a3b
agx-orin-64gb|32gb|cuda|87|qwen3.5-35b-a3b|32768|0|qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text qwen3.5-9b qwen3.5-35b-a3b
"
printf '%-16s %-5s %-5s %-5s %-16s %-6s %s\n' preset tier build arch default ctx "download"
while IFS='|' read -r preset tier build arch dflt ctx desk models; do
    [ -n "$preset" ] || continue
    if ! vars "$preset"; then
        fail "$preset: profile.sh failed: $(cat "$TMP/err")"
        continue
    fi
    expect "$preset" PROFILE "$tier"
    expect "$preset" BUILD "$build"
    expect "$preset" CUDA_ARCH "$arch"
    expect "$preset" DEFAULT_MODEL "$dflt"
    expect "$preset" CTX_SIZE "$ctx"
    expect "$preset" DISABLE_DESKTOP "$desk"
    expect "$preset" MODELS "$models"
    # GPU offload only for CUDA builds; nothing on the CPU ones
    case "$(get LLAMA_ARGS)" in
        *--n-gpu-layers*) [ "$build" = cuda ] && pass || fail "$preset: --n-gpu-layers on a CPU build" ;;
        *) [ "$build" = cpu ] && pass || fail "$preset: no --n-gpu-layers on a CUDA build" ;;
    esac
    printf '%-16s %-5s %-5s %-5s %-16s %-6s %s GB\n' "$preset" "$(get PROFILE)" "$(get BUILD)" "$(get CUDA_ARCH)" \
        "$(get DEFAULT_MODEL)" "$(get CTX_SIZE)" "$(awk -v b="$(get DOWNLOAD_BYTES)" 'BEGIN { printf "%.2f", b / 1e9 }')"
    # every script's dry run works for this board
    for s in 02-system.sh 03-build-llama.sh 04-models.sh 05-services.sh 06-always-on.sh; do
        if env NC_CONF="$TMP/none.conf" NC_SIM="$preset" bash "$JET/$s" --dry-run >"$TMP/dry" 2>&1; then
            pass
        else
            fail "$preset: $s --dry-run failed: $(tail -n 3 "$TMP/dry")"
        fi
    done
    if grep -q '@[A-Z_]*@' "$TMP/dry"; then fail "$preset: unfilled placeholder in the units"; else pass; fi
    # the CUDA flags only where they belong
    env NC_CONF="$TMP/none.conf" NC_SIM="$preset" bash "$JET/03-build-llama.sh" --dry-run >"$TMP/dry" 2>&1
    if [ "$build" = cuda ]; then
        grep -q -- "-DCMAKE_CUDA_ARCHITECTURES=$arch" "$TMP/dry" && pass || fail "$preset: no CUDA arch $arch in the build plan"
    else
        grep -q -- "-DGGML_CUDA=ON" "$TMP/dry" && fail "$preset: CUDA in a CPU build plan" || pass
    fi
done <<EOF
$CASES
EOF

# ---------------------------------------------------------------------------
# The tested Jetson Nano 2GB: exactly the configuration it was built and run with.
vars nano-2gb NC_SIM_HOME=/home/u NC_SIM_LLAMA_BUILD=cpu
expect "nano-2gb parity" LLAMA_ARGS "--host 127.0.0.1 --port 8080 --models-dir /home/u/models --models-max 1 --ctx-size 4096 --parallel 1 --threads 4 --cache-ram 0 --reasoning off --reasoning-budget 0 --image-max-tokens 384 --no-ui"
expect "nano-2gb parity" DOWNLOAD_0 "qwen3.5-0.8b/Qwen3.5-0.8B-Q4_K_M.gguf|unsloth/Qwen3.5-0.8B-GGUF|6ab461498e2023f6e3c1baea90a8f0fe38ab64d0|Qwen3.5-0.8B-Q4_K_M.gguf|532517120|bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517"
expect "nano-2gb parity" DOWNLOAD_1 "qwen3.5-0.8b/mmproj-F16.gguf|unsloth/Qwen3.5-0.8B-GGUF|6ab461498e2023f6e3c1baea90a8f0fe38ab64d0|mmproj-F16.gguf|204987232|56e4c6cfe73b0c82e3e82bc518d7591997e61d81f723fc41a586f4fa69ea2453"
expect "nano-2gb parity" DOWNLOAD_2 "lfm2.5-vl-450m/LFM2.5-VL-450M-Q4_K_M.gguf|LiquidAI/LFM2.5-VL-450M-GGUF|1abed04b6fe71314d8c446a1371c03d7c332266d|LFM2.5-VL-450M-Q4_K_M.gguf|229313568|1093f1331319199bbcacdbd7ecc9aa6e5678db6b55073948d0f508be90c8ab68"
expect "nano-2gb parity" DOWNLOAD_3 "lfm2.5-vl-450m/mmproj-LFM2.5-VL-450m-Q8_0.gguf|LiquidAI/LFM2.5-VL-450M-GGUF|1abed04b6fe71314d8c446a1371c03d7c332266d|mmproj-LFM2.5-VL-450m-Q8_0.gguf|102815168|ebfc428baa37efad8bae93864f914b2634a09009f91ad59f974fe1a1565d8561"
expect "nano-2gb parity" DOWNLOAD_4 "qwen3.5-2b-text.gguf|unsloth/Qwen3.5-2B-GGUF|f6d5376be1edb4d416d56da11e5397a961aca8ae|Qwen3.5-2B-Q4_K_M.gguf|1280835840|aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223"
expect "nano-2gb parity" DOWNLOAD_BYTES 2350468928
expect "nano-2gb parity" COMPACT_MODEL qwen3.5-2b-text
expect "nano-2gb parity" IMAGE_TOKENS 420
expect "nano-2gb parity" SWAP_GB 8
expect "nano-2gb parity" JOBS 2
expect "nano-2gb parity" LOWMEM 1
expect "nano-2gb parity" POWER_MODE max
expect "nano-2gb parity" MIN_FREE_MB 1450
# always on (06-always-on.sh)
expect "nano-2gb always on" WATCHDOG_SEC 20
expect "nano-2gb always on" PANIC_REBOOT_SEC 10
expect "nano-2gb always on" MEMGUARD on
expect "nano-2gb always on" MEMGUARD_MIN_MB 99
expect "nano-2gb always on" MEMGUARD_SEC 10
expect "nano-2gb always on" MEMGUARD_REBOOT_AFTER 3
expect "nano-2gb always on" NETWATCH on
expect "nano-2gb always on" NETWATCH_TARGET gateway
expect "nano-2gb always on" NETWATCH_RESTART_AFTER 3
expect "nano-2gb always on" NETWATCH_REBOOT_AFTER 10
expect "nano-2gb always on" NETWATCH_APP_AFTER 3
expect "nano-2gb always on" JOURNAL_MAX_MB 64
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb bash "$JET/03-build-llama.sh" --dry-run >"$TMP/dry" 2>&1
want_cmake="-DCMAKE_BUILD_TYPE=Release -DCMAKE_C_COMPILER=gcc-11 -DCMAKE_CXX_COMPILER=g++-11 -DCMAKE_C_FLAGS=--param ggc-min-expand=20 --param ggc-min-heapsize=32768 -DCMAKE_CXX_FLAGS=--param ggc-min-expand=20 --param ggc-min-heapsize=32768 -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=ON -DGGML_CUDA=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_APP=OFF -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_SERVER=ON -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_IS_DEV=OFF"
got_cmake="$(sed -n '/CPU build in/,$p' "$TMP/dry" | sed -n '2,$p' | sed 's/^ *//' | tr '\n' ' ' | sed 's/ $//')"
if [ "$got_cmake" = "$want_cmake" ]; then pass; else fail "nano-2gb parity: CMake flags changed: $got_cmake"; fi
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb NC_SIM_HOME=/home/u NC_SIM_USER=u NC_SIM_LLAMA_BUILD=cpu \
    bash "$JET/05-services.sh" --dry-run >"$TMP/units" 2>&1
grep -qx 'ExecStart=/usr/local/bin/llama-server --host 127.0.0.1 --port 8080 --models-dir /home/u/models --models-max 1 --ctx-size 4096 --parallel 1 --threads 4 --cache-ram 0 --reasoning off --reasoning-budget 0 --image-max-tokens 384 --no-ui' "$TMP/units" \
    && pass || fail "nano-2gb parity: llama-server.service ExecStart changed"
for line in 'Environment=NANO_CONTEXT_TOKENS=4096' 'Environment=NANO_DEFAULT_MODEL=qwen3.5-0.8b' \
            'Environment=NANO_IMAGE_TOKENS=420' 'Environment=NANO_COMPACT_MODEL=qwen3.5-2b-text' \
            'User=u' 'ExecStart=/usr/bin/python3 /home/u/nano-chat/nano_chat.py'; do
    grep -qxF "$line" "$TMP/units" && pass || fail "nano-2gb units: missing '$line'"
done
# 24/7: llama-server and nano-chat restart always, without a start limit
[ "$(grep -cx 'Restart=always' "$TMP/units")" -eq 2 ] && pass || fail "units: Restart=always not in both services"
[ "$(grep -cx 'StartLimitIntervalSec=0' "$TMP/units")" -eq 2 ] && pass || fail "units: StartLimitIntervalSec=0 not in both services"
grep -q 'Restart=on-failure' "$TMP/units" && fail "units: Restart=on-failure left" || pass
# The always-on units and files
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb bash "$JET/06-always-on.sh" --dry-run >"$TMP/aon" 2>&1
for line in 'Environment=NANO_MEMGUARD_MIN_MB=99' 'Environment=NANO_MEMGUARD_SEC=10' \
            'Environment=NANO_PORT=8000' 'Environment=NANO_NETWATCH_TARGET=gateway' \
            'Environment=NANO_NETWATCH_REBOOT_AFTER=10' 'OOMScoreAdjust=-1000' 'Restart=always' \
            'OnUnitActiveSec=60s' 'Persistent=false' 'RuntimeWatchdogSec=20' 'ShutdownWatchdogSec=2min' \
            'kernel.panic = 10' 'kernel.panic_on_oops = 1' 'Storage=persistent' 'SystemMaxUse=64M'; do
    grep -qxF "$line" "$TMP/aon" && pass || fail "06 dry run: missing '$line'"
done
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb MEMGUARD=off NETWATCH=off WATCHDOG_SEC=0 \
    bash "$JET/06-always-on.sh" --dry-run >"$TMP/aon" 2>&1
grep -Eq '^===== .*(nano-memguard|nano-netwatch)|RuntimeWatchdogSec' "$TMP/aon" && fail "06 dry run: parts that are off still listed" || pass
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb MEMGUARD_MIN_MB=150 NANO_PORT=8100 \
    bash "$JET/06-always-on.sh" --dry-run >"$TMP/aon" 2>&1
grep -qxF 'Environment=NANO_MEMGUARD_MIN_MB=150' "$TMP/aon" && grep -qxF 'Environment=NANO_PORT=8100' "$TMP/aon" \
    && pass || fail "06 dry run: overrides not in the units"
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb bash "$JET/06-always-on.sh" --dry-run --uninstall >"$TMP/aon" 2>&1 \
    && grep -q 'would remove' "$TMP/aon" && pass || fail "06 --dry-run --uninstall"
# The memory guard threshold scales with RAM: 5%, between 64 and 512 MB
for c in nano-4gb:198 orin-nano-4gb:172 xavier-nx-8gb:388 orin-nx-16gb:512 agx-orin-64gb:512; do
    vars "${c%%:*}"
    expect "${c%%:*} memguard" MEMGUARD_MIN_MB "${c#*:}"
done
vars nano-2gb NC_SIM_MEM_MB=1000
expect "small board memguard floor" MEMGUARD_MIN_MB 64

# ---------------------------------------------------------------------------
# GPU layers follow the installed build
vars orin-nano-8gb NC_SIM_LLAMA_BUILD=cpu
expect "orin cpu fallback" GPU_LAYERS_EFFECTIVE 0
case "$(get LLAMA_ARGS)" in *--n-gpu-layers*) fail "orin cpu fallback: still --n-gpu-layers" ;; *) pass ;; esac
vars orin-nano-8gb NC_SIM_LLAMA_BUILD=cuda
expect "orin cuda" GPU_LAYERS_EFFECTIVE 999
vars orin-nano-8gb NC_SIM_LLAMA_BUILD=cuda GPU_LAYERS=20
expect "GPU_LAYERS override" GPU_LAYERS_EFFECTIVE 20
# A CUDA build on JetPack 4 (gpu-nano patches): the GPU only reads prompts, of two models
NANO_ARGS="--host 127.0.0.1 --port 8080 --models-dir /home/u/models --models-max 1 --ctx-size 4096 --parallel 1 --threads 4 --cache-ram 0 --reasoning off --reasoning-budget 0 --image-max-tokens 384 --no-ui"
vars nano-2gb NC_SIM_HOME=/home/u NC_SIM_LLAMA_BUILD=cuda
expect "nano-2gb cuda" GPU_MODE read
expect "nano-2gb cuda" GPU_LAYERS_EFFECTIVE 0
expect "nano-2gb cuda" GPU_READ_MODELS "lfm2.5-vl-450m qwen3.5-0.8b"
expect "nano-2gb cuda" LLAMA_ARGS "$NANO_ARGS --models-preset /usr/local/share/nano-chat/models-preset.ini"
expect "nano-2gb cuda" LLAMA_ENVIRONMENT "Environment=GGML_CUDA_NO_PINNED=1"
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb NC_SIM_HOME=/home/u NC_SIM_USER=u NC_SIM_LLAMA_BUILD=cuda \
    bash "$JET/05-services.sh" --dry-run >"$TMP/units" 2>&1
grep -qx 'Environment=GGML_CUDA_NO_PINNED=1' "$TMP/units" && pass || fail "nano-2gb cuda: no GGML_CUDA_NO_PINNED in the unit"
grep -qx "ExecStart=/usr/local/bin/llama-server $NANO_ARGS --models-preset /usr/local/share/nano-chat/models-preset.ini" "$TMP/units" \
    && pass || fail "nano-2gb cuda: ExecStart"
want_preset="[*]|device = none||[lfm2.5-vl-450m]|device = CUDA0|n-gpu-layers = 0|no-host = 1|load-mode = mmap||[qwen3.5-0.8b]|device = CUDA0|n-gpu-layers = 0|no-host = 1|load-mode = mmap"
got_preset="$(sed -n '/models-preset.ini (GPU_LAYERS=read)/,$p' "$TMP/units" | grep -v '^=====\|^#' | tr '\n' '|' | sed 's/|$//')"
[ "$got_preset" = "$want_preset" ] && pass || fail "nano-2gb cuda: preset is '$got_preset'"
# ... and the CPU build has neither
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb NC_SIM_HOME=/home/u NC_SIM_USER=u NC_SIM_LLAMA_BUILD=cpu \
    bash "$JET/05-services.sh" --dry-run >"$TMP/units" 2>&1
grep -q '^Environment=GGML_CUDA\|models-preset' "$TMP/units" && fail "nano-2gb cpu: GPU settings in the units" || pass
vars nano-2gb NC_SIM_LLAMA_BUILD=cuda GPU_READ_MODELS="qwen3.5-2b-text no-such-model"
expect "GPU_READ_MODELS override" GPU_READ_MODELS qwen3.5-2b-text
grep -q "no-such-model" "$TMP/err" && pass || fail "GPU_READ_MODELS: no warning for a model not in MODELS"
vars nano-2gb NC_SIM_LLAMA_BUILD=cpu GPU_LAYERS=read
expect "GPU_LAYERS=read on a CPU build" GPU_MODE off
grep -q "needs a CUDA build" "$TMP/err" && pass || fail "GPU_LAYERS=read on a CPU build: no warning"
vars nano-2gb NC_SIM_LLAMA_BUILD=cuda GPU_LAYERS=0
expect "GPU_LAYERS=0 on a CUDA build" GPU_MODE off
# elsewhere a CUDA build still offloads every layer, unless asked to read only
vars orin-nano-4gb NC_SIM_LLAMA_BUILD=cuda
expect "orin 4gb cuda" GPU_MODE layers
expect "orin 4gb cuda" GPU_LAYERS_EFFECTIVE 999
vars orin-nano-8gb NC_SIM_LLAMA_BUILD=cuda GPU_LAYERS=read
expect "orin GPU_LAYERS=read" GPU_MODE read
expect "orin GPU_LAYERS=read" GPU_READ_MODELS "qwen3.5-0.8b lfm2.5-vl-450m qwen3.5-2b-text lfm2.5-vl-1.6b qwen3.5-4b"
case "$(get LLAMA_ARGS)" in *--n-gpu-layers*) fail "orin GPU_LAYERS=read: --n-gpu-layers" ;; *) pass ;; esac
# JetPack 6 without the CUDA toolkit: CPU build
vars orin-nano-8gb NC_SIM_CUDA=none
expect "JetPack 6 without nvcc" BUILD cpu
# a board from the future: guessed from the SoC, CPU build
env NC_CONF="$TMP/none.conf" NC_SIM_MODEL="Some Carrier Board" NC_SIM_SOC=tegra234 NC_SIM_MEM_MB=15000 \
    NC_SIM_L4T=R38.2.0 NC_SIM_CUDA=13.0 bash "$JET/profile.sh" --vars >"$TMP/vars" 2>"$TMP/err"
expect "unknown carrier board" BOARD_FAMILY orin
expect "unknown carrier board" PROFILE 16gb
expect "unknown carrier board" CUDA_ARCH 87

# ---------------------------------------------------------------------------
# Overrides: environment, config file, environment over config file
vars nano-2gb CTX_SIZE=2048 THREADS=3 NANO_PORT=8100
case "$(get LLAMA_ARGS)" in *"--ctx-size 2048 --parallel 1 --threads 3 "*) pass ;; *) fail "env override not in LLAMA_ARGS" ;; esac
expect "env override" NANO_PORT 8100
cat >"$TMP/test.conf" <<'CONF'
PROFILE=16gb
MODELS="qwen3.5-0.8b qwen3.5-9b"
CTX_SIZE=12000
DISABLE_DESKTOP=1
CONF
env NC_CONF="$TMP/test.conf" NC_SIM=nano-2gb bash "$JET/profile.sh" --vars >"$TMP/vars" 2>"$TMP/err"
expect "config file" PROFILE 16gb
expect "config file" MODELS "qwen3.5-0.8b qwen3.5-9b"
expect "config file" CTX_SIZE 12000
expect "config file" DISABLE_DESKTOP 1
expect "config file" TRIM_SERVICES 1
expect "config file" CONF_USED 1
expect "config file" DEFAULT_MODEL qwen3.5-9b
expect "config file: compact model not in MODELS" COMPACT_MODEL qwen3.5-9b
env NC_CONF="$TMP/test.conf" NC_SIM=nano-2gb CTX_SIZE=6000 bash "$JET/profile.sh" --vars >"$TMP/vars" 2>"$TMP/err"
expect "env beats config file" CTX_SIZE 6000
expect "env beats config file" PROFILE 16gb

# Bad values stop with a message
for bad in "CTX_SIZE=abc" "MODELS=no-such-model" "PROFILE=3gb" "BUILD=gpu" "DISABLE_DESKTOP=yes" \
           "POWER_MODE=fast" "MODELS_DIR=models" "GGML_NATIVE=on" "NETWATCH=yes" "MEMGUARD=1" \
           "WATCHDOG_SEC=3" "MEMGUARD_SEC=1" "MEMGUARD_MIN_MB=lots" "NETWATCH_TARGET=a b" \
           "NETWATCH_REBOOT_AFTER=-1" "JOURNAL_MAX_MB=8" "GPU_LAYERS=gpu" "GPU_LAYERS=-1"; do
    if env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb "$bad" bash "$JET/profile.sh" --vars >/dev/null 2>"$TMP/err"; then
        fail "$bad was accepted"
    elif grep -q ERROR "$TMP/err"; then
        pass
    else
        fail "$bad: no error message"
    fi
done
if env NC_CONF="$TMP/none.conf" NC_SIM=no-such-board bash "$JET/profile.sh" >/dev/null 2>&1; then
    fail "unknown NC_SIM preset accepted"
else
    pass
fi

# The summary prints for every preset (and says "untested" off the 2 GB board)
env NC_CONF="$TMP/none.conf" NC_SIM=agx-orin-64gb bash "$JET/profile.sh" >"$TMP/sum" 2>&1 && grep -q untested "$TMP/sum" \
    && pass || fail "summary for agx-orin-64gb"
env NC_CONF="$TMP/none.conf" NC_SIM=nano-2gb bash "$JET/profile.sh" >"$TMP/sum" 2>&1 && ! grep -q untested "$TMP/sum" \
    && pass || fail "summary for nano-2gb"

# ---------------------------------------------------------------------------
# Syntax of every shell script, and shellcheck if it is installed
for f in "$JET"/*.sh "$JET"/tests/*.sh "$ROOT"/scripts/*.sh; do
    [ -f "$f" ] || continue
    if bash -n "$f" 2>"$TMP/err"; then pass; else fail "bash -n $f: $(cat "$TMP/err")"; fi
done
if command -v shellcheck >/dev/null 2>&1; then
    if shellcheck -x -S warning "$JET"/*.sh "$ROOT"/scripts/*.sh; then pass; else fail "shellcheck"; fi
else
    echo "(shellcheck is not installed: skipped)"
fi

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
