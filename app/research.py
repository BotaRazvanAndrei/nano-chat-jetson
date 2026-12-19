# -*- coding: utf-8 -*-
"""
Web research for Nano Chat: code does the legwork, the model only plans and answers.

Standard library only, Python 3.6 compatible (the Jetson runs 3.6.9). No model is
loaded or called from here unless the caller passes an `llm` function.

The flow for one message (docs/SEARCH.md explains it and how nano_chat.py uses it):

  1. plan       one short, schema-constrained model call (or pure code) that names what is
                in the photo and writes 1-3 precise search queries.  plan_search()
  2. search     the queries run against DuckDuckGo HTML in parallel threads, spaced to stay
                under its rate limit (Bing, then Wikipedia as fallbacks); results are
                deduplicated by URL, ranked
                in code (rank fusion + BM25 + shopping intent) with diverse domains.
  3. read       the top 3-4 pages are fetched in parallel (size cap, timeout, charset
                handling, HTML only), their main text is extracted, the most relevant
                passages are picked and prices are pulled out (JSON-LD, meta tags, text).
  4. evidence   a compact numbered block ([1] title . domain . URL, price, passages) that
                fits a token budget, plus short instructions for the answering model.

Pasted links ("read this: https://...") have their own entry point, read_links(), so the
caller decides when they are read (with or without the Search toggle).

Progress is reported through on_event(dict) callbacks: stages planning, planned,
searching, found, reading, page, read, evidence (and notice). Everything degrades
gracefully: no model plan -> code queries; DuckDuckGo refusing -> Bing -> Wikipedia;
no page readable -> snippets only; nothing at all -> mode "none" (the caller answers
the old way, without search). Nothing here raises to the caller.
"""

import base64
import codecs
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html import unescape
from html.parser import HTMLParser

# ---------------------------------------------------------------------------
# Settings (module level so nano_chat.py and the tests can change them)
# ---------------------------------------------------------------------------
DDG_HTML_URL = "https://html.duckduckgo.com/html/"
BING_URL = "https://www.bing.com/search"
WIKI_API_URL = "https://%s.wikipedia.org/w/api.php"
WIKI_LANG = "en"
UA = "Mozilla/5.0 (X11; Linux aarch64; rv:128.0) Gecko/20100101 Firefox/128.0"
ACCEPT_LANGUAGE = "en-US,en;q=0.8,ro;q=0.6"

MAX_QUERIES = 3
SEARCH_TIMEOUT = 6.0        # per search request
DDG_STAGGER = 1.0           # s between starting the parallel searches (DuckDuckGo rate-limits)
DDG_COOLDOWN = 600.0        # s of "one DuckDuckGo request per message" after it refused us
SEARCH_BUDGET = 8.0         # s for the whole search stage
FETCH_TIMEOUT = 6.0         # per page (connect + read)
FETCH_MAX_BYTES = 400000    # read at most this much of a page (decompressed)
FETCH_PAGES = 3             # pages read for a normal question
FETCH_PAGES_SHOP = 4        # pages read when the user wants to buy something
MAX_LINKS = 3               # pasted links read per message
TOTAL_BUDGET = 20.0         # s hard limit for search + reading (the plan call is separate)
LINKS_BUDGET = 12.0         # s hard limit for reading pasted links
EVIDENCE_TOKENS = 600       # default size of the evidence block
MAX_SOURCES = 6             # numbered sources in the evidence block
CHARS_PER_TOKEN = 3.2       # same conservative estimate as nano_chat.py
PASSAGE_CHARS = 420
ALLOW_PRIVATE = False       # fetch pages on private/loopback addresses (tests only)

PLAN_MAX_TOKENS = 160
PLAN_POLICY = "auto"        # auto | always | never   (when to ask the model for queries)
# How the plan reply is constrained. Measured on the Nano (qwen3.5-0.8b): with a grammar or a
# json_schema the model writes 1.2 tok/s instead of ~3.9 (grammar checks over a 250k vocab)
# and a compact grammar even produced junk queries ("]", "shop_type"). So by default the
# prompt asks for one line of JSON and parse_plan() validates it (code queries as fallback).
PLAN_CONSTRAINT = "none"    # none | grammar | json_schema

# Sites whose pages can't be read without JavaScript or a login: kept as snippets only.
UNREADABLE = ("youtube.com", "youtu.be", "facebook.com", "instagram.com", "tiktok.com",
              "pinterest.", "twitter.com", "x.com", "linkedin.com", "threads.net")
SHOP_HINTS = ("shop", "store", "magazin", "buy", "cumpar", "price", "pret", "product", "produs",
              "/p/", "/dp/", "/item", "/itm/", "-p-", "/oferte", "/sku", "cart", "deal", "outlet")
REVIEW_HINTS = ("review", "test", "recenzi", "compar", " vs ", "best ", "top ")

# Test hooks (tests/smoke_research.sh points a running server at a mock web):
#   RESEARCH_DDG_URL, RESEARCH_BING_URL, RESEARCH_WIKI_URL, RESEARCH_ALLOW_PRIVATE=1
DDG_HTML_URL = os.environ.get("RESEARCH_DDG_URL") or DDG_HTML_URL
BING_URL = os.environ.get("RESEARCH_BING_URL") or BING_URL
WIKI_API_URL = os.environ.get("RESEARCH_WIKI_URL") or WIKI_API_URL
ALLOW_PRIVATE = os.environ.get("RESEARCH_ALLOW_PRIVATE") == "1" or ALLOW_PRIVATE

_tls = threading.local()


def est_tokens(s):
    return int(len(s) / CHARS_PER_TOKEN) + 1


