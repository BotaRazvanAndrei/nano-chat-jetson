# Nano Chat

A private ChatGPT-style chat server for NVIDIA Jetson boards: small AI models answer on
the board itself, and you chat from your phone's browser. Nothing leaves your home
network unless you turn on web search.

<p align="center">
  <img src="assets/jetson-nano-devkit.jpg" alt="A Jetson Nano Developer Kit on a white table" width="560">
  <br>
  <sub>Jetson Nano Developer Kit (4GB); the 2GB kit this was built on looks similar.
  Photo: "Nvidia Jetson Nano 2 Development Kit 15 14 39 352000" by Ubahnverleih,
  <a href="https://creativecommons.org/publicdomain/zero/1.0/">CC0 1.0</a>, via
  <a href="https://commons.wikimedia.org/wiki/File:Nvidia_Jetson_Nano_2_Development_Kit_15_14_39_352000.jpeg">Wikimedia Commons</a>; resized.</sub>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/desktop-recall-dark.png">
    <img src="assets/screenshots/desktop-recall-light.png" alt="The chat page on a computer: a question about an earlier chat, with the earlier chat it found shown as a card above the answer" width="860">
  </picture>
</p>
<p align="center">
  <img src="assets/screenshots/phone-chat-dark.png" alt="Phone, dark mode: a Python question with a code answer" width="200">
  <img src="assets/screenshots/phone-photo-light.png" alt="Phone, light mode: a photo of a plant and the answer about it" width="200">
  <img src="assets/screenshots/phone-memory-dark.png" alt="Phone, dark mode: the memory editor with core.md" width="200">
  <img src="assets/screenshots/phone-monitor-dark.png" alt="Phone, dark mode: the How it works monitor with CPU, RAM, GPU and temperature gauges" width="200">
</p>
<p align="center"><sub>Screenshots use made-up demo data and scripted answers (see <a href="scripts/screenshots.sh">scripts/screenshots.sh</a>).
More in <a href="assets/screenshots/">assets/screenshots/</a>.</sub></p>

## Features

- **Chat page for phone and computer**: streaming answers, Markdown and code, dark and
  light mode, chat list, works as a home-screen app. One HTML file, no build step.
- **Photos**: send a photo and ask about it (with a model that can see).
- **Several models**: pick one per chat; the engine loads it on demand.
- **Smart web search** (optional, per message): Nano searches, reads the best pages and
  answers with numbered sources. Details: [docs/SEARCH.md](docs/SEARCH.md).
  - The model plans 1 to 3 queries from your message and photo, only when it has to
    ("where can I buy these?" with a photo); otherwise plain code builds them.
  - Several queries at once on DuckDuckGo, with Bing and Wikipedia as fallbacks.
  - The top 3 or 4 pages are read, and prices are picked out of them.
  - The answer cites its sources, shown as cards under it (title, site, price).
  - Links you paste in a message are clickable and are read as sources.
  - On the Nano 2GB the code part takes about 2 s; a plan from a photo adds 2 to 4 min on
    Qwen 0.8B and about half that on LFM 450M.
- **Memory**: a short `core.md` about you is read at the start of every chat. Say
  "remember that ..." or "forget ..." in any chat, or edit it in the page.
- **Recall**: ask "what did we decide about X last time?" and it searches your earlier
  chats (SQLite full-text search) and shows which ones it used.
- **Nightly memory job**: at 03:00 a model reads the day's chats, updates `core.md`, writes
  a short note per chat and archives the transcripts, all in a local git repository.
- **Background answers**: close the page and the answer keeps going; it is there when you
  come back.
- **"How it works" screen**: live CPU, RAM, GPU, temperatures, the model at work and the
  files the app touches.
- **Small**: Python 3.6+ standard library only, no Docker, no database server.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/phone-search-dark.png">
    <img src="assets/screenshots/phone-search-light.png" alt="Phone: web search in progress, with the two queries and the pages being read" width="200">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/phone-search-answer-dark.png">
    <img src="assets/screenshots/phone-search-answer-light.png" alt="Phone: the answer citing its sources, with a card per page showing the site and the price" width="200">
  </picture>
  <br><sub>Web search: reading the pages, then the answer with its sources (made-up shops).</sub>
