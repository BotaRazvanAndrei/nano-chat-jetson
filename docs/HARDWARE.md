# Hardware

What you need, which Jetson boards the setup knows about, and where NVIDIA's own
instructions for flashing each board are.

**Honest status:** Nano Chat was built and tested on one board, a **Jetson Nano 2GB
Developer Kit** with JetPack 4.6.1. Everything else below is what the setup scripts are
written to do, checked with dry runs on a computer, not on real boards. If you try one,
please report back (see [CONTRIBUTING.md](../CONTRIBUTING.md)).

## Boards

| Board | RAM | JetPack | llama.cpp build | Tier | Status |
|---|---|---|---|---|---|
| Jetson Nano 2GB Developer Kit | 2 GB | 4.6.x | CPU | 2gb | **tested** |
| Jetson Nano Developer Kit (4GB) | 4 GB | 4.6.x | CPU | 4gb | untested |
| Jetson TX2 / TX2 NX | 4 or 8 GB | 4.6.x | CPU | 4gb / 8gb | untested |
| Jetson Xavier NX | 8 or 16 GB | 4.6.x or 5.1.x | CPU on 4.6, CUDA on 5.x | 8gb / 16gb | untested |
| Jetson AGX Xavier | 16, 32 or 64 GB | 4.6.x or 5.1.x | CPU on 4.6, CUDA on 5.x | 16gb / 32gb | untested |
| Jetson Orin Nano | 4 or 8 GB | 5.1.x or 6.x | CUDA | 4gb / 8gb | untested |
| Jetson Orin NX | 8 or 16 GB | 5.1.x or 6.x | CUDA | 8gb / 16gb | untested |
| Jetson AGX Orin | 32 or 64 GB | 5.1.x or 6.x | CUDA | 32gb | untested |
| Jetson Thor | 128 GB | 7.x | CPU (no CUDA target set yet) | 32gb | untested, detection only |

The tier is picked from the RAM the board reports, not from its name, so a module on a
third-party carrier board gets the right tier too. The models in each tier are listed in
[MODELS.md](MODELS.md). Run `jetson/profile.sh` on the board to see what it detected.

### JetPack versions

| JetPack | L4T | Ubuntu | CUDA | Python | What the setup does |
|---|---|---|---|---|---|
| 4.6.x | R32.7 | 18.04 | 10.2 | 3.6 | Builds llama.cpp for the CPU. CUDA 10.2 is too old for stock llama.cpp, and text generation is limited by memory speed anyway. A patched CUDA build (experimental, not published yet) lets the GPU read prompts; the setup uses it when it is installed. |
| 5.1.x | R35 | 20.04 | 11.4 | 3.8 | Builds llama.cpp with CUDA for the board's GPU; if that build fails, it builds for the CPU instead and tells you. |
| 6.x | R36 | 22.04 | 12.2 / 12.6 | 3.10 | Same as 5.1.x. |

Check yours on the board with `cat /etc/nv_tegra_release` (the first line shows `R32`,
`R35` or `R36`).

The Jetson Nano (2GB and 4GB), TX2 and TX1 stop at JetPack 4.6.x. Xavier boards stop at
JetPack 5.1.x. Orin boards can run 5.1.x or 6.x; use 6.x if you are starting fresh.

## Flashing: NVIDIA's instructions per board

Follow NVIDIA's guide for your board to get JetPack onto the card or drive, then
continue with [SETUP.md](SETUP.md). For the Nano 2GB, SETUP.md also covers flashing an
SD card from a Mac.