def _now():
    return time.time()


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def fold(s):
    """lower case, no diacritics (ș -> s, ă -> a): Romanian typed with or without them."""
    s = unicodedata.normalize("NFKD", (s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def squash(s):
    return " ".join((s or "").split())


def cut(s, n):
    s = squash(s)
    if len(s) <= n:
        return s
    c = s[:n].rsplit(" ", 1)[0]
    return (c if len(c) > n * 0.6 else s[:n]) + "\u2026"


_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")

STOP = set("""
a an the and or but if of to in on at by for from with without into onto about as is are was were be
been being am do does did have has had i me my mine you your we our they them their it its this that
these those there here what which who whom whose when where why how can could would should will shall
may might must not no yes so than then too very just also only some any all each every more most much
many few one ones please pls thanks thank hi hello hey get got show tell give let make find search
look up looking online web internet google info information want wanna need like know see etc vs via
si sau dar daca de la in pe cu din din-o din-un pentru despre ca ce care cine cand unde cum cat cate
este e sunt era au am ai are fi fost un o niste unui unei unor acest aceasta acestea acesti asta astea
asa ala aia aceea acel acea lui lor le ii il ei ea eu tu noi voi mi imi iti ne va vrea vreau as poti
poate pot te rog mie mine tine sa nu da mai foarte doar deja si-a s-a sa-mi cauta gaseste gasesti
cautati gasiti arata spune zi ma-ta il-ul
""".split())

# Filler for query building (on top of STOP): words that describe the act of asking.
FILLER = set("""
search searching find finding look lookup google browse check online web internet net please pls go goes well
for me these this those them it that one ones show tell give get about info information details
saw seen here there just like really also already
can could would you some any good the a an i im i'm want wanna need help with my
cauta cautati cauti caută găsește gaseste gasesti găsește-mi gaseste-mi cauta-mi caută-mi arata
arată-mi arata-mi spune-mi spune zi te rog pe net internet online pentru mine mi imi îmi vreau
vrea as aș poti poți niste niște astea acestea aceste ăstea asta ăsta acesta aceasta astia aștia
despre informatii informații ceva am văzut vazut aici acolo
ok okay okey oke hmm hm um uh alright yeah yep bine deci pai păi aha mersi
""".split())

INTENT_WORDS = set("""
buy buying purchase price prices pricing cost costs cheap cheapest cheaper deal deals sale shop shops
store stores order where cumpar cumpăr cumpara cumpăra cumparat pret preț pretul prețul preturi
prețuri costa costă ieftin ieftine ieftina magazin magazine unde comand comanda comandă reducere
reduceri oferta ofertă oferte
""".split())

DEICTIC = set("""
these this those them it that they its their such same above previous earlier one ones
astea acestea aceste ăstea asta ăsta acesta aceasta aceștia astia lor ei ele ea el aia ăia aceia
""".split())

_SHOP_RE = re.compile(
    r"\b(buy|buying|purchase|price[sd]?|pricing|how much|cost[s]?|cheap(?:er|est)?|deals?|for sale|"
    r"where (?:can|to|do|should) (?:i |we )?(?:get|buy|find|order)|shops?|stores?|order online|"
    r"cumpar\w*|pret\w*|cat costa|unde (?:gasesc|pot|il|le|o|sa)\w*|magazin\w*|ieftin\w*|"
    r"comand\w*|ofert\w*|reducer\w*)\b")

_RO_RE = re.compile(u"[ăâîșşțţ]|\\b(si|este|pentru|unde|care|vreau|caut|cauta|gasesc|gaseste|"
                    u"mai|bun[ae]?|cum|sunt|astea|pret|cumpar|niste|ce|imi|mi|asta|acestea)\\b",
                    re.I)


def tokens(s):
    return [t for t in _TOKEN_RE.findall(fold(s)) if t not in STOP and (len(t) > 1 or t.isdigit())]


def looks_romanian(text):
    t = text or ""
    if re.search(u"[ăâîșşțţĂÂÎȘŞȚŢ]", t):
        return True
    return len(_RO_RE.findall(fold(t))) >= 2


def shopping_intent(text):
    """True for buy / price / where-to-get questions (English and Romanian)."""
    return bool(_SHOP_RE.search(fold(text or "")))


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------
_TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|gclsrc|dclid|msclkid|mc_cid|mc_eid|_ga|_gl|yclid|"
                       r"ref_src|igshid|si|spm|srsltid)$", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)


def domain(url):
    """host without www. (and with :port when it is not the default one)"""
    try:
        u = urllib.parse.urlsplit(url)
        d = (u.hostname or "").lower()
        port = u.port
    except ValueError:
        return ""
    d = d[4:] if d.startswith("www.") else d
    if port and not (u.scheme == "http" and port == 80) and not (u.scheme == "https" and port == 443):
        d += ":%d" % port
    return d


def clean_url(url):
    """Drops tracking parameters and the #fragment."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    q = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(q), ""))


def url_key(url):
    u = urllib.parse.urlsplit(clean_url(url))
    q = "&".join(sorted(u.query.split("&"))) if u.query else ""
    return domain(url) + (u.path.rstrip("/") or "/") + ("?" + q if q else "")


def find_links(text, limit=None):
    """http(s) URLs pasted in a message, in order, without trailing punctuation."""
    limit = limit or MAX_LINKS
    out, seen = [], set()
    for m in _URL_RE.finditer(text or ""):
        u = m.group(0)
        while u and u[-1] in ".,;:!?)]}\u2026'\"":
            if u[-1] == ")" and u.count("(") > u.count(")") - 1:
                break
            u = u[:-1]
        try:
            p = urllib.parse.urlsplit(u)
        except ValueError:
            continue
        if p.scheme.lower() not in ("http", "https") or not p.hostname:
            continue
        k = url_key(u)
        if k not in seen:
            seen.add(k)
            out.append(u)
        if len(out) >= limit:
            break
    return out


def is_private_host(host):
    """True for localhost / private / link-local addresses (and names that resolve there)."""
    if not host:
        return True
    h = host.strip("[]").lower()
    if h in ("localhost", "localhost.localdomain") or h.endswith(".local") or h.endswith(".localhost"):
        return True
    try:
        addrs = [ipaddress.ip_address(h)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(h, None, 0, socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError, OSError):
            return False   # unresolvable: the fetch fails on its own
        addrs = []
        for info in infos:
            try:
                addrs.append(ipaddress.ip_address(info[4][0].split("%")[0]))
            except ValueError:
                pass
    for a in addrs:
        if a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast \
                or a.is_unspecified:
            return True
    return False


class BlockedURL(Exception):
    pass


class SearchError(Exception):
    pass


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urllib.parse.urlsplit(newurl)
        if p.scheme not in ("http", "https"):
            raise BlockedURL("redirect to %s" % p.scheme)
        if not ALLOW_PRIVATE and is_private_host(p.hostname):
            raise BlockedURL("redirect to a private address")
        return urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)


def _opener():
    op = getattr(_tls, "opener", None)
    if op is None:
        op = urllib.request.build_opener(_SafeRedirect())
        _tls.opener = op
    return op


def describe_net_error(e):
    reason = getattr(e, "reason", e)
    if isinstance(e, BlockedURL):
        return "blocked (%s)" % e
    if isinstance(reason, socket.gaierror):
        return "no internet (name lookup failed)"
    if isinstance(reason, socket.timeout) or "timed out" in str(reason):
        return "timed out"
    if isinstance(e, urllib.error.HTTPError):
        return "HTTP %d" % e.code
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    if isinstance(reason, OSError) and getattr(reason, "errno", None) in (101, 113, 51, 65):
        return "no internet (network unreachable)"
    return (str(reason)[:120] or e.__class__.__name__)


def _offline_error(e):
    return describe_net_error(e).startswith("no internet") or isinstance(
        getattr(e, "reason", None), (socket.gaierror, ConnectionRefusedError))


# ---------------------------------------------------------------------------
# 1. Query planning
# ---------------------------------------------------------------------------
PLAN_PROMPT = (
    "Task: plan a web search for the request below. Do not answer it yet.\n"
    "{photo}"
    "Write 1 to 3 short search queries (3-8 words each) that would find the best pages: use exact "
    "names, brands and model numbers, and words from the earlier messages when the request refers "
    "to them. Fix spelling mistakes. No filler words like \"search\", \"find\" or \"for me\". "
    "Write the queries in English, "
    "except one in the user's language when they want a local shop. Set \"shop\" to true if the user "
    "wants to buy something, compare prices or find a store.\n"
    "Request: {text}\n"
    "Reply with one line of JSON only, like: {shape}"
)
PLAN_SHAPE_PHOTO = '{"item": "<brand model type>", "queries": ["<query>", "<query>"], "shop": false}'
PLAN_SHAPE = '{"queries": ["<query>", "<query>"], "shop": false}'
PLAN_PHOTO = ("First, in \"item\", name the main thing in the attached photo: brand, model, type "
              "and colour; copy any brand or model text you can read on it.\n")


def plan_schema(photo):
    props = {}
    order = []
    if photo:
        props["item"] = {"type": "string", "maxLength": 100}
        order.append("item")
    props["queries"] = {"type": "array", "minItems": 1, "maxItems": MAX_QUERIES,
                        "items": {"type": "string", "minLength": 3, "maxLength": 80}}
    props["shop"] = {"type": "boolean"}
    order += ["queries", "shop"]
    return {"type": "object", "properties": props, "required": order, "additionalProperties": False}


def plan_text(text, photo):
    t = squash(text) or ("What is this, and where can I find it?" if photo else "")
    return PLAN_PROMPT.format(photo=PLAN_PHOTO if photo else "", text=cut(t, 600),
                              shape=PLAN_SHAPE_PHOTO if photo else PLAN_SHAPE)


def plan_messages(prefix, text, image=None, lead=""):
    """prefix: the chat's messages before the new one, exactly as the chat sends them (system
    + history), so the plan request extends what llama.cpp has cached. The answer request
    then extends the plan request (answer_messages): plan + its reply + the evidence. With
    a photo the new message is [image, text], so the photo is encoded once, for the plan.
    lead: e.g. the "(Now: ...)" line."""
    body = (lead + "\n" if lead else "") + plan_text(text, bool(image))
    if image:
        content = [{"type": "image_url", "image_url": {"url": image}}, {"type": "text", "text": body}]
    else:
        content = body
    return list(prefix or []) + [{"role": "user", "content": content}]


def plan_grammar(photo):
    """GBNF for the plan on one line, no optional whitespace: ~45 tokens instead of the ~75 a
    pretty-printed json_schema reply took on the Nano (where 1 token costs 0.3-0.8 s)."""
    q = r'"\"" s "\""'
    head = r'"{\"item\":\"" s "\",\"queries\":["' if photo else r'"{\"queries\":["'
    return ("root ::= %s %s ( \",\" %s ( \",\" %s )? )? \"],\\\"shop\\\":\" ( \"true\" | \"false\" ) \"}\"\n"
            "s ::= [^\"\\\\\\x00-\\x1F]{1,90}\n" % (head, q, q, q))


def plan_payload(model, messages, photo, max_tokens=None):
    """llama-server /v1/chat/completions request for the plan, constrained by a GBNF grammar
    (PLAN_CONSTRAINT "grammar"), by response_format json_schema ("json_schema") or by
    nothing but the prompt ("none"; parse_plan copes with loose output)."""
    p = {
        "model": model, "messages": messages, "stream": False, "max_tokens": max_tokens or PLAN_MAX_TOKENS,
        "temperature": 0.2, "top_p": 0.9, "cache_prompt": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if PLAN_CONSTRAINT == "grammar":
        p["grammar"] = plan_grammar(photo)
    elif PLAN_CONSTRAINT == "json_schema":
        p["response_format"] = {"type": "json_schema",
                                "json_schema": {"name": "search_plan", "schema": plan_schema(photo)}}
    return p


# Qwen3.5's template renders an earlier assistant turn without the empty think block it was
# generated after; nano_chat.py sends it back inside the content (see history_answer there)
# so the template reproduces the cached tokens. Same here for the plan reply.
EMPTY_THINK = "<think>\n\n</think>\n\n"


def plan_reply_message(raw, model):
    """The plan reply as an assistant message that re-renders to exactly the tokens the model
    generated (so the answer request EXTENDS the plan request in llama.cpp's cache)."""
    if (model or "").startswith("qwen3.5"):
        return {"role": "assistant", "content": EMPTY_THINK + raw, "reasoning_content": " "}
    return {"role": "assistant", "content": raw}


# Added after the question when a plan call ran: the model has just written a JSON plan and
# then sees the same request again, so small models (LFM2.5-VL 450M) repeated the plan
# instead of answering. Saying the search is over and naming the format fixes that.
ANSWER_AFTER_PLAN = ("(The search is done. Now answer my request in plain sentences, using the sources above. Do not write JSON.)")


# GBNF for the answer after a plan call: it may not start with "{", "[", a quote or a code fence. The
# instruction above was not enough for LFM2.5-VL 450M: having just written the JSON plan,
# it wrote it again as the "answer" (seen on the Nano 2GB). Leading whitespace is allowed
# because many tokens start with a space; everything after the first character is free.
ANSWER_GRAMMAR = (
    "root ::= ws first rest\n"
    "ws ::= [ \\t\\n]*\n"
    "first ::= [^{}\\x5b\\x5d`\"\\x00-\\x20]\n"
    "rest ::= [^\\x00]*\n"
)


def answer_messages(plan_msgs, raw, model, final_text):
    """The answer request after a plan call: plan request + plan reply + the evidence message.
    The models on the Nano are hybrid/recurrent (Qwen3.5 Gated DeltaNet, LFM2 conv), so
    llama.cpp can't roll its state back to where two prompts diverge, only extend it: a
    request that is the plan request plus more reuses everything (photo included)."""
    return list(plan_msgs) + [plan_reply_message(raw, model), {"role": "user", "content": final_text}]


def _json_object(raw):
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    i = raw.find("{")
    while i >= 0:
        depth, instr, esc = 0, False, False
        for j in range(i, len(raw)):
            c = raw[j]
            if instr:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    instr = False
            elif c == '"':
                instr = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(raw[i:j + 1])
                        if isinstance(obj, dict):
                            return obj
                    except ValueError:
                        pass
                    break
        i = raw.find("{", i + 1)
    return None


_LEAD_FILLER = re.compile(r"^(?:please\s+|pls\s+)?(?:search(?:\s+for)?|find|look\s+up|google|"
                          r"cauta|caută|gaseste|găsește)\s+", re.I)


def clean_query(q):
    if not isinstance(q, str):
        return ""
    q = squash(q.replace("\n", " ")).strip(" \"'`.,;:!?()[]{}")
    q = _LEAD_FILLER.sub("", q).strip()
    words = q.split()
    if len(words) > 10:
        q = " ".join(words[:10])
    if len(q) > 90:
        q = q[:90].rsplit(" ", 1)[0]
    if not re.search(r"\w", q, re.U) or len(q) < 2:
        return ""
    low = fold(q)
    if low in ("search query", "query", "queries", "search", "item", "photo", "image", "unknown", "n/a",
               "shop", "true", "false", "none", "null") or "<" in q or ">" in q:
        return ""
    if re.match(r"^[a-z]+(_[a-z]+)+$", low) or len(re.findall(r"[^\W_]", q, re.U)) < 3:
        return ""          # shop_type, item_name, "]" ...: JSON debris, not a query
    if re.match(r"^(query|brand|model)\s*\d*$", low):
        return ""
    return q


def _dedupe_queries(qs):
    out, seen = [], []
    for q in qs:
        q = clean_query(q)
        if not q:
            continue
        k = set(tokens(q)) or {fold(q)}
        if any(k == s or (k <= s and len(k) > 1) for s in seen):
            continue
        seen.append(k)
        out.append(q)
    return out[:MAX_QUERIES]


_MIXED_CASE = re.compile(r"^[a-z\u00e0-\u024f]+[A-Z]")     # eMAG, iPhone, reComputer


def _turns(history):
    """history items as (role, text): plain strings (role None) or (role, text) pairs."""
    out = []
    for h in history or []:
        role, t = (h[0], h[1]) if isinstance(h, (tuple, list)) and len(h) == 2 else (None, h)
        if isinstance(t, str) and t.strip():
            out.append((role, t))
    return out


def context_words(history, limit=3):
    """Salient words of the last turns to add to a query like "where can I buy these?":
    brands, model numbers, capitalised names, and words that recur across turns, at least
    once in the user's own words ("jetson" typed in lower case, then "Jetson Orin" in the
    answer). history: strings or (role, text) pairs, oldest first. An answer the user stopped
    ("(stopped)" at its end) is left out: it was often off track."""
    recent = [(r, t) for r, t in _turns(history)
              if not (r != "user" and t.rstrip().endswith("(stopped)"))][-4:]
    scores, shown, seen = {}, {}, {}
    for age, (role, h) in enumerate(reversed(recent)):
        h = re.sub(r"https?://\S+", " ", h)
        h = re.sub(r"\[photo\]", " ", h)
        for m in re.finditer(r"[A-Za-z\u00c0-\u024f0-9][\w\-\u00c0-\u024f]*", h):
            w = m.group(0)
            f = fold(w)
            if f in STOP or f in FILLER or f in INTENT_WORDS or f in ("nano", "user", "assistant") or len(f) < 2:
                continue
            prev = h[:m.start()].rstrip(" \t*_#>`\"'([")
            start = not prev or prev[-1] in ".!?:\n"
            weight = 0.0
            if re.search(r"\d", w) and re.search(r"[A-Za-z]", w):
                weight += 2.0        # model numbers: X5, G9, 27GL850
            if (w[:1].isupper() and not start) or _MIXED_CASE.search(w):
                weight += 1.5        # names, brands (eMAG, iPhone too)
            if w.isupper() and len(w) > 1:
                weight += 0.5
            if weight:
                scores[f] = scores.get(f, 0) + weight / (1 + age)
            if f not in shown or (w[:1].isupper() and not shown[f][:1].isupper()):
                shown[f] = w
            seen.setdefault(f, {})[age] = role
    for f, where in seen.items():
        # the topic: said in more than one turn, at least once by the user (or roles unknown)
        if len(where) > 1 and len(f) > 2 and not f.isdigit() and \
                any(r in ("user", None) for r in where.values()):
            scores[f] = scores.get(f, 0) + sum(1.0 / (1 + a) for a in where)
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    return [shown[f] for f, _ in ranked[:limit]]


def strip_filler(text):
    """The content words of a request: "can you search these skis online for me" -> "skis"."""
    t = re.sub(r"https?://\S+", " ", text or "")
    words = re.findall(r"[\w\-\u00c0-\u024f'\u2019.+#]+", t, re.U)
    keep = []
    for w in words:
        w = w.strip(".'\u2019")
        f = fold(w)
        if not f or f in FILLER or f in STOP or f in INTENT_WORDS:
            continue
        keep.append(w)
    return keep


def is_deictic(text):
    return any(fold(w) in DEICTIC for w in re.findall(r"[\w\u00c0-\u024f]+", text or "", re.U))


# A follow-up that leans on the conversation without a pronoun opens with a continuation word
# or a preposition, maybe after an "ok, so"/"thanks": "ok and on the second-hand market?",
# "okay, so in the second-hand market", "what about used ones?", "și pe eMAG?", "dar second
# hand?". Matched on fold()ed text, so "și" and "si" are the same.
_LEAD_INTERJ = (r"(?:ok(?:ay|ey|e)?|k|hm+|um+|uh+|ah+|oh+|well|so|alright|right|yeah|yep|yes|no|nope|"
                r"nice|cool|great|thanks|thank\s+you|thx|bine|deci|pai|aha|mersi|super|perfect)")
_LEAD_CONT = (r"(?:and|also|but|or|what\s+about|how\s+about|same\s+(?:for|with|but|in|on)|"
              r"in|on|at|for|from|with|without|under|over|near|via|"
              r"si|dar|iar|sau|ce\s+zici\s+de|cum\s+ramane\s+cu|pe|la|pentru|cu|din|fara|sub|peste|langa)")
_CONTINUATION_RE = re.compile(r"^[\W_]*(?:%s\b[\W_]*)*%s\b" % (_LEAD_INTERJ, _LEAD_CONT), re.U)


def is_continuation(text):
    """True when the message opens like a follow-up ("and ...", "ok, what about ...")."""
    return bool(_CONTINUATION_RE.match(fold(text or "")))


def leans_on_history(text):
    return is_deictic(text) or is_continuation(text)


def has_own_name(text):
    """Whether the message names something itself: a brand, place or model number ("Atomic
    G9", "OLX", "16gb", "under 300 euro"). One without could be a follow-up in any words."""
    t = re.sub(r"https?://\S+", " ", text or "")
    for m in re.finditer(r"[\w\-\u00c0-\u024f]+", t, re.U):
        w = m.group(0)
        f = fold(w)
        if f in STOP or f in FILLER or f in INTENT_WORDS:
            continue
        if re.search(r"\d", w) or _MIXED_CASE.search(w) or (w.isupper() and len(w) > 1):
            return True      # 16gb, eMAG, OLX
        prev = t[:m.start()].rstrip(" \t*_\"'([")
        if w[:1].isupper() and prev and prev[-1] not in ".!?:\n":
            return True
    return False


def fallback_queries(text, history=None, item=""):
    """Pure-code queries: the request without filler (+ the photo item from a plan) + words
    from the recent conversation when the request leans on it ("these", "it", "and ...")."""
    words = strip_filler(text)
    base = list(strip_filler(item)) if item else []
    for w in words:
        if fold(w) not in set(fold(b) for b in base):
            base.append(w)
    if history and (leans_on_history(text) or len(words) < 3):
        have = set(fold(w) for w in base)
        for w in context_words(history):
            if fold(w) not in have:
                base.append(w)
                have.add(fold(w))
    q1 = " ".join(base[:10]).strip()
    qs = [q1] if q1 else []
    if q1 and shopping_intent(text):
        qs.append(q1 + (" pret" if looks_romanian(text) else " price"))
    elif q1 and re.search(r"\b(best|vs|compare|which|recenzi|review|mai bun)", fold(text)):
        qs.append(q1 + " review")
    return _dedupe_queries(qs)


def needs_model_plan(text, photo, history=None):
    """Whether the planning call is worth its time (10-60 s text-only, minutes with a photo):
    a photo (only the model can see it), a request that leans on the conversation (a pronoun,
    an opening "and"/"in the", or a short one that names nothing itself), or a long chatty
    one. A keyword-like question with a name ("atomic redster g9 price") is searched with
    code-built queries."""
    if PLAN_POLICY == "always":
        return True
    if PLAN_POLICY == "never":
        return False
    if photo:
        return True
    content = strip_filler(text)
    if history and (leans_on_history(text) or len(content) < 2):
        return True
    if history and len(content) <= 6 and not has_own_name(text):
        return True      # "so in the second-hand market": only the model can tell a follow-up
    return len((text or "").split()) > 25


def _parts(toks):
    """tokens and their hyphen/dot parts: "second-hand" -> {"second-hand", "second", "hand"}"""
    out = set()
    for t in toks:
        out.add(t)
        out.update(x for x in re.split(r"[.\-]", t) if len(x) > 1 and x not in STOP)
    return out


def parse_plan(raw, text, history=None, photo=False):
    """Validates the model's JSON. Always returns a usable plan dict:
    {queries, item, shop, source: model|code, error}."""
    obj = _json_object(raw)
    item = ""
    shop = shopping_intent(text)
    err = None
    qs = []
    if obj is None:
        err = "plan was not JSON"
    else:
        item = cut(obj.get("item") or "", 100) if isinstance(obj.get("item"), str) else ""
        if fold(item) in ("unknown", "none", "n/a", "photo", "image", "nothing"):
            item = ""
        if obj.get("shop") is True:
            shop = True
        raw_qs = obj.get("queries")
        if isinstance(raw_qs, str):
            raw_qs = [raw_qs]
        qs = _dedupe_queries(raw_qs if isinstance(raw_qs, list) else [])
        if photo and item and qs:
            # the queries must be about the photo: if none mentions the item, add one that does
            it = set(t for t in tokens(" ".join(w for w in strip_filler(item)
                                                    if w[:1].isupper() or re.search(r"\d", w))))
            it = it or set(tokens(item))
            if it and not any(set(tokens(q)) & it for q in qs):
                qs = _dedupe_queries([" ".join(strip_filler(item)[:8])] + qs)
        # the model dropped what the user actually asked for ("boots" in "what boots go with
        # them?"): put the code query first
        own = _parts(tokens(" ".join(strip_filler(text))))
        if qs and len(own) >= 2 and not any(_parts(tokens(q)) & own for q in qs):
            fb = fallback_queries(text, history, item)
            if fb:
                qs = _dedupe_queries([fb[0]] + qs)
        if not qs:
            err = "plan had no usable queries"
    source = "model"
    if not qs:
        qs = fallback_queries(text, history, item)
        source = "code"
    return {"queries": qs, "item": item, "shop": shop, "source": source, "error": err,
            "ro": looks_romanian(text)}


def code_plan(text, history=None):
    return {"queries": fallback_queries(text, history), "item": "", "shop": shopping_intent(text),
            "source": "code", "error": None, "ro": looks_romanian(text)}


def http_llm(base_url, timeout=180, on_conn=None):
    """A minimal llm(payload) -> (text, info) for llama-server's /v1/chat/completions
    (non-streaming). on_conn(conn) lets the caller keep the connection to abort it on Stop."""
    u = urllib.parse.urlsplit(base_url.rstrip("/"))
    prefix = u.path.rstrip("/")
    if prefix.endswith("/v1"):
        prefix = prefix[:-3]

    def call(payload):
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=timeout)
        if on_conn:
            on_conn(conn)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            conn.request("POST", prefix + "/v1/chat/completions", body=body,
                         headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            raw = r.read()
            if r.status != 200:
                raise IOError("HTTP %d: %s" % (r.status, raw[:300].decode("utf-8", "replace")))
            obj = json.loads(raw.decode("utf-8"))
            ch = (obj.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            return msg.get("content") or "", {"timings": obj.get("timings") or {},
                                              "usage": obj.get("usage") or {},
                                              "finish": ch.get("finish_reason")}
        finally:
            if on_conn:
                on_conn(None)
            conn.close()
    return call


def plan_search(text, history=None, image=None, llm=None, model="", prefix=None, lead="",
                on_event=None, force=False, messages=None):
    """Plans the search. llm: function(payload) -> (text, info) or text; None = code only.
    history: recent message texts (for the code fallback); prefix: the chat's messages for
    the cache-friendly plan request (or messages: the whole request, built by the caller).
    Never raises; returns a plan dict (+ raw: the reply exactly as generated, ms, info)."""
    emit = on_event or (lambda e: None)
    t0 = _now()
    use_model = llm is not None and (force or needs_model_plan(text, bool(image), history))
    if not use_model:
        p = code_plan(text, history)
        p["ms"] = int((_now() - t0) * 1000)
        emit({"stage": "planned", "text": _planned_text(p), "queries": p["queries"], "item": "",
              "source": "code"})
        return p
    emit({"stage": "planning", "photo": bool(image),
          "text": "Looking at the photo to plan the search\u2026" if image else "Working out what to search for\u2026"})
    info = {}
    try:
        msgs = messages if messages is not None else plan_messages(prefix, text, image, lead)
        out = llm(plan_payload(model, msgs, bool(image)))
        raw, info = (out if isinstance(out, tuple) else (out, {}))
        p = parse_plan(raw, text, history, bool(image))
        p["raw"] = raw
    except Exception as e:
        p = code_plan(text, history)
        p["error"] = "plan call failed: %s" % (str(e)[:160] or e.__class__.__name__)
    p["ms"] = int((_now() - t0) * 1000)
    p["info"] = info
    emit({"stage": "planned", "text": _planned_text(p), "queries": p["queries"], "item": p["item"],
          "source": p["source"]})
    return p


def _planned_text(p):
    if not p["queries"]:
        return "Couldn't work out what to search for."
    s = "Searching: " + " \u00b7 ".join("\u201c%s\u201d" % q for q in p["queries"])
    return ("Photo: %s. " % p["item"] if p.get("item") else "") + s


# ---------------------------------------------------------------------------
# 2. Searching
# ---------------------------------------------------------------------------
def _ddg_url(href):
    href = unescape(href or "")
    if href.startswith("//"):
        href = "https:" + href
    u = urllib.parse.urlsplit(href)
    if (not u.netloc or u.netloc.endswith("duckduckgo.com")) and u.path.startswith("/l/"):
        return urllib.parse.parse_qs(u.query).get("uddg", [""])[0]
    if u.netloc.endswith("duckduckgo.com"):
        return ""     # ads (y.js) and internal links
    return href if u.scheme in ("http", "https") else ""


class _DDGParser(HTMLParser):
    """Results of html.duckduckgo.com (result__a / result__snippet; the lite page's
    result-link / result-snippet are understood too)."""
    TITLE = ("result__a", "result-link")
    SNIPPET = ("result__snippet", "result-snippet")

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.results = []
        self._field = None
        self._tag = None
        self._depth = 0
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if self._field:
            if tag == self._tag:
                self._depth += 1
            return
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "a" and any(c in cls for c in self.TITLE):
            self.results.append({"title": "", "url": _ddg_url(a.get("href") or ""), "snippet": ""})
            self._begin("title", tag)
        elif any(c in cls for c in self.SNIPPET) and self.results and not self.results[-1]["snippet"]:
            self._begin("snippet", tag)

    def _begin(self, field, tag):
        self._field, self._tag, self._depth, self._buf = field, tag, 0, []

    def handle_endtag(self, tag):
        if self._field and tag == self._tag:
            if self._depth:
                self._depth -= 1
                return
            self.results[-1][self._field] = squash("".join(self._buf))
            self._field = None

    def handle_data(self, data):
        if self._field:
            self._buf.append(data)


def _http_get(url, data=None, headers=None, timeout=None, limit=3000000):
    timeout = timeout or SEARCH_TIMEOUT
    h = {"User-Agent": UA, "Accept-Language": ACCEPT_LANGUAGE}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with _opener().open(req, timeout=timeout) as r:
        return r.status if hasattr(r, "status") else r.getcode(), r.read(limit)


def parse_ddg(page):
    p = _DDGParser()
    p.feed(page)
    p.close()
    out, seen = [], set()
    for r in p.results:
        if r["url"] and r["title"] and r["url"] not in seen:
            seen.add(r["url"])
            out.append(r)
    return out


def _refused(page):
    low = page.lower()
    return "anomaly" in low or "challenge" in low or "bots use duckduckgo" in low


def search_ddg(q, region="wt-wt"):
    url = DDG_HTML_URL
    data = urllib.parse.urlencode({"q": q, "kl": region}).encode("utf-8")
    status, raw = _http_get(url, data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": url})
    page = raw.decode("utf-8", "replace")
    out = parse_ddg(page)
    if not out and (status == 202 or _refused(page)):
        raise SearchError("DuckDuckGo refused the automated request")
    return out


def search_wikipedia(q, lang=None):
    params = urllib.parse.urlencode({
        "action": "query", "format": "json", "formatversion": "2", "generator": "search",
        "gsrsearch": q, "gsrlimit": "3", "prop": "extracts|info", "exintro": "1",
        "explaintext": "1", "exchars": "600", "exlimit": "3", "inprop": "url", "redirects": "1"})
    api = WIKI_API_URL % (lang or WIKI_LANG) if "%s" in WIKI_API_URL else WIKI_API_URL
    status, raw = _http_get(api + "?" + params,
                            headers={"User-Agent": "NanoChat/1.0 (private home assistant)"})
    pages = (json.loads(raw.decode("utf-8")).get("query") or {}).get("pages") or []
    pages.sort(key=lambda p: p.get("index", 99))
    return [{"title": p.get("title", ""), "url": p.get("fullurl", ""), "snippet": p.get("extract", "")}
            for p in pages if p.get("fullurl") and p.get("extract")]


def _run_threads(jobs, deadline, stop=None, stagger=0.0):
    """jobs: list of (key, fn). Runs each in a daemon thread (started `stagger` s apart),
    waits until all finish, the deadline passes or stop is set. Returns
    {key: ("ok", value) | ("err", exc)}; unfinished keys are missing (abandoned)."""
    results = {}
    lock = threading.Lock()
    done = threading.Event()
    pending = [len(jobs)]

    def run(key, fn, delay):
        if delay:
            time.sleep(delay)
        try:
            val = ("ok", fn())
        except Exception as e:
            val = ("err", e)
        with lock:
            results[key] = val
            pending[0] -= 1
            if pending[0] <= 0:
                done.set()

    if not jobs:
        return {}
    for i, (key, fn) in enumerate(jobs):
        t = threading.Thread(target=run, args=(key, fn, i * stagger), name="research-%s" % i)
        t.daemon = True
        t.start()
    while not done.is_set():
        left = deadline - _now()
        if left <= 0 or (stop is not None and stop.is_set()):
            break
        done.wait(min(0.2, left))
    with lock:
        return dict(results)


class _BingParser(HTMLParser):
    """Organic results of www.bing.com/search: <li class="b_algo"> <h2><a href> ... <p>."""

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.results = []
        self.li = 0            # depth inside the current b_algo <li>
        self.h2 = False        # inside the result's <h2> (the real title link)
        self.field = None
        self.buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "li":
            if self.li:
                self.li += 1
            elif "b_algo" in (a.get("class") or "").split():
                self.li = 1
                self.results.append({"title": "", "url": "", "snippet": ""})
            return
        if not self.li or self.field:
            return
        r = self.results[-1]
        if tag == "h2":
            self.h2 = True
        elif tag == "a" and a.get("href"):
            # Bing puts a site link first (favicon, site name, cite URL: "site.comhttps://...");
            # the title is the link inside <h2>
            if self.h2 and not r["title"]:
                url = _bing_url(a.get("href"))
                if url:
                    r["url"] = url
                self.field, self.buf = "title", []
            elif not r["url"]:
                r["url"] = _bing_url(a.get("href"))
        elif tag == "p" and not r["snippet"]:
            self.field, self.buf = "snippet", []

    def handle_endtag(self, tag):
        if self.field and ((self.field == "title" and tag == "a") or (self.field == "snippet" and tag == "p")):
            self.results[-1][self.field] = squash("".join(self.buf))
            self.field = None
        if tag == "h2":
            self.h2 = False
        if tag == "li" and self.li:
            self.li -= 1
            if not self.li:
                self.h2 = False

    def handle_data(self, data):
        if self.field:
            self.buf.append(data)


def _bing_url(href):
    """Bing wraps results in /ck/a?...&u=a1<base64url of the target>."""
    href = unescape(href or "")
    u = urllib.parse.urlsplit(href)
    if u.netloc.endswith("bing.com") and u.path.startswith("/ck/"):
        enc = urllib.parse.parse_qs(u.query).get("u", [""])[0]
        if enc.startswith("a1"):
            try:
                href = base64.urlsafe_b64decode(enc[2:] + "=" * (-len(enc[2:]) % 4)).decode("utf-8", "replace")
            except (ValueError, TypeError):
                return ""
        else:
            return ""
    p = urllib.parse.urlsplit(href)
    if p.scheme not in ("http", "https") or p.netloc.endswith("bing.com") or p.netloc.endswith("microsoft.com"):
        return ""
    return href


def search_bing(q, region="wt-wt"):
    params = {"q": q, "setlang": "ro" if region == "ro-ro" else "en"}
    if region == "ro-ro":
        params["cc"] = "RO"
    status, raw = _http_get(BING_URL + "?" + urllib.parse.urlencode(params), headers={
        "Accept": "text/html,application/xhtml+xml"})
    page = raw.decode("utf-8", "replace")
    p = _BingParser()
    p.feed(page)
    p.close()
    out, seen = [], set()
    for r in p.results:
        if r["url"] and r["title"] and r["url"] not in seen:
            seen.add(r["url"])
            out.append(r)
    if not out and ("captcha" in page.lower() or status == 202):
        raise SearchError("Bing refused the automated request")
    return out


# DuckDuckGo blocks an address that sends a burst of requests ("anomaly", HTTP 202), and
# the block lasts a while. So: queries go out ~1 s apart, the first refusal stops the rest
# (they go to the fallback engine instead), and for DDG_COOLDOWN seconds after a refusal
# only one query per message is sent to DuckDuckGo.
_ENGINE_LOCK = threading.Lock()
_DDG_BLOCKED = [0.0]


def ddg_cooling():
    with _ENGINE_LOCK:
        return _now() < _DDG_BLOCKED[0]


def _ddg_refused():
    with _ENGINE_LOCK:
        _DDG_BLOCKED[0] = _now() + DDG_COOLDOWN


def _ddg_ok():
    with _ENGINE_LOCK:
        _DDG_BLOCKED[0] = 0.0


def on_topic(results, q):
    """Drop results that mention none of the query's words (title, snippet or URL). Bing
    answers automated requests it distrusts with unrelated results (a query for a Jetson
    board got Kyoto travel pages and YouTube's home page); answering from those is worse
    than answering without the web. A query of only common words keeps everything."""
    terms = set(t for t in tokens(q) if t not in FILLER and t not in INTENT_WORDS and len(t) > 1)
    if not terms:
        return list(results)
    keep = []
    for r in results:
        hay = fold(" ".join((r.get("title") or "", r.get("snippet") or "", r.get("url") or "")))
        words = set(_TOKEN_RE.findall(hay))
        if terms & words or any(t in hay for t in terms if len(t) >= 4):
            keep.append(r)
    return keep


def search_all(queries, region_for=None, deadline=None, stop=None):
    """Runs the queries (DuckDuckGo first, Bing as the fallback, Wikipedia last), in
    parallel threads started DDG_STAGGER s apart. Returns (per_query, engine, errors, offline):
    per_query = {query index: [results]}; engine = the engine(s) that answered."""
    deadline = deadline or (_now() + SEARCH_BUDGET)
    refused = threading.Event()
    if ddg_cooling():
        refused.set()
    used = {}
    errors = []
    lock = threading.Lock()
    queries = list(queries)

    def one(i, q, reg):
        # the first query always tries DuckDuckGo (also while cooling down: it may be over);
        # the others only while nobody has been refused in this round
        errs, offline = [], 0
        engines = []
        if i == 0 or not refused.is_set():
            engines.append(("DuckDuckGo", search_ddg))
        engines.append(("Bing", search_bing))
        for name, fn in engines:
            if name == "DuckDuckGo" and i > 0 and refused.is_set():
                continue
            if _now() > deadline - 0.5 or (stop is not None and stop.is_set()):
                break
            try:
                res = fn(q, reg)
            except Exception as e:
                if isinstance(e, SearchError) and name == "DuckDuckGo":
                    refused.set()
                    _ddg_refused()
                errs.append("%s: %s" % (name, str(e) if isinstance(e, SearchError) else describe_net_error(e)))
                offline += 1 if _offline_error(e) else 0
                if offline and name == "DuckDuckGo" and "name lookup" in errs[-1]:
                    break      # no DNS: the next engine won't resolve either
                continue
            if name == "DuckDuckGo":
                _ddg_ok()
            got_n = len(res or [])
            res = on_topic(res or [], q)
            if got_n and not res:
                errs.append("%s: %d results, none about the query" % (name, got_n))
                continue
            if res:
                with lock:
                    used[name] = used.get(name, 0) + 1
                return res, errs, offline
            errs.append("%s: no results" % name)
        return [], errs, offline

    jobs = []
    for i, q in enumerate(queries):
        reg = region_for(q, i) if region_for else "wt-wt"
        jobs.append((i, (lambda i=i, q=q, reg=reg: one(i, q, reg))))
    got = _run_threads(jobs, deadline, stop, DDG_STAGGER)
    per, offline_n, attempts = {}, 0, 0
    for i in range(len(queries)):
        if i not in got:
            errors.append("search: timed out")
            continue
        kind, val = got[i]
        if kind != "ok":
            errors.append("search: %s" % describe_net_error(val))
            continue
        res, errs, off = val
        errors.extend(errs)
        offline_n += off
        attempts += len(errs) + (1 if res else 0)
        if res:
            per[i] = res
    if per:
        return per, " + ".join(sorted(used, key=lambda k: -used[k])), errors, False
    if stop is not None and stop.is_set():
        return {}, None, errors, False
    reached = attempts > offline_n
    if queries and _now() < deadline - 1:
        got = _run_threads([(0, lambda: search_wikipedia(queries[0]))], min(deadline, _now() + SEARCH_TIMEOUT), stop)
        if 0 not in got:
            errors.append("Wikipedia: timed out")
        else:
            kind, val = got[0]
            if kind == "ok" and val:
                return {0: val}, "Wikipedia", errors, False
            if kind == "ok":
                errors.append("Wikipedia: no results")
                reached = True
            else:
                errors.append("Wikipedia: %s" % describe_net_error(val))
                reached = reached or not _offline_error(val)
    return {}, None, errors, not reached


class BM25(object):
    def __init__(self, docs, k1=1.2, b=0.75):
        self.docs = [tokens(d) for d in docs]
        self.k1, self.b = k1, b
        n = len(self.docs) or 1
        self.avg = (sum(len(d) for d in self.docs) / float(n)) or 1.0
        df = {}
        for d in self.docs:
            for t in set(d):
                df[t] = df.get(t, 0) + 1
        self.idf = dict((t, math.log(1 + (n - c + 0.5) / (c + 0.5))) for t, c in df.items())

    def score(self, i, qterms):
        d = self.docs[i]
        if not d:
            return 0.0
        tf = {}
        for t in d:
            tf[t] = tf.get(t, 0) + 1
        s = 0.0
        for t, w in qterms.items():
            f = tf.get(t)
            if f:
                s += w * self.idf.get(t, 0) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(d) / self.avg))
        return s


def query_terms(question, queries=(), item=""):
    w = {}
    for t in tokens(question):
        w[t] = max(w.get(t, 0), 0.7)
    for q in queries:
        for t in tokens(q):
            w[t] = max(w.get(t, 0), 1.0)
    for t in tokens(item):
        w[t] = max(w.get(t, 0), 1.0)
    for t in list(w):
        if t in INTENT_WORDS:
            w[t] *= 0.3     # "price", "buy": rank by them a little, not mostly
    return w


def readable(url):
    d = domain(url)
    for u in UNREADABLE:
        if u.endswith("."):
            if d.startswith(u) or ("." + u) in d:
                return False
        elif d == u or d.endswith("." + u):
            return False
    path = urllib.parse.urlsplit(url).path.lower()
    return not re.search(r"\.(pdf|jpe?g|png|gif|webp|mp4|mp3|zip|docx?|xlsx?|pptx?)$", path)


def rank_results(per_query, question, queries, item="", shop=False):
    """Fuses the result lists: reciprocal rank fusion over the queries (agreement between
    queries is a strong signal) + BM25 of title/snippet/URL words against the question and
    queries + shopping/review boosts. Returns the merged list, best first, with domains
    kept diverse (the 2nd result of a domain is pushed down, a 3rd dropped)."""
    merged = {}
    for qi in sorted(per_query):
        for rank, r in enumerate(per_query[qi]):
            url = clean_url(r.get("url") or "")
            if not url:
                continue
            k = url_key(url)
            m = merged.get(k)
            if m is None:
                m = merged[k] = {"title": cut(r.get("title") or url, 120), "url": url, "domain": domain(url),
                                 "snippet": squash(r.get("snippet") or ""), "rrf": 0.0, "hits": 0, "best": rank}
            m["rrf"] += 1.0 / (8 + rank)
            m["hits"] += 1
            m["best"] = min(m["best"], rank)
            if len(squash(r.get("snippet") or "")) > len(m["snippet"]):
                m["snippet"] = squash(r.get("snippet"))
    items = list(merged.values())
    if not items:
        return []
    qt = query_terms(question, queries, item)
    bm = BM25(["%s %s %s" % (x["title"], x["snippet"], re.sub(r"[/_\-.?=&]+", " ", urllib.parse.urlsplit(x["url"]).path))
               for x in items])
    raw = [bm.score(i, qt) for i in range(len(items))]
    if sum(1 for v in raw if v > 0) >= 3:
        # results sharing no word with the question or queries (Bing's "Atomic Wallet" for
        # "atomic redster g9 skis") are noise once there are enough real matches
        keep = [i for i, v in enumerate(raw) if v > 0]
        items = [items[i] for i in keep]
        raw = [raw[i] for i in keep]
    top_bm = max(raw) or 1.0
    top_rrf = max(x["rrf"] for x in items) or 1.0
    for i, x in enumerate(items):
        s = x["rrf"] / top_rrf + 0.8 * raw[i] / top_bm
        hay = fold("%s %s %s" % (x["url"], x["title"], x["snippet"]))
        if shop:
            if any(h in hay for h in SHOP_HINTS) or PRICE_RE.search(x["snippet"]):
                s += 0.35
            if any(h in hay for h in REVIEW_HINTS):
                s += 0.15
        if not readable(x["url"]):
            s -= 0.25
        if x["domain"].endswith("wikipedia.org") and shop:
            s -= 0.2
        x["score"] = round(s, 4)
    items.sort(key=lambda x: (-x["score"], x["best"]))
    out, per_dom, later = [], {}, []
    for x in items:
        n = per_dom.get(x["domain"], 0)
        if n == 0:
            out.append(x)
        elif n == 1:
            later.append(x)
        per_dom[x["domain"]] = n + 1
    return out + later


# ---------------------------------------------------------------------------
# 3. Reading pages
# ---------------------------------------------------------------------------
_META_CHARSET = re.compile(br"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-:.]+)""", re.I)


def _norm_charset(cs):
    if not cs:
        return None
    cs = cs.strip().strip("\"'").lower()
    if cs in ("iso-8859-1", "latin-1", "latin1", "us-ascii", "ascii"):
        cs = "cp1252"          # what browsers do
    try:
        return codecs.lookup(cs).name
    except LookupError:
        return None


def decode_html(raw, header_charset=None):
    """bytes -> str: BOM, then the HTTP charset, then <meta charset>, then UTF-8, then cp1252."""
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8", "replace"), "utf-8"
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return raw.decode("utf-16", "replace"), "utf-16"
    cs = _norm_charset(header_charset)
    if cs:
        return raw.decode(cs, "replace"), cs
    m = _META_CHARSET.search(raw[:8192])
    cs = _norm_charset(m.group(1).decode("ascii", "ignore")) if m else None
    if cs and not cs.startswith("utf-16"):
        return raw.decode(cs, "replace"), cs
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as e:
        if e.start > len(raw) - 4:             # cut in the middle of a character by the size cap
            return raw.decode("utf-8", "replace"), "utf-8"
        return raw.decode("cp1252", "replace"), "cp1252"


def fetch_page(url, timeout=None, max_bytes=None, deadline=None, stop=None):
    """GET a page. Returns {url, final, ok, html, charset, bytes, ctype, error, ms}."""
    timeout = timeout or FETCH_TIMEOUT
    max_bytes = max_bytes or FETCH_MAX_BYTES
    t0 = _now()
    out = {"url": url, "final": url, "ok": False, "html": "", "charset": None, "bytes": 0,
           "ctype": "", "error": None, "ms": 0, "truncated": False}
    end = min(deadline or (t0 + timeout), t0 + timeout)
    try:
        p = urllib.parse.urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            raise BlockedURL("not an http(s) link")
        if not ALLOW_PRIVATE and is_private_host(p.hostname):
            raise BlockedURL("private address")
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept-Language": ACCEPT_LANGUAGE, "Accept-Encoding": "gzip",
            "Accept": "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.8,*/*;q=0.5"})
        with _opener().open(req, timeout=max(1.0, end - _now())) as r:
            out["final"] = r.geturl()
            ctype = (r.headers.get("Content-Type") or "").lower()
            out["ctype"] = ctype.split(";")[0].strip()
            if out["ctype"] and not (out["ctype"] in ("text/html", "application/xhtml+xml", "text/plain")
                                     or out["ctype"].endswith("+xml") and "html" in out["ctype"]):
                raise ValueError("not a web page (%s)" % out["ctype"])
            gz = "gzip" in (r.headers.get("Content-Encoding") or "").lower()
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS) if gz else None
            chunks, size = [], 0
            while size < max_bytes:
                if _now() > end:
                    out["truncated"] = True
                    if size < 2000:
                        raise socket.timeout("timed out")
                    break
                if stop is not None and stop.is_set():
                    raise IOError("stopped")
                data = r.read(16384)
                if not data:
                    break
                if dec is not None:
                    data = dec.decompress(data, max_bytes - size)
                chunks.append(data)
                size += len(data)
            if size >= max_bytes:
                out["truncated"] = True
            raw = b"".join(chunks)[:max_bytes]
            m = re.search(r"charset=([^\s;]+)", ctype)
            html, cs = decode_html(raw, m.group(1) if m else None)
            if not out["ctype"]:
                head = html[:1000].lower()
                if "<html" not in head and "<!doctype html" not in head and "<body" not in head:
                    raise ValueError("not a web page")
            out.update(ok=True, html=html, charset=cs, bytes=len(raw))
    except Exception as e:
        out["error"] = str(e) if isinstance(e, ValueError) else describe_net_error(e)
    out["ms"] = int((_now() - t0) * 1000)
    return out


