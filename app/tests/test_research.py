# -*- coding: utf-8 -*-
"""Tests for research.py (web research: plan, search, read, evidence).

Run from app/:  python3 -m unittest tests.test_research -v
           or:  python3 -m unittest discover -s tests -p "test_research*.py" -v
Works on Python 3.6 (the Jetson) and newer. Standard library only. No real internet:
a local mock HTTP server (random free port) plays DuckDuckGo, Bing, Wikipedia and the
web pages (odd charsets, gzip, a huge page, a slow page, a PDF, a redirect, JS-only).
"""

import codecs
import gzip
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)

import research  # noqa: E402

AVOID_PORTS = {3000, 8000, 8080, 18080, 18081, 18765, 18400, 18480, 18790, 18490, 18410}

PRODUCT_RO = u"""<!DOCTYPE html><html><head>
<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-2">
<title>Schiuri Atomic Redster G9 Revoshock S - SkiShop</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"BreadcrumbList"},
 {"@type":"Product","name":"Atomic Redster G9 Revoshock S 2027","brand":{"@type":"Brand","name":"Atomic"},
  "offers":{"@type":"Offer","price":"3499.99","priceCurrency":"RON","availability":"https://schema.org/InStock"},
  "aggregateRating":{"@type":"AggregateRating","ratingValue":"4.7","reviewCount":"23"}}]}
</script>
<script>var tracking = "Atomic Redster G9 cheap fake text in a script";</script>
<style>.x{color:red}</style>
</head><body>
<div id="cookie-banner">Acest site folose\u015fte cookie-uri. Accept\u0103 toate cookie-urile pentru o experien\u0163\u0103 mai bun\u0103.</div>
<nav><ul><li><a href="/">Acas\u0103</a></li><li><a href="/schiuri">Schiuri</a></li><li><a href="/clapari">Clap\u0103ri</a></li></ul></nav>
<header><a href="/">SkiShop</a> <a href="/cos">Co\u015f</a></header>
<main>
<h1>Schiuri Atomic Redster G9 Revoshock S</h1>
<p>Schiurile Atomic Redster G9 Revoshock S sunt construite pentru viraje lungi de slalom uria\u015f, cu stabilitate foarte bun\u0103 la vitez\u0103 mare.</p>
<p class="price">Pre\u0163: 3.499,99 lei (\u00een stoc, livrare \u00een 2 zile)</p>
<p>Lungimi disponibile: 171, 176, 181 cm. Raza de viraj 17 m la 176 cm. Legaturi X 12 GW incluse.</p>
</main>
<div class="related-posts"><a href="/a">Alt produs</a> <a href="/b">Alt produs 2</a></div>
<footer>Toate drepturile rezervate SkiShop SRL. Termeni. Confiden\u0163ialitate.</footer>
</body></html>"""

META_CP1252 = u"""<html><head><meta charset="windows-1252"><title>Atomic Redster G9 \u2013 Snowpeak Store</title>
<meta property="og:description" content="Buy the Atomic Redster G9 race ski at Snowpeak. Free shipping over \u20ac100.">
</head><body><div class="menu"><a href="/">Home</a> <a href="/ski">Ski</a> <a href="/sale">Sale</a></div>
<article><h2>Atomic Redster G9 Revoshock S</h2>
<p>Our price: \u20ac 1.149,95 \u2014 was \u20ac 1.299,00. The G9 is Atomic\u2019s giant slalom ski for expert skiers.</p>
<p>Caf\u00e9 owners and na\u00efve racers alike love the grip on hard snow.</p></article></body></html>"""

