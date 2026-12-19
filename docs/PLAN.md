# Nano Chat on the Jetson Nano 2GB: Plan

> This is the original build plan and log for the first board (a Jetson Nano 2GB), kept as history. Personal details (names, network names, addresses) were removed. For setting up your own board, follow [SETUP.md](SETUP.md).

**Goal:** a small, private ChatGPT-style server on the Jetson Nano 2GB. It runs headless on Wi-Fi, has a chat page with photos, web search and model switching, and remembers things between chats.

**How we work:** one phase at a time. When we reach a phase, we discuss it, then do it. Tick the boxes as we go.

Related files:
- `MODELS.md`: which models, sizes, roles, expected speed
- `MEMORY.md`: the memory between chats and auto compacting idea
- `jetson/` scripts: phases 2 to 5, run one by one on the board

---

## What we need (hardware)

- [x] Jetson Nano 2GB Developer Kit
- [x] 128 GB microSD card
- [x] USB-C power supply, 5V 3A (plain USB-C, the board does not use USB-C Power Delivery)
- [x] Wi-Fi USB dongle
- [x] Micro-USB **data** cable (not a charge-only cable), for the headless first setup
- [x] Laptop with a terminal (macOS Terminal, or PowerShell/PuTTY on Windows)
- [ ] Optional: Ethernet cable to the router (easiest network fallback)

---

## Phase 0: Flash the SD card
- [x] Download NVIDIA's **"Jetson Nano 2GB Developer Kit SD Card Image"** (JetPack 4.6.1). The 4GB image does not boot on the 2GB board.
- [x] Install balenaEtcher, flash the image to the 128 GB card
- [x] Known issue: some older 2GB boards fail the first boot with 4.6.1. Fix: boot the JetPack 4.6 image first, leave it on ~30 min, then flash 4.6.1 again.

**Done when:** the card is flashed and inserted in the slot under the module.

## Phase 1: Headless first boot (no monitor, no keyboard)
- [x] Plug the micro-USB data cable from the Jetson to the laptop, then plug in USB-C power
- [x] Wait ~1 min, open the serial setup from the laptop:
  - macOS: `ls /dev/cu.usbmodem*` then `screen /dev/cu.usbmodemXXXX 115200`
  - Windows: find the COM port in Device Manager, open it in PuTTY at 115200
- [x] Go through the text setup wizard: license, language, time zone, username, password, hostname (e.g. `nano`)
- [x] Partition size: choose the **maximum** (so the whole 128 GB is usable)
- [x] After setup, log in over the USB cable: `ssh <user>@192.168.55.1`
- [x] Connect the Wi-Fi dongle: `sudo nmcli device wifi connect "WIFI_NAME" password "WIFI_PASSWORD"`
- [x] Find the Wi-Fi address: `hostname -I`
- [x] Unplug the USB cable, connect over Wi-Fi: `ssh <user>@<board>.local` (or the IP)
- [x] Optional: SSH key so no password each time: `ssh-copy-id <user>@<board>.local`

**Done when:** you can SSH in over Wi-Fi with only power plugged in, like any remote server.

## Phase 2: Base system tuning
- [x] Boot without the desktop (frees RAM): `sudo systemctl set-default multi-user.target`
- [x] Max performance mode: `sudo nvpmodel -m 0`
- [x] 8 GB swap file on the SD card (for compiling, not for running models)
- [x] Reboot, check free memory with `free -h` (target: about 1.6 GB free)

**Done when:** headless boot, swap active, ~1.6 GB RAM free.

## Phase 3: Build llama.cpp (the engine)
- [x] Install a newer compiler (gcc 11 from the Ubuntu toolchain PPA)
- [x] Install CMake 3.31 (prebuilt binary from Kitware, verified to run on Ubuntu 18.04)
- [x] Build the latest `llama-server`, CPU version (~1 hour, 2 parallel jobs to avoid running out of RAM)
- [x] Check it supports model switching: `llama-server --help | grep models-dir`

**Done when:** `llama-server` is installed and has router mode (`--models-dir`).

## Phase 4: Models
- [x] Download the 3 starter models (see `MODELS.md`, ~2.35 GB)
- [x] Start the router: one model in memory at a time
- [x] Test each model with a quick question, note the real speed in `MODELS.md`

**Done when:** all 3 models answer, real speeds recorded.

## Phase 5: Nano Chat page
- [x] Install the chat page (already written: streaming, photos, model picker, web search with sources)
- [x] Run both as services that start on boot
- [ ] Open `http://nano.local:8000` from the phone
- [ ] Test web search from home (DuckDuckGo, Wikipedia as backup)

**Done when:** chatting, photos and web search work from the phone.

## Phase 6: Memory between chats
- [x] See `MEMORY.md`: memory files on the SD card, read at the start of each chat, auto compacted (core memory, nightly compaction, recall of earlier chats, warm start)