VOID = set("area base br col embed hr img input link meta param source track wbr".split())
SKIP_TAGS = set("script style noscript svg template iframe nav footer aside form button select "
                "option canvas video audio object embed map dialog".split())
HARD_SKIP = set("script style noscript svg template".split())
BLOCK_TAGS = set("p div section article main li ul ol h1 h2 h3 h4 h5 h6 tr table br dd dt dl "
                 "blockquote pre figcaption hr td th header summary details caption address".split())
_BAD_ATTR = re.compile(r"cookie|consent|gdpr|onetrust|didomi|cmp-|banner|newsletter|popup|modal|"
                       r"subscribe|breadcrumb|(?:^|[\s_-])nav(?:$|[\s_-])|navbar|menu|sidebar|"
                       r"footer|share|social|advert|(?:^|[\s_-])ads?(?:$|[\s_-])|promo|signup|"
                       r"login|skip-link|visually-hidden|sr-only|related-posts|comments?-form", re.I)


class _Extractor(HTMLParser):
    """Main text of a page as blocks, plus title/meta/JSON-LD. strict=False skips only
    script/style-like tags (used when the strict pass found almost nothing)."""

    def __init__(self, strict=True):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.strict = strict
        self.blocks = []          # [text, link_chars, heading]
        self.buf, self.link_chars, self.in_a, self.heading = [], 0, 0, False
        self.skip_tag, self.skip_depth = None, 0
        self.title, self.in_title = "", False
        self.meta = {}
        self.ld, self.in_ld, self.ld_buf = [], False, []
        self.itemprops = {}
        self.article = 0

    def _skip_this(self, tag, a):
        if tag in HARD_SKIP:
            return True
        if not self.strict:
            return False
        if tag == "header" and self.article:
            return False
        if tag in SKIP_TAGS or tag == "header":
            return True
        if a.get("hidden") is not None or a.get("aria-hidden") == "true":
            return True
        if re.search(r"display\s*:\s*none", a.get("style") or ""):
            return True
        role = (a.get("role") or "").lower()
        if role in ("navigation", "banner", "contentinfo", "dialog", "alertdialog", "menu", "search"):
            return True
        if tag in ("div", "section", "ul", "span", "p", "table", "aside"):
            attrs = "%s %s" % (a.get("id") or "", a.get("class") or "")
            if attrs.strip() and _BAD_ATTR.search(attrs) and not re.search(r"product|price|content|article|main|post", attrs, re.I):
                return True
        return False

    def handle_starttag(self, tag, attrs):
        a = dict((k, v if v is not None else "") for k, v in attrs)
        if tag == "meta":
            k = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if k and a.get("content"):
                self.meta.setdefault(k, a.get("content"))
            return
        ip = a.get("itemprop")
        if ip in ("price", "pricecurrency", "priceCurrency", "lowPrice") and a.get("content"):
            self.itemprops.setdefault(ip.lower(), a.get("content"))
        if self.skip_tag:
            if tag == self.skip_tag and tag not in VOID:
                self.skip_depth += 1
            return
        if tag == "script" and "ld+json" in (a.get("type") or "").lower():
            self.in_ld, self.ld_buf = True, []
            self.skip_tag, self.skip_depth = "script", 0
            return
        if tag == "title" and not self.title:
            self.in_title = True
            return
        if tag not in VOID and self._skip_this(tag, a):
            self.skip_tag, self.skip_depth = tag, 0
            return
        if tag in ("article", "main"):
            self.article += 1
        if tag in BLOCK_TAGS:
            self._flush()
            if tag in ("h1", "h2", "h3", "h4"):
                self.heading = True
        if tag == "a":
            self.in_a += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skip_tag:
            if tag == self.skip_tag:
                if self.skip_depth:
                    self.skip_depth -= 1
                else:
                    if self.in_ld:
                        self.ld.append("".join(self.ld_buf))
                        self.in_ld = False
                    self.skip_tag = None
            return
        if tag == "title":
            self.in_title = False
            return
        if tag in ("article", "main") and self.article:
            self.article -= 1
        if tag == "a" and self.in_a:
            self.in_a -= 1
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_data(self, data):
        if self.in_ld:
            self.ld_buf.append(data)
            return
        if self.in_title:
            self.title += data
            return
        if self.skip_tag:
            return
        self.buf.append(data)
        if self.in_a:
            self.link_chars += len(data.strip())

    def _flush(self):
        t = squash("".join(self.buf))
        if t:
            self.blocks.append([t, self.link_chars, self.heading])
        self.buf, self.link_chars, self.heading = [], 0, False

    def close(self):
        try:
            HTMLParser.close(self)
        except Exception:
            pass
        self._flush()


