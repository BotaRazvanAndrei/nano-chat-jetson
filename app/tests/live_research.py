#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Manual live check of research.py against the real internet (DuckDuckGo + the pages).

    python3 tests/live_research.py "where can I buy atomic redster g9 skis"
    python3 tests/live_research.py --history "I have Atomic Redster G9 skis" "where can I buy these?"
    python3 tests/live_research.py --link "summarize https://example.com"
    python3 tests/live_research.py --llama http://127.0.0.1:18080 --model qwen3.5-0.8b \
        --photo skis.png "find these online"

Without --llama the queries are built by code (no model call). With --llama the planning
call goes to that llama-server (it costs 10-60 s on the Nano: don't use it while someone
is chatting). Prints every progress event with its time, the timings and the evidence.
Python 3.6+, standard library only. Not part of the unit tests (needs the internet).
"""
import argparse
import base64
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import research  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    ap.add_argument("--history", action="append", default=[], help="an earlier message (repeatable)")
    ap.add_argument("--photo", help="image file to attach (planning needs --llama)")
    ap.add_argument("--llama", help="llama-server URL for the planning call")
    ap.add_argument("--model", default="qwen3.5-0.8b")
    ap.add_argument("--budget", type=int, default=research.EVIDENCE_TOKENS, help="evidence tokens")
    ap.add_argument("--link", action="store_true", help="read the pasted links only (no search)")
    ap.add_argument("--json", action="store_true", help="also print the result as JSON")
    a = ap.parse_args()

    t0 = time.time()

    def on_event(e):
        extra = dict((k, v) for k, v in e.items() if k not in ("stage", "text"))
        print("%6.2fs  %-9s %s %s" % (time.time() - t0, e.get("stage"), e.get("text") or "",
                                      json.dumps(extra, ensure_ascii=False) if extra else ""))
        sys.stdout.flush()

    image = None
    if a.photo:
        ext = os.path.splitext(a.photo)[1].lower().lstrip(".") or "png"
        ext = "jpeg" if ext == "jpg" else ext
        with open(a.photo, "rb") as f:
            image = "data:image/%s;base64,%s" % (ext, base64.b64encode(f.read()).decode("ascii"))

    links = research.find_links(a.question)
    if a.link:
        res = research.read_links(links, a.question, on_event=on_event, budget_tokens=a.budget)
    else:
        llm = research.http_llm(a.llama) if a.llama else None
        prefix = [{"role": "system", "content": "You are Nano, a helpful assistant."}]
        for i, h in enumerate(a.history):
            prefix.append({"role": "user" if i % 2 == 0 else "assistant", "content": h})
        res = research.run(a.question, history=a.history, image=image, llm=llm, model=a.model,
                           prefix=prefix, on_event=on_event, budget_tokens=a.budget, links=links,
                           force_plan=bool(llm))
        p = res.get("plan") or {}
        print("\nplan: source=%s queries=%s item=%r shop=%s error=%s" % (
            p.get("source"), p.get("queries"), p.get("item"), p.get("shop"), p.get("error")))
        if p.get("raw"):
            print("plan raw: %s" % p["raw"])
        if p.get("info"):
            print("plan timings: %s" % json.dumps((p["info"] or {}).get("timings"), ensure_ascii=False))
    print("\nmode=%s engine=%s tokens=%s pages=%s error=%s" % (
        res["mode"], res["engine"], res["tokens"], res["pages"], res["error"]))
    print("timings (ms): %s" % res["timings"])
    print("\n----- evidence (%d chars, ~%d tokens) -----" % (len(res["evidence"]), res["tokens"]))
    print(res["evidence"] or "(none)")
    print("----- sources -----")
    for s in res["sources"]:
        print("[%d] %s%s  %s  %s" % (s["n"], "" if s["read"] else "(snippet) ", s["title"], s["url"],
                                     s.get("price") or ""))
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
