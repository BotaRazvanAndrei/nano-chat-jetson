# -*- coding: utf-8 -*-
"""A fake llama-server for testing compact.py (Python 3.6+, standard library).

It answers POST /v1/chat/completions like llama-server does (non-streaming,
OpenAI format). The "good" behaviour acts like a well-behaved model: it pulls
"I ..."/"My ..." sentences out of a chat excerpt and merges NEW FACTS into the
CURRENT MEMORY of a merge prompt. The bad behaviours return garbage, nothing,
too much, missing headings, dropped facts, invented facts, hang, fail with
HTTP 500 or bad JSON. It also enforces a context limit with its own token
count and answers HTTP 400 "exceed_context_size_error" like llama-server.

It listens on 127.0.0.1 on a port picked by the OS (never 3000 or 8000).
"""

import http.server
import json
import math
import re
import socketserver
import threading
from collections import OrderedDict

SECTIONS = ["About me", "Preferences", "Ongoing projects", "Recent things"]


class Request(object):
    def __init__(self, kind, body, tokens):
        self.kind = kind
        self.body = body
        self.system = body["messages"][0]["content"]
        self.user = body["messages"][-1]["content"]
        self.max_tokens = body.get("max_tokens") or 0
        self.tokens = tokens


def count_tokens(messages):
    """The mock's own token count: pessimistic, independent of compact.py's.
    At least one token per word or punctuation mark, at least one per 3.5
    characters, two per non-ASCII character, plus chat template overhead."""
    total = 0
    for m in messages:
        text = m["content"]
        pieces = len(re.findall(r"\w+|[^\w\s]", text))
        non_ascii = len(text) - len(text.encode("ascii", "ignore"))
        total += max(pieces, int(math.ceil(len(text) / 3.5))) + non_ascii + 8
    return total


# ------------------------------------------------------------------ good model

def good_extract(user):
    facts, in_user = [], False
    for line in user.splitlines():
        m = re.match(r"^User(?: \(continued\))?: (.*)$", line)
        if m:
            in_user, text = True, m.group(1)
        elif line.startswith("Assistant"):
            in_user = False
            continue
        elif in_user:
            text = line
        else:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            s = sentence.strip().rstrip(".!?")
            if re.match(r"^(I |I'm |My )", s) and len(s.split()) <= 15:
                facts.append(s)
    if not facts:
        return "NONE"
    return "\n".join("- " + f for f in facts[:6])


def parse_merge_prompt(user):
    current = user.split("CURRENT MEMORY:\n", 1)[1].split("\n\nNEW FACTS", 1)[0]
    facts_part = user.split("NEW FACTS", 1)[1].split(":\n", 1)[1]
    facts_part = facts_part.split("\n\nWrite the updated memory", 1)[0]
    sections = OrderedDict((name, []) for name in SECTIONS)
    name = None
    for line in current.splitlines():
        if line.startswith("## "):
            name = line[3:].strip()
        elif line.startswith("- ") and name in sections:
            sections[name].append(line[2:])
    facts = []
    for line in facts_part.splitlines():
        m = re.match(r"^- \[(\d{4}-\d{2}-\d{2})\] (.*)$", line)
        if m:
            facts.append((m.group(1), m.group(2)))
    return sections, facts


def place(text):
    t = text.lower()
    if "prefer" in t or "answers" in t:
        return "Preferences"
    if "working on" in t or "building" in t or "learning" in t or "project" in t:
        return "Ongoing projects"
    if re.search(r"\b(went|visited|yesterday|today|trip|concert)\b", t):
        return "Recent things"
    return "About me"


def good_merge_sections(user):
    sections, facts = parse_merge_prompt(user)
    for date, text in facts:
        name = place(text)
        line = "[{}] {}".format(date, text) if name == "Recent things" else text
        if line.lower() not in [x.lower() for x in sections[name]]:
            sections[name].append(line)
    return sections


def render(sections):
    out = []
    for name, items in sections.items():
        out.append("## " + name)
        out.extend("- " + i for i in items)
    return "\n".join(out) + "\n"


def good_merge_answer(user):
    return {"content": render(good_merge_sections(user))}


def good(kind, user, index, mock):
    if kind == "extract":
        return {"content": good_extract(user)}
    return good_merge_answer(user)


# ------------------------------------------------------------------ bad models

def merge_only(bad):
    """Use a bad merge answer, but extract facts normally."""
    def behaviour(kind, user, index, mock):
        if kind == "extract":
            return good(kind, user, index, mock)
        return bad(user)
    return behaviour


def bad_garbage(user):
    return {"content": "Sure! Here is a little poem about memory.\nRoses are red,\n"
                       "violets are blue,\nI forget many things\nand so do you.\n"
                       "Let me know if you want more!"}