def _walk_ld(obj, found, depth=0):
    if depth > 6:
        return
    if isinstance(obj, list):
        for x in obj:
            _walk_ld(x, found, depth + 1)
    elif isinstance(obj, dict):
        t = obj.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(isinstance(x, str) and x.lower() in ("product", "productgroup", "offer", "aggregateoffer",
                                                    "individualproduct", "vehicle") for x in types):
            found.append(obj)
        for k in ("@graph", "mainEntity", "itemListElement", "item", "hasVariant"):
            if k in obj:
                _walk_ld(obj[k], found, depth + 1)


def _ld_products(scripts):
    prods = []
    for s in scripts[:8]:
        s = s.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            try:
                obj = json.loads(re.sub(r",\s*([}\]])", r"\1", s.replace("\n", " ")))
            except ValueError:
                continue
        found = []
        _walk_ld(obj, found)
        for p in found:
            prods.append(p)
    return prods


def _fmt_amount(v):
    try:
        f = float(str(v).replace(",", "."))
    except ValueError:
        return str(v)
    return ("%.2f" % f).rstrip("0").rstrip(".") if f != int(f) else "{:,}".format(int(f))


def product_facts(prods):
    """[(text, price_str)] from JSON-LD Product / Offer objects."""
    out = []
    for p in prods[:3]:
        name = p.get("name") if isinstance(p.get("name"), str) else ""
        brand = p.get("brand")
        if isinstance(brand, dict):
            brand = brand.get("name")
        brand = brand if isinstance(brand, str) else ""
        offers = p.get("offers") if p.get("offers") is not None else (p if "price" in p or "lowPrice" in p else None)
        if isinstance(offers, list):
            offers = offers[0] if offers else None
        price = None
        avail = ""
        if isinstance(offers, dict):
            amt = offers.get("price") if offers.get("price") not in (None, "") else offers.get("lowPrice")
            if isinstance(offers.get("priceSpecification"), dict) and amt in (None, ""):
                amt = offers["priceSpecification"].get("price")
            cur = offers.get("priceCurrency") or ""
            if amt not in (None, "") and str(amt).strip() not in ("0", "0.0", "0.00"):
                price = ("%s %s" % (_fmt_amount(amt), cur)).strip()
                hi = offers.get("highPrice")
                if hi not in (None, "") and offers.get("lowPrice") not in (None, ""):
                    price = "%s\u2013%s %s" % (_fmt_amount(offers.get("lowPrice")), _fmt_amount(hi), cur)
            av = offers.get("availability")
            if isinstance(av, str):
                avail = av.rstrip("/").rsplit("/", 1)[-1]
        rating = p.get("aggregateRating")
        rtxt = ""
        if isinstance(rating, dict) and rating.get("ratingValue"):
            rtxt = "rating %s/%s" % (rating.get("ratingValue"), rating.get("bestRating") or 5)
            if rating.get("reviewCount") or rating.get("ratingCount"):
                rtxt += " (%s reviews)" % (rating.get("reviewCount") or rating.get("ratingCount"))
        bits = [b for b in (cut(name, 90), ("brand " + brand) if brand and fold(brand) not in fold(name) else "",
                            price or "", avail, rtxt) if b]
        if name or price:
            out.append(("Product: " + " \u00b7 ".join(bits), price))
    return out


