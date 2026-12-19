# Customize

The look is not final, and it is meant to be changed. Everything you see is one file,
`app/static/index.html` (HTML, CSS and JavaScript, no build step, no framework). Edit it,
run `scripts/deploy.sh <user>@<board>.local`, and reload the page. No restart is needed:
the app reads the file on each page load.

## Try changes on your computer first

You don't need the board to work on the page. This runs the app with a fake engine:

```
bash app/tests/preview.sh               # the app + a mock engine: open http://localhost:18300
scripts/screenshots.sh /tmp/shots       # or: demo data + every screenshot, from the current app
```

The "How it works" screen shows demo values on a computer that is not a Jetson.

## Colours

The colours are CSS variables at the top of `index.html`, one set for light mode and
one for dark mode (the page follows the phone's or computer's setting):

```css
:root{
  --bg:#ffffff;      /* page background */
  --fg:#0d0d0d;      /* text */
  --muted:#6b6b76;   /* secondary text */
  --side:#f9f9f9;    /* sidebar */
  --accent:#10a37f;  /* green: buttons, the "loaded" dot, links in the monitor */
  --composer:#ffffff;/* the message box */
  --code-bg:#f7f7f7; /* code blocks */
  ...
}
@media (prefers-color-scheme:dark){:root{
  --bg:#212121; --fg:#ececec; --accent:#1fc7a0; ...
}}
```

The "How it works" screen has its own set further down (search for `--sm-card`):
`--sm-cpu`, `--sm-ram`, `--sm-gpu` for the gauges, `--sm-ok`, `--sm-warm`, `--sm-hot`
for temperatures.

Also change the two `<meta name="theme-color">` lines near the top: they colour the
phone's status bar.

## Fonts

One line sets the font for everything (search for `body{font:`):

```css
body{font:16px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Ubuntu,"Helvetica Neue",Arial,sans-serif; ...}
```

Change the size (`16px`), the line height (`1.6`) or the font list. Code uses the
`ui-monospace,...` list (search for `.md code`). The page loads nothing from the
internet, so use fonts that are installed on your devices.

## Texts

| What | Where in `index.html` |
|---|---|
| Page title and home-screen name | `<title>Nano Chat</title>`, `apple-mobile-web-app-title` |
| Text on an empty chat | search for `Private chat on your` |
| Placeholder in the message box | `placeholder="Message Nano"` |
| Hint line under the message box | the `updateComposer` function, starting with `Runs privately on` |
| The tips on an empty chat | the elements with ids `tipPhoto`, `tipSearch`, `tipMemory`, `tipRecall` |

The board name in these texts (for example "Runs privately on Jetson Nano 2GB") comes from
the board itself: `/proc/device-tree/model` without "NVIDIA " and " Developer Kit". To show
another name, set `NANO_BOARD_NAME` in the environment of `nano-chat.service` (for example
with `sudo systemctl edit nano-chat`, then `Environment=NANO_BOARD_NAME=Kitchen Jetson`).

How the assistant behaves is set in `app/nano_chat.py`: `INSTRUCTIONS` near the top is the
system prompt (name, tone, language rules). Keep it short: on small boards every word
of it is read again at the start of each chat.

## Models in the menu

The model menu lists whatever the engine has. `app/nano_chat.py` adds a friendly name,
a short note and whether the model can see photos:

```python
MODELS = OrderedDict([
    # id                   (name,           photos, note shown in the picker)
    ("qwen3.5-0.8b",       ("Qwen 0.8B",    True,  "photos, best all-rounder")),
    ("lfm2.5-vl-450m",     ("LFM 450M",     True,  "photos, fastest")),
    ("qwen3.5-2b-text",    ("Qwen 2B",      False, "text only, smartest")),
    ("lfm2.5-vl-1.6b",     ("LFM 1.6B",     True,  "photos, fast")),
    ...
])
```

A model that is not in this table shows up by its file name (without `.gguf` and the
quantization, so `Foo-7B-Q4_K_M` becomes `Foo-7B`). Whether it can see photos comes from
the engine: for a model folder with an `mmproj` file (see [MODELS.md](MODELS.md)) it
lists `image` among the model's inputs, and the page then lets you send it photos.
Add a line to the table only for a nicer name or note. After editing, deploy with `--restart`.

The model a new chat starts with, the context size and the cost of one photo come from the
board profile (`NANO_DEFAULT_MODEL`, `NANO_CONTEXT_TOKENS`, `NANO_IMAGE_TOKENS` in
`nano-chat.service`, written by `05-services.sh`); change them with `DEFAULT_MODEL`,
`CTX_SIZE` and `IMAGE_MAX_TOKENS` below.

