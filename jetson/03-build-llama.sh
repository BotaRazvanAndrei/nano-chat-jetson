#!/usr/bin/env bash
# 03-build-llama.sh - build llama-server from source (docs/SETUP.md step 5).
#
#   - a C++ compiler new enough for llama.cpp:
#       Ubuntu 18.04 (JetPack 4): gcc 11 from the ubuntu-toolchain-r/test PPA (18.04 ships gcc 7)
#       Ubuntu 20.04 (JetPack 5): gcc 10 from Ubuntu (also accepted by CUDA 11.4's nvcc)
#       Ubuntu 22.04 (JetPack 6): gcc 11 from Ubuntu
#   - CMake 3.31 prebuilt aarch64 binary from Kitware (checked with SHA-256)
#   - llama.cpp pinned to LLAMA_TAG, only the llama-server target, static libs,
#     no OpenSSL (models are downloaded by 04-models.sh), no bundled web UI
#   - BUILD=cpu: CPU only (JetPack 4: its CUDA 10.2 is too old for llama.cpp)
#     BUILD=cuda: GPU build for the board's CUDA arch (72 Xavier, 87 Orin); if it
#     fails for any reason, the script builds the CPU version instead
#   - installed as /usr/local/bin/llama-server; the kind of build is written to
#     /usr/local/share/nano-chat/llama-build (05-services.sh reads it)
#
# Takes 40 minutes (Nano 2GB, CPU build) to an hour or more (CUDA builds). Run it
# inside tmux so a dropped SSH session does not kill the build:
#   tmux   then   ./03-build-llama.sh
# Safe to re-run: finished steps are skipped and make resumes the build.
#   ./03-build-llama.sh --dry-run    show the plan (compiler, CMake flags), change nothing
#
# Settings (nano-chat.conf or environment variables; defaults depend on the board):
#   BUILD=auto        auto | cpu | cuda
#   JOBS=2            parallel compile jobs; a failed build is retried once with 1
#   GGML_NATIVE=ON    tune for this CPU; GGML_NATIVE=OFF builds plain armv8-a
#   LOWMEM=1          make gcc collect garbage more often (lower peak RAM, a bit slower)
#   CUDA_ARCH=87      override the detected GPU architecture
#   LLAMA_TAG=v1.2.0  another llama.cpp release (untested)
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=common.sh
. "$SCRIPT_DIR/common.sh"

# ---------------------------------------------------------------------------
# Pinned versions
# ---------------------------------------------------------------------------
# llama.cpp v1.2.0: stable release of 2026-12-16 (same commit as build b13368).
# It has router mode (--models-dir, --models-max, --models-preset) and every
# flag in board.sh.
LLAMA_TAG="${LLAMA_TAG:-v1.2.0}"
LLAMA_REPO="https://github.com/ggml-org/llama.cpp.git"

CMAKE_VERSION="3.31.12"
CMAKE_SHA256="83f8fd91d2038a56556e1400390fcfe42f79602940c494f6c6f1cdae7f9e7f40"
CMAKE_URL="https://github.com/Kitware/CMake/releases/download/v${CMAKE_VERSION}/cmake-${CMAKE_VERSION}-linux-aarch64.tar.gz"
CMAKE_DIR="/opt/cmake-${CMAKE_VERSION}-linux-aarch64"

PPA_URL="http://ppa.launchpadcontent.net/ubuntu-toolchain-r/test/ubuntu"
PPA_KEY_FPR="C8EC952E2A0E1FBDC5090F6A2C277A0A352154E5"   # signing key per api.launchpad.net
PPA_KEY_FILE="/etc/apt/trusted.gpg.d/ubuntu-toolchain-r-test.asc"
PPA_LIST="/etc/apt/sources.list.d/ubuntu-toolchain-r-ubuntu-test-bionic.list"

# Compiler per Ubuntu release. Empty = the system gcc/g++.
case "$UBUNTU_CODENAME" in
    bionic) GCC_VERSION=11; GCC_FROM_PPA=1 ;;
    focal)  GCC_VERSION=10; GCC_FROM_PPA=0 ;;
    jammy)  GCC_VERSION=11; GCC_FROM_PPA=0 ;;
    *)      GCC_VERSION="";  GCC_FROM_PPA=0 ;;
esac

SRC_ROOT="$NC_HOME/src"
CACHE_DIR="$SRC_ROOT/cache"
LLAMA_SRC="$SRC_ROOT/llama.cpp"
BUILD_DIR_CPU="$LLAMA_SRC/build-nano"
BUILD_DIR_CUDA="$LLAMA_SRC/build-cuda"
LOG="$SRC_ROOT/llama-build.log"
MIN_SWAP_MB=4000