_CUR = (u"US\\$|C\\$|A\\$|\u20ac|\\$|\u00a3|\u00a5|\u20b9|z\u0142|K\u010d|lei|Lei|LEI|RON|EUR|USD|GBP|"
        u"CHF|PLN|HUF|CZK|SEK|NOK|DKK|CAD|AUD|Ft|kr")
_NUM = u"\\d{1,3}(?:[.,\u00a0\u202f ]\\d{3})+(?:[.,]\\d{1,2})?|\\d+(?:[.,]\\d{1,2})?"
PRICE_RE = re.compile(u"(?:(?<![\\w])(%s)\\s?(%s)(?![\\d])|(?<![\\w.,])(%s)\\s?(%s)(?![\\w]))" % (
    _CUR, _NUM, _NUM, _CUR))


def _price_value(num):
    n = num.replace(u"\u00a0", "").replace(u"\u202f", "").replace(" ", "")
    m = re.match(r"^(.*?)[.,](\d{1,2})$", n)
    if m:
        n = re.sub(r"[.,]", "", m.group(1)) + "." + m.group(2)
    else:
        n = re.sub(r"[.,]", "", n)
    try:
        return float(n)
    except ValueError:
        return None


def price_amount(s):
    """3499.99 from "3.499,99 lei" or "3499.99 RON" (None if there is no number)."""
    m = re.search(_NUM, s or "")
    return round(_price_value(m.group(0)), 2) if m and _price_value(m.group(0)) is not None else None