## Board settings: `jetson/nano-chat.conf`

The setup scripts take their settings from the board profile (chosen by RAM). One file
overrides any of them:

```
cd ~/nano-chat-setup
cp nano-chat.conf.example nano-chat.conf
nano nano-chat.conf
./profile.sh               # shows the result
```

| Setting | What it does | Run again |
|---|---|---|
| `PROFILE` | force a tier: `2gb`, `4gb`, `8gb`, `16gb`, `32gb` (default `auto`, by RAM) | all |
| `MODELS` | which models to download and offer | `04`, `05` |
| `DEFAULT_MODEL` | the model a new chat starts with | `05` |
| `COMPACT_MODEL` | the model the nightly memory job uses | `05` |
| `MODELS_DIR` | where the models live (an NVMe drive on big boards) | `04`, `05` |
| `CTX_SIZE` | context in tokens (memory + chat + search + photo + answer) | `05` |
| `THREADS` | CPU threads for the engine | `05` |
| `GPU_LAYERS` | GPU use, CUDA build only: `auto`, `read`, or how many layers go to the GPU. `auto` = `read` on JetPack 4, all layers on JetPack 5/6. `read`: the weights stay in CPU RAM, the GPU reads prompts and photos, the CPU writes | `05` |
| `GPU_READ_MODELS` | the models that use the GPU in `read` mode (2gb/4gb boards: `lfm2.5-vl-450m qwen3.5-0.8b`; bigger boards: all) | `05` |
| `CACHE_RAM` | prompt cache in RAM, MiB (0 on small boards) | `05` |
| `IMAGE_MAX_TOKENS` | detail for photos | `05` |
| `MODELS_MAX` | models kept in RAM at the same time | `05` |
| `EXTRA_LLAMA_ARGS` | anything else for `llama-server` | `05` |
| `NANO_PORT`, `LLAMA_PORT` | the chat page's port (8000), the engine's port (8080, local only) | `05` |
| `DISABLE_DESKTOP` | `1` boots to text mode to free RAM, `0` keeps the desktop | `02` |
| `TRIM_SERVICES` | `1` turns off services a chat server does not need | `02` |
| `POWER_MODE` | `max`, `keep`, or a power mode number | `02` |
| `SWAP_GB`, `ZRAM`, `WIFI_POWERSAVE` | swap file size, compressed RAM swap, Wi-Fi power saving | `02` |
| `BUILD` | `auto`, `cpu` or `cuda` | `03` |
| `JOBS`, `LOWMEM`, `GGML_NATIVE`, `CUDA_ARCH` | how llama.cpp is compiled | `03` |
| `WATCHDOG_SEC`, `PANIC_REBOOT_SEC` | hardware watchdog timeout (20 s), reboot after a kernel panic (10 s); `0` = off | `06` |
| `MEMGUARD`, `MEMGUARD_MIN_MB`, `MEMGUARD_SEC`, `MEMGUARD_REBOOT_AFTER` | memory guard `on`/`off`; free a model's RAM below 5% free RAM for 10 s; reboot after 3 kills that did not help | `06` |
| `NETWATCH`, `NETWATCH_TARGET`, `NETWATCH_RESTART_AFTER`, `NETWATCH_REBOOT_AFTER`, `NETWATCH_APP_AFTER` | network watch `on`/`off`; what to ping (`gateway`); minutes down before restarting Wi-Fi (3) and rebooting (10); failed app checks before restarting it (3) | `06` |
| `JOURNAL_MAX_MB` | disk space for the kept journal (64) | `06` |

"Run again" is the setup script to run after a change (`02` = `./02-system.sh` and so on).
The same names work as environment variables for one run, for example
`CTX_SIZE=8192 ./05-services.sh`.

You can try settings for any board on your computer without touching anything:

```
NC_SIM=orin-nano-8gb jetson/profile.sh
NC_SIM=orin-nano-8gb jetson/03-build-llama.sh --dry-run
```

`NC_SIM` presets: `nano-2gb`, `nano-4gb`, `xavier-nx-jp4`, `xavier-nx-8gb`,
`agx-xavier-32gb`, `orin-nano-4gb`, `orin-nano-8gb`, `orin-nx-16gb`, `agx-orin-32gb`,
`agx-orin-64gb`.

## Memory

`~/nano-chat/memory/core.md` on the board is the memory every chat starts with. Edit it
in the page (Memory > core.md) or with any editor. Keep it short (about 400 words): on
the Nano 2GB every word costs reading time at the start of each chat. How the memory,
the nightly notes and recall work: [MEMORY.md](MEMORY.md).