</p>

## Supported boards

| Board | Tier | Status |
|---|---|---|
| Jetson Nano 2GB (JetPack 4.6.1) | 2gb | **tested**: this is the author's board |
| Jetson Nano 4GB, TX2 (JetPack 4.6) | 4gb / 8gb | untested |
| Jetson Xavier NX, AGX Xavier (JetPack 4.6 or 5.1) | 8gb to 32gb | untested |
| Jetson Orin Nano, Orin NX, AGX Orin (JetPack 5.1 or 6) | 4gb to 32gb | untested |

The setup detects the board, its RAM and JetPack version, picks a set of models for the
RAM, and builds llama.cpp with CUDA on JetPack 5/6 (falling back to a CPU build if that
fails) or for the CPU on JetPack 4. Only the Nano 2GB has been tried on real hardware;
the rest is tested with dry runs. Details: [docs/HARDWARE.md](docs/HARDWARE.md),
models per tier: [docs/MODELS.md](docs/MODELS.md).

## Quick start

You need a Jetson with JetPack flashed, on your network, and a computer with a terminal.
The full walk-through, including flashing and a first boot without a monitor, is in
[docs/SETUP.md](docs/SETUP.md).

On your computer:
```
git clone https://github.com/BotaRazvanAndrei/nano-chat-jetson.git
cd nano-chat-jetson
scripts/deploy.sh <user>@<board>.local
```

On the board (`ssh <user>@<board>.local`):
```
cd ~/nano-chat-setup
./profile.sh            # what was detected and what will be installed
./02-system.sh          # then: sudo reboot, and run it once more
./03-build-llama.sh     # about 40 min on a Nano 2GB
./04-models.sh          # downloads 2.4 GB (2gb tier) up to 27 GB (32gb tier)
./05-services.sh
./06-always-on.sh       # watchdogs: it keeps running with nobody around
```

Then open `http://<board>.local:8000` on your phone.

## How it works

```mermaid
flowchart LR
    phone["Phone or computer<br/>(browser)"] -- "HTTP, port 8000" --> app["Nano Chat app<br/>nano_chat.py"]
    app -- "OpenAI-style API<br/>127.0.0.1:8080" --> llama["llama-server<br/>(router mode)"]
    llama --> models[("GGUF models<br/>loaded on demand")]
    app --> memory[("~/nano-chat/memory<br/>core.md, chats, notes")]
    app --> recall["recall.py<br/>SQLite FTS5 index"]
    app --> research["research.py<br/>search, read, cite"]
    research -. "only when asked" .-> web["DuckDuckGo / Bing /<br/>Wikipedia, web pages"]
    timer["nano-compact.timer<br/>03:00"] --> compact["compact.py"]
    compact --> llama
    compact --> memory
```