def find_prices(text, limit=4):
    """["1.299,99 lei", "$349"] as written, deduplicated, plausible values only."""
    out, seen = [], set()
    for m in PRICE_RE.finditer(text or ""):
        cur = m.group(1) or m.group(4)
        num = m.group(2) or m.group(3)
        v = _price_value(num)
        if v is None or v <= 0 or v > 5000000:
            continue
        if cur in ("kr", "Ft") and v < 10:
            continue
        s = squash(m.group(0))
        k = (round(v, 2), fold(cur).replace("$", "usd"))
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def extract(html, url=""):
    """Page -> {title, description, blocks: [text], facts: [str], prices: [str], words}."""
    ex = _Extractor(strict=True)
    try:
        ex.feed(html)
    except Exception:
        pass
    ex.close()
    blocks = ex.blocks
    if sum(len(b[0]) for b in blocks) < 300:
        ex2 = _Extractor(strict=False)
        try:
            ex2.feed(html)
        except Exception:
            pass
        ex2.close()
        if sum(len(b[0]) for b in ex2.blocks) > sum(len(b[0]) for b in blocks):
            blocks = ex2.blocks
            ex.ld = ex.ld or ex2.ld
    meta = ex.meta
    title = squash(meta.get("og:title") or ex.title or "")
    desc = squash(meta.get("og:description") or meta.get("description") or "")
    kept, seen = [], set()
    for text, links, heading in blocks:
        if len(text) < 25 and not heading and not PRICE_RE.search(text):
            continue
        if links > 0.6 * len(text) and len(text) < 400:
            continue                      # menus, tag clouds, "related" link lists
        low = fold(text)
        if re.search(r"\b(accept(?:a|ati)?|cookie|consimt|privacy policy|toate drepturile|all rights reserved)\b", low) \
                and len(text) < 300:
            continue
        k = low[:200]
        if k in seen:
            continue
        seen.add(k)
        kept.append((text, heading))
    facts, prices = [], []
    for fact, price in product_facts(_ld_products(ex.ld)):
        facts.append(fact)
        if price:
            prices.append(price)
    amt = meta.get("product:price:amount") or meta.get("og:price:amount") or ex.itemprops.get("price")
    cur = meta.get("product:price:currency") or meta.get("og:price:currency") or ex.itemprops.get("pricecurrency") or ""
    if amt and not prices:
        prices.append(("%s %s" % (_fmt_amount(amt), cur)).strip())
    return {"title": title, "description": desc, "blocks": kept, "facts": facts, "prices": prices,
            "words": sum(len(t.split()) for t, _ in kept)}


