#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stand-in for llama-server while taking screenshots: app/tests/mock_llama.py with the
2GB model set and scripted answers for the demo questions, streamed at about the speed
measured on a Jetson Nano 2GB. The answers are written by hand, not by a model.

  python3 demo_llama.py APP_DIR        (port from MOCK_PORT; DEMO_SPEED=4 streams 4x faster)
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(sys.argv[1] if len(sys.argv) > 1 else ".", "tests"))
import mock_llama as mock  # noqa: E402

SPEED = float(os.environ.get("DEMO_SPEED", "1"))
mock.MODELS[:] = ["qwen3.5-0.8b", "lfm2.5-vl-450m", "qwen3.5-2b-text"]
mock.TEXT_ONLY.clear()
mock.TEXT_ONLY.add("qwen3.5-2b-text")
mock.LOAD_DELAY = 1.0 / SPEED

# words per second and seconds before the first word, roughly as measured on the Nano 2GB
# (token speeds in docs/MODELS.md; about 1.3 tokens per English word)
PACE = {"qwen3.5-0.8b": (3.0, 1.5), "lfm2.5-vl-450m": (7.0, 1.0), "qwen3.5-2b-text": (1.35, 2.0)}
PHOTO_WAIT = {"lfm2.5-vl-450m": 8.0, "qwen3.5-0.8b": 16.0}

ANSWERS = [
    ("csv", "Use the `csv` module from the standard library. This adds up the `amount` column:\n\n"
            "```python\nimport csv\n\ntotal = 0.0\nwith open(\"costs.csv\") as f:\n"
            "    for row in csv.DictReader(f):\n        total += float(row[\"amount\"])\n\n"
            "print(f\"Total: {total:.2f}\")\n```\n\n"
            "`DictReader` uses the first line as column names, so `row[\"amount\"]` is the value in "
            "that column. If some cells can be empty, check `if row[\"amount\"]:` before adding."),
    ("bike light", "On 28 November you settled on:\n\n"
                   "- **Front:** 400 lumens with a cut-off beam and USB-C charging. 800 lumens was "
                   "too bright for town.\n"
                   "- **Rear:** red, at least 50 lumens, flashing by day and steady at night.\n\n"
                   "The budget was about 60 euro for both, and the plan was to charge them on Sunday "
                   "evenings."),
]
PHOTO_ANSWER = ("This is a drawing of a young **basil** plant in a terracotta pot by a window. The "
                "leaves are green and upright, so it is getting enough light for now.\n\n"
                "In winter, basil wants at least 6 hours of light a day: keep it at the sunniest "
                "window, turn the pot every few days so it grows evenly, and water when the top "
                "2 cm of soil are dry.")
# the web-search demo (scripts/screenshots/demo_web.py): cites the numbered sources
SEARCH_ANSWER = ("For town riding, 300 to 500 lumens with a cut-off beam is the sweet spot [2]. "
                 "Under 40 euro, all with USB-C:\n\n"
                 "- **Brightway Commuter 400**, \u20ac34.90: the review's pick [1][2].\n"
                 "- **Orbit 450**, \u20ac39.00: brighter, longer in flash mode [3].\n"
                 "- **Lumenlab Ray 400**, \u20ac29.95: cheapest, short battery [4].")
PLAN = '{"queries": ["400 lumen front bike light cut-off beam USB-C"], "shop": true}'
DEFAULT_ANSWER = "This is a demo: the answers here are written by hand for the screenshots."


class Handler(mock.Handler):
    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            return mock.Handler.do_POST(self)
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
        model, messages = req.get("model"), req.get("messages") or []
        if model not in mock.MODELS:
            return self.send_json({"error": {"code": 400, "message": "model '%s' not found" % model,
                                             "type": "invalid_request_error"}}, 400)
        if req.get("stream") is False:      # a web-search plan call (not used by the demo question)
            return self.send_json({"id": "chatcmpl-demo", "object": "chat.completion", "model": model,
                                   "choices": [{"index": 0, "finish_reason": "stop",
                                                "message": {"role": "assistant", "content": PLAN}}]})
        last = messages[-1] if messages else {"content": ""}
        text = mock.text_of(last.get("content", "")).lower()
        photo = mock.has_image(last.get("content"))
        if photo and model in mock.TEXT_ONLY:
            return self.send_json({"error": {"code": 500, "type": "server_error",
                                             "message": "image input is not supported"}}, 500)
        if mock.STATE["loaded"] != model:
            mock.STATE["loading"] = model
            time.sleep(mock.LOAD_DELAY)
            mock.STATE["loaded"], mock.STATE["loading"] = model, None
        answer = PHOTO_ANSWER if photo else DEFAULT_ANSWER
        if not photo and "web search results" in text:
            answer = SEARCH_ANSWER
        elif not photo:
            q = text.split("\n\n")[-1]
            for key, a in ANSWERS:
                if key in q:
                    answer = a
                    break
        wps, wait = PACE.get(model, (3.0, 1.5))
        if photo:
            wait = PHOTO_WAIT.get(model, wait)
        time.sleep(wait / SPEED)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        base = {"id": "chatcmpl-demo", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
        self.sse(dict(base, choices=[{"index": 0, "finish_reason": None, "delta": {"role": "assistant", "content": None}}]))
        words = answer.split(" ")
        t0 = time.time()
        try:
            for i, w in enumerate(words):
                time.sleep(1.0 / (wps * SPEED))
                piece = w if i == len(words) - 1 else w + " "
                self.sse(dict(base, choices=[{"index": 0, "finish_reason": None, "delta": {"content": piece}}]))
            n = int(len(words) * 1.3)
            self.sse(dict(base, choices=[{"index": 0, "finish_reason": "stop", "delta": {}}],
                          timings={"prompt_n": 60, "cache_n": 400, "predicted_n": n,
                                   "predicted_per_second": n / max(time.time() - t0, 0.001),
                                   "prompt_per_second": 8.5}))
            self.chunk("data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


if __name__ == "__main__":
    srv = mock.Server(("127.0.0.1", mock.PORT), Handler)
    sys.stderr.write("demo llama-server on http://127.0.0.1:%d\n" % mock.PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
