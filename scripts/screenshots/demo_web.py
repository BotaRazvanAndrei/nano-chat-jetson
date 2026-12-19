#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A made-up web for the web-search screenshots: a search engine page in DuckDuckGo's HTML
format and four fictional shop and review pages on .example domains (reserved names that
never exist on the internet). The app runs with http_proxy pointing here, so every
http://<host>/... request (search and pages) arrives at this server.

  python3 demo_web.py PORT

One page answers slowly (SLOW_PAGE), so the "search in progress" screenshot shows pages
still being read next to pages already read.
"""
import socketserver
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

SLOW_PAGE = "lumenlab.example"
SLOW_SECONDS = 4.5


def product(title, name, price, currency, shown_price, text):
    return (u"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>%s</title>
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product","name":"%s",
"offers":{"@type":"Offer","price":"%s","priceCurrency":"%s","availability":"https://schema.org/InStock"}}</script>
</head><body><nav><a href="/">Home</a> <a href="/lights">Lights</a> <a href="/cart">Cart</a></nav>
<main><h1>%s</h1><p class="price">%s</p>%s</main>
<footer>Cookies: we use cookies to keep your cart. Accept all / Settings. &copy; Demo shop</footer>
</body></html>""" % (title, name, price, currency, name, shown_price, text))


PAGES = {
    "brightway.example": product(
        u"Brightway Commuter 400 front light \u2013 Brightway", u"Brightway Commuter 400", "34.90", "EUR",
        u"\u20ac34.90",
        u"<p>The Commuter 400 is a 400 lumen front light with a German StVZO cut-off beam, so it "
        u"lights the road without dazzling people coming the other way.</p>"
        u"<p>It charges over USB-C in 3 hours and runs 2.5 hours on high, 9 hours on low. "
        u"Waterproof to IPX6. Fits round and aero handlebars; tool-free mount.</p>"),
    "velostore.example": product(
        u"Orbit 450 USB-C bike light | Velostore", u"Orbit 450 USB-C", "39.00", "EUR",
        u"Our price: \u20ac39.00",
        u"<p>Orbit 450: 450 lumens, wide flood beam with a sharp top cut-off for town riding.</p>"
        u"<p>USB-C charging, a battery indicator and a memory for the last mode. "
        u"Runtime 2 h on high, 12 h in flash mode. Weight 110 g.</p>"),
    "lumenlab.example": product(
        u"Lumenlab Ray 400 \u2013 Lumenlab", u"Lumenlab Ray 400", "29.95", "EUR", u"\u20ac29.95",
        u"<p>Ray 400: 400 lumens, cut-off beam, USB-C. A good budget pick, but the mount only "
        u"fits round bars up to 31.8 mm.</p><p>Runtime 1.5 hours on high.</p>"),
    "ridereview.example": (
        u"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Best commuter bike lights: six cut-off beams tested \u2013 Ride Review</title></head>
<body><nav>Reviews | News | Deals</nav><article><h1>Best commuter bike lights: six cut-off beams tested</h1>
<p>For riding in town, 300 to 500 lumens with a cut-off beam is the sweet spot: bright enough to
be seen and to see potholes, without blinding drivers and other cyclists.</p>
<p>Our pick is the Brightway Commuter 400: the cleanest beam in the test and the easiest mount.
The Orbit 450 is a little brighter and runs longer in flash mode. The Lumenlab Ray 400 is the
cheapest, but its battery lasted only 1.5 hours on high.</p>
<p>All three charge over USB-C. Avoid lights without a cut-off if you ride mostly in town.</p>
</article><footer>Newsletter / Privacy / Cookies</footer></body></html>"""),
}

RESULTS = [
    ("http://ridereview.example/best-commuter-bike-lights",
     u"Best commuter bike lights: six cut-off beams tested \u2013 Ride Review",
     u"300 to 500 lumens with a cut-off beam is the sweet spot for town riding. Our pick: Brightway Commuter 400."),
    ("http://brightway.example/lights/commuter-400",
     u"Brightway Commuter 400 front light \u2013 Brightway",
     u"400 lumen front light with a cut-off beam, USB-C charging. \u20ac34.90, in stock."),
    ("http://velostore.example/orbit-450-usb-c",
     u"Orbit 450 USB-C bike light | Velostore",
     u"450 lumens, cut-off beam for town, USB-C. Our price \u20ac39.00."),
    ("http://lumenlab.example/ray-400",
     u"Lumenlab Ray 400 \u2013 Lumenlab",
     u"Ray 400: 400 lumens, cut-off beam, USB-C, \u20ac29.95."),
]


def results_page():
    items = []
    for url, title, snippet in RESULTS:
        items.append(u'<div class="result"><h2><a class="result__a" href="%s">%s</a></h2>'
                     u'<a class="result__snippet" href="%s">%s</a></div>' % (url, title, url, snippet))
    return (u"<!DOCTYPE html><html><body>%s</body></html>" % u"".join(items)).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        pass

    def send(self, body, status=200, ctype="text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):            # the search engine (DuckDuckGo's HTML endpoint is a POST)
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        time.sleep(0.3)
        self.send(results_page())

    def do_GET(self):
        host = urllib.parse.urlsplit(self.path).hostname or ""
        if host.startswith("ddg."):
            return self.send(results_page())
        page = PAGES.get(host)
        if page is None:
            return self.send(b"not found", 404, "text/plain")
        if host == SLOW_PAGE:
            time.sleep(SLOW_SECONDS)
        self.send(page.encode("utf-8"))


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    srv = Server(("127.0.0.1", int(sys.argv[1])), Handler)
    sys.stderr.write("demo web on http://127.0.0.1:%s (use it as http_proxy)\n" % sys.argv[1])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