def _sentences(text, limit):
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\u00c0-\u024f\"'(])", text)
    out, cur = [], ""
    for s in parts:
        while len(s) > limit:
            out.append(s[:limit].rsplit(" ", 1)[0])
            s = s[len(out[-1]):].strip()
        if cur and len(cur) + 1 + len(s) > limit:
            out.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        out.append(cur)
    return out


def passages(page, limit=None):
    """Blocks -> passages of up to ~limit chars (short neighbours merged, long ones split)."""
    limit = limit or PASSAGE_CHARS
    out, cur = [], ""
    for text, heading in page["blocks"]:
        if heading:
            if cur:
                out.append(cur)
            cur = text if len(text) < 140 else ""
            if len(text) >= 140:
                out.extend(_sentences(text, limit))
            continue
        if len(text) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.extend(_sentences(text, limit))
        elif cur and len(cur) + 1 + len(text) > limit:
            out.append(cur)
            cur = text
        else:
            cur = (cur + " \u2014 " + text if cur and not cur.endswith((".", ":", "!", "?")) else (cur + " " + text)).strip()
    if cur:
        out.append(cur)
    return [p for p in out if len(p) >= 30 or PRICE_RE.search(p)]


def select_passages(pages, qterms, shop=False, lead=False):
    """Scores every passage of every page (BM25 with IDF over all pages) and returns, per
    page, its passages sorted best first: [(score, index, text)]. lead=True (a pasted link
    with no real question): the opening passages win."""
    allp, owner = [], []
    for pi, pg in enumerate(pages):
        for k, p in enumerate(pg["passages"]):
            allp.append(p)
            owner.append((pi, k))
    out = [[] for _ in pages]
    if not allp:
        return out
    bm = BM25(allp)
    for i, p in enumerate(allp):
        pi, k = owner[i]
        s = bm.score(i, qterms) if qterms else 0.0
        if lead or not qterms:
            s += 2.0 / (1 + k)
        else:
            s += 0.3 / (1 + k / 5.0)
        if shop and PRICE_RE.search(p):
            s += 0.8
        if len(p) < 60:
            s *= 0.6
        out[pi].append((s, k, p))
    for lst in out:
        lst.sort(key=lambda x: -x[0])
    return out


def _read_page(c, r):
    """One fetched candidate (r: None = timed out, ("err", exc) or ("ok", fetch_page result))
    as a page dict."""
    pg = {"url": c["url"], "title": c.get("title") or "", "domain": c.get("domain") or domain(c["url"]),
          "snippet": c.get("snippet") or "", "ok": False, "error": None, "prices": [], "facts": [],
          "passages": [], "ms": None, "link": c.get("link", False)}
    if r is None:
        pg["error"] = "timed out"
    elif r[0] == "err":
        pg["error"] = describe_net_error(r[1])
    elif not r[1]["ok"]:
        pg["error"] = r[1]["error"]
        pg["ms"] = r[1]["ms"]
    else:
        f = r[1]
        pg["ms"] = f["ms"]
        try:
            ex = extract(f["html"], f["final"])
        except Exception as e:      # a parser crash on one page must not end the research
            ex = None
            pg["error"] = "could not read the page (%s)" % e.__class__.__name__
        if ex is not None:
            if ex["title"] and (not pg["title"] or pg["link"]):
                pg["title"] = cut(ex["title"], 120)
            if f["final"] and f["final"] != c["url"]:
                pg["final"] = f["final"]
            pg["passages"] = passages(ex)
            if ex["description"] and len(ex["description"]) > 40:
                pg["passages"].insert(0, cut(ex["description"], PASSAGE_CHARS))
            pg["facts"] = ex["facts"]
            prices = list(ex["prices"])
            have = set(price_amount(x) for x in prices)
            for p in find_prices(" ".join(t for t, _ in ex["blocks"][:60]), 6):
                if len(prices) >= 4:
                    break
                v = price_amount(p)
                if p not in prices and v not in have:
                    prices.append(p)
                    have.add(v)
            pg["prices"] = prices
            pg["ok"] = bool(pg["passages"] or pg["facts"])
            if not pg["ok"]:
                pg["error"] = "no readable text (needs JavaScript?)"
    return pg


def read_pages(cands, qterms, shop, deadline, stop=None, emit=None, lead=False):
    """Fetches cands (ranked results) in parallel, extracts and scores. Returns pages:
    [{n?, url, title, domain, ok, error, prices, facts, passages, scored, snippet}] in
    cands order. Each page is reported (a "page" event) as soon as it is read, so the
    progress line shows the fast sites done while a slow one is still loading."""
    emit = emit or (lambda e: None)
    done, lock, closed = {}, threading.Lock(), []

    def report(pg):
        emit({"stage": "page", "domain": pg["domain"], "url": pg["url"], "ok": pg["ok"],
              "error": pg["error"], "ms": pg["ms"]})

    def job(i, c):
        try:
            r = ("ok", fetch_page(c["url"], deadline=deadline, stop=stop))
        except Exception as e:
            r = ("err", e)
        pg = _read_page(c, r)
        with lock:                  # a page that finishes after the deadline is dropped
            if closed:
                return pg
            done[i] = pg
            report(pg)
        return pg

    jobs = [(i, (lambda i=i, c=c: job(i, c))) for i, c in enumerate(cands)]
    _run_threads(jobs, deadline, stop)
    with lock:
        closed.append(True)
        late = [i for i in range(len(cands)) if i not in done]
    for i in late:              # still loading at the deadline (or stopped)
        done[i] = _read_page(cands[i], None)
        report(done[i])
    pages = [done[i] for i in range(len(cands))]
    scored = select_passages(pages, qterms, shop, lead)
    for pg, sc in zip(pages, scored):
        pg["scored"] = sc
    return pages


# ---------------------------------------------------------------------------
# 4. Evidence block
# ---------------------------------------------------------------------------
ANSWER_RULES = (
    "Answer from these sources and cite them like [1]. Only use facts, models and prices that "
    "appear in them. If they don't answer the question, say so plainly."
)
ANSWER_RULES_SHOP = (
    "Recommend the best options you found: name each one, give its price and link when a source "
    "shows them, and cite like [1]. Only use models, prices and facts that appear in the sources. "
    "If the evidence is weak or doesn't match, say so plainly."
)
ANSWER_RULES_LINK = (
    "Answer from the linked page(s) above and cite like [1]. If the page could not be read, say so."
)


def _url_for_prompt(url, limit=140):
    u = clean_url(url)
    return u if len(u) <= limit else ""