- **`llama-server`** (from [llama.cpp](https://github.com/ggml-org/llama.cpp), built on
  the board) runs the models. In router mode it serves every model in one folder and
  loads the one a request names; small boards keep one model in RAM at a time. It only
  listens on `127.0.0.1`.
- **`app/nano_chat.py`** serves the page and its API on port 8000. It builds each prompt
  (instructions, `core.md`, the chat so far, recalled notes, search results, the photo)
  within the model's context, streams the answer to the page, and saves every turn to
  `memory/chats/` as Markdown.
- **`app/research.py`** does the web search: plans queries (code, or the model for a
  photo), searches, ranks, reads the best pages and builds numbered sources within the
  context. See [docs/SEARCH.md](docs/SEARCH.md).
- **`app/recall.py`** keeps a full-text index of all chats and notes, and finds the right
  earlier chats when you ask about one. Plain code, no model involved.
- **`app/compact.py`** runs each night: one model call per new chat, every result checked
  against the transcript (no invented names or numbers; facts only from what the
  user said about themselves), then one git commit.
- **`app/sysmon.py`** feeds the "How it works" screen from `/proc` and `/sys`, only while
  the screen is open.
- **`app/static/index.html`** is the whole page: HTML, CSS and JavaScript in one file.

Memory and recall in detail: [docs/MEMORY.md](docs/MEMORY.md).

## My board: Jetson Nano 2GB

The board this was built and tested on:

- Jetson Nano 2GB Developer Kit, JetPack 4.6.1 (L4T R32.7.1), Ubuntu 18.04, Python 3.6.9
- 128 GB microSD card, a Realtek USB Wi-Fi dongle, 5 V 3 A USB-C power
- headless (desktop off), MAXN power mode, 8 GB swap file plus zram
- llama.cpp 1.2.0 built with the board's CUDA 10.2 for its Maxwell GPU (sm_53), with
  clang 14 as the CUDA compiler and a few patches (experimental, see Work in progress).
  "GPU reads, CPU writes": for LFM2.5-VL and Qwen3.5 0.8B the GPU reads the prompt and
  photos, and the CPU writes the answer. Qwen3.5 2B stays on the CPU: next to the GPU
  code it would leave ~40 MB of RAM free.

**Speeds** (writing on the CPU, 4 threads; reading on the CPU before, the GPU now):

| Model | Writing | Reading the prompt, CPU → GPU | Photos, CPU → GPU |
|---|---|---|---|
| LFM2.5-VL 450M | 9.3 tokens/s (~7 words/s) | ~17 → ~70 tokens/s | ~15 → ~6 s per photo |
| Qwen3.5 0.8B (default) | 3.9 tokens/s (~3 words/s) | ~9 → ~28 tokens/s | ~30 → ~12 s per photo |

With the GPU, writing is about 10% slower, and a long prompt is read 3 to 4 times faster.
| Qwen3.5 2B (text only) | 1.8 tokens/s (~1.3 words/s) | ~3.4 tokens/s | no |

A follow-up in the same chat starts in a few seconds (prompt cache). The first message
of a new chat reads the memory and instructions first, which takes up to a minute with
Qwen 0.8B; switching models adds 20 to 40 s for loading.

**RAM** (1.98 GB usable): Ubuntu without the desktop uses about 300 MB, Qwen 0.8B with its
photo add-on and a 4096-token context about 1.05 GB, the router and the app about 20 MB
each. The rest is page cache.

**Services:**

| Unit | What |
|---|---|
| `llama-server.service` | the engine, `127.0.0.1:8080`, one model in RAM |
| `nano-chat.service` | the chat page, port 8000 |
| `nano-compact.timer` | the nightly memory job at 03:00, using Qwen 2B (up to 5 hours) |
| `nano-memguard.service` | frees RAM before the board locks up |
| `nano-netwatch.timer` | checks Wi-Fi and the chat page every minute |

The "How it works" screen costs about 5 ms of CPU per update (every 2 s), only while it
is open.

## Work in progress

- **CUDA on the original Nano** (experimental): current llama.cpp built for the Nano's
  Maxwell GPU (sm_53) with the old CUDA 10.2 that JetPack 4 ships. It runs on the
  author's board (see above). The build steps and patches are not published yet, so
  `03-build-llama.sh` still builds for the CPU on JetPack 4. When the engine is a CUDA
  build, the setup turns the GPU reading on by itself (`GPU_LAYERS`,
  [docs/CUSTOMIZE.md](docs/CUSTOMIZE.md)).

## Customize

The page is not final, and it is easy to change: it is one HTML file with the colours in
CSS variables at the top (light and dark), one line for the font, and plain texts. Models,
context size, ports, keeping the desktop and more are set in one file,
`jetson/nano-chat.conf`. Both are explained in [docs/CUSTOMIZE.md](docs/CUSTOMIZE.md).

## Memory and recall

- `memory/core.md`: a short file about you, read by every chat. Edit it in the page
  (Memory), or type "remember that ..." / "forget ..." in a chat.
- `memory/chats/`: every chat as a Markdown file. Each night the memory job moves them to
  `memory/archive/` and writes a short note per chat to `memory/notes/`.
- Recall: ask about an earlier chat ("what did we decide about the bike lights last
  time?"), or tap **Recall** before sending. The page shows which earlier chats were used.
- Everything is plain text in a git repository on the board, so you can read, edit, back
  up or delete it. Details: [docs/MEMORY.md](docs/MEMORY.md).

## Running 24/7

The board is meant to answer around the clock with nobody touching it.
`jetson/06-always-on.sh` adds the safety nets:

- **Hardware watchdog**: if the kernel or systemd hangs, the board's watchdog chip resets it.
  A kernel panic or oops also ends in a reboot.
- **Memory guard** (`nano-memguard`): when free RAM stays near zero, the kernel kills the
  model process before the board thrashes itself into a freeze; the engine reloads the
  model on the next message. A reboot if that does not help.
- **Network watch** (`nano-netwatch`): every minute it pings the router and asks the chat
  page. Lost Wi-Fi gets the radio switched off and on, then NetworkManager restarted, then
  a reboot after 10 minutes. A chat page that stops answering is restarted.
- No suspend, services that always restart, and a journal kept on disk so you can read
  what happened after a reboot.

Reboots are limited to one an hour, and never in the first 15 minutes after boot. Details
and settings: [docs/SETUP.md](docs/SETUP.md#7-keep-it-running-247).

## Remote access

The chat page has **no password**. Keep it on your home network and do not forward port
8000 on your router.

To use it away from home, put the board and your phone on a private VPN.
[Tailscale](https://tailscale.com/download/linux) works well and is free for personal use:

```
curl -fsSL https://tailscale.com/install.sh | sh      # on the board
sudo tailscale up                                      # prints a login link
```

Install the Tailscale app on your phone, log in to the same account, and open
`http://<board>:8000` (the board's name in your Tailscale network).

## Troubleshooting

| Problem | What to check |
|---|---|
| The page does not load | Same network? `systemctl status nano-chat` on the board. Some Android phones don't resolve `.local` names: use the board's IP (`hostname -I`). |
| "The AI engine is offline" | `systemctl status llama-server`, `journalctl -u llama-server -n 50`. Are the models in `~/models`? Run `./04-models.sh` again. |
| The first answer takes a minute | Normal on the Nano 2GB: loading a model takes 20 to 40 s, reading the memory and instructions up to a minute. Follow-ups are faster. |
| Random reboots or freezes | Usually power: use a 5 V 3 A supply (Nano 2GB) or the kit's own. Check `free -h`; the desktop should be off on small boards. What the previous boot logged: `journalctl -b -1 -n 200`. |
| The board froze: power light on, but no Wi-Fi, no SSH, no page | With `06-always-on.sh` it gets itself out within about 10 minutes: the memory guard frees RAM (or reboots), the network watch restarts Wi-Fi and then reboots, the hardware watchdog resets a hung kernel. Without it, or if it does not come back: unplug the power for 10 s and plug it in again. Afterwards, see what happened: `journalctl -b -1 -t nano-memguard -t nano-netwatch` and `journalctl -b -1 -k \| grep -iE 'killed process\|out of memory\|oops\|panic\|rtl'`. |
| Turn the watchdogs off | All of it: `./06-always-on.sh --uninstall`. One part: `MEMGUARD=off`, `NETWATCH=off`, `NETWATCH_REBOOT_AFTER=0` or `WATCHDOG_SEC=0` in `nano-chat.conf`, then `./06-always-on.sh` again. |
| The network watch restarts Wi-Fi although it works | Your router does not answer ping: set `NETWATCH_TARGET` to another device on your network that does. Log: `journalctl -t nano-netwatch`. |
| `soctherm: OC ALARM` in the kernel log | The board draws more current than its supply allows, so it slows itself down (over-current throttling). Harmless, but use a good 5 V 3 A USB-C supply (Nano 2GB) or 5 V 4 A barrel jack (Nano 4GB), and a short cable. Normal during builds and benchmarks; frequent during chats means a weak supply. |
| The llama.cpp build fails | Out of memory: set `JOBS=1` in `nano-chat.conf`. Odd CPU errors: `GGML_NATIVE=OFF`. The log is `~/src/llama-build.log`. A failed CUDA build falls back to the CPU and keeps its log as `~/src/llama-build-cuda-failed.log`. |
| Downloads fail with certificate errors | The clock is wrong: `date`, then `sudo timedatectl set-ntp true`. |
| Scripts misread numbers (`1,9G`) | A non-English locale. Set `LANG=en_US.UTF-8` in `/etc/default/locale` and reboot. |
| No Wi-Fi networks listed | `sudo ip link set wlan0 up`, then `nmcli device wifi list`. |
| "can't see photos" | The chosen model is text only. Pick a model with photo support. |
| The memory did not update overnight | `journalctl -u nano-compact -n 100` and `systemctl list-timers nano-compact.timer`. |

## Lessons learned

Things that cost time on the first board, so they don't cost you:

- **Garbled serial console** during the first-boot wizard: the terminal was not in UTF-8.
  `screen -U` fixes it (`scripts/connect-serial.sh` uses it).
- **Wi-Fi found no networks** until the interface was brought up once with
  `sudo ip link set wlan0 up`.
- **The clock was five years behind** on first boot, so every HTTPS download failed until
  NTP set it.
- **A non-English locale** made tools print decimal commas (`1,9G`), which broke scripts
  that parse their output. Pick English in the wizard; the scripts also force
  `LC_NUMERIC=C`.
- **The SD card still had old partitions** from another device. Flashing wipes them; check
  the disk number twice before you write.
- **Follow-up messages were slow** (40+ s on the Nano): Qwen3.5's chat template prints
  earlier answers without the empty `<think></think>` block they were generated after, so
  the prompt no longer matched llama.cpp's cache and ~370 tokens were read again every
  time. The app now sends each earlier answer with that block and a non-empty
  `reasoning_content`, so the template reproduces the cached text exactly.
- **llama.cpp's default 8 GB prompt cache in RAM** would swap on a 2 GB board:
  `--cache-ram 0`.
- **A current CPU build beats an old GPU build** on the Nano: new models need a new
  llama.cpp, and writing text is limited by memory speed, not by the GPU. A current build
  patched for CUDA 10.2 does help with reading: the weights stay in normal memory
  (`-ngl 0`), llama.cpp hands long prompts to the GPU, and the CPU still writes.
- **Every process of the CUDA build used ~400 MB before doing anything**: on CUDA 10.2,
  asking for the GPU's PCI address starts the GPU, which loads all of llama.cpp's GPU
  code. The router and the models kept off the GPU paid for it too. A patch reads the
  address from the device properties instead (router: +410 MB → +6 MB).
- **Pinned memory is slow for the CPU on the Nano**: llama.cpp puts its CPU-side buffers
  in CUDA "pinned" memory, which the CPU reads uncached on Tegra boards older than Xavier
  (writing dropped from 9.75 to 4.3 tokens/s). `GGML_CUDA_NO_PINNED=1` and `--no-host`
  keep them in normal memory.
- **The board froze for hours with the power light on**: an experiment pinned most of the
  RAM as GPU memory. With 9 GB of swap free, the kernel swapped everything else out instead
  of killing anything, the USB Wi-Fi driver failed to get memory and never recovered, and
  USB networking did not come up either. The kernel's OOM killer never ran. Now the memory
  guard acts on low free RAM alone, and the network watch reboots a board whose Wi-Fi is
  gone (`06-always-on.sh`).

## Credits and license

The code in this repository is under the [MIT license](LICENSE).

- [llama.cpp](https://github.com/ggml-org/llama.cpp) (MIT) is downloaded and built from
  source on the board; it is not included here.
- The models are downloaded separately, each under its own license: Qwen3.5 (Apache-2.0),
  LFM2.5-VL (LFM Open License v1.0, with a limit on commercial use by large companies).
  See [docs/MODELS.md](docs/MODELS.md).
- Board photo: CC0, by Ubahnverleih via Wikimedia Commons. Full credits:
  [CREDITS.md](CREDITS.md).

Contributions and reports from other boards are welcome: [CONTRIBUTING.md](CONTRIBUTING.md).
The original build plan and log: [docs/PLAN.md](docs/PLAN.md).
