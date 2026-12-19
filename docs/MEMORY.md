# Memory between chats (Phase 6)

## The idea
Nano Chat remembers things across chats, in two ways:
1. **Core memory** (`core.md`): a short file about the owner, read at the start of every chat. A nightly script folds new chats into it and keeps it short.
2. **Recall** (like Claude's memory of past chats): every chat gets a short Markdown **note**, and all notes and transcripts are searchable. When the owner asks "what did we talk about X in the other chat?", the app finds the right chats (one or several), and puts a few short, cited lines from them into that one message.

Everything is Markdown on the 128 GB SD card. The search index is a SQLite file made from the Markdown, so it can always be deleted and rebuilt.

## Important: how the "learning" works
- Reading files does **not** change the model's parameters. The model itself never learns; the **notes** grow and get rewritten.
- The model only "knows" what fits in its context window: **4096 tokens** in total for memory + chat + search results + recalled notes + answer.
- So the 128 GB card can store unlimited history, but only a small, compacted summary is read each time, plus a small recalled block when asked.
- Training or fine-tuning the model on the Jetson is not possible with 2 GB of RAM.

## Budget
- Core memory read every chat: **max ~400 words (~600 tokens)**
- Recalled block (only on messages that ask about earlier chats): **max ~300 tokens**, at most 3 chats. Every 100 recalled tokens cost about 11 s of reading on the default 0.8B model, so it stays small and precise.
- Keep the start of the prompt identical between messages (memory first, changing things like the time, search results and recalled notes after, in the newest user message only), so llama.cpp can reuse it instead of re-reading it every message.
- **Warm start:** the memory part (~400 tokens, ~2 min of reading on the 2B) is read once, not at the start of every chat. llama.cpp keeps a checkpoint where the first user message starts, so a new chat with the same `core.md` only reads its own message (~15 tokens, ~4 s). When that state is gone (the nightly compaction or another program used the model, the app restarted, the model was unloaded) or `core.md` changed, the app re-reads the memory in the background: only while no answer is running, the CPU is idle (load < 1.5), the nightly job is not running and no benchmark asked it to wait (`~/nano-chat/.warm-pause`, created by the GPU benchmark scripts; ignored once it is 3 h old); after a `core.md` change only after 10 min without messages (re-reading throws away the open chat's cached state); a model that is not in memory only with ≥1.3 GB RAM free. A message that arrives meanwhile cancels it. The journal says `warm-up (...): <model> read N new tokens in X s`. `NANO_WARM=0` turns it off.

## File layout (on the SD card)

```
~/nano-chat/memory/
  core.md               <- read at the start of EVERY chat (short, compacted)      [git]
  notes/
    2026-12-18_2105.md  <- one short note per chat (written nightly)              [git]
  index.md              <- table of contents of all notes, newest first           [git]
  chats/
    2026-12-18_2105.md  <- full transcript of each chat, saved automatically
  archive/              <- transcripts after compacting (kept forever)
  recall.sqlite         <- search index over notes and transcripts (rebuildable)
  .forgets              <- every "forget ..." command (chat, turn, words)
  .git/                 <- core.md, notes/ and index.md history, easy to undo
```

`chats/`, `archive/`, `recall.sqlite*`, `.recall.lock` and `.forgets` are in `.gitignore`.

`core.md` sections: Remembered (only the owner's "remember ..." lines), About me, Preferences, Ongoing projects, Recent things.

### A chat note (`notes/<chat id>.md`)

```
---
id: 2026-12-16_2105
date: 2026-12-16
title: Desk photo and monitor arm
model: qwen3.5-0.8b
topics: desk, monitor arm, Ergotron, cable tray
related: [[2026-12-12_1000]]
source: qwen3.5-2b-text
---
## Summary
- Owner sent a desk photo; the monitor sits too low
- Nano suggested the Ergotron LX arm for the 27 inch screen

## Facts & decisions
- Has a 27 inch monitor
```

- The name is the chat id (the transcript's file name), so a note always points to its chat. If the archive already had that name, the nightly job names both the transcript and the note `...-2`.
- At most ~120 words. `source:` is the model that wrote it, or `fallback` when it was made from the transcript without a model (title from the first message, summary from the first messages, topics by word frequency). Every chat with a real message gets a note, even when the model's answer was unusable.
- `related:` is filled by code, not the model: older notes that share topics, title words or names (at most 3). The search uses the links both ways.
- Notes can be edited by hand; the parser is lenient (missing front matter, `*` bullets, other headings).

### `index.md`

One line per chat, newest first, grouped by month: `- 2026-12-16 — Desk photo and monitor arm — desk, monitor arm, Ergotron · [[2026-12-16_2105]]`. Generated from the notes; never edited by hand (it is rewritten).

## The flow
1. **New chat:** Nano Chat reads `core.md` and puts it at the top of the system prompt (unchanged by recall).
2. **During the chat:** every message is saved to `chats/<date>_<time>.md`, and the recall index is updated (one turn costs ~1.4 ms on the Jetson).
3. **Explicit commands** (most reliable): "remember that ..." / "forget ..." edit `core.md` directly. "forget ..." also reaches notes and recall (below).
4. **Recall** (a message about earlier chats): see the next section.
5. **Nightly compaction** (`compact.py`, 03:00, systemd, max 5 h): reads each new transcript once and asks the model, in the **same call**, for facts about the owner (for `core.md`) and for the chat's note (title, 1-3 summary lines, topics). Code checks every part against the transcript (no invented names or numbers, no secrets, sizes). A fact is kept only if it comes from something the user said about themselves ("I…", "my…", "we…", or the Romanian forms), not from a question, a search request or a photo: asking about a city does not mean the user lives there. Then it merges the facts into `core.md`, writes the notes and `index.md`, commits `core.md` + notes + `index.md` in **one** git commit, moves the transcripts to `archive/`, and updates the recall index. When `core.md` does not change, the notes get their own commit. Archived chats that have no note yet (older ones) get a fallback note, up to 50 per night.

## Recall: "what did we talk about X in the other chat?"
All of it is deterministic code (`app/recall.py`, SQLite FTS5); the model is never asked to search.

**When:** only when the message asks about earlier chats. Ordinary messages cost ~1-9 ms and never open the index for writing.
- Phrases, English and Romanian (with or without diacritics): "what did we talk/discuss/decide…", "did we ever discuss", "remember when", "do you remember", "remind me what", "last/previous/other time", "in the other/previous chat", "ce am vorbit/discutat/stabilit", "data trecută", "ultima dată", "îți amintești", "mai ții minte", "în alt chat", "chatul de ieri", ...
- Weaker phrases ("you said…", "mi-ai spus…") only count when the words asked about are **not** already in the current chat.
- Naming a past chat: "the IKEA list chat", or a note's model-written title written out ("IKEA list for the desk corner: which lamp?").
- The **Recall** chip next to Search in the page searches for any message (for that one message; it turns itself off after sending).
- "remember that ..." is the memory command, never a recall question.
- Questions about earlier chats are not indexed themselves (nor their answers, which restate other chats), so asking twice finds the chat with the answer, not the chat that asked first. A chat that only asked such questions gets the fallback note "Looked up earlier chats".
- Chats that only asked about earlier chats get the "Looked up earlier chats" note and are never found or quoted.
- Generic verbs and fillers are never search terms: happen/happened/happening, going, talked, discuss, recap, summarize; RO: întâmplat, petrecut, făcut, sesiune, rezumi.
- Recency questions ("last session/chat/time", "ce am vorbit", "ultima dată/conversație") with no other words quote the most recent earlier chat that has content of its own. A live chat without a note is quoted from its first two and last two turns, and the model is told to begin "Last time we talked about" / „Ultima dată am vorbit despre”.
- "Last time" plus words that match nothing falls back to the most recent chat (mode "fallback"). When nothing matches at all, the block gives the model the exact sentence to say in the user's language (EN or RO).

**How:**
1. Query words: the message minus the phrase, stopwords (EN+RO), filler ("talk", "chat", "vorbit"...) and time words; at most 8; prefix matching (`monitor*`, and a shorter stem for long Romanian words: `semimaraton*` finds "semimaratonul").
2. Time hints, EN+RO: today/azi, yesterday/ieri, alaltăieri, last night/aseară, N days/weeks/months ago (acum N zile...), weekdays (luni..duminică), last/this week/month/year, last weekend, "16 dec", "december 16", "3.11.2026", "in march". Chats in that range are kept (others only if none is in range; then the hint was probably part of the topic, "the Japan trip in April", and the block and the page drop the "from April" label).
3. Ranking in two passes. First, per chat (SQLite does the counting): how important each word is (rare words weigh more), whether it is in the note's title/topics (×2.5) or note (×1.4), how many of the words the chat covers, a small boost for recent chats. Second, only for the best 8 chats: each matching piece of the transcript is scored, so a piece with several of the words wins. Chats under 35% of the best are dropped; "last time" puts the newest good match first. The current chat (and the one it continues) is never searched.
4. The block: at most 3 chats; per chat the note lines that contain the words (then the start of the summary), and the best transcript snippet around the words; repeated content is dropped; hard limit 300 tokens (with the chat app's own token estimate), fewer chats rather than none when the limit is small. When only one chat is quoted, its whole note goes in (the decision is often in a fact line that doesn't repeat the question's words). Inside the chat app the limit also shrinks for long messages so the prompt stays within 4096 tokens.
5. When nothing matches, a one-line block tells the model to say so plainly instead of guessing.

**What the model gets** (in the newest user message only), for "what did we talk about my desk and the cable tray in the other chats?":

```
Notes from earlier chats about "desk, cable, tray":
[Chat "IKEA list for the desk corner" · Sat 12 Dec]
- Shopping list: SKADIS pegboard, ALEX drawers, SIGNUM cable tray
- Owner bought the SKADIS pegboard and the cable tray
- User: Make me an IKEA shopping list for my desk corner → Nano: Here is a list: SKADIS pegboard, ALEX drawer unit, SIGNUM cable tray, FORSA lamp.
[Chat "Desk photo and monitor arm" · Wed 16 Dec]
- Owner sent a desk photo; the monitor sits too low
- Nano suggested the Ergotron LX arm for the 27 inch screen
- User: [photo] What do you think of my desk setup? → Nano: Nice desk! The monitor sits a bit low. A monitor arm would bring the top edge to eye level, and a cable tray would hide the cables.
(Answer from these notes; if several chats fit, combine them and name the chat for each part. If they don't cover the question, say so instead of guessing.)
```
(276 tokens by the app's estimate.)

**What the page gets:** a `recall` event in the `/api/chat` stream, before the answer: `{"type": "recall", "reason": "phrase"|"title"|"manual", "mode": "match"|"recent"|"fallback", "searched", "found", "terms", "time", "tokens", "items": [{id, chat, title, date, when, snippet, note, archived}]}` (`id` opens the chat, `when` is "yesterday 21:05" / "Wed 16 Dec"). The page shows "Searched 12 earlier chats" (or "… nothing about “X” found") above the answer and a card per chat (title, day, snippet); a card opens that chat, or its note when the transcript is gone. The event's `mode` field says how the chats were picked: `match` (the words matched), `recent` (a recency question: the latest chats) or `fallback` (nothing matched, so the latest chat). Depending on the mode and the time hint, the page line reads, for example: "Your last chat", "Your last 3 chats", "Your chats from yesterday", "Nothing about “telescope” · your last chat", "Nothing about “telescope” in 6 earlier chats", "No chats from Monday". A busy chat carries the same object as `recall` in `GET /api/chats/<id>`, so a page that comes back mid-answer shows it too. With the Recall chip on and no room left (a very long message) a `notice` says so.

**In the chat app** (`nano_chat.py`): the index is synced in a background thread at start-up, each saved turn is indexed right after its `done` event (inside the one-answer-at-a-time lock, so the next message already finds it), a deleted chat leaves the index, and the recalled block goes in the newest user message only, after "(Noted during this chat: …)" and before web results. Earlier messages are re-sent byte-identical (the prompt cache), recalled block included; only "forget" re-sends them without the forgotten words. Every recall call is guarded: without `recall.py`, or with a broken index, chats work as before. The "How it works" view lists "Recall index searched/updated", "Note x.md read", "Notes index read".

**Memory tab:** a switch between `core.md` (edit as before) and **Chat notes**: the notes newest first by month (title, day, first summary line), `index.md` rendered with links to each note, and a note page (topics, summary, facts & decisions, related chats, "Open chat", "Show file"). Read-only. API: `GET /api/notes` (`{available, notes: [{chat, id, date, when, title, topics, summary, related, source}], index}`) and `GET /api/notes/<chat>` (the parsed note plus its file text; 404 for a bad or missing name).

**Speed** (Jetson Nano, Python 3.6.9, SQLite 3.22, synthetic chats of 20 turns with very common words, i.e. a worst case): 30 chats 10-36 ms, 300 chats 24-49 ms, 1000 chats 39-128 ms per recall search; rare topic words are at the low end. Building the index: ~13 ms per chat (300 chats in ~4 s, done in the background at start-up); index size ~45 KB per chat.

## "forget X"
- `core.md`: the matching lines are removed right away (as before).
- Notes: matching summary lines, facts, topics and a matching title are removed from the notes of chats **before** the command; `index.md` is rewritten; the app commits the changed notes and `index.md` ("Forget in chat notes: …"). Older versions stay in git history. The reply says which note lines went ("Nothing in core.md matched, but I removed it from the notes of 1 earlier chat: …").
- Recall index: matching transcript pieces of earlier chats are hidden, and the forget is recorded in the index; a later chat that mentions it again is still found. A rebuild applies it again: the command is in the transcript and in `memory/.forgets` (kept even when that chat is deleted).
- Nightly job: notes written that night leave out what a later "forget" in any chat asked to forget, and a fact extracted from an earlier chat is not added back to `core.md` (the same matching rule as the app).
- Transcripts are never edited (nothing is ever lost by a misread command); the words stay in `archive/` on the card, they are just never recalled. Deleting the chat removes them for real.
- Matching is the app's rule: the phrase appears, or every keyword starts a word ("forget Pisu" matches "Cat is called Pisu"). Too vague ("forget it") does nothing.

## Nightly time (10 chats × 20 turns)
About 24k real tokens of transcript (answers are cut to 300 characters for reading), in ~20 pieces of ≤1800 estimated tokens.

| Who reads the transcripts | reading | notes + facts written | merge into core.md (2B) | total |
|---|---|---|---|---|
| Qwen 2B (default) | ~118 min | ~26 min (~11 min without notes) | 15-30 min | **~2 h 40 - 2 h 55** |
| Qwen 0.8B (`NANO_COMPACT_READ_MODEL=qwen3.5-0.8b`) | ~46 min | ~12 min | 15-30 min | **~1 h 15 - 1 h 30** |
| LFM 450M | ~24 min | ~5 min | 15-30 min | ~45-60 min (quality not checked) |

Notes in the same pass cost only the extra answer (~80 tokens per piece); a separate notes pass would read everything twice (+~50 min with 0.8B). The 5 h limit holds for the default; `NANO_COMPACT_EXTRACT_MINUTES` (150) stops taking new transcripts in time on heavy days, and the rest waits for the next night.

## Settings and tools
- `NANO_COMPACT_READ_MODEL`: model that reads transcripts (facts + notes); empty = `NANO_COMPACT_MODEL` (2B). The merge always uses `NANO_COMPACT_MODEL`.
- `NANO_COMPACT_NOTES`: 1 (default) writes notes; 0 turns them off (old prompt, facts only).
- `python3 app/recall.py --search "what did we talk about the desk?"` shows the exact block the model would get, with sources and timing (`--force` to search without a recall phrase). Also `--sync`, `--rebuild`, `--notes` (fallback notes for archived chats without one), `--index-md`, `--stats`. Uses `NANO_HOME` (default `~/nano-chat`).
- The index schema is version 3; an index from an older version rebuilds itself.
- A missing, old or corrupt `recall.sqlite` is rebuilt by itself (a corrupt one, or one from an older schema, is kept as `.broken`); deleting it is always safe. `recall.sqlite*`, `.recall.lock` and `.forgets` are in `memory/.gitignore`.

## Risks and safeguards
- Small models (0.8B to 2B) can drop or invent facts while compacting -> every fact and note line is checked against the transcript, git history for undo, and a **Memory tab** in the page to read and edit `core.md` and to browse the notes and `index.md`.
- Recall can only quote what was said; the model can still misread the block -> the block tells it to name the chat for each part and to say when the notes don't cover the question, and the page shows the sources.
- Compacting is slow on this CPU -> nightly, with a lock; a chat started during the run is left for the next night.
- Memory is private: everything stays on the SD card.

## Decisions made
- [x] Compacting model: Qwen 2B (slow is fine at night); reading model configurable.
- [x] When: nightly at 03:00 (systemd timer, `Persistent=true`).
- [x] What is worth remembering: facts about the owner, preferences, projects, recent events in `core.md`; what each chat was about in its note.
- [x] Word limit for `core.md`: 400.
- [x] One shared memory for all models.
- [x] Recall: Markdown is the source of truth, SQLite FTS5 index is derived; code retrieves, the model only reads ≤300 tokens.

## What we need to build
- [x] Save transcripts automatically
- [x] Read `core.md` into the prompt at the start of each chat
- [x] "remember / forget" commands
- [x] `compact.py` script and nightly systemd timer, git commits
- [x] Memory tab in the page (view + edit `core.md`)
- [x] Recall, phase A: `app/recall.py` (notes, `index.md`, index, search, forget), notes in `compact.py`, tests
- [x] Recall, phase B: hooks in `nano_chat.py` (index on start-up and after each turn, recall on messages, forget, Recall chip, sources in the stream), page (Recall chip, "Searched N earlier chats" with tappable chat cards, notes browser in the Memory tab), `smoke.sh` section, install check for `recall.py`
- [ ] Check on the real models: note quality from 2B vs 0.8B, whether the models use the block well and name the chats