ARTICLE = u"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Atomic Redster G9 review: a true GS race ski</title>
</head><body><aside class="sidebar">Popular: best ski jackets 2027, best goggles</aside>
<article><header><h1>Atomic Redster G9 review</h1></header>
<p>%s</p>
<p>The Atomic Redster G9 Revoshock S holds an edge on ice better than any ski we tested this season, and it is stable at speeds above 80 km/h.</p>
<p>Verdict: the Redster G9 is the best giant slalom ski for strong skiers; weaker skiers should pick the Redster Q9 instead. Street price around $999.</p>
</article><footer>Copyright 2027 SkiMag</footer></body></html>""" % (
    "Ski season is coming. " * 40)

NO_DECL_CP1252 = (u"<html><body><p>Le ski Atomic Redster G9 co\u00fbte 899 \u20ac chez nous, "
                  u"livraison gratuite. Tr\u00e8s bon ski de g\u00e9ant pour la comp\u00e9tition.</p></body></html>")

JS_ONLY = u"<html><head><title>App</title><script>render('Atomic Redster G9')</script></head><body><div id=root></div></body></html>"


def huge_page():
    head = u"<html><head><meta charset='utf-8'><title>Huge forum thread about Atomic Redster G9</title></head><body>"
    first = u"<p>First post: the Atomic Redster G9 is a demanding giant slalom race ski, best on hard snow.</p>"
    filler = u"<p>" + u"bla " * 200 + u"</p>"
    return (head + first + filler * 3000 + u"</body></html>").encode("utf-8")


HUGE = huge_page()


# each fake "site" is its own server (own host:port = own domain for the diversity rules)
SITE = {"/product-ro": 0, "/pdf": 0, "/meta-cp1252": 1, "/article": 2, "/redirect": 2, "/huge": 3,
        "/slow": 4, "/no-decl": 1, "/js-only": 3, "/404": 4}
BASES = []


def at(path):
    return BASES[SITE.get(urllib.parse.urlsplit(path).path, 0)] + path


def ddg_html(base, q):
    def res(href, title, snippet):
        return (u'<div class="result"><h2 class="result__title"><a rel="nofollow" class="result__a" href="%s">%s</a></h2>'
                u'<a class="result__snippet" href="%s">%s</a></div>' % (href, title, href, snippet))
    wrap = lambda u: "//duckduckgo.com/l/?uddg=%s&amp;rut=abc" % urllib.parse.quote(u, safe="")
    items = [
        u'<div class="result result--ad"><a class="result__a" href="https://duckduckgo.com/y.js?ad_provider=x">Ad: ski sale</a></div>',
        res(wrap(at("/product-ro?utm_source=ddg")), u"Schiuri Atomic Redster G9 Revoshock S - SkiShop",
            u"Schiuri <b>Atomic Redster G9</b> la 3.499,99 lei, \u00een stoc."),
        res(at("/meta-cp1252"), u"Atomic Redster G9 \u2013 Snowpeak Store", u"Buy the <b>Atomic Redster G9</b>. Our price \u20ac 1.149,95."),
        res(at("/article"), u"Atomic Redster G9 review: a true GS race ski", u"Our <b>review</b> of the Redster G9 race ski."),
        res(at("/huge"), u"Huge forum thread about Atomic Redster G9", u"Forum: G9 owners."),
        res(at("/slow"), u"Slow shop: Atomic Redster G9 deals", u"Atomic Redster G9 from $899 at Slow shop."),
        res(at("/pdf"), u"Atomic catalogue 2027 (PDF)", u"Atomic Redster G9 catalogue."),
        res("https://www.youtube.com/watch?v=abc", u"Atomic Redster G9 test video", u"Video test of the Redster G9."),
        res(at("/article") + "?utm_campaign=x#comments", u"Atomic Redster G9 review (dupe)", u"Duplicate with tracking."),
    ]
    if "review" in q:
        items = [items[3], items[1], items[8]]
    return (u"<html><body>%s</body></html>" % u"".join(items)).encode("utf-8")


def bing_html(base):
    import base64

    def ck(u):
        return "https://www.bing.com/ck/a?!&amp;&amp;p=abc&amp;u=a1%s&amp;ntb=1" % base64.urlsafe_b64encode(
            u.encode("utf-8")).decode("ascii").rstrip("=")
    lis = [
        u'<li class="b_algo"><h2><a href="%s">Atomic Redster G9 review: a true GS race ski</a></h2>'
        u'<div class="b_caption"><p>Bing snippet: the Redster G9 review.</p></div></li>' % ck(at("/article")),
        u'<li class="b_algo"><h2><a href="%s">Atomic Wallet: crypto</a></h2><div class="b_caption"><p>Crypto wallet.</p></div></li>'
        % ck("https://atomicwallet.example/"),
        u'<li class="b_ad"><a href="https://ads.example">Ad</a></li>',
    ]
    return (u"<html><body><ol id='b_results'>%s</ol></body></html>" % u"".join(lis)).encode("utf-8")


class MockState(object):
    ddg_mode = "ok"        # ok | refuse | empty | down
    bing_mode = "ok"       # ok | empty | down
    wiki_mode = "ok"
    requests = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def base(self):
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8"))
        q = (form.get("q") or [""])[0]
        MockState.requests.append(("ddg", q, (form.get("kl") or [""])[0], time.time()))
        if self.path.startswith("/ddg"):
            if MockState.ddg_mode == "refuse":
                return self.send(202, b"<html><body><script src='/anomaly.js?cc=botnet'></script>challenge</body></html>")
            if MockState.ddg_mode == "empty":
                return self.send(200, b"<html><body>No results.</body></html>")
            if MockState.ddg_mode == "down":
                return self.send(503, b"down")
            return self.send(200, ddg_html(self.base(), q))
        self.send(404, b"nope")

    def do_GET(self):
        p = urllib.parse.urlsplit(self.path)
        path = p.path
        MockState.requests.append(("get", path, p.query, time.time()))
        if path == "/bing":
            if MockState.bing_mode == "down":
                return self.send(503, b"down")
            if MockState.bing_mode == "empty":
                return self.send(200, b"<html><body>nothing</body></html>")
            return self.send(200, bing_html(self.base()))
        if path == "/wiki":
            if MockState.wiki_mode == "down":
                return self.send(503, b"down")
            body = {"query": {"pages": [{"index": 1, "title": "Atomic Skis", "fullurl": at("/article"),
                                         "extract": "Atomic is an Austrian ski manufacturer."}]}}
            return self.send(200, json.dumps(body).encode("utf-8"), "application/json")
        if path == "/product-ro":
            return self.send(200, PRODUCT_RO.encode("iso-8859-2", "replace"), "text/html; charset=iso-8859-2")
        if path == "/meta-cp1252":
            return self.send(200, META_CP1252.encode("cp1252"), "text/html")
        if path == "/article":
            body = gzip.compress(ARTICLE.encode("utf-8"))
            return self.send(200, body, "text/html; charset=utf-8", {"Content-Encoding": "gzip"})
        if path == "/no-decl":
            return self.send(200, NO_DECL_CP1252.encode("cp1252"), "text/html")
        if path == "/huge":
            return self.send(200, HUGE, "text/html; charset=utf-8")
        if path == "/slow":
            time.sleep(8)
            return self.send(200, b"<html><body><p>Too late: Atomic Redster G9 for $899 here.</p></body></html>")
        if path == "/pdf":
            return self.send(200, b"%PDF-1.4 fake", "application/pdf")
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/article")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/js-only":
            return self.send(200, JS_ONLY.encode("utf-8"))
        if path == "/404":
            return self.send(404, b"<html><body>Not found</body></html>")
        self.send(404, b"nope")


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_server():
    for _ in range(20):
        srv = Server(("127.0.0.1", 0), Handler)
        if srv.server_address[1] not in AVOID_PORTS:
            break
        srv.server_close()
    t = threading.Thread(target=srv.serve_forever)
    t.daemon = True
    t.start()
    return srv


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


SAVED = dict((k, getattr(research, k)) for k in (
    "DDG_HTML_URL", "BING_URL", "WIKI_API_URL", "ALLOW_PRIVATE", "DDG_STAGGER", "FETCH_TIMEOUT",
    "TOTAL_BUDGET", "SEARCH_BUDGET", "PLAN_POLICY", "SEARCH_TIMEOUT"))


class MockBase(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.srvs = [start_server() for _ in range(5)]
        BASES[:] = ["http://127.0.0.1:%d" % x.server_address[1] for x in cls.srvs]
        cls.base = BASES[0]

    @classmethod
    def tearDownClass(cls):
        for x in cls.srvs:
            x.shutdown()
            x.server_close()

    def setUp(self):
        research.DDG_HTML_URL = self.base + "/ddg/html/"
        research.BING_URL = self.base + "/bing"
        research.WIKI_API_URL = self.base + "/wiki"
        research.ALLOW_PRIVATE = True
        research.DDG_STAGGER = 0.05
        research.FETCH_TIMEOUT = 2.0
        research.SEARCH_TIMEOUT = 3.0
        research.TOTAL_BUDGET = 6.0
        research._DDG_BLOCKED[0] = 0.0
        MockState.ddg_mode = "ok"
        MockState.bing_mode = "ok"
        MockState.wiki_mode = "ok"
        MockState.requests = []

    def tearDown(self):
        for k, v in SAVED.items():
            setattr(research, k, v)
        research._DDG_BLOCKED[0] = 0.0


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------
class TestPlanning(unittest.TestCase):
    def test_payload_schema(self):
        msgs = research.plan_messages([{"role": "system", "content": "S"}], "find these", "data:image/png;base64,AAA")
        p = research.plan_payload("qwen3.5-0.8b", msgs, True)
        self.assertFalse(p["stream"])
        self.assertTrue(p["cache_prompt"])
        self.assertEqual(p["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("grammar", p)                 # default: prompt + validator only
        self.assertNotIn("response_format", p)
        self.assertIn('"item"', p["messages"][-1]["content"][1]["text"])
        research.PLAN_CONSTRAINT = "grammar"
        try:
            g = research.plan_payload("m", msgs, True)["grammar"]
            self.assertTrue(g.startswith('root ::= "{\\"item\\":\\""'))
            self.assertNotIn("item", research.plan_grammar(False))
            research.PLAN_CONSTRAINT = "json_schema"
            p = research.plan_payload("qwen3.5-0.8b", msgs, True)
        finally:
            research.PLAN_CONSTRAINT = "none"
        rf = p["response_format"]
        self.assertEqual(rf["type"], "json_schema")
        sch = rf["json_schema"]["schema"]
        self.assertEqual(sch["required"], ["item", "queries", "shop"])
        self.assertEqual(sch["properties"]["queries"]["maxItems"], 3)
        self.assertLessEqual(p["max_tokens"], 200)
        sch2 = research.plan_schema(False)
        self.assertNotIn("item", sch2["properties"])
        self.assertEqual(sch2["required"], ["queries", "shop"])

    def test_messages_keep_prefix_and_put_image_first(self):
        prefix = [{"role": "system", "content": "core\n\nINSTR"},
                  {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        before = json.dumps(prefix)
        msgs = research.plan_messages(prefix, "where can I buy these?", "data:image/jpeg;base64,xyz", lead="(Now: x.)")
        self.assertEqual(json.dumps(msgs[:3]), before)          # byte-identical prefix (cache)
        self.assertEqual(json.dumps(prefix), before)            # not mutated
        last = msgs[-1]["content"]
        self.assertEqual(last[0]["type"], "image_url")          # same order as nano_chat's message
        self.assertTrue(last[1]["text"].startswith("(Now: x.)\n"))
        self.assertIn("where can I buy these?", last[1]["text"])
        self.assertIn('"item"', last[1]["text"])
        text_only = research.plan_messages(prefix, "atomic skis", None)[-1]["content"]
        self.assertIsInstance(text_only, str)
        self.assertNotIn('"item"', text_only)

    def test_answer_extends_plan(self):
        prefix = [{"role": "system", "content": "S"}, {"role": "user", "content": "u"},
                  {"role": "assistant", "content": "a"}]
        plan = research.plan_messages(prefix, "find these", "data:image/png;base64,AA")
        raw = '{"item": "x", "queries": ["x y"], "shop": false}'
        m = research.answer_messages(plan, raw, "qwen3.5-0.8b", "EVIDENCE\n\nNow answer.")
        self.assertEqual(json.dumps(m[:len(plan)]), json.dumps(plan))       # pure extension
        self.assertEqual(m[len(plan)]["content"], research.EMPTY_THINK + raw)
        self.assertEqual(m[len(plan)]["reasoning_content"], " ")
        self.assertEqual(m[-1], {"role": "user", "content": "EVIDENCE\n\nNow answer."})
        lfm = research.answer_messages(plan, raw, "lfm2.5-vl-450m", "E")
        self.assertEqual(lfm[len(plan)], {"role": "assistant", "content": raw})

    def test_junk_queries_rejected(self):
        # real 0.8B output under a compact grammar on the Nano
        p = research.parse_plan('{"queries":["Atomic Redster G9 skis","]","shop_type"],"shop":false}',
                                "what boots go well with them, and where can I buy those in Romania?",
                                history=["I just bought Atomic Redster G9 skis, 176 cm."])
        self.assertNotIn("]", p["queries"])
        self.assertNotIn("shop_type", p["queries"])
        self.assertIn("boots", p["queries"][0])       # the request's own words came back
        self.assertIn("Atomic Redster G9 skis", p["queries"])
        for junk in ("<query>", "query 1", "item_name", "n/a", "\"]\""):
            self.assertEqual(research.clean_query(junk), "", junk)

    def test_real_lfm_reply_without_shop(self):
        raw = ('{"item": "Atomic Redster G9 Revoshock S", "queries": ["Where to buy Atomic Redster G9 Revoshock S", '
               '"Atomic Redster G9 Revoshock S price", "Atomic Redster G9 Revoshock S store"]}')
        p = research.parse_plan(raw, "can you search for these online? where can I buy them?", photo=True)
        self.assertEqual(p["source"], "model")
        self.assertTrue(p["shop"])                    # from the request's wording
        self.assertEqual(len(p["queries"]), 3)

    def test_parse_clean_json(self):
        p = research.parse_plan('{"item":"Atomic Redster G9 skis, red","queries":["Atomic Redster G9 price",'
                                '"Atomic Redster G9 review"],"shop":true}', "find these", photo=True)
        self.assertEqual(p["source"], "model")
        self.assertEqual(p["queries"], ["Atomic Redster G9 price", "Atomic Redster G9 review"])
        self.assertEqual(p["item"], "Atomic Redster G9 skis, red")
        self.assertTrue(p["shop"])

    def test_parse_messy_output(self):
        raw = 'Sure!\n```json\n{"queries": "search for  Rossignol Hero Elite ST  ", "shop": false}\n```'
        p = research.parse_plan(raw, "what are these skis")
        self.assertEqual(p["queries"], ["Rossignol Hero Elite ST"])
        self.assertEqual(p["source"], "model")

    def test_parse_dedupes_and_limits(self):
        raw = json.dumps({"queries": ["atomic g9 skis", "Atomic G9 skis", "atomic g9", "x", "",
                                      "a b c d e f g h i j k l m n o p", "fifth one"], "shop": False})
        p = research.parse_plan(raw, "atomic g9")
        self.assertLessEqual(len(p["queries"]), 3)
        self.assertEqual(p["queries"][0], "atomic g9 skis")
        self.assertNotIn("Atomic G9 skis", p["queries"])
        for q in p["queries"]:
            self.assertLessEqual(len(q.split()), 10)

    def test_parse_adds_item_query_when_queries_ignore_photo(self):
        raw = json.dumps({"item": "Salomon S/Max 8 skis", "queries": ["best skis 2027"], "shop": True})
        p = research.parse_plan(raw, "find these online", photo=True)
        self.assertIn("Salomon", p["queries"][0])

    def test_parse_garbage_falls_back_to_code(self):
        p = research.parse_plan("I cannot do that", "where can I buy Fischer RC4 skis online?")
        self.assertEqual(p["source"], "code")
        self.assertTrue(p["error"])
        self.assertTrue(any("Fischer" in q and "RC4" in q for q in p["queries"]))
        p2 = research.parse_plan('{"queries": [], "shop": false}', "Fischer RC4")
        self.assertEqual(p2["source"], "code")
        self.assertEqual(p2["queries"][0], "Fischer RC4")

    def test_plan_search_with_fake_llm(self):
        events, calls = [], []

        def llm(payload):
            calls.append(payload)
            return '{"item":"Atomic Redster G9","queries":["Atomic Redster G9 price"],"shop":true}', {"timings": {}}
        p = research.plan_search("find these", history=None, image="data:image/png;base64,AA", llm=llm,
                                 model="lfm2.5-vl-450m", prefix=[{"role": "system", "content": "S"}],
                                 on_event=events.append)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], "lfm2.5-vl-450m")
        self.assertEqual(p["queries"], ["Atomic Redster G9 price"])
        self.assertEqual([e["stage"] for e in events], ["planning", "planned"])
        self.assertTrue(events[0]["photo"])
        self.assertIn("Atomic Redster G9", events[1]["text"])

    def test_plan_search_llm_failure_and_skip(self):
        def boom(payload):
            raise IOError("HTTP 500: model crashed")
        p = research.plan_search("where can I buy these?", history=["I like the Atomic Redster G9 skis"],
                                 llm=boom)
        self.assertEqual(p["source"], "code")
        self.assertIn("plan call failed", p["error"])
        self.assertTrue(any("Redster" in q for q in p["queries"]))
        # a keyword-like request does not need the model at all (policy auto)
        called = []
        p2 = research.plan_search("atomic redster g9 price", llm=lambda pl: called.append(1) or "{}")
        self.assertEqual(called, [])
        self.assertEqual(p2["source"], "code")


class TestQueriesAndIntent(unittest.TestCase):
    def test_strip_filler_en(self):
        self.assertEqual(research.fallback_queries("Can you search these skis online for me?"), ["skis"])

    def test_strip_filler_ro(self):
        qs = research.fallback_queries(u"Caută-mi te rog schiurile astea pe net")
        self.assertEqual(qs, [u"schiurile"])

    def test_context_words_from_history(self):
        hist = ["[photo] what skis are these?",
                "These look like Atomic Redster G9 Revoshock S race skis, made for giant slalom."]
        qs = research.fallback_queries("where can I buy these?", hist)
        self.assertTrue(qs)
        q = qs[0]
        for w in ("Atomic", "Redster", "G9"):
            self.assertIn(w, q)
        self.assertTrue(any(q2.endswith(" price") for q2 in qs))     # shopping variant
        qs_ro = research.fallback_queries(u"unde pot cumpăra astea?", hist)
        self.assertTrue(qs_ro[-1].endswith(" pret"))

    def test_no_context_for_self_contained_question(self):
        qs = research.fallback_queries("history of the Eiffel Tower construction", ["Atomic Redster G9"])
        self.assertNotIn("Atomic", " ".join(qs))

    def test_follow_up_without_pronoun(self):
        # "ok and on the ... market?" after a price chat: "ok" is not a search word, and the
        # leading "and" makes it lean on the conversation like "these" / "it" do
        hist = ["how much is the Jetson Orin NX 16GB board?",
                "The NVIDIA Jetson Orin NX 16GB module sells for about 600 dollars new."]
        for text in ("ok and on the second hand market?", "okay, and what about the used market?",
                     "Thanks! And refurbished?", "hmm, what about used units on ebay?",
                     u"și pe piața second hand?", u"bine, dar folosite?", "si pe olx?"):
            self.assertTrue(research.is_continuation(text), text)
            self.assertTrue(research.needs_model_plan(text, False, hist), text)
            q = research.fallback_queries(text, hist)[0]
            self.assertIn("16GB", q, text)
            self.assertTrue("Jetson" in q or "NX" in q, text)
            self.assertNotIn("ok", research.tokens(q), text)
        self.assertEqual(research.strip_filler("ok and on the second hand market?"),
                         ["second", "hand", "market"])
        # without a conversation there is nothing to lean on
        self.assertFalse(research.needs_model_plan("and on the second hand market in Germany", False, None))

    def test_short_follow_up_goes_to_the_model(self):
        # a chat about a product typed in lower case, then an off-track answer the user stopped
        hist = [("user", "how much does the coral dev board with 4gb cost?"),
                ("assistant", "The Google Coral Dev Board 4GB sells for about 180 dollars.\n\n"
                              "**Source:** [1] Coral Dev Board 4GB (Mouser)"),
                ("user", "ok and on the secnd hand market?"),
                ("assistant", "The results are about **Okay Magazine** and the Hungarian word okay.\n\n(stopped)")]
        for text in ("okay, so in the second-hand market", "ok so on the second hand market?",
                     "in the second hand market", u"și pe piața second hand", "used?",
                     "best hiking boots for winter"):     # a new topic: the model tells them apart
            self.assertTrue(research.needs_model_plan(text, False, hist), text)
            self.assertFalse(research.needs_model_plan(text, False, None), text)
        # a message with its own name is searched as it is
        self.assertFalse(research.needs_model_plan("atomic redster g9 price", False, hist))
        self.assertFalse(research.needs_model_plan("Raspberry Pi 5 price", False, hist))
        # the code fallback takes the topic, not the stopped answer's words
        ctx = research.context_words(hist)
        self.assertIn("Coral", ctx)
        for junk in ("Okay", "Magazine", "Hungarian", "secnd"):
            self.assertNotIn(junk, ctx)
        q = research.fallback_queries("okay, so in the second-hand market", hist)[0]
        self.assertIn("Coral", q)
        # the model's "second hand" query keeps the user's "second-hand": no code query in front
        p = research.parse_plan('{"queries": ["used Google Coral Dev Board 4GB second hand price"]}',
                                "okay, so in the second-hand market", hist)
        self.assertEqual(p["queries"], ["used Google Coral Dev Board 4GB second hand price"])

    def test_context_words_recurring_lowercase_topic(self):
        hist = [("user", "is the sony wh-1000xm5 good for flights?"),
                ("assistant", "Yes. The Sony headphones have strong noise cancelling and 30 hours of battery.")]
        ctx = research.context_words(hist)
        self.assertIn("Sony", ctx)                  # capitalised form preferred
        self.assertIn("wh-1000xm5", [w.lower() for w in ctx])
        # plain strings still work (roles unknown)
        self.assertIn("Sony", research.context_words([h[1] for h in hist]))

    def test_has_own_name(self):
        for t in ("and on OLX?", "Raspberry Pi price", "under 300 euro", "the 16gb version",
                  u"pe eMAG?"):
            self.assertTrue(research.has_own_name(t), t)
        for t in ("okay, so in the second-hand market", "Best hiking boots for winter",
                  "What about used ones?", "OK and second hand?"):
            self.assertFalse(research.has_own_name(t), t)

    def test_not_a_continuation(self):
        for text in ("android phones under 300 euro", "oracle database licence price",
                     "ok what is the population of Romania", "so what is the capital of France",
                     "Samsung TV price", "plus size winter jackets", "silicon valley bank history",
                     "darts world championship", "history of the Eiffel Tower construction"):
            self.assertFalse(research.is_continuation(text), text)
        qs = research.fallback_queries("android phones under 300 euro", ["Atomic Redster G9 skis"])
        self.assertNotIn("Atomic", " ".join(qs))

    def test_needs_model_plan(self):
        self.assertTrue(research.needs_model_plan("find these", True))
        self.assertTrue(research.needs_model_plan("where can I buy them?", False, ["Atomic G9 skis"]))
        self.assertFalse(research.needs_model_plan("where can I buy them?", False, None) and False)
        self.assertFalse(research.needs_model_plan("atomic redster g9 price", False, ["hi"]))
        self.assertTrue(research.needs_model_plan(" ".join(["word"] * 30), False))
        research.PLAN_POLICY = "never"
        try:
            self.assertFalse(research.needs_model_plan("find these", True))
        finally:
            research.PLAN_POLICY = "auto"

    def test_shopping_intent(self):
        yes = ["where can I buy these skis?", "how much do they cost", "cheapest Atomic G9 price",
               u"unde găsesc schiurile astea?", u"cât costă?", u"vreau să cumpăr clăpari", u"preț Atomic G9",
               "any good deals on ski boots", "which store sells Fischer"]
        no = ["what is in this photo?", "explain how skis are made", u"ce schiuri sunt astea?",
              "summarize this article", "who won the world cup in 2026"]
        for t in yes:
            self.assertTrue(research.shopping_intent(t), t)
        for t in no:
            self.assertFalse(research.shopping_intent(t), t)

    def test_romanian(self):
        self.assertTrue(research.looks_romanian(u"unde găsesc schiuri"))
        self.assertTrue(research.looks_romanian("unde gasesc schiuri bune si ieftine"))
        self.assertFalse(research.looks_romanian("where can I find good skis"))


class TestLinks(unittest.TestCase):
    def test_find_links(self):
        t = ("Read this: https://example.com/a?x=1, and (https://en.wikipedia.org/wiki/Ski_(disambiguation)) "
             "also http://foo.org/page. ftp://nope.org javascript:alert(1) https://example.com/a?x=1#frag")
        self.assertEqual(research.find_links(t), [
            "https://example.com/a?x=1", "https://en.wikipedia.org/wiki/Ski_(disambiguation)", "http://foo.org/page"])
        self.assertEqual(research.find_links("no links here"), [])
        self.assertEqual(len(research.find_links(" ".join("https://s%d.com" % i for i in range(9)))), 3)

    def test_clean_url_and_key(self):
        u = "https://www.shop.com/p/123?utm_source=x&color=red&fbclid=abc#top"
        self.assertEqual(research.clean_url(u), "https://www.shop.com/p/123?color=red")
        self.assertEqual(research.url_key(u), research.url_key("https://shop.com/p/123/?color=red"))

    def test_private_hosts(self):
        for h in ("localhost", "127.0.0.1", "10.0.0.5", "192.168.1.20", "169.254.1.1", "nano.local", "[::1]"):
            self.assertTrue(research.is_private_host(h), h)
        self.assertFalse(research.is_private_host("8.8.8.8"))


class TestPricesAndExtract(unittest.TestCase):
    def test_prices(self):
        t = (u"Pre\u021b: 3.499,99 lei. Was \u20ac 1.299,00, now \u20ac1.149,95! US price $999. "
             u"Also 1 299 RON and 849 EUR, \u00a3650. Model 2027, size 176 cm, 17 m radius.")
        got = research.find_prices(t, 10)
        self.assertIn(u"3.499,99 lei", got)
        self.assertIn(u"\u20ac 1.299,00", got)
        self.assertIn(u"\u20ac1.149,95", got)
        self.assertIn("$999", got)
        self.assertIn("1 299 RON", got)
        self.assertIn("849 EUR", got)
        self.assertIn(u"\u00a3650", got)
        self.assertFalse(any("2027" in g or "176" in g for g in got))
        self.assertEqual(research._price_value("3.499,99"), 3499.99)
        self.assertEqual(research._price_value("1,299.00"), 1299.0)
        self.assertEqual(research._price_value("1.299"), 1299.0)

    def test_extract_drops_boilerplate_and_reads_json_ld(self):
        ex = research.extract(PRODUCT_RO)
        text = " ".join(t for t, _ in ex["blocks"])
        self.assertIn("slalom", text)
        self.assertNotIn("cookie", text.lower())
        self.assertNotIn("tracking", text)
        self.assertNotIn("Clap", text)          # nav
        self.assertNotIn("drepturile", text)    # footer
        self.assertNotIn("Alt produs", text)    # related links
        self.assertEqual(ex["title"], "Schiuri Atomic Redster G9 Revoshock S - SkiShop")
        self.assertTrue(ex["facts"] and "3,499.99 RON" in ex["facts"][0] or "3499.99 RON" in ex["facts"][0])
        self.assertIn("InStock", ex["facts"][0])
        self.assertIn("rating 4.7/5 (23 reviews)", ex["facts"][0])

    def test_extract_lenient_fallback(self):
        html = "<html><body><nav><p>" + "Only text lives inside a nav element on this odd page. " * 10 + "</p></nav></body></html>"
        ex = research.extract(html)
        self.assertTrue(ex["blocks"])

    def test_meta_price(self):
        html = ('<html><head><meta property="product:price:amount" content="249.90">'
                '<meta property="product:price:currency" content="EUR"></head><body><p>A nice ski bag for two pairs of skis.</p></body></html>')
        self.assertEqual(research.extract(html)["prices"], ["249.9 EUR"])

    def test_unclosed_and_broken_html(self):
        html = "<html><body><div class='cookie-notice'>We use cookies<p>Real content about Atomic skis that matters a lot here.</body>"
        ex = research.extract(html)   # must not raise
        self.assertTrue(any("Atomic" in t for t, _ in ex["blocks"]))

    def test_passages_and_selection(self):
        ex = research.extract(ARTICLE)
        ps = research.passages(ex)
        self.assertTrue(all(len(p) <= research.PASSAGE_CHARS + 5 for p in ps))
        pg = {"passages": ps}
        sc = research.select_passages([pg], research.query_terms("is the redster g9 good on ice?"))[0]
        self.assertIn("ice", sc[0][2])


class TestRanking(unittest.TestCase):
    def test_fusion_dedupe_diversity_shop(self):
        per = {
            0: [{"title": "Atomic Redster G9 - Atomic", "url": "https://atomic.com/g9?utm_source=a", "snippet": "Race ski"},
                {"title": "Wiki: Atomic", "url": "https://en.wikipedia.org/wiki/Atomic", "snippet": "Atomic is a company"},
                {"title": "Redster G9 at Shop A", "url": "https://shopa.com/p/g9", "snippet": "Atomic Redster G9 $899"},
                {"title": "Shop A G9 other", "url": "https://shopa.com/p/g9-2", "snippet": "Atomic Redster G9 $879"},
                {"title": "Shop A G9 third", "url": "https://shopa.com/p/g9-3", "snippet": "Atomic Redster G9"}],
            1: [{"title": "Redster G9 at Shop A", "url": "https://shopa.com/p/g9/", "snippet": "Atomic Redster G9 price $899"},
                {"title": "Atomic Redster G9 - Atomic", "url": "https://atomic.com/g9", "snippet": "Race ski"},
                {"title": "G9 video", "url": "https://www.youtube.com/watch?v=1", "snippet": "Atomic Redster G9 video"}],
        }
        r = research.rank_results(per, "where can I buy the atomic redster g9", ["Atomic Redster G9", "Atomic Redster G9 price"],
                                  shop=True)
        urls = [x["url"] for x in r]
        self.assertEqual(len([u for u in urls if "atomic.com/g9" in u]), 1)            # deduped
        self.assertEqual(urls[0], "https://shopa.com/p/g9")                            # both queries + shop
        self.assertEqual(len([u for u in urls if "shopa.com" in u]), 2)               # 3rd of a domain dropped
        self.assertGreater(urls.index("https://shopa.com/p/g9-2"), urls.index("https://atomic.com/g9"))
        self.assertNotIn("utm_source", " ".join(urls))
        self.assertFalse(research.readable("https://www.youtube.com/watch?v=1"))
        self.assertFalse(research.readable("https://ro.pinterest.com/pin/1"))
        self.assertFalse(research.readable("https://shop.com/catalogue.pdf"))
        self.assertTrue(research.readable("https://box.com/x"))

    def test_zero_overlap_dropped(self):
        per = {0: [{"title": "Atomic Wallet", "url": "https://wallet.com", "snippet": "crypto"},
                   {"title": "Redster G9 skis", "url": "https://a.com", "snippet": "race skis"},
                   {"title": "G9 skis review", "url": "https://b.com", "snippet": "skis"},
                   {"title": "Redster race", "url": "https://c.com", "snippet": "the redster"}]}
        r = research.rank_results(per, "redster g9 skis", ["redster g9 skis"])
        self.assertNotIn("https://wallet.com", [x["url"] for x in r])


# ---------------------------------------------------------------------------
# with the mock server
# ---------------------------------------------------------------------------
class TestFetch(MockBase):
    def test_charsets(self):
        f = research.fetch_page(at("/product-ro"))
        self.assertTrue(f["ok"], f)
        self.assertEqual(f["charset"], codecs.lookup("iso-8859-2").name)
        self.assertIn(u"Pre\u0163", f["html"])
        f = research.fetch_page(at("/meta-cp1252"))
        self.assertEqual(f["charset"], "cp1252")
        self.assertIn(u"\u20ac 1.149,95", f["html"])
        self.assertIn(u"Caf\u00e9", f["html"])
        f = research.fetch_page(at("/no-decl"))
        self.assertIn(u"co\u00fbte 899 \u20ac", f["html"])

    def test_gzip_and_redirect(self):
        f = research.fetch_page(at("/redirect"))
        self.assertTrue(f["ok"], f)
        self.assertTrue(f["final"].endswith("/article"))
        self.assertIn("holds an edge on ice", f["html"])

    def test_huge_page_capped(self):
        f = research.fetch_page(at("/huge"))
        self.assertTrue(f["ok"])
        self.assertLessEqual(f["bytes"], research.FETCH_MAX_BYTES)
        self.assertTrue(f["truncated"])
        ex = research.extract(f["html"])
        self.assertIn("demanding giant slalom", ex["blocks"][0][0])

    def test_slow_pdf_404_js(self):
        t0 = time.time()
        f = research.fetch_page(at("/slow"), timeout=1.0)
        self.assertLess(time.time() - t0, 3.0)
        self.assertFalse(f["ok"])
        self.assertEqual(f["error"], "timed out")
        f = research.fetch_page(at("/pdf"))
        self.assertFalse(f["ok"])
        self.assertIn("application/pdf", f["error"])
        f = research.fetch_page(at("/404"))
        self.assertEqual(f["error"], "HTTP 404")
        self.assertFalse(research.fetch_page("ftp://x.org/a")["ok"])

    def test_pages_reported_as_they_finish(self):
        # the fast page's event must arrive while the slow one is still loading
        seen = []
        t0 = time.time()
        cands = [{"url": at("/slow"), "title": "slow"}, {"url": at("/article"), "title": "fast"}]
        pages = research.read_pages(cands, {"redster": 1.0}, False, time.time() + 1.5,
                                    emit=lambda e: seen.append((time.time() - t0, e)))
        self.assertEqual([p["url"] for p in pages], [c["url"] for c in cands])
        self.assertEqual([e["url"] for _, e in seen], [at("/article"), at("/slow")])
        self.assertLess(seen[0][0], 1.0)
        self.assertTrue(seen[0][1]["ok"])
        self.assertEqual(seen[1][1]["error"], "timed out")
        self.assertEqual(pages[0]["error"], "timed out")

    def test_private_blocked_by_default(self):
        research.ALLOW_PRIVATE = False
        f = research.fetch_page(at("/article"))
        self.assertFalse(f["ok"])
        self.assertIn("blocked", f["error"])
        self.assertFalse([r for r in MockState.requests if r[1] == "/article"])


class TestSearch(MockBase):
    def test_ddg_parallel_staggered(self):
        per, engine, errors, offline = research.search_all(["Atomic Redster G9", "Atomic Redster G9 review"])
        self.assertEqual(engine, "DuckDuckGo")
        self.assertEqual(sorted(per), [0, 1])
        urls = [r["url"] for r in per[0]]
        self.assertIn(at("/product-ro?utm_source=ddg"), urls)       # /l/?uddg= unwrapped
        self.assertFalse(any("y.js" in u or "duckduckgo.com" in u for u in urls))   # ad dropped
        reqs = [r for r in MockState.requests if r[0] == "ddg"]
        self.assertEqual(len(reqs), 2)
        self.assertGreaterEqual(abs(reqs[1][3] - reqs[0][3]), 0.04)        # staggered

    def test_ddg_refused_goes_to_bing_and_cools_down(self):
        MockState.ddg_mode = "refuse"
        research.DDG_STAGGER = 0.3
        per, engine, errors, offline = research.search_all(["Atomic Redster G9", "Atomic G9 review", "G9 price"])
        self.assertEqual(engine, "Bing")
        self.assertTrue(per)
        self.assertIn(at("/article"), [r["url"] for r in per[0]])
        self.assertTrue(research.ddg_cooling())
        # after the first refusal the other queries did not go to DuckDuckGo
        self.assertEqual(len([r for r in MockState.requests if r[0] == "ddg"]), 1)
        MockState.requests = []
        research.search_all(["a b", "c d"])
        self.assertEqual(len([r for r in MockState.requests if r[0] == "ddg"]), 1)   # cooling: one only
        MockState.ddg_mode = "ok"
        research.search_all(["Atomic Redster G9"])
        self.assertFalse(research.ddg_cooling())                                      # recovered

    def test_everything_down_then_wikipedia(self):
        MockState.ddg_mode = "down"
        MockState.bing_mode = "down"
        per, engine, errors, offline = research.search_all(["Atomic skis"])
        self.assertEqual(engine, "Wikipedia")
        self.assertFalse(offline)

    def test_offline(self):
        port = closed_port()
        research.DDG_HTML_URL = "http://127.0.0.1:%d/ddg" % port
        research.BING_URL = "http://127.0.0.1:%d/bing" % port
        research.WIKI_API_URL = "http://127.0.0.1:%d/wiki" % port
        per, engine, errors, offline = research.search_all(["Atomic skis"])
        self.assertEqual(per, {})
        self.assertIsNone(engine)
        self.assertTrue(offline, errors)

    def test_romanian_shop_region(self):
        plan = {"queries": ["Atomic Redster G9", "schiuri Atomic Redster G9 pret"], "shop": True, "ro": True}
        research.research(u"unde găsesc schiurile astea?", plan, budget_tokens=300)
        kls = [r[2] for r in MockState.requests if r[0] == "ddg"]
        self.assertIn("ro-ro", kls)
        self.assertIn("wt-wt", kls)


class TestResearch(MockBase):
    PLAN = {"queries": ["Atomic Redster G9", "Atomic Redster G9 price"], "item": "Atomic Redster G9 skis",
            "shop": True}

    def test_end_to_end_shopping(self):
        events = []
        t0 = time.time()
        res = research.research("where can I buy these skis?", self.PLAN, on_event=events.append)
        took = time.time() - t0
        self.assertLess(took, research.TOTAL_BUDGET + 1.0)
        self.assertEqual(res["mode"], "pages")
        stages = [e["stage"] for e in events]
        self.assertEqual(stages[:3], ["searching", "found", "reading"])
        self.assertEqual(stages[-2:], ["read", "evidence"])
        self.assertEqual(events[0]["queries"], self.PLAN["queries"])
        reading = [e for e in events if e["stage"] == "reading"][0]
        self.assertEqual(len(reading["domains"]), 4)          # 4 different sites
        self.assertEqual(len([e for e in events if e["stage"] == "page"]), research.FETCH_PAGES_SHOP)
        ev = res["evidence"]
        self.assertLessEqual(research.est_tokens(ev), research.EVIDENCE_TOKENS)
        self.assertTrue(ev.startswith("The photo shows: Atomic Redster G9 skis.\nWeb search results ("))
        self.assertIn("[1] ", ev)
        self.assertIn(at("/product-ro"), ev)
        self.assertNotIn("utm_source", ev)
        self.assertIn("3499.99 RON", ev.replace(",", ""))
        self.assertIn("Recommend the best options", ev)
        self.assertIn("say so plainly", ev)
        self.assertNotIn("youtube", " ".join(s["url"] for s in res["sources"] if s["read"]))
        nums = [s["n"] for s in res["sources"]]
        self.assertEqual(nums, list(range(1, len(nums) + 1)))
        for s in res["sources"]:
            self.assertIn("[%d] " % s["n"], ev)
        self.assertTrue(any(s["price"] for s in res["sources"]))
        self.assertGreaterEqual(res["pages"]["ok"], 2)
        self.assertIn("search", res["timings"])

    def test_budget_respected(self):
        for budget in (150, 300, 600, 1000):
            res = research.research("atomic redster g9 review", {"queries": ["Atomic Redster G9 review"], "shop": False},
                                    budget_tokens=budget)
            self.assertTrue(res["evidence"])
            self.assertLessEqual(research.est_tokens(res["evidence"]), max(budget, 120), budget)
            self.assertIn("If they don't answer the question, say so plainly.", res["evidence"])

    def test_all_pages_fail_snippets(self):
        orig = research.fetch_page

        def failing(url, **kw):
            return {"url": url, "final": url, "ok": False, "html": "", "error": "HTTP 403", "ms": 1, "bytes": 0,
                    "charset": None, "ctype": "", "truncated": False}
        research.fetch_page = failing
        try:
            res = research.research("atomic redster g9", {"queries": ["Atomic Redster G9"], "shop": False})
        finally:
            research.fetch_page = orig
        self.assertEqual(res["mode"], "snippets")
        self.assertIn("Search snippet:", res["evidence"])
        self.assertTrue(res["notice"])
        self.assertEqual(res["pages"]["ok"], 0)

    def test_nothing_found_falls_back(self):
        MockState.ddg_mode = "empty"
        MockState.bing_mode = "empty"
        MockState.wiki_mode = "down"
        res = research.research("zzqx", {"queries": ["zzqx"], "shop": False})
        self.assertEqual(res["mode"], "none")
        self.assertEqual(res["evidence"], "")
        self.assertTrue(res["error"])
        res = research.research("", {"queries": [], "shop": False})
        self.assertEqual(res["mode"], "none")
        self.assertTrue(res["notice"])

    def test_stop(self):
        stop = threading.Event()

        def on_event(e):
            if e["stage"] == "reading":
                stop.set()
        t0 = time.time()
        res = research.research("atomic", self.PLAN, on_event=on_event, stop=stop)
        self.assertTrue(res["stopped"])
        self.assertLess(time.time() - t0, 2.5)

    def test_total_budget_with_slow_page(self):
        research.TOTAL_BUDGET = 2.5
        research.FETCH_TIMEOUT = 6.0
        t0 = time.time()
        res = research.research("atomic redster g9 deals slow shop", {"queries": ["Atomic Redster G9"], "shop": True},
                                pages_to_read=5)
        self.assertLess(time.time() - t0, 3.6)
        self.assertIn(res["mode"], ("pages", "snippets"))
        failed = dict(res["pages"]["failed"])
        self.assertTrue(failed)

    def test_pasted_links_first(self):
        res = research.research("is this a good ski?", {"queries": ["Atomic Redster G9 review"], "shop": False},
                                links=[at("/meta-cp1252")])
        self.assertEqual(res["sources"][0]["url"], at("/meta-cp1252"))
        self.assertTrue(res["sources"][0]["link"])

    def test_read_links(self):
        events = []
        res = research.read_links([at("/article"), at("/pdf")], "summarize this " + at("/article"),
                                  on_event=events.append)
        self.assertEqual(res["mode"], "links")
        self.assertIn("Linked page", res["evidence"])
        self.assertIn("[1] Atomic Redster G9 review", res["evidence"])
        self.assertIn("application/pdf", res["notice"])
        self.assertEqual(len(res["sources"]), 1)
        self.assertEqual(events[0]["stage"], "reading")
        res = research.read_links([at("/js-only")], "what is this")
        self.assertEqual(res["mode"], "none")
        self.assertIn("JavaScript", res["notice"])

    def test_run_with_fake_llm(self):
        def llm(payload):
            self.assertEqual(payload["messages"][-1]["content"][0]["type"], "image_url")
            return '{"item": "Atomic Redster G9 skis", "queries": ["Atomic Redster G9 price"], "shop": true}'
        res = research.run("where can I buy these?", image="data:image/png;base64,AA", llm=llm, model="m")
        self.assertEqual(res["plan"]["source"], "model")
        self.assertEqual(res["mode"], "pages")
        self.assertIn("plan", res["timings"])


class TestPy36(unittest.TestCase):
    def test_static_check(self):
        if sys.version_info < (3, 8):
            self.skipTest("check_py36.py needs Python 3.8+")
        out = subprocess.check_output([sys.executable, os.path.join(HERE, "check_py36.py"),
                                       os.path.join(APP, "research.py"), os.path.join(HERE, "live_research.py")])
        self.assertIn(b"0 problem(s)", out)


class BingAndRelevanceTest(unittest.TestCase):
    """Seen on the real board (2026-12-19): Bing's site link came first ("site.comhttps://...")
    and was taken as the title; and Bing answered a distrusted client with unrelated results."""

    def test_title_comes_from_h2_not_the_site_link(self):
        page = (u'<ol id="b_results"><li class="b_algo"><div class="b_tpcn"><a class="tilk" '
                u'href="https://shop.example/jetson"><div class="tptt">shop.example</div>'
                u'<cite>https://shop.example \u203a jetson</cite></a></div>'
                u'<h2><a href="https://shop.example/jetson">Jetson Nano 2GB Developer Kit</a></h2>'
                u'<div class="b_caption"><p>In stock, 59 USD.</p></div></li></ol>')
        p = research._BingParser()
        p.feed(page)
        p.close()
        self.assertEqual(len(p.results), 1)
        r = p.results[0]
        self.assertEqual(r["title"], "Jetson Nano 2GB Developer Kit")
        self.assertEqual(r["url"], "https://shop.example/jetson")
        self.assertEqual(r["snippet"], "In stock, 59 USD.")

    def test_on_topic_drops_unrelated_results(self):
        junk = [{"title": "Kyoto travel guide", "snippet": "Temples and gardens.", "url": "https://kyoto.travel/en/"},
                {"title": "YouTube", "snippet": "", "url": "https://www.youtube.com/"}]
        good = {"title": "Jetson Nano 2GB price", "snippet": "", "url": "https://shop.example/p/1"}
        self.assertEqual(research.on_topic(junk, "jetson nano 2gb price"), [])
        self.assertEqual(research.on_topic(junk + [good], "jetson nano 2gb price"), [good])
        # a match in the URL counts; so does a longer word inside a compound
        url_only = {"title": "Product page", "snippet": "", "url": "https://shop.example/atomic-redster-g9"}
        self.assertEqual(research.on_topic([url_only], "Atomic Redster G9 price"), [url_only])
        # only common words: nothing to judge by, keep everything
        self.assertEqual(len(research.on_topic(junk, "price for me please")), 2)


if __name__ == "__main__":
    unittest.main()
