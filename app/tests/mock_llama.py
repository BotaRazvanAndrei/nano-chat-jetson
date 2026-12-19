#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fake llama-server in router mode, for testing Nano Chat without a Jetson.

  GET  /v1/models             router-style list (llama.cpp v1.2.0): status.value
                              loaded/unloaded/loading, architecture.input_modalities
                              ("image" for photo models) and, once a model was started,
                              status.args (photo models: "--mmproj <file>")
  POST /v1/chat/completions   OpenAI-style SSE stream (chunked), slow on purpose

Behaviour (env vars):
  MOCK_PORT        default 18080
  MOCK_LOAD_DELAY  seconds to "load" a model that is not loaded (default 3)
  MOCK_PHOTO_DELAY seconds before the first token when the last message has a photo (default 2)
  MOCK_WPS         words per second (default 8)
  MOCK_LOG         file: every request is appended as one JSON line (image data shortened),
                   plus {"event": "disconnect", ...} lines when the client goes away

Magic words in the last user message:
  long-test     ~200-word answer (to test Stop)
  think-test    answer starts with <think>...</think> split across chunks
  ctx-overflow  400 error like llama.cpp's "exceed context size"

Prompt cache: each request is rendered to text the way the Qwen3.5 chat template does it
(other models: plain ChatML), and compared with the previous prompt + generated answer
of that model (1 slot, like llama-server). The final chunk's timings report cache_n /
prompt_n in characters, and a {"event": "cache", "prefix", "cache_len", "full"} line is
logged: full = the whole cached text is a prefix of the new prompt (what a hybrid model
like Qwen3.5 needs to reuse it without falling back to a checkpoint).
"""
import hashlib
import json
import os
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(os.environ.get("MOCK_PORT", "18080"))
LOAD_DELAY = float(os.environ.get("MOCK_LOAD_DELAY", "3"))
PHOTO_DELAY = float(os.environ.get("MOCK_PHOTO_DELAY", "2"))
WPS = float(os.environ.get("MOCK_WPS", "8"))
LOG = os.environ.get("MOCK_LOG")

# mystery-model and pixel-vision-2b-Q4_K_M are not in nano_chat.py's table: one text only,
# one that can see photos only because the engine says so (--mmproj in its args)
MODELS = ["qwen3.5-0.8b", "lfm2.5-vl-450m", "qwen3.5-2b-text", "mystery-model", "pixel-vision-2b-Q4_K_M"]
TEXT_ONLY = {"qwen3.5-2b-text", "mystery-model"}
STATE = {"loaded": None, "loading": None, "cache": ""}
LOCK = threading.Lock()


def log_line(obj):
    if not LOG:
        return
    with LOCK:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def shorten_images(messages):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c2 = []
            for part in c:
                if part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    c2.append({"type": "image_url", "image_url": {"url": url[:40] + "...(%d chars, sha1 %s)" % (
                        len(url), hashlib.sha1(url.encode("utf-8")).hexdigest()[:12])}})
                else:
                    c2.append(part)
            c = c2
        m2 = dict(m)
        m2["content"] = c
        out.append(m2)
    return out


def render(messages, model):
    """Prompt text as llama.cpp + the Qwen3.5 template would build it (thinking off)."""
    qwen = model.startswith("qwen3.5")
    last_q = max([i for i, m in enumerate(messages) if m.get("role") == "user"] or [-1])
    out = []
    for i, m in enumerate(messages):
        c = m.get("content")
        if isinstance(c, list):
            c = "".join("<image %s>" % hashlib.sha1(p["image_url"]["url"].encode("utf-8")).hexdigest()
                        if p.get("type") == "image_url" else p.get("text", "") for p in c)
        c = (c or "").strip()
        if m.get("role") == "assistant" and qwen:
            rc = m.get("reasoning_content") or None      # llama.cpp drops an empty one
            if not isinstance(rc, str):
                rc = ""
                if "</think>" in c:
                    rc = c.split("</think>")[0].rstrip("\n").split("<think>")[-1].lstrip("\n")
                    c = c.split("</think>")[-1].lstrip("\n")
            if i > last_q:
                out.append("<|im_start|>assistant\n<think>\n" + rc.strip("\n") + "\n</think>\n\n" + c)
            else:
                out.append("<|im_start|>assistant\n" + c)
            out.append("<|im_end|>\n")
        else:
            out.append("<|im_start|>%s\n%s<|im_end|>\n" % (m.get("role"), c))
    out.append("<|im_start|>assistant\n" + ("<think>\n\n</think>\n\n" if qwen else ""))
    return "".join(out)


def common_prefix(a, b):
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def text_of(content):
    if isinstance(content, str):
        return content
    return " ".join(p.get("text", "") for p in content if p.get("type") == "text")


def has_image(content):
    return isinstance(content, list) and any(p.get("type") == "image_url" for p in content)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("mock: " + (fmt % args) + "\n")

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/v1/models") or self.path.startswith("/models"):
            data = []
            for m in MODELS:
                if STATE["loading"] == m:
                    st = "loading"
                elif STATE["loaded"] == m:
                    st = "loaded"
                else:
                    st = "unloaded"
                args = ["llama-server", "--ctx-size", "4096", "--model", "/models/%s/%s.gguf" % (m, m)]
                if m not in TEXT_ONLY:
                    args += ["--mmproj", "/models/%s/mmproj-F16.gguf" % m]
                # like llama.cpp v1.2.0: architecture.input_modalities for every model, from
                # its mmproj file; the args only once the router started the model
                inputs = ["text"] if m in TEXT_ONLY else ["text", "image"]
                data.append({"id": m, "object": "model", "owned_by": "llamacpp", "created": 0,
                             "architecture": {"input_modalities": inputs, "output_modalities": ["text"]},
                             "status": {"value": st, "args": args if st != "unloaded" else []}})
            return self.send_json({"object": "list", "data": data})
        if self.path.startswith("/health"):
            return self.send_json({"status": "ok"})
        self.send_json({"error": {"code": 404, "message": "File Not Found", "type": "not_found_error"}}, 404)

    def chunk(self, data):
        raw = data.encode("utf-8")
        self.wfile.write(("%x\r\n" % len(raw)).encode("ascii") + raw + b"\r\n")
        self.wfile.flush()

    def sse(self, obj):
        self.chunk("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            return self.send_json({"error": {"code": 404, "message": "File Not Found", "type": "not_found_error"}}, 404)
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length).decode("utf-8"))
        model = req.get("model")
        messages = req.get("messages") or []
        log_line({"event": "request", "model": model, "max_tokens": req.get("max_tokens"),
                  "stream": req.get("stream"), "messages": shorten_images(messages),
                  "extra": {k: v for k, v in req.items() if k not in ("messages",)}})
        if model not in MODELS:
            return self.send_json({"error": {"code": 400, "message": "model '%s' not found" % model,
                                             "type": "invalid_request_error"}}, 400)
        last = messages[-1] if messages else {"content": ""}
        last_text = text_of(last.get("content", ""))
        any_image = any(has_image(m.get("content")) for m in messages)
        if "ctx-overflow" in last_text:
            return self.send_json({"error": {"code": 400, "type": "exceed_context_size_error",
                                             "message": "the request exceeds the available context size, try increasing it",
                                             "n_prompt_tokens": 5000, "n_ctx": 4096}}, 400)
        if any_image and model in TEXT_ONLY:
            return self.send_json({"error": {"code": 500, "type": "server_error",
                                             "message": "image input is not supported - hint: if this is unexpected, you may need to provide the mmproj"}}, 500)

        prompt = render(messages, model)
        # Router behaviour: the request blocks, silently, while the model loads.
        if STATE["loaded"] != model:
            STATE["cache"] = ""
            STATE["loading"] = model
            time.sleep(LOAD_DELAY)
            STATE["loaded"], STATE["loading"] = model, None
        if has_image(last.get("content")):
            time.sleep(PHOTO_DELAY)

        user_q = last_text.split("\n\n")[-1][:80]
        words = ["Hello", "from", model, "(mock).", "You", "wrote:", "\u201c%s\u201d." % user_q]
        if has_image(last.get("content")):
            words += ["I", "can", "see", "a", "photo."]
        if "Web search results" in last_text:
            words += ["The", "search", "says", "so", "[1]", "and", "[2]."]
        words += ["Some", "**bold**", "and", "`code`.\n\n-", "item", "one\n-", "item", "two\n\nDone."]
        if "long-test" in last_text:
            words = ("This is a long answer to test the stop button. " * 20).split()
        pieces = [w + " " for w in words]
        pieces[-1] = pieces[-1].rstrip()    # a real answer ends with <|im_end|>, not a space
        if "think-test" in last_text:
            pieces = ["<thi", "nk>secret ", "reasoning</th", "ink>\n\n"] + pieces

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        sent, finish = 0, "stop"
        cache = STATE["cache"]
        prefix = common_prefix(cache, prompt)
        full = bool(cache) and prefix == len(cache)
        log_line({"event": "cache", "model": model, "prefix": prefix, "cache_len": len(cache),
                  "prompt_len": len(prompt), "full": full})
        STATE["cache"] = prompt
        out_text = []
        max_tokens = int(req.get("max_tokens") or 10 ** 6)
        t0 = time.time()
        try:
            base = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": int(t0), "model": model}
            first = dict(base, choices=[{"index": 0, "finish_reason": None, "delta": {"role": "assistant", "content": None}}])
            self.sse(first)
            for p in pieces:
                if sent >= max_tokens:
                    finish = "length"
                    break
                time.sleep(1.0 / WPS)
                self.sse(dict(base, choices=[{"index": 0, "finish_reason": None, "delta": {"content": p}}]))
                out_text.append(p)
                STATE["cache"] = prompt + "".join(out_text)
                sent += 1
            dt = max(time.time() - t0, 0.001)
            self.sse(dict(base, choices=[{"index": 0, "finish_reason": finish, "delta": {}}],
                          timings={"prompt_n": len(prompt) - prefix, "cache_n": prefix, "predicted_n": sent,
                                   "predicted_per_second": sent / dt, "prompt_per_second": 50.0}))
            self.chunk("data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            log_line({"event": "complete", "words": sent})
        except (BrokenPipeError, ConnectionResetError) as e:
            log_line({"event": "disconnect", "words": sent})
            sys.stderr.write("mock: client went away after %d pieces (%s)\n" % (sent, e.__class__.__name__))
            self.close_connection = True


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    srv = Server(("127.0.0.1", PORT), Handler)
    sys.stderr.write("mock llama-server on http://127.0.0.1:%d\n" % PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
