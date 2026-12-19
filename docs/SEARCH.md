# Web search

Web search is off until you turn it on. Tap **Search** (the globe) under the message box,
and that message is answered with what Nano finds on the web. The code is in
`app/research.py`; `app/nano_chat.py` calls it.

## What happens when you send a message with Search on

1. **Plan.** Nano works out what to search for, as 1 to 3 short queries.
   - Most of the time plain code does this: it drops filler words ("can you tell me…") and
     adds a few words from the last turns of the chat.
   - The model writes the plan only when code can't: when you send a photo ("where can I
     buy these?"), when you point back at something ("how much does it cost?"), when a
     follow-up opens with "and", "what about", "in the", "și", "dar" ("ok, and second
     hand?"), when a short message in an ongoing chat names nothing itself ("so in the
     second-hand market") or when the message is long and chatty. A message that names
     something ("Atomic G9 price") is searched as it is.
   - The words added from the chat favour the topic you typed (it also shows up in the
     answers) and skip an answer you stopped. That is one short model call that returns one line of JSON
     (`{"item": …, "queries": […], "shop": …}`). A broken reply is repaired or replaced by
     the code plan, never shown to you.
2. **Search.** The queries go to DuckDuckGo in parallel. If DuckDuckGo refuses (it limits
   quick repeated requests), Bing answers instead; if both fail, Wikipedia does.
3. **Rank.** The results of all queries are merged and ranked. Sites that can't be read as
   text (video, social media) go down; at most two results per site are kept.
4. **Read.** The top 3 pages (4 when you want to buy something) are opened and read in
   parallel. Nano keeps the main text, drops menus, footers and cookie banners, and pulls
   out prices (from shop data on the page or from the text: lei/RON, €, $, £).
5. **Answer.** The best passages go to the model as numbered sources, and the answer cites
   them like [1]. **Source cards** under the answer show each page's title, site and price,
   and open the page.

While this runs, the page shows the photo item, the queries and one chip per page being
read. When the answer starts it folds into one line, such as "Searched 2 queries · read 4 of
4 pages".

**Links you paste** in a message are clickable in the chat, and Nano reads them as sources
first, even with Search off.

If search fails (no internet, every engine refused), you get a short notice and an answer
without web results. A message too long to leave room for sources is answered without
them, with a notice.

## How long it takes (Jetson Nano 2GB)

| Step | Time |
|---|---|
| Search, rank and read pages (code) | about 2 s, at most 20 s |
| Plan from a photo | 2–4 min on Qwen 0.8B, about half that on LFM 450M |
| Plan from text only | about 1 min on Qwen 0.8B |
| Answer | reading the sources (~450 tokens on Qwen 0.8B) plus writing, as usual |

For "what is this, where can I buy it?" with a photo, LFM 450M is the faster choice.
Bigger boards are faster at every model step; the code part is about the same.

## Privacy

With Search on, your queries go to DuckDuckGo (or Bing or Wikipedia) and the pages are
fetched from their sites, from your home IP. The plan call and the answer still run on the
board. With Search off, nothing goes out except links you paste yourself.

## Design notes

**Code does the work; the model makes at most two calls.** A small model on a small board
is slow at reading and worse at following tool-use instructions. So searching, ranking,
reading and cutting text to size are plain code; the model only plans (when needed) and
answers.

**The answer extends the plan.** The models used here (Qwen3.5 and LFM2) are hybrid or
recurrent, so llama.cpp can only reuse a cached prompt when the new prompt *continues* it,
not when it branches off. The answer request is therefore built as: the chat so far, then
the plan message (with the photo), the plan reply exactly as generated, then a new message
with the sources. The photo is read once, during the plan. Measured on the board: a request
that branched after the plan re-read 296 of 427 tokens, including the photo (149 s); one
that extended it re-read 4 of 381. Later turns re-send this exchange byte for byte, so the
cache keeps working.

**Budgets.** Everything has to fit the context (4096 tokens on the 2GB board) together
with memory, history and the answer. The sources get up to 450 tokens on Qwen 0.8B, 600 on
LFM 450M (it reads faster) and 300 on Qwen 2B; less if the message is long. Below 150
tokens, web results are skipped.

**Limits.** At most 3 queries, 6 s per search, 8 s for the search stage, 6 s and 400 KB per
page, 20 s for searching and reading together, 12 s for pasted links. Stop works at every
stage within about 3 s.

**DuckDuckGo rate limits.** After a few quick requests DuckDuckGo starts refusing an IP.
After one refusal Nano sends it only one request per message for 10 minutes and uses Bing
for the rest. Bing's results are less relevant, so expect somewhat weaker sources then.

**Safety.** Pages are fetched with a size and time cap. Addresses on your own network
(private, loopback and link-local IPs) are refused, also after a redirect. Links in your
messages are turned into links in the page as plain DOM nodes, never as HTML, and only for
`http://` and `https://`.

**Settings** at the top of `app/research.py`: `PLAN_POLICY` (`auto`, `always`, `never`),
`MAX_QUERIES`, `FETCH_PAGES`, `FETCH_PAGES_SHOP`, the timeouts, `DDG_STAGGER` and
`DDG_COOLDOWN`. In `app/nano_chat.py`: `RESEARCH_EVIDENCE` (source tokens per model),
`PLAN_TIMEOUT` and `READ_PASTED_LINKS`.

**Tests.** `app/tests/test_research.py` (unit tests against fake sites and fake search
engines, no internet) and `app/tests/smoke_research.sh` (the whole flow through
`nano_chat.py` with a mock model: photo plan, follow-ups, pasted links, reload and Stop
during a plan, a junk plan reply, no internet). `app/tests/live_research.py` tries the real
web by hand.