# CMake flags shared by both builds. The CPU list is exactly the one the Nano 2GB
# was built with, so a re-run there finds its build folder up to date.
cmake_args() {   # cmake_args cpu|cuda CC CXX -> CMAKE_ARGS
    local kind="$1" cc="$2" cxx="$3" extra=""
    if [ "$LOWMEM" = "1" ]; then
        # gcc's defaults for 2 GB RAM let its heap reach 2x the live data before
        # collecting; these keep it near 1.2x. Lower peak RAM, ~10-20% slower.
        extra="--param ggc-min-expand=20 --param ggc-min-heapsize=32768"
    fi
    CMAKE_ARGS=(
        -DCMAKE_BUILD_TYPE=Release
        "-DCMAKE_C_COMPILER=$cc"
        "-DCMAKE_CXX_COMPILER=$cxx"
        "-DCMAKE_C_FLAGS=$extra"
        "-DCMAKE_CXX_FLAGS=$extra"
        -DBUILD_SHARED_LIBS=OFF       # one self-contained binary, no libllama.so to install
        "-DGGML_NATIVE=$GGML_NATIVE"
    )
    if [ "$kind" = cuda ]; then
        CMAKE_ARGS+=(
            -DGGML_CUDA=ON
            "-DCMAKE_CUDA_COMPILER=${NVCC:-/usr/local/cuda/bin/nvcc}"
            "-DCMAKE_CUDA_HOST_COMPILER=$cxx"
            "-DCMAKE_CUDA_ARCHITECTURES=$CUDA_ARCH"   # only this board's GPU: faster build
        )
    else
        CMAKE_ARGS+=(-DGGML_CUDA=OFF)
    fi
    CMAKE_ARGS+=(
        -DLLAMA_BUILD_TESTS=OFF
        -DLLAMA_BUILD_EXAMPLES=OFF
        -DLLAMA_BUILD_APP=OFF         # the unified "llama" binary is not needed
        -DLLAMA_BUILD_TOOLS=ON        # the server lives under tools/
        -DLLAMA_BUILD_SERVER=ON
        -DLLAMA_BUILD_UI=OFF          # no npm build of the bundled web UI...
        -DLLAMA_USE_PREBUILT_UI=OFF   # ...and no download of it at build time
        -DLLAMA_OPENSSL=OFF           # needs OpenSSL >= 3.0; 18.04 has 1.1.1
        -DLLAMA_BUILD_IS_DEV=OFF      # building a release tag
    )
    if [ "$GGML_NATIVE" != "ON" ]; then
        CMAKE_ARGS+=(-DGGML_CPU_ARM_ARCH=armv8-a)
    fi
}

if [ "$DRY_RUN" = 1 ]; then
    step "Dry run: what 03-build-llama.sh would build on this board (profile $PROFILE)"
    ppa_note=""
    if [ "$GCC_FROM_PPA" = 1 ]; then ppa_note=" from the ubuntu-toolchain-r/test PPA"; fi
    info "llama.cpp $LLAMA_TAG, CMake $CMAKE_VERSION (Kitware), compiler: gcc ${GCC_VERSION:-(system)}$ppa_note"
    info "build: $BUILD ($BUILD_REASON)"
    info "jobs: $JOBS, GGML_NATIVE=$GGML_NATIVE, LOWMEM=$LOWMEM"
    if [ "$BUILD" = cuda ]; then
        [ -n "$CUDA_ARCH" ] || die "BUILD=cuda but the GPU architecture is unknown: set CUDA_ARCH in nano-chat.conf."
        cmake_args cuda "gcc-${GCC_VERSION}" "g++-${GCC_VERSION}"
        info "CUDA build in $BUILD_DIR_CUDA with:"
        printf '      %s\n' "${CMAKE_ARGS[@]}"
        info "if the CUDA build fails: CPU build in $BUILD_DIR_CPU instead"
    fi
    cmake_args cpu "gcc-${GCC_VERSION}" "g++-${GCC_VERSION}"
    info "CPU build in $BUILD_DIR_CPU with:"
    printf '      %s\n' "${CMAKE_ARGS[@]}"
    exit 0
fi

require_normal_user
require_jetson
single_instance

# ---------------------------------------------------------------------------
step "Preflight"
info "profile $PROFILE, build $BUILD ($BUILD_REASON)"
swap_mb="$(swap_total_mb)"
if [ "$swap_mb" -lt "$MIN_SWAP_MB" ] && [ "${FORCE:-0}" != "1" ]; then
    die "Only ${swap_mb} MB swap. The build needs it: run ./02-system.sh first (or FORCE=1 to try anyway)."