**Done when:** a new chat knows things from older chats.

## Phase 7: Later ideas (not now)
- [ ] BitNet 2B (1-bit model, ~0.5 GB, needs its own engine `bitnet.cpp`)
- [ ] Connect n8n to the Jetson's OpenAI-compatible API
- [ ] Speculative decoding (small model drafts, bigger model checks) for more speed
- [x] GPU build of llama.cpp for faster prompt reading: current llama.cpp patched for CUDA 10.2 (2026-12-19, see the notes)
- [ ] Password on the chat page

---

## Notes and decisions log
- 2026-12-19 (evening): the engine is now a CUDA build ("GPU reads, CPU writes"): current llama.cpp built for CUDA 10.2 with clang 14 and patches. The LFM and 0.8B read prompts and photos on the GPU (`GPU_LAYERS=read`, `GPU_READ_MODELS`); the 2B stays on the CPU (on the GPU it would leave ~40 MB of RAM free). Measured: a ~950-token prompt in 13 s instead of 52 (LFM) and 34 s instead of ~105 (0.8B), photos 6 s and 12 s; writing ~10% slower. A patch stopped every process of the CUDA build from loading ~400 MB of GPU code at start. The 0.8B keeps ~250 MB of CUDA setup in swap; it is never read again. Undo: `switch-engine.sh cpu` (keeps the CPU build as `/usr/local/bin/llama-server.cpu`).
- 2026-12-19 (afternoon): "Hello" in a new chat on Qwen 2B took ~2 min: the memory part of the prompt (~400 tokens) is read at ~3.6 tokens/s, and the model's cached state had been replaced by memory-compaction test runs. llama.cpp already reuses that part between chats (checkpoint at the first user message), so the app now re-reads it in the background when the state is gone ("warm start", see MEMORY.md). Measured: a new chat's "Hello" reads 13 new tokens in 4 s, 13 s in total. Swap: the 8 GB swap file on the SD card stays as a safety net; it cannot speed anything up (the CPU's reading speed is the limit, and a model in swap would be far slower).
- 2026-12-19: deployed (after the owner approved the preview on a Mac) the page fixes (background answers, list spinner, long-press delete, stored photos, reattach timer, Qwen3.5 prompt-cache fix) and the 'How it works' system monitor (`sysmon.py`, ~5 ms per 2 s poll, only while open). Then the nightly part too: new `compact.py` + `recall.py` (per-chat notes, index.md, recall.sqlite) deployed after 94 tests x3 on Python 3.6.15 and 124 tests on the board itself (Python 3.6.9, SQLite 3.22). Previous compact.py: `~/nano-chat-backups/compact-before-recall.py`. Recall in the chat UI (phase B) followed the same day (Recall button next to Search, "Searched N earlier chats" cards, Chat notes in the Memory tab). Backup of the previous app on the board: `~/nano-chat-backups/app-20261219-0102.tgz`. Remote access: Tailscale (see the README).
- 2026-12-18: Phases 0-2 done. Card flashed from the Mac with `scripts/flash-sd.sh` (JetPack 4.6.1 image, 13.8 GB). First-boot wizard driven over the micro-USB serial console: user `<user>`, hostname `nano`, local time zone, APP partition max (118 GB), 4 GB swap from the wizard, MAXN.
- Wi-Fi: Realtek RTL8821CU dongle works with the built-in `rtl8821cu` driver (the interface had to be brought up once before scanning). Joined the home Wi-Fi. Reach it from the Mac with `ssh nano` (an SSH key and a `Host nano` entry in `~/.ssh/config`); `ssh nano-usb` goes over the USB cable (192.168.55.1, the board's fixed USB address).
- Fixed on first boot: the clock was ~5 years behind (set from the Mac, NTP keeps it now) and the wizard set numbers/dates to a non-English locale (decimal commas: `1,9G`), which breaks script parsing; `/etc/default/locale` is now plain `en_US.UTF-8` (backup `.before-nano-chat`).
- Phase 3: llama.cpp v1.2.0 built in 40 min with gcc 11 (no out-of-memory). Phase 4: all 3 models answer, both photo models read a test image; speeds in MODELS.md. Phase 5: services installed and enabled, web search (DuckDuckGo) works from the Jetson; chat at http://nano.local:8000.
- After Phase 2 and a reboot: headless, 1.7 GB RAM available, 8 GB swap file + zram, Wi-Fi power saving off.
- The GPU is stuck on CUDA 10.2 (JetPack 4.6 is the last for this board). We run on the CPU with the newest llama.cpp instead, because generating text is limited by memory speed, so the GPU barely helps there and old builds can't run new models.
- One model in RAM at a time. Switching models takes ~20 to 40 s on the first message.
- The chat page has no password: home Wi-Fi only.
