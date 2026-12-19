#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Drive the chat page in headless Google Chrome and save the README screenshots.
Called by scripts/screenshots.sh, which starts the app and the demo engine first.

  python3 shoot.py NANO_PORT OUT_DIR PHOTO DEBUG_PORT PROFILE_DIR

Talks to Chrome over the DevTools protocol with a tiny WebSocket client (standard
library only). It first chats through the page like a person would (a coding question,
a photo, a question about an earlier chat), then opens each view at desktop and phone
size, in dark and light mode, and saves one PNG per view. Last, on the phone, it asks a
question with Search on (the made-up web of demo_web.py) and saves the search in
progress and the answer with its source cards, dark and light.
"""
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request

CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
SIZES = {"desktop": (1440, 900, 1, False), "phone": (390, 844, 2, True)}
THEMES = ("dark", "light")
VIEWS = {
    "desktop": ["chat", "photo", "recall", "memory", "notes", "monitor"],
    "phone": ["chat", "photo", "recall", "sidebar", "memory", "notes", "monitor"],
}
QUESTIONS = {
    "chat": ("qwen3.5-0.8b", "How do I add up one column of a CSV file in Python?", False),
    "photo": ("lfm2.5-vl-450m", "What plant is this? Does it get enough light?", True),
    "recall": ("qwen3.5-0.8b", "What did we decide about the bike lights last time?", False),
}
SEARCH_QUESTION = ("qwen3.5-0.8b", "Best 400 lumen bike light with USB-C under 40 euro, where to buy?")


class WS(object):
    """Just enough of RFC 6455 for one DevTools page connection."""

    def __init__(self, url):
        hostport, path = url[len("ws://"):].split("/", 1)
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=120)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                           % (path, hostport, key)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        if b" 101 " not in buf.split(b"\r\n", 1)[0]:
            raise IOError("WebSocket handshake failed: %r" % buf[:200])
        self.buf = buf.split(b"\r\n\r\n", 1)[1]
        self.next_id = 0

    def _take(self, n):
        while len(self.buf) < n:
            data = self.sock.recv(1 << 20)
            if not data:
                raise IOError("DevTools connection closed")
            self.buf += data
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, obj):
        data = json.dumps(obj).encode()
        head = bytearray([0x81])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(head) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _recv(self):
        msg = b""
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            msg += self._take(n)
            if b0 & 0x80:
                return json.loads(msg.decode())

    def call(self, method, **params):
        self.next_id += 1
        my = self.next_id
        self._send({"id": my, "method": method, "params": params})
        while True:
            m = self._recv()
            if m.get("id") == my:
                if "error" in m:
                    raise RuntimeError("%s: %s" % (method, m["error"]))
                return m.get("result", {})


HELPERS = r"""
window.__d = {
  $: function (id) { return document.getElementById(id); },
  sleep: function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); },
  until: function (fn, ms) {
    var t0 = Date.now();
    return new Promise(function (ok, fail) {
      (function tick() {
        var v; try { v = fn(); } catch (e) { v = null; }
        if (v) return ok(v);
        if (Date.now() - t0 > (ms || 20000)) return fail(new Error('timed out waiting'));
        setTimeout(tick, 150);
      })();
    });
  },
  answered: function (n) {
    var metas = document.querySelectorAll('.msg.bot .meta:not([hidden])');
    return document.getElementById('sendBtn').getAttribute('aria-label') !== 'Stop' &&
      metas.length >= n && metas[metas.length - 1].textContent.trim().length > 0;
  }
};
true
"""


class Page(object):
    def __init__(self, ws, base):
        self.ws, self.base = ws, base

    def js(self, expr, timeout=None):
        r = self.ws.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if r.get("exceptionDetails"):
            raise RuntimeError("page script failed: %s" % json.dumps(r["exceptionDetails"])[:500])
        return r.get("result", {}).get("value")

    def open(self, hash_="", model=None):
        """Load the page fresh (on chat hash_), with `model` picked in the model menu."""
        for attempt in (0, 1):
            # via a blank page: a change of the #hash alone would not reload the page
            self.ws.call("Page.navigate", url="about:blank")
            time.sleep(0.2)
            self.ws.call("Page.navigate", url=self.base + ("#" + hash_ if hash_ else ""))
            t0 = time.time()
            while True:
                try:
                    if self.js("document.readyState === 'complete' && !!document.getElementById('modelSel')"
                               " && document.getElementById('modelSel').options.length > 0"):
                        break
                except RuntimeError:
                    pass
                if time.time() - t0 > 20:
                    raise RuntimeError("the page did not load: " + self.base)
                time.sleep(0.2)
            if not model or self.js("document.getElementById('modelSel').value") == model:
                break
            # the page keeps the picked model in localStorage: set it, then load again
            self.js("localStorage.setItem('nano.model', %s); true" % json.dumps(json.dumps(model)))
        self.js(HELPERS)

    def size(self, kind, theme):
        w, h, dpr, mobile = SIZES[kind]
        self.ws.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=dpr, mobile=mobile)
        self.ws.call("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5 if mobile else 1)
        self.ws.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme},
                                                             {"name": "prefers-reduced-motion", "value": "reduce"}])

    def shot(self, path):
        data = self.ws.call("Page.captureScreenshot", format="png")["data"]
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))


def ask(page, model, question, photo_path):
    """One new chat with one question, typed into the page. Returns the chat id."""
    page.open()
    page.js("document.getElementById('newBtn').click(); var s = document.getElementById('modelSel');"
            " s.value = %s; s.dispatchEvent(new Event('change')); true" % json.dumps(model))
    if photo_path:
        doc = page.ws.call("DOM.getDocument")
        node = page.ws.call("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector="#fileIn")["nodeId"]
        page.ws.call("DOM.setFileInputFiles", nodeId=node, files=[photo_path])
        page.js("__d.until(function () { return !__d.$('photoPrev').hidden; }, 10000).then(function () { return true; })")
    page.js("var i = __d.$('input'); i.value = %s; i.dispatchEvent(new Event('input')); __d.$('sendBtn').click(); true"
            % json.dumps(question))
    page.js("__d.until(function () { return __d.answered(1); }, 180000).then(function () { return true; })")
    time.sleep(1.0)
    return page.js("decodeURIComponent(location.hash.slice(1))")


def search_shots(page, out_dir):
    """Phone, Search on: one shot per theme while pages are being read (one page of the demo
    web is slow), then one per theme of the answer with its source cards."""
    model, question = SEARCH_QUESTION
    saved = []

    def both(name):
        for theme in THEMES:
            page.size("phone", theme)
            time.sleep(0.4)
            path = os.path.join(out_dir, "phone-%s-%s.png" % (name, theme))
            page.shot(path)
            saved.append(path)
            sys.stderr.write("saved %s\n" % path)

    page.size("phone", THEMES[0])
    # Search on from the start (saved in localStorage), so no "Web search on" toast covers the shot
    page.js("localStorage.setItem('nano.search', 'true'); true")
    page.open(model=model)
    page.js("__d.$('newBtn').click(); __d.$('searchBtn').getAttribute('aria-pressed') === 'true'")
    page.js("var i = __d.$('input'); i.value = %s; i.dispatchEvent(new Event('input')); __d.$('sendBtn').click(); true"
            % json.dumps(question))
    # pages read and a page still being read, side by side
    page.js("__d.until(function () { return document.querySelector('.rs-d.reading') && document.querySelector('.rs-d.ok'); },"
            " 30000).then(function () { return true; })")
    page.js("document.activeElement && document.activeElement.blur(); true")
    both("search")
    page.js("__d.until(function () { return __d.answered(1) && document.querySelector('.src-card'); }, 180000)"
            ".then(function () { return true; })")
    time.sleep(1.0)
    # the end of the answer, a little up so its "Searched ..." line clears the header
    page.js("var s = __d.$('scroller'); s.scrollTop = s.scrollHeight; s.scrollTop = Math.max(0, s.scrollTop - 48); true")
    both("search-answer")
    return saved


def show(page, view, chats):
    """Open one view, ready for its screenshot."""
    if view in ("chat", "photo", "recall", "sidebar"):
        page.open(chats["recall" if view == "sidebar" else view],
                  model=QUESTIONS["recall" if view == "sidebar" else view][0])
        page.js("__d.until(function () { return __d.answered(1); }, 20000).then(function () { return true; })")
        if view == "recall":
            page.js("__d.until(function () { return document.querySelector('.recall .rc-card'); }, 10000)"
                    ".then(function () { return true; })")
        if view == "sidebar":
            page.js("__d.$('menuBtn').click(); true")
        # the chat list (always shown on a wide screen), with the archived chats unfolded
        page.js("__d.until(function () { return __d.$('chatList').querySelector('details'); }, 10000)"
                ".then(function (d) { d.open = true; return true; })")
        if view != "sidebar":
            # start of the conversation: the question and the beginning of the answer
            page.js("__d.$('scroller').scrollTop = 0; true")
    elif view in ("memory", "notes"):
        page.open()
        page.js("__d.$('memBtn').click(); true")
        time.sleep(0.5)
        if view == "memory":
            page.js("__d.$('segCore').click(); true")
            page.js("__d.until(function () { return __d.$('memText').value.length > 20; }, 10000).then(function () { return true; })")
            page.js("__d.$('memText').scrollTop = 0; __d.$('memText').setSelectionRange(0, 0); true")
        else:
            page.js("__d.$('segNotes').click(); true")
            page.js("__d.until(function () { return __d.$('nbItems').children.length > 1; }, 10000).then(function () { return true; })")
    elif view == "monitor":
        page.open()
        page.js("__d.$('sysBtn').click(); true")
        time.sleep(9)     # the monitor polls every 2 s: let the charts fill a little
    page.js("document.activeElement && document.activeElement.blur(); true")
    time.sleep(0.8)


def main():
    nano_port, out_dir, photo, debug_port, profile = sys.argv[1:6]
    base = "http://127.0.0.1:%s/" % nano_port
    os.makedirs(out_dir, exist_ok=True)
    chrome = subprocess.Popen([CHROME, "--headless=new", "--remote-debugging-port=%s" % debug_port,
                               "--user-data-dir=%s" % profile, "--no-first-run", "--no-default-browser-check",
                               "--disable-extensions", "--hide-scrollbars", "--force-color-profile=srgb",
                               "--lang=en-US", "--window-size=1440,900", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        targets = None
        for _ in range(100):
            try:
                targets = json.loads(urllib.request.urlopen("http://127.0.0.1:%s/json/list" % debug_port, timeout=2).read())
                if any(t.get("type") == "page" for t in targets):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        url = [t for t in (targets or []) if t.get("type") == "page"][0]["webSocketDebuggerUrl"]
        page = Page(WS(url), base)
        page.ws.call("Page.enable")
        page.size("desktop", "dark")

        chats = {}
        for name in ("chat", "photo", "recall"):
            model, question, with_photo = QUESTIONS[name]
            sys.stderr.write("asking (%s): %s\n" % (model, question))
            chats[name] = ask(page, model, question, photo if with_photo else None)
            if not chats[name]:
                raise RuntimeError("no chat id after asking: " + question)
        if not page.js("!!document.querySelector('.recall .rc-card')"):
            raise RuntimeError("the recall question showed no earlier-chat cards")

        saved = []
        for kind in ("desktop", "phone"):
            for theme in THEMES:
                page.size(kind, theme)
                for view in VIEWS[kind]:
                    show(page, view, chats)
                    path = os.path.join(out_dir, "%s-%s-%s.png" % (kind, view, theme))
                    page.shot(path)
                    saved.append(path)
                    sys.stderr.write("saved %s\n" % path)
        # last, so the search chat is not in the chat list of the shots above
        sys.stderr.write("asking with Search on: %s\n" % SEARCH_QUESTION[1])
        saved += search_shots(page, out_dir)
        print("%d screenshots in %s" % (len(saved), out_dir))
    finally:
        chrome.terminate()
        try:
            chrome.wait(10)
        except subprocess.TimeoutExpired:
            chrome.kill()


if __name__ == "__main__":
    main()