def bad_empty(user):
    return {"content": ""}


def bad_over_limit(user):
    sections = good_merge_sections(user)
    words = []
    for w in re.findall(r"[a-z]{4,}", user.split("CURRENT MEMORY:", 1)[1]):
        if w not in words:
            words.append(w)
    for i in range(len(words)):
        sections["About me"].append(" ".join((words[i:] + words[:i])[:12]))
    return {"content": render(sections)}


def bad_missing_heading(user):
    sections = good_merge_sections(user)
    del sections["Preferences"]
    return {"content": render(sections)}


def bad_dropped_facts(user):
    sections = good_merge_sections(user)
    for name in ("About me", "Preferences", "Ongoing projects"):
        sections[name] = sections[name][:1]
    return {"content": render(sections)}


def bad_unknown_heading(user):
    return {"content": render(good_merge_sections(user)) + "## Hobbies\n- Likes chess\n"}


def bad_truncated(user):
    return {"content": render(good_merge_sections(user))[:40], "finish": "length"}


def bad_rambling(user):
    lines = render(good_merge_sections(user)).splitlines()
    out = []
    for line in lines:
        out.append(line)
        if line.startswith("- "):
            out.append("This fact is important because the user mentioned it.")
    return {"content": "\n".join(out)}


def bad_http_500(user):
    return {"status": 500}


def bad_json(user):
    return {"raw": b"<html>not json</html>"}


def hang(seconds):
    def bad(user):
        return {"hang": seconds}
    return bad


def wrapped_in_think(user):
    return {"content": "<think>\nThe user is a nurse. I should merge.\n</think>\n\n```markdown\n"
                       + render(good_merge_sections(user)) + "```\n"}


def with_invented_fact(user):
    sections = good_merge_sections(user)
    sections["About me"].append("Has a brother named Bogdan who lives in Paris")
    return {"content": render(sections)}


def sequence(*answers):
    """Merge answers in order (the last one repeats); extraction stays good."""
    def behaviour(kind, user, index, mock):
        if kind == "extract":
            return good(kind, user, index, mock)
        return answers[min(index, len(answers) - 1)](user)
    return behaviour


def extract_garbage(kind, user, index, mock):
    if kind == "extract":
        return {"content": "I am not sure what you mean. Could you clarify?\nAlso, hello.\n"
                           "Here is some text.\nAnd more text."}
    return good(kind, user, index, mock)


# ------------------------------------------------------------------ server

class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass   # the client gave up (timeout test); stay quiet


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def _send(self, status, payload):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, {"status": "ok"})

    def do_POST(self):
        mock = self.server.mock
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"code": 404, "message": "not found",
                                       "type": "not_found_error"}})
            return
        tokens = count_tokens(body["messages"])
        kind = "merge" if "CURRENT MEMORY:" in body["messages"][-1]["content"] else "extract"
        req = Request(kind, body, tokens)
        with mock.lock:
            index = sum(1 for r in mock.requests if r.kind == kind)
            mock.requests.append(req)
        if tokens + req.max_tokens > mock.n_ctx:
            mock.rejected.append(req)
            self._send(400, {"error": {
                "code": 400, "type": "exceed_context_size_error",
                "message": "the request exceeds the available context size, try increasing it",
                "n_prompt_tokens": tokens, "n_ctx": mock.n_ctx}})
            return
        if mock.on_request:
            mock.on_request(kind, index)
        answer = mock.behaviour(kind, req.user, index, mock)
        if "hang" in answer:
            mock.release.wait(answer["hang"])
            return   # close without answering
        if "status" in answer:
            self._send(answer["status"], {"error": {"code": answer["status"],
                                                    "message": "boom", "type": "server_error"}})
            return
        if "raw" in answer:
            self._send(200, answer["raw"])
            return
        content = answer["content"]
        self._send(200, {
            "id": "chatcmpl-mock", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "finish_reason": answer.get("finish", "stop"),
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": tokens, "completion_tokens": len(content.split()),
                      "total_tokens": tokens + len(content.split())},
        })


class MockLlama(object):
    def __init__(self, behaviour=good, n_ctx=4096, on_request=None):
        self.behaviour = behaviour
        self.n_ctx = n_ctx
        self.on_request = on_request
        self.requests = []
        self.rejected = []
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.mock = self
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True

    @property
    def url(self):
        return "http://127.0.0.1:{}".format(self.server.server_address[1])

    def of_kind(self, kind):
        return [r for r in self.requests if r.kind == kind]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        return False


def closed_port_url():
    """A URL where nothing listens (connection refused)."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:{}".format(port)