fi
ok "swap: ${swap_mb} MB"
mkdir -p "$SRC_ROOT" "$CACHE_DIR"
avail="$(free_bytes_in "$SRC_ROOT")"
need_disk=$((4 * 1000 * 1000 * 1000))
if [ "$BUILD" = cuda ]; then need_disk=$((8 * 1000 * 1000 * 1000)); fi
[ "$avail" -ge "$need_disk" ] || die "Need ~$(human_gb "$need_disk") free in $SRC_ROOT, have $(human_gb "$avail")."
ok "disk: $(human_gb "$avail") free in $SRC_ROOT"
if [ "$DISABLE_DESKTOP" = 1 ] && systemctl is-active --quiet graphical.target; then
    warn "The desktop is running and uses RAM. Reboot after ./02-system.sh first for a safer build."
fi
warn_if_not_in_tmux
sudo_init keepalive

# Free the RAM a running llama-server holds (re-run after step 05).
LLAMA_WAS_ACTIVE=0
if systemctl is-active --quiet llama-server.service; then
    info "Stopping llama-server.service during the build (restarted at the end)."
    sudo systemctl stop llama-server.service
    LLAMA_WAS_ACTIVE=1
fi

# ---------------------------------------------------------------------------
step "Compiler: gcc ${GCC_VERSION:-(system)}"
ensure_packages build-essential git curl ca-certificates
if [ -z "$GCC_VERSION" ]; then
    warn "Ubuntu '${UBUNTU_CODENAME:-unknown}' is not one this script knows; using the system gcc/g++."
    CC_BIN="$(command -v gcc)"
    CXX_BIN="$(command -v g++)"
elif command -v "gcc-${GCC_VERSION}" >/dev/null 2>&1 && command -v "g++-${GCC_VERSION}" >/dev/null 2>&1; then
    ok "$(first_line "g++-${GCC_VERSION}" --version)"
    CC_BIN="$(command -v "gcc-${GCC_VERSION}")"
    CXX_BIN="$(command -v "g++-${GCC_VERSION}")"
else
    if [ "$GCC_FROM_PPA" = 1 ]; then
        if [ ! -s "$PPA_KEY_FILE" ]; then
            info "Fetching the PPA signing key $PPA_KEY_FPR"
            key_tmp="$(mktemp)"
            add_cleanup "rm -f '$key_tmp'"
            curl -fsSL --retry 3 -o "$key_tmp" \
                "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x${PPA_KEY_FPR}"
            grep -q 'BEGIN PGP PUBLIC KEY BLOCK' "$key_tmp" || die "The keyserver did not return a key."
            if command -v gpg >/dev/null 2>&1; then
                got_fpr="$(gpg --batch --with-colons --import-options show-only --import "$key_tmp" 2>/dev/null \
                    | awk -F: '$1 == "fpr" { print $10; exit }' || true)"
                if [ -n "$got_fpr" ] && [ "$got_fpr" != "$PPA_KEY_FPR" ]; then
                    die "Key fingerprint mismatch: got $got_fpr, expected $PPA_KEY_FPR"
                fi
            fi
            sudo install -m 0644 "$key_tmp" "$PPA_KEY_FILE"
        fi
        list_line="deb ${PPA_URL} ${UBUNTU_CODENAME} main"
        if [ "$(cat "$PPA_LIST" 2>/dev/null || true)" != "$list_line" ]; then
            printf '%s\n' "$list_line" | sudo tee "$PPA_LIST" >/dev/null
        fi
    fi
    apt_get update || warn "apt-get update reported errors (see above); trying the install anyway."
    apt_get install -y --no-install-recommends "gcc-${GCC_VERSION}" "g++-${GCC_VERSION}" \
        || die "Could not install gcc-${GCC_VERSION} / g++-${GCC_VERSION}."
    ok "$(first_line "g++-${GCC_VERSION}" --version)"
    CC_BIN="$(command -v "gcc-${GCC_VERSION}")"
    CXX_BIN="$(command -v "g++-${GCC_VERSION}")"
fi

# ---------------------------------------------------------------------------
step "CMake ${CMAKE_VERSION} (Kitware prebuilt, needs only glibc 2.17)"
CMAKE="$CMAKE_DIR/bin/cmake"
cmake_ver="$("$CMAKE" --version 2>/dev/null || true)"
if [[ "$cmake_ver" == *"cmake version ${CMAKE_VERSION}"* ]]; then
    ok "already in $CMAKE_DIR"