def build_evidence(pages, extra=None, budget=None, shop=False, item="", queries=(),
                   engine=None, kind="search", question=""):
    """The numbered evidence block for the answering model, within `budget` tokens.
    pages: read pages (best first); extra: search results that were not read (snippet only).
    Returns (text, sources) where sources are what the UI shows ([n] = index + 1)."""
    extra = extra or []
    rules = ANSWER_RULES_LINK if kind == "links" else (ANSWER_RULES_SHOP if shop else ANSWER_RULES)
    if kind == "links":
        head = "Linked page%s (fetched just now):" % ("s" if len(pages) > 1 else "")
    else:
        head = "Web search results (%s) for: %s" % (engine or "web", " | ".join(queries) or cut(question, 80))
        if item:
            head = "The photo shows: %s.\n%s" % (item, head)
    budget = max(120, int(budget or EVIDENCE_TOKENS))
    used = est_tokens(head) + est_tokens(rules) + 4
    lines_by_src = []
    sources = []
    ok_pages = [p for p in pages if p["ok"]]
    failed = [p for p in pages if not p["ok"]]
    # snippet-only candidates: unread search results, then pages that failed to load
    snip = [dict(x, read=False) for x in extra] + [
        {"url": p["url"], "title": p["title"], "domain": p["domain"], "snippet": p["snippet"], "read": False,
         "link": p.get("link")} for p in failed if p["snippet"] or p.get("link")]
    # headers first (so every read page gets a number and a price), then passages by share
    blocks = []
    for p in ok_pages[:MAX_SOURCES]:
        n = len(blocks) + 1
        url = _url_for_prompt(p.get("final") or p["url"])
        hdr = "[%d] %s \u00b7 %s%s" % (n, cut(p["title"] or p["domain"], 90), p["domain"], (" \u00b7 " + url) if url else "")
        lines = [hdr]
        if p["facts"]:
            lines.append(cut(p["facts"][0], 200))
        if p["prices"] and not (p["facts"] and p["prices"][0] in p["facts"][0]):
            lines.append("Prices seen: " + ", ".join(p["prices"][:3]))
        elif len(p["prices"]) > 1:
            lines.append("Prices seen: " + ", ".join(p["prices"][:3]))
        blocks.append({"page": p, "lines": lines, "n": n})
        used += est_tokens("\n".join(lines)) + 1
        sources.append({"n": n, "title": p["title"] or p["domain"], "url": p.get("final") or p["url"],
                        "domain": p["domain"], "read": True,
                        "price": p["prices"][0] if p["prices"] else None, "link": bool(p.get("link"))})
    # reserve room for a couple of snippet lines when pages were read, all of it otherwise
    snip_take = []
    room_for_snips = 0
    if snip and len(blocks) < MAX_SOURCES:
        take = snip[:max(0, MAX_SOURCES - len(blocks))][: (2 if blocks else MAX_SOURCES)]
        for s in take:
            line_cost = est_tokens(s["title"] + s["domain"] + (s["url"] if len(s["url"]) <= 140 else "") +
                                   cut(s["snippet"], 170 if blocks else 260)) + 8
            room_for_snips += line_cost
            snip_take.append(s)
    room = budget - used - room_for_snips
    weights = [1.0, 0.8, 0.65, 0.5, 0.45, 0.4][:len(blocks)]
    if blocks and room > 0:
        total_w = sum(weights)
        carry = 0.0
        for b, w in zip(blocks, weights):
            share = room * w / total_w + carry
            spent = 0
            picked = []
            for s, k, text in b["page"]["scored"]:
                if len(picked) >= 4:
                    break
                t = "- " + text
                c = est_tokens(t) + 1
                if spent + c > share:
                    # a shortened passage still beats nothing for the first one
                    if not picked and share - spent > 40:
                        t = "- " + cut(text, int((share - spent - 2) * CHARS_PER_TOKEN))
                        c = est_tokens(t) + 1
                        picked.append((k, t))
                        spent += c
                    continue
                picked.append((k, t))
                spent += c
            picked.sort()
            b["lines"].extend(t for _, t in picked)
            carry = max(0.0, share - spent)
            used += spent
    for b in blocks:
        lines_by_src.append(list(b["lines"]))
    # snippet-only sources
    left = budget - used - 2
    for s in snip_take:
        n = len(sources) + 1
        url = _url_for_prompt(s["url"])
        line = "[%d] %s \u00b7 %s%s" % (n, cut(s["title"] or s["domain"], 90), s["domain"], (" \u00b7 " + url) if url else "")
        sn = cut(s["snippet"], 170 if blocks else 260)
        if s.get("link") and not sn:
            sn = "(the page could not be read)"
        full = line + ("\nSearch snippet: " + sn if sn else "")
        c = est_tokens(full) + 1
        if c > left:
            if est_tokens(line) + 1 <= left and not blocks:
                full, c = line, est_tokens(line) + 1
            else:
                break
        lines_by_src.append(full.split("\n"))
        left -= c
        used += c
        price = find_prices(s["snippet"], 1)
        sources.append({"n": n, "title": s["title"] or s["domain"], "url": s["url"], "domain": s["domain"],
                        "read": False, "price": price[0] if price else None, "link": bool(s.get("link"))})
    if not lines_by_src:
        return "", []
    def render():
        return head + "\n" + "\n".join("\n".join(ls) for ls in lines_by_src) + "\n" + rules

    # final guard (the estimates above are per piece): drop passages from the end, then
    # whole sources from the end (numbers stay 1..n), until it fits
    text = render()
    while est_tokens(text) > budget:
        done = False
        for ls in reversed(lines_by_src):
            if len(ls) > 1 and ls[-1].startswith("- "):
                ls.pop()
                done = True
                break
        if not done:
            if len(lines_by_src) > 1:
                lines_by_src.pop()
                sources.pop()
            elif len(lines_by_src[0]) > 1:
                lines_by_src[0].pop()
            else:
                break
        text = render()
    return text, sources


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def _result(**kw):
    r = {"mode": "none", "evidence": "", "tokens": 0, "sources": [], "queries": [], "engine": None,
         "error": None, "offline": False, "stopped": False, "item": "", "shop": False,
         "pages": {"tried": 0, "ok": 0, "failed": []}, "timings": {}, "notice": None}
    r.update(kw)
    return r


def research(question, plan, on_event=None, stop=None, budget_tokens=None,
             total_budget=None, links=None, pages_to_read=None):
    """Search + read + evidence for a planned question. links: pasted URLs read first (they
    become [1], [2], ...). Returns a result dict (mode pages | snippets | none; see _result)."""
    emit = on_event or (lambda e: None)
    t0 = _now()
    deadline = t0 + (total_budget or TOTAL_BUDGET)
    queries = list(plan.get("queries") or [])
    shop = bool(plan.get("shop"))
    item = plan.get("item") or ""
    res = _result(queries=queries, shop=shop, item=item)
    if not queries and not links:
        res["error"] = "nothing to search for"
        res["notice"] = "Couldn't work out what to search for."
        return res
    ro = plan.get("ro", looks_romanian(question))

    def region_for(q, i):
        # a Romanian shopper gets one query with Romanian results (shops, lei prices)
        if shop and ro and (i == len(queries) - 1 or looks_romanian(q)):
            return "ro-ro"
        return "wt-wt"

    ranked = []
    if queries:
        emit({"stage": "searching", "queries": queries,
              "text": "Searching: " + " \u00b7 ".join("\u201c%s\u201d" % q for q in queries)})
        per, engine, errors, offline = search_all(queries, region_for,
                                                  deadline=min(deadline, _now() + SEARCH_BUDGET), stop=stop)
        res["timings"]["search"] = int((_now() - t0) * 1000)
        res["engine"] = engine
        if stop is not None and stop.is_set():
            res["stopped"] = True
            return res
        ranked = rank_results(per, question, queries, item, shop)
        if errors and not ranked:
            res["error"] = "; ".join(errors)
            res["offline"] = offline
        emit({"stage": "found", "engine": engine, "count": len(ranked),
              "text": ("Found %d results (%s)" % (len(ranked), engine)) if ranked else "No search results"})
    link_items = [{"url": u, "title": domain(u), "domain": domain(u), "snippet": "", "link": True}
                  for u in (links or [])]
    if not ranked and not link_items:
        res["timings"]["total"] = int((_now() - t0) * 1000)
        return res
    n_read = pages_to_read or (FETCH_PAGES_SHOP if shop else FETCH_PAGES)
    link_keys = set(url_key(x["url"]) for x in link_items)
    ranked = [r for r in ranked if url_key(r["url"]) not in link_keys]
    to_read = link_items + [r for r in ranked if readable(r["url"])][:max(0, n_read - len(link_items))]
    read_keys = set(url_key(x["url"]) for x in to_read)
    rest = [r for r in ranked if url_key(r["url"]) not in read_keys]
    pages = []
    t1 = _now()
    if to_read and _now() < deadline - 1 and not (stop is not None and stop.is_set()):
        doms = []
        for x in to_read:
            if x["domain"] not in doms:
                doms.append(x["domain"])
        emit({"stage": "reading", "domains": [x["domain"] for x in to_read],   # one per page
              "text": "Reading " + ", ".join(doms) + "\u2026"})
        qt = query_terms(question, queries, item)
        lead = bool(link_items) and len(qt) <= 1
        pages = read_pages(to_read, qt, shop, deadline, stop, emit, lead)
        res["timings"]["fetch"] = int((_now() - t1) * 1000)
    if stop is not None and stop.is_set():
        res["stopped"] = True
        return res
    okn = sum(1 for p in pages if p["ok"])
    res["pages"] = {"tried": len(pages), "ok": okn,
                    "failed": [(p["domain"], p["error"]) for p in pages if not p["ok"]]}
    emit({"stage": "read", "ok": okn, "tried": len(pages),
          "text": "Read %d of %d pages" % (okn, len(pages)) if pages else "No pages read"})
    if not pages:
        pages = [dict(x, ok=False, error=None, prices=[], facts=[], passages=[], scored=[]) for x in to_read]
    text, sources = build_evidence(pages, rest, budget_tokens, shop, item, queries, res["engine"],
                                   kind="search", question=question)
    res.update(evidence=text, tokens=est_tokens(text) if text else 0, sources=sources,
               mode=("pages" if okn else ("snippets" if text else "none")))
    if not okn and text:
        res["notice"] = "Couldn't open the result pages; answering from the search snippets."
    res["timings"]["total"] = int((_now() - t0) * 1000)
    emit({"stage": "evidence", "mode": res["mode"], "tokens": res["tokens"], "sources": len(sources),
          "text": "Collected %d source%s" % (len(sources), "" if len(sources) == 1 else "s")})
    return res


def read_links(urls, question="", on_event=None, stop=None, budget_tokens=None,
               total_budget=None):
    """The "read this link" case: fetches the pasted URLs (no search). Returns the same
    result shape as research() with mode "links" (or "none" if nothing could be read)."""
    emit = on_event or (lambda e: None)
    t0 = _now()
    urls = list(urls or [])[:MAX_LINKS]
    res = _result()
    if not urls:
        return res
    items = [{"url": u, "title": domain(u), "domain": domain(u), "snippet": "", "link": True} for u in urls]
    doms = []
    for x in items:
        if x["domain"] not in doms:
            doms.append(x["domain"])
    emit({"stage": "reading", "domains": [x["domain"] for x in items],   # one per page
          "text": "Reading " + ", ".join(doms) + "\u2026"})
    qt = query_terms(re.sub(r"https?://\S+", " ", question or ""))
    lead = len(qt) <= 1 or bool(re.search(r"\b(summar|rezum|what (is|does) (this|it) say|tl;?dr|read)",
                                          fold(question or "")))
    pages = read_pages(items, qt, False, t0 + (total_budget or LINKS_BUDGET), stop, emit, lead)
    if stop is not None and stop.is_set():
        res["stopped"] = True
        return res
    okn = sum(1 for p in pages if p["ok"])
    res["pages"] = {"tried": len(pages), "ok": okn,
                    "failed": [(p["domain"], p["error"]) for p in pages if not p["ok"]]}
    res["timings"]["fetch"] = int((_now() - t0) * 1000)
    emit({"stage": "read", "ok": okn, "tried": len(pages), "text": "Read %d of %d pages" % (okn, len(pages))})
    if okn:
        text, sources = build_evidence([p for p in pages if p["ok"]], [], budget_tokens, kind="links",
                                       question=question)
        res.update(evidence=text, tokens=est_tokens(text), sources=sources, mode="links")
    if okn < len(pages):
        bad = ", ".join("%s (%s)" % (d, e) for d, e in res["pages"]["failed"])
        res["notice"] = "Couldn't read %s." % bad
        res["error"] = bad
    res["timings"]["total"] = int((_now() - t0) * 1000)
    return res


def run(question, history=None, image=None, llm=None, model="", prefix=None, lead="",
        on_event=None, stop=None, budget_tokens=None, links=None, force_plan=False):
    """Convenience: plan_search() + research() (used by tests/live_research.py)."""
    t0 = _now()
    plan = plan_search(question, history, image, llm, model, prefix, lead, on_event, force_plan)
    if stop is not None and stop.is_set():
        return _result(stopped=True, queries=plan["queries"])
    res = research(question, plan, on_event, stop, budget_tokens, links=links)
    res["plan"] = plan
    res["timings"]["plan"] = plan.get("ms")
    res["timings"]["all"] = int((_now() - t0) * 1000)
    return res
