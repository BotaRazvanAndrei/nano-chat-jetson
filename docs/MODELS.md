# Models

Nano Chat runs GGUF models with llama.cpp's `llama-server` in router mode: several models
sit in one folder, and the one a chat asks for is loaded on demand. Only one model is in
memory at a time on small boards; switching takes 20 to 40 s on the first message.

The setup scripts pick a set of models for your board's RAM (a "tier"). You can change
the set, or add your own GGUF files, in `jetson/nano-chat.conf` (see
[CUSTOMIZE.md](CUSTOMIZE.md)). `jetson/profile.sh` prints what your board will get.

The models are **not part of this repository**. `jetson/04-models.sh` downloads them from
Hugging Face, pinned to an exact commit, and checks each file's size and SHA-256. Each
model has its own license (below); read it before you use a model for anything commercial.

## The models

| Name in the app | What it is | Photos | Download | License |
|---|---|---|---|---|
| `qwen3.5-0.8b` | Qwen3.5 0.8B, Q4_K_M + vision projector F16 | yes | 533 MB + 205 MB | Apache-2.0 |
| `lfm2.5-vl-450m` | Liquid AI LFM2.5-VL 450M, Q4_K_M + projector Q8_0 | yes | 229 MB + 103 MB | LFM Open License v1.0 |
| `qwen3.5-2b-text` | Qwen3.5 2B, Q4_K_M, text only | no | 1.28 GB | Apache-2.0 |
| `lfm2.5-vl-1.6b` | Liquid AI LFM2.5-VL 1.6B, Q4_K_M + projector Q8_0 | yes | 731 MB + 583 MB | LFM Open License v1.0 |
| `qwen3.5-4b` | Qwen3.5 4B, Q4_K_M + projector F16 | yes | 2.74 GB + 672 MB | Apache-2.0 |
| `qwen3.5-9b` | Qwen3.5 9B, Q4_K_M + projector F16 | yes | 5.68 GB + 918 MB | Apache-2.0 |
| `qwen3.5-35b-a3b` | Qwen3.5 35B-A3B (mixture of experts, 3B active per word), UD-IQ4_XS + projector F16 | yes | 17.49 GB + 899 MB | Apache-2.0 |

Sources (all on huggingface.co, pinned commits are in `jetson/board.sh`):