else
    tarball="$CACHE_DIR/cmake-${CMAKE_VERSION}-linux-aarch64.tar.gz"
    if [ ! -f "$tarball" ]; then
        info "Downloading $CMAKE_URL"
        if ! curl -fL --retry 5 --retry-delay 5 -C - -o "$tarball.part" "$CMAKE_URL"; then
            info "Resume failed; downloading from the start."
            rm -f "$tarball.part"
            curl -fL --retry 5 --retry-delay 5 -o "$tarball.part" "$CMAKE_URL"
        fi
        mv "$tarball.part" "$tarball"
    fi
    got_sha="$(sha256sum "$tarball" | awk '{ print $1 }')"
    if [ "$got_sha" != "$CMAKE_SHA256" ]; then
        rm -f "$tarball"
        die "CMake download is corrupt (sha256 $got_sha). Run the script again to re-download."
    fi
    sudo rm -rf "$CMAKE_DIR"
    sudo tar -xzf "$tarball" -C /opt
    sudo chown -R root:root "$CMAKE_DIR"
    cmake_ver="$("$CMAKE" --version 2>/dev/null || true)"
    [[ "$cmake_ver" == *"cmake version ${CMAKE_VERSION}"* ]] || die "Installed CMake does not run: $cmake_ver"
    ok "installed in $CMAKE_DIR"
fi
for tool in cmake ctest cpack; do
    sudo ln -sfn "$CMAKE_DIR/bin/$tool" "/usr/local/bin/$tool"
done
hash -r
ok "$(first_line cmake --version) (linked in /usr/local/bin)"

# ---------------------------------------------------------------------------
step "llama.cpp source at tag $LLAMA_TAG"
if [ -d "$LLAMA_SRC/.git" ]; then
    want="$(git -C "$LLAMA_SRC" rev-parse -q --verify "refs/tags/${LLAMA_TAG}^{commit}" 2>/dev/null || true)"
    if [ -z "$want" ]; then
        info "Fetching tag $LLAMA_TAG"
        git -C "$LLAMA_SRC" fetch --depth 1 origin "refs/tags/${LLAMA_TAG}:refs/tags/${LLAMA_TAG}"
        want="$(git -C "$LLAMA_SRC" rev-parse "refs/tags/${LLAMA_TAG}^{commit}")"
    fi
    have="$(git -C "$LLAMA_SRC" rev-parse HEAD 2>/dev/null || true)"
    if [ "$have" != "$want" ]; then
        git -C "$LLAMA_SRC" checkout -q --force "$LLAMA_TAG"
    fi
    ok "$LLAMA_SRC is at $LLAMA_TAG ($(git -C "$LLAMA_SRC" rev-parse --short HEAD))"
else
    rm -rf "$LLAMA_SRC"
    git clone --depth 1 --branch "$LLAMA_TAG" "$LLAMA_REPO" "$LLAMA_SRC"
    ok "cloned $LLAMA_TAG"
fi