- **Jetson Nano 2GB Developer Kit:** [Getting started](https://developer.nvidia.com/embedded/learn/get-started-jetson-nano-2gb-devkit),
  [user guide](https://developer.nvidia.com/embedded/learn/jetson-nano-2gb-devkit-user-guide).
  Use the **2GB** SD card image: the 4GB kit's image does not boot on the 2GB board.
- **Jetson Nano Developer Kit (4GB):** [Getting started](https://developer.nvidia.com/embedded/learn/get-started-jetson-nano-devkit)
- **Jetson Xavier NX Developer Kit:** [Getting started](https://developer.nvidia.com/embedded/learn/get-started-jetson-xavier-nx-devkit)
- **Jetson Orin Nano Developer Kit:** [Quick start](https://docs.nvidia.com/jetson/orin-nano-devkit/user-guide/latest/quick_start.html),
  and the [Jetson AI Lab setup guide](https://www.jetson-ai-lab.com/initial_setup_jon.html)
  (covers the firmware update older kits need before JetPack 6).
- **Jetson AGX Orin Developer Kit:** [User guide](https://docs.nvidia.com/jetson/agx-orin-devkit/user-guide/latest/index.html)
- **Other boards and modules** (AGX Xavier, Orin NX, carrier boards): flash with
  [NVIDIA SDK Manager](https://developer.nvidia.com/sdk-manager) from an Ubuntu PC
  ([how-to](https://docs.nvidia.com/sdk-manager/install-with-sdkm-jetson/index.html)),
  or follow your carrier board maker's instructions.
- All developer kits: [getting started](https://developer.nvidia.com/embedded/learn/getting-started-jetson),
  older JetPack releases: [JetPack archive](https://developer.nvidia.com/embedded/jetpack-archive),
  [download center](https://developer.nvidia.com/embedded/downloads).

## What else you need

- **Storage.** A microSD card of 64 GB or more (A1/A2, UHS-I), or an NVMe SSD on boards
  that have the slot (Orin, Xavier NX, AGX). The setup needs about 15 GB free on top of
  JetPack for the 2gb tier (the llama.cpp build, 2.4 GB of models and an 8 GB swap file)
  and up to 40 GB for the 32gb tier. An NVMe drive is much faster than a card for loading models.
- **A good power supply** (see below). Most random crashes on Jetsons are power.
- **Network.** Ethernet is easiest. Wi-Fi works with a supported USB dongle or M.2
  card; the author's Nano 2GB uses a Realtek RTL8821CU USB dongle with the driver built
  into JetPack 4.6.
- **For a headless first boot** (no monitor or keyboard): a USB **data** cable from the
  board to your computer (micro-USB on Nano and Xavier NX, USB-C on Orin kits). Many
  cheap cables only charge; if no serial port shows up, try another cable.
- **A computer** with a terminal on the same network (Mac, Linux or Windows).
- **Cooling.** The Nano 2GB's heatsink copes with chat use; long answers in a hot room
  can make it slow down. A small 5 V fan on the heatsink helps. The other kits come with
  a fan.

## Power supply notes

- **Jetson Nano 2GB:** USB-C, 5 V 3 A. It does not use USB Power Delivery, so a laptop
  charger may give it only 5 V at a low current. Use a plain 5 V 3 A USB-C supply (for
  example the Raspberry Pi 4 supply). Too weak a supply shows up as random reboots
  when a model is loading.
- **Jetson Nano (4GB):** a 5 V 4 A barrel-jack supply, with the J48 jumper fitted, for
  the full-speed power mode. The micro-USB port (5 V 2 A) is not enough for running models.
- **Xavier NX, Orin Nano, Orin NX, AGX Xavier, AGX Orin developer kits:** use the power
  supply that came with the kit.
- On any board, check the power mode with `sudo nvpmodel -q`. The setup switches to the
  fastest mode (`POWER_MODE=max`) unless you change that in `jetson/nano-chat.conf`.

## RAM on the 2GB board

How the 2 GB are used once everything runs (measured):

| What | RAM |
|---|---|
| Ubuntu without the desktop, services trimmed | about 300 MB |
| Qwen 0.8B loaded (model + photo add-on + 4096-token context) | about 1.05 GB |
| `llama-server` router + Nano Chat app | about 20 MB each |
| Free for the page cache and short peaks | the rest, about 0.5 GB |

The desktop takes several hundred MB more, which is why the setup turns it off on boards with
less than 16 GB (`DISABLE_DESKTOP=1`). zram plus an 8 GB swap file on the card catch peaks
(mostly while compiling); models are never meant to run from swap.