- [unsloth/Qwen3.5-0.8B-GGUF](https://huggingface.co/unsloth/Qwen3.5-0.8B-GGUF)
- [LiquidAI/LFM2.5-VL-450M-GGUF](https://huggingface.co/LiquidAI/LFM2.5-VL-450M-GGUF)
- [unsloth/Qwen3.5-2B-GGUF](https://huggingface.co/unsloth/Qwen3.5-2B-GGUF)
- [LiquidAI/LFM2.5-VL-1.6B-GGUF](https://huggingface.co/LiquidAI/LFM2.5-VL-1.6B-GGUF)
- [unsloth/Qwen3.5-4B-GGUF](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF)
- [unsloth/Qwen3.5-9B-GGUF](https://huggingface.co/unsloth/Qwen3.5-9B-GGUF)
- [unsloth/Qwen3.5-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen3.5-35B-A3B-GGUF)

Every URL, size and checksum was checked against Hugging Face on 2026-12-19.

**Licenses in short** (not legal advice, read the license itself):
- **Apache-2.0** (Qwen3.5): use, change and share freely, also commercially; keep the license notice.
- **LFM Open License v1.0** (Liquid AI): free for personal use and research, and for commercial use
  by companies with less than 10 million US dollars of yearly revenue. Larger companies need a
  separate license from Liquid AI.

## Tiers (what each board gets)

| Tier | Boards (examples) | Models downloaded | Default | Nightly job | Context | Download |
|---|---|---|---|---|---|---|
| **2gb** | Jetson Nano 2GB | 0.8B, LFM 450M, 2B text | `qwen3.5-0.8b` | `qwen3.5-2b-text` | 4096 | 2.35 GB |
| **4gb** | Jetson Nano 4GB, Orin Nano 4GB | 2gb set + LFM 1.6B | `qwen3.5-0.8b` | `qwen3.5-2b-text` | 4096 | 3.66 GB |
| **8gb** | Xavier NX 8GB, Orin Nano 8GB, Orin NX 8GB | 2gb set + LFM 1.6B + Qwen 4B | `qwen3.5-4b` | `qwen3.5-4b` | 8192 | 7.08 GB |
| **16gb** | Xavier NX 16GB, Orin NX 16GB, AGX Xavier 16GB | 2gb set + Qwen 4B + Qwen 9B | `qwen3.5-9b` | `qwen3.5-9b` | 16384 | 12.36 GB |
| **32gb** | AGX Xavier 32/64GB, AGX Orin 32/64GB | 2gb set + Qwen 9B + Qwen 35B-A3B | `qwen3.5-35b-a3b` | `qwen3.5-9b` | 32768 | 27.33 GB |

The 2gb tier is what runs on the author's board and is the only one tested. The other
tiers are a careful guess: each model plus its working memory stays well under the RAM
of the smallest board in its tier. Every tier keeps the three small 2GB models, so you
always have a fast fallback. Boards with 64 GB use the 32gb tier; put bigger models in
by hand if you want them (below).

Disk space: the 32gb tier downloads 27 GB. The AGX Xavier's 32 GB eMMC is too small
for that plus JetPack: put the models on an NVMe drive or SD card and set `MODELS_DIR`
in `jetson/nano-chat.conf`.

## Speed on the Jetson Nano 2GB (measured)

llama.cpp 1.2.0, CPU only, 4 threads, MAXN power mode, measured on 2026-12-18.

| Model | Writing | Reading the prompt | A photo (small test image) |
|---|---|---|---|
| `lfm2.5-vl-450m` | 9.3 tokens/s (~7 words/s) | ~17 tokens/s | ~15 s in total |
| `qwen3.5-0.8b` | 3.9 tokens/s (~3 words/s) | ~8.5 to 9 tokens/s | ~30 s in total |
| `qwen3.5-2b-text` | 1.8 tokens/s (~1.3 words/s) | ~3.4 tokens/s | no photos |

- Reading the prompt is the slow part on the Nano: the memory part of the prompt (identity,
  `core.md`, instructions: ~400 tokens) alone takes ~45 s on Qwen 0.8B and ~2 min on Qwen 2B.
  Nano Chat reads it **in advance**: llama.cpp keeps a checkpoint where the first user message
  starts, so a new chat with the same memory only reads its own message, and when something
  else used the model (the nightly compaction, a test) or `core.md` changed, the app re-reads
  the memory in the background while nobody is chatting ("warm start", `NANO_WARM`).
  Measured on the 2B: "Hello" in a new chat read 13 new tokens in 4 s (394 reused) and took
  13 s in total, against ~2 min without it. Follow-ups in the same chat also start in seconds.
- With web search, the first word of a new chat comes after about 60 s with Qwen 0.8B (model
  load plus reading ~500 tokens).
- No numbers for other boards yet. If you run it on one, please share yours (see
  [CONTRIBUTING.md](../CONTRIBUTING.md)).

## Folder layout

```
~/models/                          (MODELS_DIR)
  qwen3.5-0.8b/                    <- a photo model gets its own folder
    Qwen3.5-0.8B-Q4_K_M.gguf
    mmproj-F16.gguf                <- the vision projector: name must start with "mmproj"
  lfm2.5-vl-450m/
    LFM2.5-VL-450M-Q4_K_M.gguf
    mmproj-LFM2.5-VL-450m-Q8_0.gguf
  qwen3.5-2b-text.gguf             <- a text-only model sits directly in the folder
```

The router names a model after its folder (photo models) or its file name without
`.gguf` (text-only models). That name is what the app shows and what you put in
`MODELS`, `DEFAULT_MODEL` and `COMPACT_MODEL`.

## Adding your own model

1. Copy the GGUF file(s) into the models folder on the board, in the layout above.
2. Restart the engine: `sudo systemctl restart llama-server`.
3. The new name shows up in `curl -s http://127.0.0.1:8080/v1/models`.

The chat page lists every model the engine reports. It has a short display name for the
models in the catalog above; another model is shown by its file name. Photo support comes
from the engine: a model folder with an `mmproj` file can see photos (see
[CUSTOMIZE.md](CUSTOMIZE.md)). Keep the file small enough for your RAM: as a rule, the GGUF file(s) should be at
most about half of the board's memory.

## Settings that matter on 2 GB

- Context: 4096 tokens (more means more RAM).
- One chat at a time (`--parallel 1`); other answers wait in a queue.
- Prompt RAM cache off (`--cache-ram 0`); the default of 8 GB would swap.
- Thinking off (`--reasoning off --reasoning-budget 0`); thinking would take minutes at
  these speeds.
- Photos are resized to at most 768 px in the browser and limited to 384 image tokens.
- With a CUDA build (experimental on JetPack 4), the GPU reads prompts and photos for the
  LFM and the 0.8B (`GPU_LAYERS=read`, `GPU_READ_MODELS`); the weights stay in CPU RAM
  and the CPU writes. The 2B stays on the CPU. The GPU code costs ~0.5 GB of RAM per
  model that uses it.

## Ideas for later

- **BitNet b1.58 2B4T**: 2.4B parameters in about 0.5 GB (1-bit). Needs `bitnet.cpp`, not llama.cpp.
- **Speculative decoding** (a small model drafts, a bigger one checks) for more speed on 8 GB and up.