# ---------------------------------------------------------------------------
# configure_and_build cpu|cuda BUILD_DIR: returns non-zero on failure (never exits),
# so a failed CUDA build can fall back to the CPU one.
configure_and_build() {
    local kind="$1" dir="$2" config_id stamp start_ts mins
    cmake_args "$kind" "$CC_BIN" "$CXX_BIN"
    config_id="$LLAMA_TAG|$(first_line "$CXX_BIN" --version)|${CMAKE_ARGS[*]}"
    stamp="$dir/.nano-config"
    step "Configure ($kind build, static, server target)"
    if [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$config_id" ] && [ -f "$dir/Makefile" ]; then
        ok "already configured"
    else
        if [ -d "$dir" ]; then
            info "Settings changed or last configure failed: starting from a clean build folder."
            rm -rf "$dir"
        fi
        if ! "$CMAKE" -S "$LLAMA_SRC" -B "$dir" "${CMAKE_ARGS[@]}" 2>&1 | tee "$LOG"; then
            warn "CMake configure failed for the $kind build (log: $LOG)."
            return 1
        fi
        printf '%s' "$config_id" >"$stamp"
        ok "configured"
    fi

    step "Build llama-server ($kind) with $JOBS jobs (log: $LOG)"
    start_ts="$(date +%s)"
    if ! nice -n 5 "$CMAKE" --build "$dir" --target llama-server -j "$JOBS" 2>&1 | tee -a "$LOG"; then
        if [ "$JOBS" -gt 1 ]; then
            warn "Build failed with $JOBS jobs; often a compiler was killed for lack of RAM."
            warn "Retrying with 1 job; make resumes where it stopped."
            sync
            if ! nice -n 5 "$CMAKE" --build "$dir" --target llama-server -j 1 2>&1 | tee -a "$LOG"; then
                warn "The $kind build failed with 1 job too. See $LOG (and 'dmesg | grep -i oom')."
                return 1
            fi
        else
            warn "The $kind build failed. See $LOG (and 'dmesg | grep -i oom')."
            return 1
        fi
    fi
    [ -x "$dir/bin/llama-server" ] || { warn "No $dir/bin/llama-server after the build."; return 1; }
    mins=$((($(date +%s) - start_ts) / 60))
    ok "built in ${mins} min: $dir/bin/llama-server"
    return 0
}

BUILT_KIND=""
BUILT_DIR=""
if [ "$BUILD" = cuda ]; then
    if [ -z "$CUDA_ARCH" ]; then
        warn "BUILD=cuda but the GPU architecture is unknown (set CUDA_ARCH). Building for the CPU."
    elif [ -z "$NVCC" ]; then
        warn "BUILD=cuda but nvcc was not found (sudo apt install nvidia-jetpack). Building for the CPU."
    elif configure_and_build cuda "$BUILD_DIR_CUDA"; then
        BUILT_KIND=cuda
        BUILT_DIR="$BUILD_DIR_CUDA"
    else
        warn "The CUDA build did not work on this board. Falling back to the CPU build."
        warn "Please report it (board, JetPack, CUDA version, the end of $LOG)."
        cp "$LOG" "$SRC_ROOT/llama-build-cuda-failed.log" 2>/dev/null || true
    fi
fi
if [ -z "$BUILT_KIND" ]; then
    configure_and_build cpu "$BUILD_DIR_CPU" || die "The CPU build failed. See $LOG (and 'dmesg | grep -i oom')."
    BUILT_KIND=cpu
    BUILT_DIR="$BUILD_DIR_CPU"
fi

# ---------------------------------------------------------------------------
step "Install /usr/local/bin/llama-server ($BUILT_KIND build)"
sudo install -m 0755 "$BUILT_DIR/bin/llama-server" "$LLAMA_BIN"
missing_libs="$(ldd "$LLAMA_BIN" 2>&1 | grep 'not found' || true)"
[ -z "$missing_libs" ] || die "llama-server is missing libraries:
$missing_libs"
sudo mkdir -p "$(dirname "$LLAMA_BUILD_STAMP")"
if [ "$BUILT_KIND" = cuda ]; then
    printf 'cuda arch=%s cuda=%s tag=%s\n' "$CUDA_ARCH" "$CUDA_VERSION" "$LLAMA_TAG" | sudo tee "$LLAMA_BUILD_STAMP" >/dev/null
else
    printf 'cpu tag=%s\n' "$LLAMA_TAG" | sudo tee "$LLAMA_BUILD_STAMP" >/dev/null
fi
ok "$(first_line "$LLAMA_BIN" --version)"
if [ "$LLAMA_WAS_ACTIVE" -eq 1 ]; then
    if [ "$BUILT_KIND" = cuda ]; then
        info "Run ./05-services.sh to add the GPU setting to llama-server.service."
    fi
    sudo systemctl start llama-server.service
    ok "llama-server.service started again"
fi

# ---------------------------------------------------------------------------
step "Done when: llama-server is installed and has router mode (--models-dir)"
help_text="$("$LLAMA_BIN" --help 2>&1 || true)"
for flag in --models-dir --models-max --cache-ram --reasoning-budget --reasoning --image-max-tokens --no-ui; do
    if [[ "$help_text" == *"$flag"* ]]; then
        check_pass "llama-server --help lists $flag"
    else
        check_fail "llama-server --help does not list $flag"
    fi
done
if [ "$BUILT_KIND" = cuda ]; then
    devices="$("$LLAMA_BIN" --list-devices 2>&1 || true)"
    if [[ "$devices" == *CUDA* ]]; then
        check_pass "llama-server sees the GPU: $(printf '%s\n' "$devices" | grep CUDA | head -n 1 | sed 's/^[[:space:]]*//')"
    else
        check_warn "llama-server --list-devices shows no CUDA device; it may run on the CPU only"
    fi
fi
if [ "$CHECK_FAILED" -ne 0 ]; then
    die "This step is not complete (see [FAIL] above)."
fi
printf '\nllama-server built (%s). Next: ./04-models.sh\n' "$BUILT_KIND"
