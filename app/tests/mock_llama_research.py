#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mock_llama.py plus non-streaming requests, for tests/smoke_research.sh.

A request with "stream": false is the web-search plan call: it gets one JSON completion
(a plan, after MOCK_PLAN_DELAY s, default 2) and updates the mock's 1-slot prompt cache
like a streamed answer does (cache = prompt + reply), logging the same "request" and
"cache" lines. Everything else is mock_llama.py's Handler unchanged.
  MOCK_PLAN_REPLY  override the reply text (e.g. "not json" to test the fallback)
"""
import io
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mock_llama as M  # noqa: E402

PLAN_DELAY = float(os.environ.get("MOCK_PLAN_DELAY", "2"))
PHOTO_PLAN = '{"item": "Atomic Redster G9 skis", "queries": ["Atomic Redster G9", "Atomic Redster G9 price"], "shop": true}'
TEXT_PLAN = '{"queries": ["Atomic Redster G9 review"], "shop": false}'


ANSWER_FILE = os.environ.get("MOCK_ANSWER_FILE")     # stream this text as every answer (demos)


class Handler(M.Handler):
    def stream_answer(self, req):
        M.log_line({"event": "request", "model": req.get("model"), "stream": True,
                    "messages": M.shorten_images(req.get("messages") or [])})
        words = open(ANSWER_FILE, encoding="utf-8").read().split(" ")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        base = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "model": req.get("model")}
        try:
            for i, w in enumerate(words):
                time.sleep(1.0 / M.WPS)
                self.sse(dict(base, choices=[{"index": 0, "finish_reason": None,
                                              "delta": {"content": w + (" " if i < len(words) - 1 else "")}}]))
            self.sse(dict(base, choices=[{"index": 0, "finish_reason": "stop", "delta": {}}],
                          timings={"predicted_n": len(words), "predicted_per_second": M.WPS}))
            self.chunk("data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        try:
            req = json.loads(body.decode("utf-8"))
        except ValueError:
            req = {}
        if not self.path.startswith("/v1/chat/completions") or req.get("stream", True) is not False:
            if ANSWER_FILE and req.get("stream") and req.get("model") in M.MODELS:
                return self.stream_answer(req)
            self.rfile = io.BytesIO(body)
            return M.Handler.do_POST(self)
        model = req.get("model")
        messages = req.get("messages") or []
        M.log_line({"event": "request", "model": model, "max_tokens": req.get("max_tokens"),
                    "stream": False, "messages": M.shorten_images(messages),
                    "extra": {k: v for k, v in req.items() if k not in ("messages",)}})
        if model not in M.MODELS:
            return self.send_json({"error": {"code": 400, "message": "model '%s' not found" % model,
                                             "type": "invalid_request_error"}}, 400)
        last = messages[-1] if messages else {"content": ""}
        prompt = M.render(messages, model)
        if M.STATE["loaded"] != model:
            M.STATE["cache"] = ""
            M.STATE["loading"] = model
            time.sleep(M.LOAD_DELAY)
            M.STATE["loaded"], M.STATE["loading"] = model, None
        cache = M.STATE["cache"]
        prefix = M.common_prefix(cache, prompt)
        M.log_line({"event": "cache", "model": model, "prefix": prefix, "cache_len": len(cache),
                    "prompt_len": len(prompt), "full": bool(cache) and prefix == len(cache)})
        t_end = time.time() + PLAN_DELAY
        while time.time() < t_end:      # interruptible: Stop shuts the socket
            time.sleep(0.1)
        reply = os.environ.get("MOCK_PLAN_REPLY") or (PHOTO_PLAN if M.has_image(last.get("content")) else TEXT_PLAN)
        M.STATE["cache"] = prompt + reply
        self.send_json({"id": "chatcmpl-mock", "object": "chat.completion", "model": model,
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": reply}}],
                        "timings": {"prompt_n": len(prompt) - prefix, "cache_n": prefix,
                                    "predicted_n": len(reply.split())}})


if __name__ == "__main__":
    srv = M.Server(("127.0.0.1", M.PORT), Handler)
    sys.stderr.write("mock llama-server (+plan calls) on http://127.0.0.1:%d\n" % M.PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
