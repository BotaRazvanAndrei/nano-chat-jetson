# Credits

## Software

- **[llama.cpp](https://github.com/ggml-org/llama.cpp)** (MIT license): the AI engine
  (`llama-server`). Not included here: `jetson/03-build-llama.sh` downloads and builds it
  from source on the board.
- **Models**: downloaded separately by `jetson/04-models.sh`, each under its own license.
  Qwen3.5 (Apache-2.0) by the Qwen team, GGUF files by Unsloth; LFM2.5-VL (LFM Open
  License v1.0) by Liquid AI. Details in [docs/MODELS.md](docs/MODELS.md).
- **Web search** (optional, per message; see [docs/SEARCH.md](docs/SEARCH.md)):
  [DuckDuckGo](https://duckduckgo.com)'s HTML results, with
  [Bing](https://www.bing.com)'s HTML results as the fallback when DuckDuckGo refuses, and
  the [Wikipedia](https://www.wikipedia.org) search API when both fail. The pages a search
  finds are read directly from their own sites. No API keys or accounts.

## Images

**Board photo** (`assets/jetson-nano-devkit.jpg`)

- Title: "Nvidia Jetson Nano 2 Development Kit 15 14 39 352000.jpeg"
- Author: Ubahnverleih
- License: CC0 1.0 Universal, Public Domain Dedication
  (https://creativecommons.org/publicdomain/zero/1.0/)
- Source: https://commons.wikimedia.org/wiki/File:Nvidia_Jetson_Nano_2_Development_Kit_15_14_39_352000.jpeg
- Changes: resized to 1600 px wide.
- What it shows: a Jetson Nano Developer Kit (the 4GB "B01" kit, with the barrel power
  jack, four USB 3.0 ports and DisplayPort). The 2GB kit this project runs on looks
  similar, with USB-C power and fewer ports.

**Screenshots** (`assets/screenshots/`): made by `scripts/screenshots.sh` from this
repository's app with made-up demo data and scripted answers; the web-search shots use a
made-up web of `.example` shops (`scripts/screenshots/demo_web.py`). The plant photo in them is
drawn by `scripts/screenshots/seed_demo.py`. Same license as the code (MIT).
