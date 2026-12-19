#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Nano Chat recall: memory across chats ("what did we talk about X in the other chat?").

Markdown is the source of truth; SQLite is only an index that can always be rebuilt:

  memory/core.md             always read (nano_chat.py puts it in the system prompt)
  memory/chats/*.md          live transcripts, written by nano_chat.py
  memory/archive/**/*.md     transcripts after the nightly compaction (compact.py)
  memory/notes/<chat>.md     one short note per archived chat (compact.py)
  memory/index.md            table of contents of the notes, newest first (compact.py)
  memory/recall.sqlite       FTS5 index over the notes and the transcript turns (this file)

A chat is identified by its file name without ".md" (e.g. "2026-12-18_2105"): it stays
the same when compact.py moves the transcript from chats/ to archive/ (photos use the
same name). nano_chat.py's chat ids ("chats/<name>", "archive/<name>") are accepted
anywhere a chat is expected.

Retrieval is deterministic code (no model calls): detect a question about past chats,
take its content words, rank chats with SQLite FTS5 (notes weigh more than raw turns,
time hints like "yesterday" / "ieri" filter and boost), pick at most 3 chats and the
best 1-2 snippets of each, and return a small block (~300 tokens) for the newest user
message plus structured sources for the page.

Python 3.6 standard library only (the Jetson has 3.6.9 and SQLite 3.22: FTS5 with
"porter unicode61 remove_diacritics 1", bm25, snippet; no UPSERT, no window functions,
at most 999 SQL variables). Also runs on macOS.

For nano_chat.py (mem = the memory folder). A broken or old index is rebuilt by itself;
search() never raises, the others can raise sqlite3.Error / OSError / RecallError on a
real disk problem: log it and go on (the index is optional, the Markdown is what counts).
  sync(mem)                          at start-up, in a background thread (builds if missing)
  update_chat(mem, cid)              after a turn is saved (never builds the whole index)
  remove_chat(mem, cid)              after a chat is deleted
  search(mem, text, exclude=[cid, carried_from], history=turns, force=recall_toggle,
         est=est_tokens)             -> {"triggered", "block", "sources", "searched", ...};
                                     the block goes in the NEWEST user message only
  forget(mem, query, chat=cid, turn=n) -> {"notes": [paths to commit], ...}
  list_notes(mem), read_note(mem, chat)   for the Memory tab

Command line (NANO_HOME as for nano_chat.py, default ~/nano-chat):
  python3 recall.py --sync              index new or changed transcripts and notes
  python3 recall.py --rebuild           rebuild recall.sqlite from the Markdown files
  python3 recall.py --search "text"     what the model would get (add --force for any text)
  python3 recall.py --notes             fallback notes for archived chats that have none
  python3 recall.py --index-md          write memory/index.md again
  python3 recall.py --stats
"""

import datetime
import io
import math
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse

try:
    import fcntl
except ImportError:     # not Linux/macOS: only the in-process lock is used
    fcntl = None

SCHEMA_VERSION = 3      # 2: questions about earlier chats (and their answers) are not indexed; 3: nor lookup notes
DB_NAME = "recall.sqlite"
LOCK_NAME = ".recall.lock"
FORGETS_NAME = ".forgets"      # forget commands, kept when their chat is deleted
NOTES_DIR = "notes"
INDEX_NAME = "index.md"
TOKENIZE = "porter unicode61 remove_diacritics 1"

CHARS_PER_TOKEN = 3.2      # nano_chat.py's estimate (est_tokens)
BUDGET_TOKENS = 300        # the whole recalled block, instructions included
MAX_CHATS = 3              # chats quoted in one block
MAX_TERMS = 8              # content words searched
CHUNK_WORDS = 120          # long turns are indexed in pieces of about this many words
SPAN = 1000000             # FTS rowid = chat number * SPAN + slot (0 = note/title row,
                           # 1 + turn * 100 + part = a piece of a turn)
MAX_TURNS = 9998
MAX_PARTS = 99
META_WEIGHT = 2.5          # a word in a chat's title or topics
NOTE_WEIGHT = 1.4          # a word in a note's summary or facts (vs 1.0 in a raw turn)
KEEP_RATIO = 0.35          # chats scoring under this share of the best one are dropped

NOTE_MAX_WORDS = 120       # Summary + Facts & decisions
NOTE_MAX_SUMMARY = 4
NOTE_MAX_FACTS = 6
NOTE_MAX_TOPICS = 8
RELATED_MAX = 3

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTHS_LONG = ["January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December"]

_LOCK = threading.RLock()


class RecallError(Exception):
    pass


def est_tokens(s):
    """The same estimate nano_chat.py uses for its prompt budget."""
    return int(len(s) / CHARS_PER_TOKEN) + 1


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------
WORD_RE = re.compile(r"[^\W_]+")
_ALPHA_WORD_RE = re.compile(r"[^\W\d_][^\W_]*")
_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,120}$")
_MD_RE = re.compile(r"```[A-Za-z0-9_+-]*|\*\*|__|`|^#{1,6}\s+|^\s*>\s?", re.M)


def fold(s):
    """Lower case without diacritics: "București" -> "bucuresti" (like the FTS tokenizer)."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def squash(s):
    return " ".join((s or "").split())


def strip_md(s):
    return _MD_RE.sub("", s or "")


STOP_EN = set("""
a about above after again against all almost also although always am among an and another
any anybody anyone anything anyway are around as at be became because been before being
below between both but by can cannot could did do does doing done down during each either
else enough etc even ever every few for from further get gets getting give given go goes
going gone got gotten had has have having he her here hers herself him himself his how
however i if in into is it its itself just know let lets like made make many may me might
mine more most much must my myself need needs never no nor not now of off often oh ok okay
on once one only or other others otherwise our ours ourselves out over own perhaps please
put quite rather really same see seem seems shall she should since so some somebody someone
something sometimes still such sure take than thank thanks that thats the their theirs them
themselves then there these they thing things think this those though through thus to too
toward under until up upon us use used using very want wanted wants was way we well were
what whatever when where whether which while who whom whose why will with within without
would yeah yes yet you your yours yourself yourselves hi hello hey dont didnt doesnt cant
im ive youre whats
""".split())

# words of the question itself ("what did we talk about ...") that never name a topic
FILLER_EN = set("""
talk talked talking talks discuss discussed discussing discussion discussions chat chats
chatted chatting conversation conversations convo convos session sessions thread threads
mention mentioned mentions told tell telling remember remembered remembering recall
recalled remind reminded earlier previous previously last time times ago other again
already said say saying says asked ask asking answer answered answers question questions
wrote write written suggested suggest suggestions recommended recommend recommendation
explained explain showed show gave give decided decide agreed agree covered cover went
summarize summarise summarized summary recap update right okay please exactly
happen happens happened happening going goes went occurred talks discussing summarizing
summaries recaps recapped overview catch latest
""".split())

STOP_RO = set(fold(w) for w in """
a acea aceasta aceea acei aceia acel acela acele acelea acest acesta aceste acestea acestei
acestia acestui acolo acum adica ai aia aici al ala ale alea am ar are as asa asta astea
asupra atat atata atatea atatia ati atunci au avea avem aveti avut ba bine ca cam cand care
careia carora caruia cat cate cati catre ce cea cei cel cele celor ceva chiar cine cineva cu
cum cumva da daca dar de deci deja desi despre din dintr dintre doar dupa e ea ei el ele era
eram este esti eu fara fata fi fie fiecare fii fim fiu fost i ii il imi in inainte inca incat
intr intre isi iti la le li lor lui m ma mai mi mie mea mei mele meu mult multa multe multi
ne nici nimic noastra noastre noi nostri nostru nu numai o or ori oricare orice pai pe pana
pentru peste poate pot prea prin sa sau se si sunt suntem sunteti ta tale tai tau te ti tie
tine toata toate tot toti totusi tu un una unde unei unele unii unor unui unul va vi voi vom
vor vreau vrei vreo vreun nou noua iar ok salut buna mersi multumesc te rog
""".split())

FILLER_RO = set(fold(w) for w in """
vorbit vorbim vorbeam vorbi vorba discutat discutam discutie discutia discutii conversatie
conversatia conversatii chatul chat spus zis zici spune spui povestit amintesti amintiti
aminti aminte minte tii tineti adu aduci aduceti trecuta trecut trecute ultima ultimul oara
alt alta altul alte celalalt cealalta celelalte recomandat sugerat aratat explicat intrebat
raspuns scris dat stabilit hotarat decis convenit precedent precedenta anterior anterioara
rezuma rezumat rezumatul actualizeaza
intamplat intampla intamplau petrecut facut facem sesiune sesiunea sesiuni conversatiei
discutiei rezumi rezumate
""".split())

TIME_WORDS = set(fold(w) for w in """
today yesterday tomorrow tonight morning evening night afternoon week weeks month months
year years day days ago monday tuesday wednesday thursday friday saturday sunday mondays
january february march april june july august september october november december jan feb
mar apr jun jul aug sep sept oct nov dec weekend recent recently lately
azi astazi ieri alaltaieri aseara dimineata seara noaptea saptamana saptamani saptamanii
luna luni lunii an anul ani zi zile zilele luni marti miercuri joi vineri sambata duminica
lunea martea miercurea joia vinerea ianuarie februarie martie aprilie mai iunie iulie
septembrie octombrie noiembrie decembrie weekendul demult candva
""".split())

STOP = STOP_EN | FILLER_EN | STOP_RO | FILLER_RO | TIME_WORDS
# never a topic on their own (fallback keywords)
KEYWORD_STOP = STOP | set("""good great best better long short big small new old little nice
high low first next right left fine idea ideas lot lots kind part example examples point
points bullet bullets help answer answers reply list lists step steps option options sorry
yes cool awesome bine mult putin frumos foarte super tare multumesc minute minutes hour hours
second seconds time times fit fits think want need make use get got know like looks look try
thing things way ways stuff something anything bit lot yet too also put set let say see
add end top off own few far ago via etc pro""".split())
_GREETING_RE = re.compile(r"(?i)^(?:hi|hello|hey|hei|salut|buna|bună|servus|ciao|yo)\b[\s,!.]*")
_NOT_ACRONYMS = set(["i", "ok", "am", "pm", "a", "an", "it", "is", "my", "no"])
_QUESTION_START = re.compile(
    r"(?i)^(?:how|what|why|which|who|where|when|can|could|should|would|is|are|do|does|did|"
    r"will|ce|cum|de ce|care|cine|unde|cand|când|cât|cat|poti|poți|pot|ai|este|e)\b")


def _greeting_only(t):
    return not _GREETING_RE.sub("", t).strip(" ,.!?\"'")


def _is_question(t):
    return "?" in t or bool(_QUESTION_START.match(t))


def light_stem(w):
    """A tiny English stemmer, only for matching words in snippets (the index uses porter)."""
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif len(w) > 4 and w.endswith("es") and w[:-2].endswith(("s", "x", "z", "ch", "sh")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if len(w) >= 4 and w[-1] == w[-2] and w[-1] not in "aeiouls":
        w = w[:-1]
    return w


def trunc(t):
    """Shorter prefix for inflected forms (Romanian endings: masinile -> masin)."""
    n = len(t)
    if n >= 8:
        return t[:n - 3]
    if n == 7:
        return t[:6]
    return t


def fts_term(t):
    """One query word as an FTS5 expression: the word as a prefix (porter-stemmed by
    FTS5, so "running" also finds "run") OR'ed with a shorter prefix for inflections."""
    t = t.replace('"', "")
    if t.isdigit() or len(t) <= 3:
        return '"%s"' % t
    forms = ['"%s"*' % t]
    p = trunc(t)
    if p != t:
        forms.append('"%s"*' % p)
    return forms[0] if len(forms) == 1 else "(" + " OR ".join(forms) + ")"


class Matcher(object):
    """Which query words a word of some text matches (an approximation of the FTS side,
    used to pick snippets and note lines)."""

    def __init__(self, terms):
        self.terms = list(terms)
        self.memo = {}
        self.forms = []
        for t in self.terms:
            if t.isdigit() or len(t) <= 3:
                self.forms.append(((), t))
            else:
                prefixes = set(p for p in (t, trunc(t), light_stem(t)) if len(p) >= 3)
                self.forms.append((tuple(prefixes), light_stem(t)))

    def hits(self, word):
        got = self.memo.get(word)
        if got is not None:
            return got
        out = self.memo[word] = set()
        for i, (prefixes, exact) in enumerate(self.forms):
            if word == exact or light_stem(word) == exact:
                out.add(i)
                continue
            for p in prefixes:
                if word.startswith(p):
                    out.add(i)
                    break
        return out

    def count(self, text):
        found = set()
        for w in WORD_RE.findall(fold(text)):
            found |= self.hits(w)
        return found


# ---------------------------------------------------------------------------
# Transcripts (the same parsing as nano_chat.py, so turn numbers agree)
# ---------------------------------------------------------------------------
REMEMBER_RE = re.compile(r"(?is)^(?:please\s+)?remember\s*(?:that\b|:)\s*(.*)$")
FORGET_RE = re.compile(r"(?is)^(?:please\s+)?forget\b\s*(?:that\b|about\b|:)?\s*(.*)$")


def parse_transcript(text):
    when, model, msgs, cur = "", "", [], None
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        s = line.rstrip()
        if s in ("## User", "## Assistant"):
            cur = {"role": "user" if s == "## User" else "assistant", "lines": []}
            msgs.append(cur)
            continue
        if cur is None:
            if s.startswith("# Chat") and not when:
                when = s[6:].strip()
            elif s.lower().startswith("model:") and not model:
                model = s[6:].strip()
            continue
        cur["lines"].append(line)
    messages = [{"role": m["role"], "text": "\n".join(m["lines"]).strip("\n").rstrip()} for m in msgs]
    turns, pending = [], None
    for m in messages:
        if m["role"] == "user":
            pending = m["text"]
        elif pending is not None:
            turns.append((pending, m["text"]))
            pending = None
    return {"when": when, "model": model, "turns": turns}


def clean_forget(q):
    q = " ".join((q or "").split()).strip().rstrip(".!?").strip()
    return re.sub(r"^(that|about|the fact that)\s+", "", q, flags=re.I)


def command(user_text):
    """("remember"|"forget", argument) for the turns nano_chat.py handles itself."""
    t = (user_text or "").strip()
    if t.startswith("[photo]"):
        return None
    m = REMEMBER_RE.match(t)
    if m:
        return ("remember", m.group(1))
    m = FORGET_RE.match(t)
    if m:
        return ("forget", clean_forget(m.group(1)))
    return None


def strip_photo(text):
    if text.startswith("[photo]"):
        return True, text[7:].strip()
    return False, text


def chat_stem(cid):
    """'chats/2026-12-18_2105' or '2026-12-18_2105.md' -> '2026-12-18_2105' (None if bad)."""
    if not isinstance(cid, str):
        return None
    s = cid.replace("\\", "/").rsplit("/", 1)[-1]
    if s.endswith(".md"):
        s = s[:-3]
    if not _STEM_RE.match(s) or ".." in s:
        return None
    return s


def position(stem, turn):
    """Order of a turn in time: chats are named YYYY-MM-DD_HHMM[...]."""
    return (stem[:15], stem, turn)


def chat_day(stem, when="", mtime=None):
    """(YYYY-MM-DD, HH:MM or '') of a chat."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:_(\d{2})(\d{2}))?", stem)
    if not m:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}):(\d{2}))?", when or "")
    if m:
        return m.group(1), ("%s:%s" % (m.group(2), m.group(3)) if m.group(2) else "")
    t = time.localtime(mtime if mtime is not None else time.time())
    return time.strftime("%Y-%m-%d", t), ""


def short_text(t, words=8, chars=60):
    ws = squash(t).split()
    s = " ".join(ws[:words])
    cut = len(ws) > words
    if len(s) > chars:
        s = s[:chars].rsplit(" ", 1)[0]
        cut = True
    s = s.rstrip(" ,;:-")
    return s + "\u2026" if cut else s


def fallback_title(turns):
    """The first real message, or its question when it opens with a preamble
    ("I'm training for a half marathon. What should I eat before long runs?")."""
    for u, _ in turns:
        if command(u):
            continue
        photo, t = strip_photo(u)
        t = _GREETING_RE.sub("", squash(strip_md(t))).strip(" \"'")
        if t:
            sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+", t) if x.strip()]
            qs = [x for x in sents[1:] if x.endswith("?") and len(x.split()) >= 3]
            if qs and not sents[0].endswith("?"):
                t = qs[0]
            elif len(sents[0].split()) >= 3:
                t = sents[0]
            t = short_text(t, 8, 60).rstrip("?.!")
            return t[0].upper() + t[1:] if t else "Chat"
        if photo:
            return "Photo"
    return "Chat"


def recall_question(user_text):
    """A message that asks about earlier chats ("what did we decide about the lens last
    week?"): its words are a search, not a topic of its own, so its chat must not be found
    by them later (asking twice would otherwise find the first question, not the answer)."""
    return bool(user_text) and bool(STRONG.search(fold(user_text)))


def chunk_turn(user, answer, words=CHUNK_WORDS):
    """[(question, answer piece)] for the index. Short turns are one piece; a long one is
    split in pieces of ~words, the question travelling with the first answer piece."""
    u = squash(strip_md(user)).split()
    a = squash(strip_md(answer)).split()
    if len(u) + len(a) <= words + words // 2:
        return [(" ".join(u), " ".join(a))]

    def windows(ws):
        out = [ws[i:i + words] for i in range(0, len(ws), words)]
        if len(out) > 1 and len(out[-1]) < words // 3:
            last = out.pop()
            out[-1] = out[-1] + last          # a short tail joins the piece before it
        return [" ".join(w) for w in out]

    rows = []
    aw = windows(a) if a else []
    if len(u) <= words // 2:
        rows.append((" ".join(u), aw[0] if aw else ""))
        rest = aw[1:]
    else:
        rows.extend((w, "") for w in windows(u))
        rest = aw
    rows.extend(("", w) for w in rest)
    return rows[:MAX_PARTS]


# ---------------------------------------------------------------------------
# "forget": the same matching as nano_chat.py uses for core.md (plus diacritics)
# ---------------------------------------------------------------------------
_FORGET_STOP = set("""a an the that this these those i me my mine myself you your yours is am
are was were be been to of in on at for and or about with what which who whom it its as by
from please all any some do does did not no""".split())


def _norm(s):
    return " ".join(WORD_RE.findall(fold(s)))


def forget_keywords(q):
    words = [w.replace("'s", "").replace("\u2019s", "")
             for w in re.findall(r"[^\W_]+(?:['\u2019][^\W_]+)?", fold(q))]
    return [w for w in words if len(w) >= 2 and w not in _FORGET_STOP]


def matches(text, query):
    """True when the query phrase is in the text, or every keyword of the query starts
    one of its words. Over-matching only hides more from recall, never loses data."""
    nb, nq = _norm(text), _norm(query)
    if nq and (" " + nq + " ") in (" " + nb + " "):
        return True
    kws = forget_keywords(query)
    if not kws:
        return False
    words = nb.split()
    stems = [light_stem(w) for w in words]
    for k in kws:
        ks = light_stem(k)
        if not any(w.startswith(k) or s.startswith(ks) for w, s in zip(words, stems)):
            return False
    return True


def _hidden(text, pos, forgets):
    for q, fstem, fturn in forgets:
        if position(fstem, fturn) > pos and matches(text, q):
            return True
    return False


# ---------------------------------------------------------------------------
# Notes: memory/notes/<chat>.md
# ---------------------------------------------------------------------------
def note_path(mem_dir, stem):
    s = chat_stem(stem)
    if s is None:
        raise RecallError("bad chat id: %r" % (stem,))
    return os.path.join(mem_dir, NOTES_DIR, s + ".md")


def _clean_line(s):
    s = squash(strip_md(s)).strip(" -*\u2022\"'\u201c\u201d")
    return s


def render_note(note):
    lines = ["---",
             "id: %s" % note["id"],
             "date: %s" % (note.get("date") or ""),
             "title: %s" % squash(note.get("title") or "Chat")]
    if note.get("model"):
        lines.append("model: %s" % note["model"])
    lines.append("topics: %s" % ", ".join(note.get("topics") or []))
    lines.append("related: %s" % ", ".join("[[%s]]" % r for r in note.get("related") or []))
    lines.append("source: %s" % (note.get("source") or "fallback"))
    lines.append("---")
    lines.append("## Summary")
    lines.extend("- " + s for s in note.get("summary") or [])
    if note.get("facts"):
        lines.append("## Facts & decisions")
        lines.extend("- " + f for f in note["facts"])
    return "\n".join(lines) + "\n"


_HEAD_KEYS = ("id", "date", "title", "model", "topics", "tags", "related", "source")


def parse_note(text, stem=None):
    """A note as a dict. Lenient: hand-edited notes keep working."""
    note = {"id": stem or "", "date": "", "title": "", "model": "", "topics": [], "related": [],
            "source": "", "summary": [], "facts": []}
    lines = (text or "").replace("\r\n", "\n").split("\n")
    i, in_front = 0, False
    if lines and lines[0].strip() == "---":
        in_front, i = True, 1
    section = None
    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        i += 1
        if in_front and s == "---":
            in_front = False
            continue
        m = re.match(r"^([A-Za-z]+)\s*:\s*(.*)$", s)
        if m and (in_front or section is None) and m.group(1).lower() in _HEAD_KEYS:
            key, val = m.group(1).lower(), m.group(2).strip()
            if key in ("topics", "tags"):
                note["topics"] = [t.strip() for t in re.split(r"[,;]", val) if t.strip()]
            elif key == "related":
                note["related"] = [r for r in (chat_stem(x) for x in re.findall(r"\[\[([^\]]+)\]\]", val)) if r]
            elif key == "id":
                note["id"] = note["id"] or val
            else:
                note[key] = val
            continue
        if in_front:
            continue
        h = re.match(r"^(#{1,6})\s+(.*)$", s)
        if h:
            if len(h.group(1)) == 1:
                continue            # "# Title" of a hand-written note: not a section
            name = fold(h.group(2))
            section = ("summary" if "summary" in name or "rezumat" in name else
                       "facts" if "fact" in name or "decision" in name else
                       "topics" if "topic" in name or "keyword" in name else "other")
            continue
        if not s:
            continue
        item = _clean_line(s)
        if not item or item.lower() == "(none)":
            continue
        if section == "summary":
            note["summary"].append(item)
        elif section == "facts":
            note["facts"].append(item)
        elif section == "topics":
            note["topics"].extend(t.strip() for t in re.split(r"[,;]", item) if t.strip())
    if stem:
        note["id"] = stem
    return note


def keywords(user_texts, other_texts=(), limit=6):
    """Topic words of a chat by frequency: user text counts double, names (capitalised in
    the middle of a sentence) count more, and repeated word pairs become one topic."""
    counts, forms, caps, pairs = {}, {}, {}, {}

    def feed(text, weight):
        for frag in re.split(r"[.,;:!?()\[\]{}\n\"]+", strip_md(text)):
            prev = None
            toks = _ALPHA_WORD_RE.findall(frag)
            for j, tok in enumerate(toks):
                f = fold(tok)
                acro = len(tok) == 2 and tok.isupper() and f not in _NOT_ACRONYMS
                if f in KEYWORD_STOP or (len(f) < 3 and not acro):
                    prev = None
                    continue
                key = light_stem(f)
                counts[key] = counts.get(key, 0) + weight
                forms.setdefault(key, {})
                forms[key][tok] = forms[key].get(tok, 0) + 1
                if j > 0 and tok[0].isupper():
                    caps[key] = caps.get(key, 0) + 1
                if prev is not None:
                    pairs[(prev, key)] = pairs.get((prev, key), 0) + weight
                prev = key

    for t in user_texts:
        feed(strip_photo(t)[1], 2)
    for t in other_texts:
        feed(t, 1)

    def surface(key):
        fs = forms[key]
        if caps.get(key):
            best = max((c, w) for w, c in fs.items() if w[0].isupper())
            return best[1]
        return max((c, w.lower()) for w, c in fs.items())[1].lower()

    scored, best_pair = [], {}
    for key, c in counts.items():
        scored.append((c * (1.6 if caps.get(key) else 1.0) *
                       (1.2 if len(key) >= 6 else 0.6 if len(key) < 4 else 1.0), key))
    for (a, b), c in pairs.items():
        if c >= 2 and a != b and counts.get(a, 0) + counts.get(b, 0) >= 4:
            scored.append((c * 1.4 + 0.5, (a, b)))
            for k in (a, b):
                # "monitor arm" rather than "monitor" when the pair is most of its uses
                if c >= 0.5 * counts[k] and c > best_pair.get(k, (0, None))[0]:
                    best_pair[k] = (c, (a, b))
    scored.sort(key=lambda x: (-x[0], str(x[1])))
    out, used = [], set()
    for score, key in scored:
        if len(out) >= limit:
            break
        if isinstance(key, tuple):
            if key[0] in used or key[1] in used:
                continue
            out.append(surface(key[0]) + " " + surface(key[1]))
            used.update(key)
        else:
            if key in used:
                continue
            pair = best_pair.get(key, (0, None))[1]
            if pair and not (set(pair) & used):
                out.append(surface(pair[0]) + " " + surface(pair[1]))
                used.update(pair)
            else:
                out.append(surface(key))
                used.add(key)
    return out


def fallback_summary(turns, limit=3):
    out = []
    for u, _ in turns:
        if command(u):
            continue
        photo, t = strip_photo(u)
        t = squash(strip_md(t))
        if not photo and (not t or _greeting_only(t)):
            continue
        short = short_text(t, 16, 110) if t else ""
        if photo:
            line = "Sent a photo" + (": " + short if short else "")
        elif _is_question(t):
            line = "Asked: " + short
        else:
            line = "Wrote: " + short
        out.append(line)
        if len(out) >= limit:
            break
    return out


def _dedupe(items, key=lambda s: _norm(s)):
    out, seen = [], set()
    for it in items:
        k = key(it)
        if k and k not in seen:
            seen.add(k)
            out.append(it)
    return out


def _words(lines):
    return sum(len(l.split()) for l in lines)


# the note of a chat that only asked about earlier chats (no topic of its own)
LOOKUP_TITLE = "Looked up earlier chats"
LOOKUP_SUMMARY = "Asked about earlier chats."


def compose_note(stem, text=None, date=None, model=None, title=None, summary=(), facts=(),
                 topics=(), source=None, forgets=()):
    """A note dict for one chat. Whatever the model gave (already validated by the caller)
    is used; the rest comes from the transcript (title from the first message, keywords by
    frequency, first messages as summary). forgets: queries to leave out ("forget X")."""
    info = parse_transcript(text or "")
    turns = [(u, a) for u, a in info["turns"] if not command(u)]
    # questions about earlier chats are lookups, not topics of this chat (see recall_question)
    topical = [(u, a) for u, a in turns if not recall_question(u)]
    day, _ = chat_day(stem, info["when"])
    forgets = [q for q in forgets if q and q.strip()]
    if turns and not topical:
        # only lookups of earlier chats: what the model wrote restates those chats; a copy
        # would compete with them in recall, and "the last chat" must skip this one
        title, summary, facts, topics = None, (), (), ()

    def ok(line):
        return not any(matches(line, q) for q in forgets)

    title = _clean_line(title or "")
    if not title or not ok(title):
        title = fallback_title(topical) if topical or not turns else LOOKUP_TITLE
        if not ok(title):
            title = "Chat"
    summary = _dedupe([_clean_line(s) for s in summary if _clean_line(s)])
    used_model = bool(summary)
    summary = [s for s in summary if ok(s)][:NOTE_MAX_SUMMARY]
    if not summary:
        summary = ([s for s in fallback_summary(topical) if ok(s)] if topical or not turns else
                   [LOOKUP_SUMMARY])
    if not summary and forgets and (fallback_summary(topical) or used_model):
        summary = ["(Some of this chat was forgotten on request.)"]
    facts = [f for f in _dedupe([_clean_line(f) for f in facts if _clean_line(f)]) if ok(f)]
    facts = facts[:NOTE_MAX_FACTS]
    tops = _dedupe([squash(t).strip(" .,;") for t in topics if squash(t).strip(" .,;")],
                   key=lambda s: light_stem(fold(s)))
    if len(tops) < 5:
        extra = keywords([u for u, _ in topical], [a for _, a in topical], limit=6)
        have = set(light_stem(fold(t)) for t in tops)
        for k in extra:
            if len(tops) >= 6:
                break
            if light_stem(fold(k)) not in have:
                tops.append(k)
                have.add(light_stem(fold(k)))
    tops = [t for t in tops if ok(t)][:NOTE_MAX_TOPICS]
    # at most NOTE_MAX_WORDS words: drop facts from the end, then summary lines
    while _words(summary + facts) > NOTE_MAX_WORDS:
        if len(facts) > 1:
            facts.pop()
        elif len(summary) > 1:
            summary.pop()
        elif facts:
            facts.pop()
        else:
            summary = [short_text(summary[0], NOTE_MAX_WORDS, 2000)]
            break
    return {"id": stem, "date": date or day, "title": title, "model": model or info["model"],
            "topics": tops, "related": [], "summary": summary, "facts": facts,
            "source": source if (source and used_model) else "fallback"}


def find_related(note, others, limit=RELATED_MAX):
    """Older chats that share topics with this note (no model call): two shared topics,
    or one rare one (a name or project that only a few chats mention)."""
    def keyset(n):
        return set(light_stem(fold(t)) for t in n.get("topics") or [] if t.strip())

    mine = keyset(note)
    if not mine:
        return []
    df = {}
    sets = []
    for o in others:
        if o.get("id") == note.get("id"):
            continue
        ks = keyset(o)
        sets.append((o, ks))
        for k in ks:
            df[k] = df.get(k, 0) + 1
    scored = []
    for o, ks in sets:
        shared = mine & ks
        if not shared:
            continue
        rare = [k for k in shared if df.get(k, 0) <= 3]
        if len(shared) < 2 and not rare:
            continue
        score = sum(1.0 / math.log(2.0 + df.get(k, 0)) for k in shared)
        scored.append((score, o.get("date") or "", o.get("id")))
    scored.sort(key=lambda x: x[1], reverse=True)
    scored.sort(key=lambda x: x[0], reverse=True)
    return [s[2] for s in scored[:limit] if s[2]]


def load_notes(mem_dir):
    """Every note, newest first."""
    d = os.path.join(mem_dir, NOTES_DIR)
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".md") or name.startswith("."):
            continue
        stem = chat_stem(name)
        if stem is None:
            continue
        try:
            out.append(parse_note(_read(os.path.join(d, name)), stem))
        except (OSError, UnicodeError):
            continue
    out.sort(key=lambda n: (n.get("date") or "", n["id"]), reverse=True)
    return out


def render_index(notes):
    lines = ["# Chats", "",
             "Newest first: date \u2014 title \u2014 topics. Written by the nightly memory job "
             "from notes/ (one short note per chat).", ""]
    month = None
    for n in sorted(notes, key=lambda n: (n.get("date") or "", n["id"]), reverse=True):
        d = n.get("date") or ""
        m = re.match(r"^(\d{4})-(\d{2})", d)
        label = "%s %s" % (MONTHS_LONG[int(m.group(2)) - 1], m.group(1)) if m and 1 <= int(m.group(2)) <= 12 else "Undated"
        if label != month:
            if month is not None:
                lines.append("")
            lines.append("## " + label)
            month = label
        topics = ", ".join(n.get("topics") or [])
        lines.append("- %s \u2014 %s%s \u00b7 [[%s]]" % (d or "?", squash(n.get("title") or "Chat"),
                                                       (" \u2014 " + topics) if topics else "", n["id"]))
    return "\n".join(lines) + "\n"


def write_index_md(mem_dir, notes=None):
    """memory/index.md from the notes. Returns True if it changed."""
    notes = load_notes(mem_dir) if notes is None else notes
    path = os.path.join(mem_dir, INDEX_NAME)
    text = render_index(notes)
    try:
        if _read(path) == text:
            return False
    except OSError:
        if not notes:
            return False
    write_atomic(path, text)
    return True


def write_note(mem_dir, note):
    path = note_path(mem_dir, note["id"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_atomic(path, render_note(note))
    return path


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------
def _read(path):
    with io.open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def write_atomic(path, text):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def scan(mem_dir, live_only=False):
    """({stem: (chat id, path)} of transcripts, {stem: path} of notes)."""
    transcripts, notes = {}, {}
    chats = os.path.join(mem_dir, "chats")
    try:
        names = sorted(os.listdir(chats))
    except OSError:
        names = []
    for n in names:
        stem = chat_stem(n) if n.endswith(".md") and not n.startswith(".") else None
        if stem:
            transcripts[stem] = ("chats/" + stem, os.path.join(chats, n))
    if live_only:
        return transcripts, notes
    for stem, v in scan_archive(mem_dir).items():
        if stem not in transcripts:
            transcripts[stem] = v
    nd = os.path.join(mem_dir, NOTES_DIR)
    try:
        names = os.listdir(nd)
    except OSError:
        names = []
    for n in names:
        stem = chat_stem(n) if n.endswith(".md") and not n.startswith(".") else None
        if stem:
            notes[stem] = os.path.join(nd, n)
    return transcripts, notes


def scan_archive(mem_dir):
    """{stem: (chat id, path)} of archived transcripts (archive/ and its subfolders)."""
    out = {}
    archive = os.path.join(mem_dir, "archive")
    if os.path.isdir(archive):
        for root, dirs, files in os.walk(archive):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for fn in sorted(files):
                if not fn.endswith(".md") or fn.startswith("."):
                    continue
                stem = chat_stem(fn)
                rel = os.path.relpath(os.path.join(root, fn), mem_dir)[:-3].replace(os.sep, "/")
                if stem and stem not in out and ".." not in rel:
                    out[stem] = (rel, os.path.join(root, fn))
    return out


def resolve_id(mem_dir, stem, loc=None):
    """The chat id nano_chat.py opens (chats/<stem> or archive/...), or None."""
    cands = []
    if loc:
        cands.append(loc)
    cands += ["chats/" + stem, "archive/" + stem]
    for c in cands:
        if os.path.isfile(os.path.join(mem_dir, c + ".md")):
            return c
    return None


# ---------------------------------------------------------------------------
# The index: memory/recall.sqlite
# ---------------------------------------------------------------------------
SCHEMA = [
    "CREATE TABLE chats (n INTEGER PRIMARY KEY, chat TEXT NOT NULL UNIQUE, loc TEXT, "
    "day TEXT, hm TEXT, title TEXT, model TEXT, size INTEGER NOT NULL DEFAULT -1, "
    "mtime REAL NOT NULL DEFAULT 0, turns INTEGER NOT NULL DEFAULT 0, "
    "rows INTEGER NOT NULL DEFAULT 0, note INTEGER NOT NULL DEFAULT 0, "
    "note_mtime REAL NOT NULL DEFAULT 0)",
    "CREATE INDEX chats_day ON chats(day)",
    "CREATE VIRTUAL TABLE docs USING fts5(title, topics, q, a, tokenize = '%s')" % TOKENIZE,
    "CREATE TABLE links (a TEXT NOT NULL, b TEXT NOT NULL, PRIMARY KEY (a, b))",
    "CREATE TABLE forgets (query TEXT NOT NULL, chat TEXT NOT NULL, turn INTEGER NOT NULL, "
    "PRIMARY KEY (query, chat, turn))",
    "PRAGMA user_version = %d" % SCHEMA_VERSION,
]


def db_path(mem_dir):
    return os.path.join(mem_dir, DB_NAME)


def _connect(path, readonly=False):
    if readonly:
        uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(path))
        conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None,
                               check_same_thread=False)
    else:
        conn = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA cache_size = -512")     # 512 KiB: RAM is shared with the model
    if not readonly:
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _broken(e):
    """A database error that a rebuild fixes (not: busy or locked)."""
    msg = str(e).lower()
    return isinstance(e, sqlite3.DatabaseError) and "locked" not in msg and "busy" not in msg


class _FileLock(object):
    """flock on memory/.recall.lock: one rebuild at a time across processes."""

    def __init__(self, mem_dir):
        self.path = os.path.join(mem_dir, LOCK_NAME)
        self.fd = None

    def __enter__(self):
        if fcntl is not None:
            try:
                self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(self.fd, fcntl.LOCK_EX)
            except OSError:
                self.fd = None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
        return False


def _check(conn):
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    if v != SCHEMA_VERSION:
        raise sqlite3.DatabaseError("index schema %s, expected %s" % (v, SCHEMA_VERSION))
    conn.execute("SELECT n FROM chats LIMIT 1").fetchall()
    conn.execute("SELECT rowid FROM docs WHERE docs MATCH '\"x\"' LIMIT 1").fetchall()


def _discard(path, log=None):
    for p in (path, path + "-journal", path + "-wal", path + "-shm"):
        try:
            os.replace(p, p + ".broken") if p == path else os.unlink(p)
        except OSError:
            pass
    if log:
        log("recall: %s was unusable; rebuilding it" % os.path.basename(path))


def open_index(mem_dir, log=None):
    """A connection to a valid index. Missing, old or broken -> rebuilt from the files."""
    path = db_path(mem_dir)
    for attempt in range(2):
        if not os.path.exists(path):
            build(mem_dir, log=log, force=False)
        conn = None
        try:
            conn = _connect(path)
            _check(conn)
            return conn
        except sqlite3.DatabaseError as e:
            if conn is not None:
                conn.close()
            if not _broken(e):
                raise
            with _LOCK, _FileLock(mem_dir):
                _discard(path, log)
    raise RecallError("could not open or rebuild %s" % path)


def open_existing(mem_dir):
    """Read-only connection to the index if it exists and is valid, else None. Never
    creates, changes or rebuilds anything (for compact.py in a run that may still fail)."""
    path = db_path(mem_dir)
    if not os.path.exists(path):
        return None
    try:
        conn = _connect(path, readonly=True)
        _check(conn)
        return conn
    except sqlite3.DatabaseError:
        return None


def build(mem_dir, log=None, force=True):
    """Build recall.sqlite from the Markdown files (into a temporary file, then swapped in,
    so readers never see half an index). force=False: skip if a valid index appeared."""
    t0 = time.time()
    path = db_path(mem_dir)
    with _LOCK, _FileLock(mem_dir):
        if not force and os.path.exists(path):
            try:
                c = _connect(path)
                try:
                    _check(c)
                    return None
                finally:
                    c.close()
            except sqlite3.DatabaseError:
                pass
        tmp = "%s.build-%d" % (path, os.getpid())
        for p in (tmp, tmp + "-journal"):
            try:
                os.unlink(p)
            except OSError:
                pass
        conn = _connect(tmp)
        try:
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("BEGIN")
            for stmt in SCHEMA:
                conn.execute(stmt)
            transcripts, notes = scan(mem_dir)
            forgets = []
            for stem in sorted(transcripts):
                try:
                    info = parse_transcript(_read(transcripts[stem][1]))
                except OSError:
                    continue
                for i, (u, _) in enumerate(info["turns"]):
                    c = command(u)
                    if c and c[0] == "forget" and c[1]:
                        forgets.append((c[1], stem, i))
            for f in saved_forgets(mem_dir):
                if f not in forgets:
                    forgets.append(f)
            conn.executemany("INSERT OR IGNORE INTO forgets(query, chat, turn) VALUES (?, ?, ?)",
                             forgets)
            for stem in sorted(transcripts):
                rel, p = transcripts[stem]
                try:
                    _index_transcript(conn, stem, rel, p, forgets, full=True, new_forgets=False)
                except OSError:
                    continue
            for stem in sorted(notes):
                try:
                    _index_note(conn, stem, notes[stem], forgets)
                except OSError:
                    continue
            conn.execute("COMMIT")
            conn.execute("INSERT INTO docs(docs) VALUES('optimize')")
        except BaseException:
            conn.close()
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        conn.close()
        os.replace(tmp, path)
        for p in (path + "-journal",):
            try:
                os.unlink(p)
            except OSError:
                pass
    n = len(transcripts) + len([s for s in notes if s not in transcripts])
    if log:
        log("recall: indexed %d chat(s) in %.1f s" % (n, time.time() - t0))
    return {"chats": n, "seconds": round(time.time() - t0, 2)}


def rebuild(mem_dir, log=None):
    return build(mem_dir, log=log, force=True)


def _load_forgets(conn):
    return [tuple(r) for r in conn.execute("SELECT query, chat, turn FROM forgets")]


def _count_rows(conn, n):
    return conn.execute("SELECT count(*) FROM docs WHERE rowid BETWEEN ? AND ?",
                        (n * SPAN, n * SPAN + SPAN - 1)).fetchone()[0]


def _put_chat_row(conn, n, title, topics="", body=""):
    conn.execute("DELETE FROM docs WHERE rowid = ?", (n * SPAN,))
    conn.execute("INSERT INTO docs(rowid, title, topics, q, a) VALUES (?, ?, ?, '', ?)",
                 (n * SPAN, title or "", topics or "", body or ""))


def _apply_forget(conn, f):
    """Hide index rows from before the forget command that match it."""
    q, fstem, fturn = f
    fpos = position(fstem, fturn)
    kws = forget_keywords(q)
    expr = " AND ".join(fts_term(k) if len(k) > 3 else '"%s"*' % k for k in kws) if kws else \
        '"%s"' % _norm(q)
    if not expr.strip('" '):
        return 0
    try:
        rows = conn.execute("SELECT rowid, title, topics, q, a FROM docs WHERE docs MATCH ?",
                            (expr,)).fetchall()
    except sqlite3.OperationalError:
        return 0
    stems = {}
    hidden = 0
    for rid, title, topics, qq, aa in rows:
        n, slot = divmod(rid, SPAN)
        if n not in stems:
            r = conn.execute("SELECT chat FROM chats WHERE n = ?", (n,)).fetchone()
            stems[n] = r[0] if r else None
        stem = stems[n]
        if stem is None:
            continue
        if slot == 0:
            if position(stem, -1) >= fpos:
                continue
            lines = aa.split("\n")
            keep = [l for l in lines if not matches(l, q)]
            tops = [t for t in topics.split(", ") if t and not matches(t, q)]
            new_title = "Chat" if matches(title, q) else title
            if (len(keep) != len(lines) or new_title != title
                    or len(tops) != len([t for t in topics.split(", ") if t])):
                _put_chat_row(conn, n, new_title, ", ".join(tops), "\n".join(keep))
                conn.execute("UPDATE chats SET title = ? WHERE n = ?", (new_title, n))
                hidden += 1
            continue
        turn = (slot - 1) // 100
        if position(stem, turn) < fpos and matches(qq + " " + aa, q):
            conn.execute("DELETE FROM docs WHERE rowid = ?", (rid,))
            hidden += 1
    for n in stems:
        conn.execute("UPDATE chats SET rows = ? WHERE n = ?", (_count_rows(conn, n), n))
    return hidden


def _index_transcript(conn, stem, rel, path, forgets, full=False, st=None, new_forgets=True):
    """Index the turns of one transcript. Transcripts only grow (nano_chat.py appends whole
    turns), so normally only the new turns are added. Call inside a transaction."""
    st = st or os.stat(path)
    text = _read(path)
    info = parse_transcript(text)
    turns = info["turns"][:MAX_TURNS]
    day, hm = chat_day(stem, info["when"], st.st_mtime)
    asks = [recall_question(u) for u, _ in turns]
    topical = [t for t, ask in zip(turns, asks) if not ask]
    title = fallback_title(topical or turns)
    if forgets and _hidden(title, position(stem, -1), forgets):
        title = "Chat"
    # a chat that only asked about earlier chats keeps its title for the page, but the
    # words of those questions are not indexed (neither as its title nor as its turns).
    # Their answers are skipped too: they restate earlier chats, and a copy would compete
    # with the original (and copy its copies) every time the owner asks again.
    find_title = title if topical else ""
    row = conn.execute("SELECT n, size, turns, note FROM chats WHERE chat = ?", (stem,)).fetchone()
    if row is None:
        cur = conn.execute("INSERT INTO chats(chat, loc, day, hm, title, model) VALUES (?, ?, ?, ?, ?, ?)",
                           (stem, rel, day, hm, title, info["model"]))
        n, start, has_note = cur.lastrowid, 0, 0
    else:
        n, old_size, old_turns, has_note = row
        start = old_turns if (not full and st.st_size >= old_size and old_turns <= len(turns)) else 0
        if start == 0:
            conn.execute("DELETE FROM docs WHERE rowid BETWEEN ? AND ?", (n * SPAN + 1, n * SPAN + SPAN - 1))
    if new_forgets:
        for i in range(start, len(turns)):
            c = command(turns[i][0])
            if c and c[0] == "forget" and c[1]:
                f = (c[1], stem, i)
                if f not in forgets:
                    conn.execute("INSERT OR IGNORE INTO forgets(query, chat, turn) VALUES (?, ?, ?)", f)
                    forgets.append(f)
                    _apply_forget(conn, f)
    mine = [f for f in forgets if position(f[1], f[2]) > position(stem, start - 1)]
    rows = []
    for i in range(start, len(turns)):
        u, a = turns[i]
        if command(u) or asks[i]:
            continue
        pos = position(stem, i)
        for p, (q, ans) in enumerate(chunk_turn(u, a)):
            if mine and _hidden(q + " " + ans, pos, mine):
                continue
            rows.append((n * SPAN + 1 + i * 100 + p, q, ans))
    conn.executemany("INSERT INTO docs(rowid, title, topics, q, a) VALUES (?, '', '', ?, ?)", rows)
    if not has_note:
        _put_chat_row(conn, n, find_title)
    conn.execute("UPDATE chats SET loc = ?, day = ?, hm = ?, model = ?, size = ?, mtime = ?, "
                 "turns = ?, rows = ?, title = CASE WHEN note > 0 THEN title ELSE ? END WHERE n = ?",
                 (rel, day, hm, info["model"], st.st_size, st.st_mtime, len(turns),
                  _count_rows(conn, n), title, n))
    return n


def _index_note(conn, stem, path, forgets):
    st = os.stat(path)
    note = parse_note(_read(path), stem)
    row = conn.execute("SELECT n FROM chats WHERE chat = ?", (stem,)).fetchone()
    day = note.get("date") or chat_day(stem)[0]
    if row is None:
        n = conn.execute("INSERT INTO chats(chat, loc, day, hm, title) VALUES (?, NULL, ?, ?, ?)",
                         (stem, day, chat_day(stem)[1], note["title"] or "Chat")).lastrowid
    else:
        n = row[0]
    pos0 = position(stem, -1)
    later = [f for f in forgets if position(f[1], f[2]) > pos0]
    keep = [l for l in note["summary"] + note["facts"] if not (later and _hidden(l, pos0, later))]
    topics = [t for t in note["topics"] if not (later and _hidden(t, pos0, later))]
    if later and _hidden(note["title"] or "", pos0, later):
        note["title"] = "Chat"
    if _lookup_note(note):
        _put_chat_row(conn, n, "")      # only asked about earlier chats: nothing of its own to find
    else:
        _put_chat_row(conn, n, note["title"] or "Chat", ", ".join(topics), "\n".join(keep))
    # note = 2: written by a model (its title names the chat); 1: from the transcript
    kind = 1 if (note.get("source") or "fallback") == "fallback" else 2
    conn.execute("UPDATE chats SET note = ?, note_mtime = ?, title = ?, day = coalesce(day, ?), "
                 "rows = ? WHERE n = ?",
                 (kind, st.st_mtime, note["title"] or "Chat", day, _count_rows(conn, n), n))
    conn.execute("DELETE FROM links WHERE a = ?", (stem,))
    conn.executemany("INSERT OR IGNORE INTO links(a, b) VALUES (?, ?)",
                     [(stem, r) for r in note["related"] if r != stem])
    return n


def _lookup_note(note):
    """The fallback note of a chat that only asked about earlier chats."""
    return (note.get("title") == LOOKUP_TITLE and not note.get("facts") and
            all(l == LOOKUP_SUMMARY for l in note.get("summary") or []))


def _remove_chat(conn, n, stem):
    conn.execute("DELETE FROM docs WHERE rowid BETWEEN ? AND ?", (n * SPAN, n * SPAN + SPAN - 1))
    conn.execute("DELETE FROM chats WHERE n = ?", (n,))
    conn.execute("DELETE FROM links WHERE a = ? OR b = ?", (stem, stem))
    conn.execute("DELETE FROM forgets WHERE chat = ?", (stem,))


def _sync(conn, mem_dir, live_only=False):
    """Bring the index in line with the files. Plans with reads, then writes in one
    IMMEDIATE transaction only if something changed. Returns the number of changes."""
    transcripts, notes = scan(mem_dir, live_only)
    known = {}
    cols = "SELECT n, chat, loc, size, mtime, note, note_mtime FROM chats"
    if live_only:
        # per message: only the live chats, not the whole archive
        rows = conn.execute(cols + " WHERE loc LIKE 'chats/%'").fetchall()
        names = [x for x in transcripts if x not in set(r[1] for r in rows)][:900]
        if names:
            rows += conn.execute(cols + " WHERE chat IN (%s)" % ",".join("?" * len(names)),
                                 names).fetchall()
    else:
        rows = conn.execute(cols).fetchall()
    for r in rows:
        known[r[1]] = r
    todo = []
    for stem, (rel, path) in transcripts.items():
        try:
            st = os.stat(path)
        except OSError:
            continue
        r = known.get(stem)
        if r is not None and r[3] == st.st_size and abs(r[4] - st.st_mtime) < 1e-3 and r[2] == rel:
            continue
        if r is not None and r[3] == st.st_size and r[2] != rel:
            todo.append(("moved", stem, rel, st))
        else:
            todo.append(("index", stem, (rel, path), st))
    for stem, r in known.items():
        loc = r[2]
        if loc is None or stem in transcripts:
            continue
        if live_only:
            if not loc.startswith("chats/"):
                continue
            ap = os.path.join(mem_dir, "archive", stem + ".md")
            try:
                st = os.stat(ap)
            except OSError:
                st = None
            if st is not None and st.st_size == r[3]:
                todo.append(("moved", stem, "archive/" + stem, st))
                continue
        todo.append(("gone", stem, r, None))
    if not live_only:
        for stem, path in notes.items():
            try:
                mt = os.stat(path).st_mtime
            except OSError:
                continue
            r = known.get(stem)
            if r is None or not r[5] or abs(r[6] - mt) > 1e-3:
                todo.append(("note", stem, path, None))
        for stem, r in known.items():
            if r[5] and stem not in notes:
                todo.append(("unnote", stem, r, None))
    if not todo:
        return 0
    with _LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            forgets = _load_forgets(conn)
            for kind, stem, arg, st in todo:
                if kind == "moved":
                    conn.execute("UPDATE chats SET loc = ?, mtime = ? WHERE chat = ?",
                                 (arg, st.st_mtime, stem))
                elif kind == "index":
                    _index_transcript(conn, stem, arg[0], arg[1], forgets, st=st)
                elif kind == "gone":
                    n, has_note = arg[0], arg[5]
                    if has_note:
                        conn.execute("DELETE FROM docs WHERE rowid BETWEEN ? AND ?",
                                     (n * SPAN + 1, n * SPAN + SPAN - 1))
                        conn.execute("UPDATE chats SET loc = NULL, size = -1, turns = 0, rows = ? "
                                     "WHERE n = ?", (_count_rows(conn, n), n))
                    else:
                        _remove_chat(conn, n, stem)
                elif kind == "note":
                    _index_note(conn, stem, arg, forgets)
                elif kind == "unnote":
                    n = arg[0]
                    conn.execute("UPDATE chats SET note = 0, note_mtime = 0 WHERE n = ?", (n,))
                    conn.execute("DELETE FROM links WHERE a = ?", (stem,))
                    if stem in transcripts:
                        rel, path = transcripts[stem]
                        _index_transcript(conn, stem, rel, path, forgets, full=True)
                    else:
                        _remove_chat(conn, n, stem)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return len(todo)


def _with_index(mem_dir, fn, log=None, create=True):
    """Run fn(conn) on a valid index; a broken index is rebuilt once and fn retried.
    create=False: without an index do nothing and return None (the start-up sync builds
    it; a chat turn must not wait for a full build)."""
    for attempt in range(2):
        if not create and not os.path.exists(db_path(mem_dir)):
            return None
        conn = open_index(mem_dir, log)
        try:
            return fn(conn)
        except sqlite3.DatabaseError as e:
            if not _broken(e) or attempt:
                raise
            conn.close()
            conn = None
            with _LOCK, _FileLock(mem_dir):
                _discard(db_path(mem_dir), log)
        finally:
            if conn is not None:
                conn.close()


def sync(mem_dir, log=None):
    """Index new or changed transcripts and notes (startup, after compaction)."""
    if not os.path.isdir(mem_dir):
        return 0
    return _with_index(mem_dir, lambda c: _sync(c, mem_dir), log)


def update_chat(mem_dir, cid, log=None):
    """After nano_chat.py saved a turn: index the new turns of that transcript (and notice
    transcripts that compaction moved). Cheap: only chats/ is looked at."""
    if not os.path.isdir(mem_dir):
        return 0
    return _with_index(mem_dir, lambda c: _sync(c, mem_dir, live_only=True), log,
                       create=False) or 0


def remove_chat(mem_dir, cid, log=None):
    """After the user deleted a chat in the page."""
    stem = chat_stem(cid)
    if stem is None or not os.path.isdir(mem_dir):
        return False

    def go(conn):
        r = conn.execute("SELECT n, note FROM chats WHERE chat = ?", (stem,)).fetchone()
        if r is None:
            return False
        with _LOCK:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if r[1]:
                    conn.execute("DELETE FROM docs WHERE rowid BETWEEN ? AND ?",
                                 (r[0] * SPAN + 1, r[0] * SPAN + SPAN - 1))
                    conn.execute("UPDATE chats SET loc = NULL, size = -1, turns = 0 WHERE n = ?", (r[0],))
                else:
                    _remove_chat(conn, r[0], stem)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return True
    return bool(_with_index(mem_dir, go, log, create=False))


def known_forgets(mem_dir):
    """[(query, chat, turn)] recorded in the index and in memory/.forgets, read-only."""
    out = saved_forgets(mem_dir)
    conn = open_existing(mem_dir)
    if conn is None:
        return out
    try:
        for f in _load_forgets(conn):
            if f not in out:
                out.append(f)
        return out
    except sqlite3.DatabaseError:
        return out
    finally:
        conn.close()


def saved_forgets(mem_dir):
    """Forget commands saved by forget(): one 'chat<TAB>turn<TAB>query' line each. The
    transcripts hold them too, but a deleted chat must not bring forgotten words back
    when the index is rebuilt."""
    out = []
    try:
        text = _read(os.path.join(mem_dir, FORGETS_NAME))
    except OSError:
        return out
    for line in text.split("\n"):
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[1].strip().lstrip("-").isdigit() and parts[2].strip():
            f = (parts[2].strip(), parts[0].strip(), int(parts[1]))
            if f not in out:
                out.append(f)
    return out


def _save_forget(mem_dir, rec):
    q, stem, turn = rec
    if rec in saved_forgets(mem_dir):
        return
    line = "%s\t%d\t%s\n" % (stem.replace("\t", " "), turn, squash(q).replace("\t", " "))
    with io.open(os.path.join(mem_dir, FORGETS_NAME), "a", encoding="utf-8") as f:
        f.write(line)


def stats(mem_dir):
    def go(conn):
        c = conn.execute("SELECT count(*), coalesce(sum(note), 0), coalesce(sum(rows), 0) FROM chats").fetchone()
        return {"chats": c[0], "notes": c[1], "rows": c[2],
                "forgets": conn.execute("SELECT count(*) FROM forgets").fetchone()[0],
                "bytes": os.path.getsize(db_path(mem_dir))}
    return _with_index(mem_dir, go)


# ---------------------------------------------------------------------------
# "forget X": notes lose the matching lines, the index stops returning those turns.
# Transcripts stay as they are (the raw record; the owner can delete a chat).
# ---------------------------------------------------------------------------
def forget(mem_dir, query, chat=None, turn=None, log=None):
    """Apply 'forget <query>' to notes and the index. chat/turn: where the command was given
    (only what came before it is forgotten; None = everything so far). Returns
    {"notes": [changed note paths relative to memory/], "lines": [removed lines],
     "hidden": index rows hidden}. The caller commits the changed notes to git."""
    q = clean_forget(query)
    out = {"notes": [], "lines": [], "hidden": 0}
    if not q or not (forget_keywords(q) or len(_norm(q)) >= 3) or not os.path.isdir(mem_dir):
        return out
    stem = chat_stem(chat) if chat else None
    fpos = position(stem, turn if turn is not None else MAX_TURNS) if stem else ("\uffff", "", 0)
    changed = []
    for note in load_notes(mem_dir):
        if position(note["id"], -1) >= fpos:
            continue
        removed = []
        if note["title"] and matches(note["title"], q):
            removed.append(note["title"])
            note["title"] = "Chat"
        for key in ("summary", "facts", "topics"):
            keep = []
            for line in note[key]:
                (removed if matches(line, q) else keep).append(line)
            note[key] = keep
        if removed:
            if not note["summary"]:
                note["summary"] = ["(Some of this chat was forgotten on request.)"]
            write_note(mem_dir, note)
            changed.append(note)
            out["notes"].append(NOTES_DIR + "/" + note["id"] + ".md")
            out["lines"].extend(removed)
    if changed:
        write_index_md(mem_dir)
    rec = (q, stem or "\uffff", turn if turn is not None else 0)
    try:
        _save_forget(mem_dir, rec)
    except OSError as e:
        if log:
            log("recall: could not save the forget command: %s" % e)

    def go(conn):
        with _LOCK:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT OR IGNORE INTO forgets(query, chat, turn) VALUES (?, ?, ?)", rec)
                hidden = _apply_forget(conn, rec)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        _sync(conn, mem_dir)
        return hidden
    try:
        out["hidden"] = _with_index(mem_dir, go, log)
    except (sqlite3.DatabaseError, RecallError, OSError) as e:
        if log:
            log("recall: forget not applied to the index: %s" % e)
    return out


# ---------------------------------------------------------------------------
# When does a message ask about earlier chats?
# ---------------------------------------------------------------------------
def _rx(*parts):
    return re.compile("|".join(parts))


_PAST_VERB = (r"(?:talk|talked|talking|discuss|discussed|discussing|chat|chatted|chatting|"
              r"decide|decided|conclude|concluded|agree|agreed|cover|covered|"
              r"come up with|figure out|figured out|settle on|settled on|go over|went over|plan|planned)")
_CHAT_NOUN = r"(?:chat|chats|conversation|conversations|convo|convos|session|sessions|thread|threads|discussion|discussions)"
_RO_NOUN = r"(?:chat|chatul|chat-ul|conversatie|conversatia|conversatii|discutie|discutia|discutii|sesiune|sesiunea)"

STRONG = _rx(
    # English
    r"\bwhat (?:did|have|had|were) we(?: two| both)? (?:ever |already |just |been |once )?" + _PAST_VERB + r"\b",
    r"\b(?:did|have|had) we (?:ever |already |once |previously |before |not )?"
    r"(?:talk|talked|discuss|discussed|chat|chatted|speak|spoke|spoken|cover|covered|go over|gone over|"
    r"went over)\b",
    r"\b(?:did|have|had) i (?:ever |already |once |previously |not )?(?:tell|told|ask|asked|show|showed) you\b",
    r"\bwe (?:already |once |previously |just |have |had )?(?:talked|discussed|chatted|spoke|were talking|"
    r"were discussing|went over|covered|had a chat|had a conversation)\b",
    r"\b(?:last|previous|other) time\b",
    r"\b(?:other|previous|earlier|last|older|past|another|different|old|recent|prior|first) " + _CHAT_NOUN + r"\b",
    r"\b(?:the|that|our) " + _CHAT_NOUN + r" (?:we had|from|about|where|in which|when|on)\b",
    r"\bremember when\b",
    # "remember the camera lens?" (a question; "remember that ..." is the memory command)
    r"^\W*(?:hey |so |and |also |ok |okay |but )?remember (?:the|our|my|those|this|which|what|how|"
    r"where|who|why)\b[^.!\n]*\?",
    r"\b(?:do|did|can|could|would) you (?:still |even )?(?:remember|recall)\b",
    r"\byou (?:still )?remember\b",
    r"\bremind me (?:what|when|which|where|how|who|about|of)\b",
    r"\b(?:yesterday|last (?:night|week|month)|the other day|earlier today|this morning|a while ago|"
    r"some time ago|previously|earlier) (?:we|you|i) (?:talked|discussed|said|told|mentioned|chatted|spoke|"
    r"suggested|recommended|explained|wrote|gave|showed|asked)\b",
    # only "what was the" is the phrase: the words up to "you/we ..." are what is asked about
    r"\bwhat (?:was|were) (?:the|that)(?= [\w ]{1,40}? (?:you|we) (?:recommended|suggested|mentioned|"
    r"talked about|discussed|found|picked|chose)\b)",
    # Romanian (matched on text without diacritics)
    r"\bce (?:am|ati|ai|mi-ai|mi ai|ne-am|ti-am) (?:mai )?(?:vorbit|discutat|zis|spus|stabilit|hotarat|decis|"
    r"povestit|convenit|recomandat|sugerat)\b",
    r"\b(?:am|ati|ai) (?:mai )?(?:vorbit|discutat|povestit) (?:noi )?(?:despre|de|ieri|atunci|data|ultima|"
    r"candva|deja|vreodata|mai devreme|alaltaieri|saptamana|aseara|azi)\b",
    r"\b(?:data|dati) (?:trecuta|cealalta|precedenta|anterioara)\b",
    r"\bultima (?:data|oara)\b",
    r"\b(?:ultima|ultimul|alt|alta|un alt|o alta|celalalt|cealalta|precedentul|precedenta|vechiul|vechea) "
    + _RO_NOUN + r"\b",
    r"\b" + _RO_NOUN + r" (?:de ieri|de alaltaieri|de azi|de dimineata|de aseara|de data trecuta|anterior|"
    r"anterioara|trecut|trecuta|precedent|precedenta|cealalta|celalalt|in care|de saptamana|de luna)\b",
    r"\b(?:iti|va|ti|iti mai|va mai) (?:amintesti|amintiti|aduci aminte|aduceti aminte)\b",
    r"\b(?:mai )?(?:tii|tineti) minte (?:ce|cand|cum|unde|despre|de|daca|ca)\b",
    r"\bmai (?:tii|tineti) minte\b",
    r"\bcand am (?:vorbit|discutat)\b",
    r"\bdespre ce am\b",
    r"\b(?:ieri|alaltaieri|aseara|saptamana trecuta|data trecuta|mai demult|candva|atunci) "
    r"(?:mi-ai|ai|am|ti-am) (?:spus|zis|vorbit|discutat|recomandat|sugerat|explicat|aratat|povestit)\b",
)

WEAK = _rx(
    r"\bwhat (?:did|have|had) (?:we|i|you) (?:just |once |already )?(?:say|said|tell|told|suggest|suggested|"
    r"recommend|recommended|mention|mentioned|write|wrote)\b",
    r"\byou (?:said|told me|mentioned|suggested|recommended|explained|wrote|gave me|showed me|sent me|promised)\b",
    r"\b(?:earlier|before|previously) you\b",
    r"\bi (?:told|showed|gave|sent) you\b",
    r"\bmi-?ai (?:spus|zis|recomandat|sugerat|aratat|explicat|dat|scris|povestit|trimis)\b",
    r"\bti-?am (?:spus|zis|aratat|povestit|trimis|scris)\b",
    r"\bai (?:spus|zis|mentionat|recomandat) (?:ca|mai devreme|atunci|odata)\b",
)

RECENCY = _rx(
    r"\b(?:last|previous) time\b", r"\b(?:data|dati) (?:trecuta|precedenta|anterioara)\b",
    r"\bultima (?:data|oara)\b", r"\b(?:last|previous|most recent|latest) " + _CHAT_NOUN + r"\b",
    r"\bultima " + _RO_NOUN + r"\b", r"\b(?:ultimul|precedentul|precedenta) " + _RO_NOUN + r"\b",
    r"\b" + _RO_NOUN + r" (?:trecut|trecuta|anterior|anterioara|precedent|precedenta)\b",
)

CHAT_REF = re.compile(r"\b(?:the|that|our|those|this|my|your|a|an|one) (?:[\w-]+ ){0,3}?" + _CHAT_NOUN +
                      r"\b|\b(?:chatul|chat-ul|conversatia|discutia|conversatiile|discutiile)\b")


def detect(text, history=None, terms=None):
    """('strong'|'weak', spans, recency) when the message asks about earlier chats, else None.
    A weak phrase ("you said", "mi-ai spus") counts only when the current chat (history:
    text or list of (user, answer)) does not already contain the words asked about."""
    f = fold(text)
    spans = [m.span() for m in STRONG.finditer(f)]
    strength = "strong" if spans else None
    if not spans:
        spans = [m.span() for m in WEAK.finditer(f)]
        if spans:
            strength = "weak"
    if not strength:
        return None
    recency = bool(RECENCY.search(f))
    if strength == "weak":
        if terms is None:
            terms = query_terms(text, spans)
        if not terms:
            return None
        if history:
            if not isinstance(history, str):
                history = "\n".join(u + "\n" + a for u, a in history)
            found = Matcher(terms).count(history)
            if len(found) == len(terms):
                return None
    return {"strength": strength, "spans": spans, "recency": recency}


def query_terms(text, spans=()):
    """Content words of a message: stopwords (EN+RO), question words and time words out."""
    f = fold(text)
    for a, b in spans:
        f = f[:a] + " " * (b - a) + f[b:]
    acronyms = set(fold(w) for w in re.findall(r"\b[A-Z]{2,4}\b", text or "")) - _NOT_ACRONYMS
    out, seen = [], set()
    for w in WORD_RE.findall(f):
        if w in seen:
            continue
        if w.isdigit():
            if len(w) < 2 or (len(w) == 4 and w.startswith("20")):
                continue
        elif w not in acronyms and (len(w) < 3 or w in STOP):
            continue
        seen.add(w)
        out.append(w)
    if len(out) > MAX_TERMS:
        keep = set(sorted(out, key=lambda w: -len(w))[:MAX_TERMS])
        out = [w for w in out if w in keep]
    return out


# ---------------------------------------------------------------------------
# Time hints: "yesterday", "ieri", "last week", "on Monday", "in December", "16.12.2026"
# ---------------------------------------------------------------------------
_MONTH_NAMES = {
    "january": 1, "ianuarie": 1, "jan": 1, "ian": 1,
    "february": 2, "februarie": 2, "feb": 2,
    "march": 3, "martie": 3, "mar": 3,
    "april": 4, "aprilie": 4, "apr": 4,
    "may": 5, "mai": 5,
    "june": 6, "iunie": 6, "jun": 6, "iun": 6,
    "july": 7, "iulie": 7, "jul": 7, "iul": 7,
    "august": 8, "aug": 8,
    "september": 9, "septembrie": 9, "sep": 9, "sept": 9,
    "october": 10, "octombrie": 10, "oct": 10,
    "november": 11, "noiembrie": 11, "nov": 11, "noi": 11,
    "december": 12, "decembrie": 12, "dec": 12,
}
_MONTH_ANY = "|".join(sorted(_MONTH_NAMES, key=len, reverse=True))
_MONTH_FULL = ("january|february|march|april|june|july|august|september|october|november|december|"
               "ianuarie|februarie|martie|aprilie|iunie|iulie|septembrie|octombrie|noiembrie|decembrie")
_NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10, "couple of": 2, "few": 3,
              "o": 1, "un": 1, "una": 1, "doua": 2, "doi": 2, "trei": 3, "patru": 4, "cinci": 5,
              "sase": 6, "sapte": 7, "opt": 8, "noua": 9, "zece": 10, "cateva": 3, "cativa": 3}
_NUM = r"(\d{1,3}|a|an|one|two|three|four|five|six|seven|eight|nine|ten|couple of|few|o|un|una|doua|doi|trei|patru|cinci|sase|sapte|opt|noua|zece|cateva|cativa)"
_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5,
             "sunday": 6, "luni": 0, "lunea": 0, "marti": 1, "martea": 1, "miercuri": 2,
             "miercurea": 2, "joi": 3, "joia": 3, "vineri": 4, "vinerea": 4, "sambata": 5,
             "duminica": 6}


def _num(s):
    return int(s) if s.isdigit() else _NUM_WORDS.get(s, 1)


def _date(y, m, d):
    try:
        return datetime.date(y, m, d)
    except ValueError:
        return None


def _month_range(y, m):
    start = datetime.date(y, m, 1)
    end = (datetime.date(y + (m == 12), m % 12 + 1, 1) - datetime.timedelta(days=1))
    return start, end


def _past_month(today, m, year=None):
    y = year or (today.year if m <= today.month else today.year - 1)
    return _month_range(y, m)


def parse_time(text, now=None):
    """{'start', 'end' (datetime.date), 'label', 'spans'} for the first time hint, else None."""
    f = fold(text)
    today = (now or datetime.datetime.now()).date()
    day = datetime.timedelta(days=1)

    def one(d, label):
        return d, d, label

    rules = [
        (r"\b(20\d\d)-(\d{1,2})-(\d{1,2})\b",
         lambda m: one(_date(int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(0))),
        (r"\b(\d{1,2})[./](\d{1,2})[./](20\d\d|\d\d)\b",
         lambda m: one(_date(int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0),
                             int(m.group(2)), int(m.group(1))), m.group(0))),
        (r"\b(\d{1,2})(?:st|nd|rd|th)?(?: of)? (" + _MONTH_ANY + r")\b\.?(?:,? (20\d\d))?",
         lambda m: _day_month(today, int(m.group(1)), _MONTH_NAMES[m.group(2)], m.group(3), m.group(0))),
        (r"\b(" + "|".join(k for k in _MONTH_NAMES if k not in ("mai", "noi", "mar")) +
         r")\.? (\d{1,2})(?:st|nd|rd|th)?\b(?:,? (20\d\d))?",
         lambda m: _day_month(today, int(m.group(2)), _MONTH_NAMES[m.group(1)], m.group(3), m.group(0))),
        (r"\b(?:the )?day before yesterday\b|\balaltaieri\b|\balaltaseara\b",
         lambda m: one(today - 2 * day, "two days ago")),
        (r"\blast night\b|\baseara\b|\bieri seara\b",
         lambda m: (today - day, today, "last night")),
        (r"\byesterday\b|\bieri\b", lambda m: one(today - day, "yesterday")),
        (r"\btoday\b|\bthis morning\b|\bearlier today\b|\btonight\b|\bazi\b|\bastazi\b|"
         r"\bde dimineata\b|\bin dimineata asta\b", lambda m: one(today, "today")),
        (r"\b" + _NUM + r" days? ago\b|\bacum " + _NUM + r" (?:zile|zi)\b",
         lambda m: _ago(today, _num(m.group(1) or m.group(2)), 1, m.group(0))),
        (r"\b" + _NUM + r" weeks? ago\b|\bacum " + _NUM + r" (?:saptamani|saptamana)\b",
         lambda m: _ago(today, 7 * _num(m.group(1) or m.group(2)), 3, m.group(0))),
        (r"\b" + _NUM + r" months? ago\b|\bacum " + _NUM + r" (?:luni|luna)\b",
         lambda m: _ago(today, 30 * _num(m.group(1) or m.group(2)), 12, m.group(0))),
        (r"\blast weekend\b|\bweekend-?ul trecut\b",
         lambda m: _weekend(today, True)),
        (r"\bthis weekend\b|\bweekend-?ul (?:asta|acesta)\b|\bin weekend\b|\bover the weekend\b",
         lambda m: _weekend(today, False)),
        (r"\blast week\b|\bthe week before\b|\bprevious week\b|\bsaptamana (?:trecuta|dinainte)\b",
         lambda m: (today - datetime.timedelta(days=today.weekday() + 7),
                    today - datetime.timedelta(days=today.weekday() + 1), "last week")),
        (r"\bthis week\b|\bearlier this week\b|\bsaptamana (?:asta|aceasta|curenta)\b",
         lambda m: (today - datetime.timedelta(days=today.weekday()), today, "this week")),
        (r"\blast month\b|\bprevious month\b|\bluna trecuta\b",
         lambda m: _past_month(today, (today.month - 2) % 12 + 1) + ("last month",)),
        (r"\bthis month\b|\bluna (?:asta|aceasta|curenta)\b",
         lambda m: (today.replace(day=1), today, "this month")),
        (r"\blast year\b|\banul trecut\b",
         lambda m: (datetime.date(today.year - 1, 1, 1), datetime.date(today.year - 1, 12, 31), "last year")),
        (r"\b(?:on |last |this past |past |pe |de |din |de la )?"
         r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday|lunea|martea|miercurea|joia|"
         r"vinerea|sambata|duminica|marti|miercuri|joi|vineri)(?: (?:trecuta|trecut))?\b",
         lambda m: _weekday(today, _WEEKDAYS[m.group(1)], m.group(0))),
        (r"(?:^|[^\w ]\s*|\b(?:pe|de|din|de la|ce am vorbit|am vorbit|vorbit|discutat) )(luni)\b(?! de)",
         lambda m: _weekday(today, 0, "luni")),
        (r"\b(?:in|during|last|since|back in|early|late|mid|from|din|luna|pe|de) (" + _MONTH_FULL +
         r"|may|luna mai)\b(?: (20\d\d))?",
         lambda m: _named_month(today, m)),
        (r"\b(?:in|din) luna (mai)\b|\bluna (mai)\b",
         lambda m: _past_month(today, 5) + ("May",)),
        (r"\b(" + _MONTH_FULL + r") (20\d\d)\b",
         lambda m: _past_month(today, _MONTH_NAMES[m.group(1)], int(m.group(2))) + (m.group(0),)),
        (r"\bin (20\d\d)\b|\bin anul (20\d\d)\b",
         lambda m: (datetime.date(int(m.group(1) or m.group(2)), 1, 1),
                    datetime.date(int(m.group(1) or m.group(2)), 12, 31), m.group(1) or m.group(2))),
    ]
    for pat, fn in rules:
        m = re.search(pat, f)
        if not m:
            continue
        try:
            got = fn(m)
        except (ValueError, KeyError):
            continue
        if not got or got[0] is None:
            continue
        start, end, label = got
        if start > end:
            start, end = end, start
        end = min(end, today)
        return {"start": min(start, end), "end": end, "label": squash(label), "spans": [m.span()]}
    return None


def _day_month(today, d, mth, year, label):
    y = int(year) if year else today.year
    dt = _date(y, mth, d)
    if dt is None:
        return None
    if not year and dt > today:
        dt = _date(y - 1, mth, d)
    return dt, dt, label


def _ago(today, n, slack, label):
    d = today - datetime.timedelta(days=n)
    return d - datetime.timedelta(days=slack), min(today, d + datetime.timedelta(days=slack)), label


def _weekend(today, last):
    """last weekend: Saturday-Sunday before this week's Monday. 'the weekend': the current
    one on a Saturday or Sunday, else the last one (only the past is searched)."""
    monday = today - datetime.timedelta(days=today.weekday())
    sat = monday - datetime.timedelta(days=2)
    if not last and today.weekday() >= 5:
        sat = monday + datetime.timedelta(days=5)
    return sat, sat + datetime.timedelta(days=1), "last weekend" if last else "the weekend"


def _weekday(today, wd, label):
    back = (today.weekday() - wd) % 7 or 7
    d = today - datetime.timedelta(days=back)
    return d, d, label.strip()


def _named_month(today, m):
    name = m.group(1)
    if name == "luna mai":
        name = "mai"
    year = int(m.group(2)) if m.group(2) else None
    return _past_month(today, _MONTH_NAMES[name], year) + (MONTHS_LONG[_MONTH_NAMES[name] - 1],)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def human_day(day, hm="", now=None):
    """'today 09:30', 'yesterday 21:05', 'Wed 16 Dec', 'Wed 16 Dec 2025'."""
    today = (now or datetime.datetime.now()).date()
    try:
        d = datetime.datetime.strptime(day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return day or ""
    if d == today:
        return ("today " + hm).strip()
    if d == today - datetime.timedelta(days=1):
        return ("yesterday " + hm).strip()
    s = "%s %d %s" % (DAYS[d.weekday()], d.day, MONTHS[d.month - 1])
    return s if d.year == today.year else "%s %d" % (s, d.year)


def _title_trigger(conn, f, terms):
    """A message that names a past chat: 'the desk chat' (a chat named as a noun plus a word
    of some chat's title or topics), or a note title of 3+ words written out."""
    if not terms:
        return None
    expr = " OR ".join(fts_term(t) for t in terms)
    try:
        rows = conn.execute("SELECT rowid, title FROM docs WHERE docs MATCH ? LIMIT 50",
                            ("{title topics} : (%s)" % expr,)).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    if CHAT_REF.search(f):
        return "title"
    nf = " " + _norm(f) + " "
    for rid, title in rows:
        nt = _norm(title or "")
        if len([w for w in nt.split() if w not in STOP]) >= 3 and (" " + nt + " ") in nf:
            # a model-written title only: a fallback title is the first message itself,
            # and asking the same question again is not asking about that chat
            r = conn.execute("SELECT note FROM chats WHERE n = ?", (rid // SPAN,)).fetchone()
            if r and r[0] == 2:
                return "title"
    return None


RANK_DEPTH = 8          # chats scored row by row after the per-chat first pass


def _rank(conn, terms, excl, th, recency, now):
    """Chats for the query words, best first.
    First pass, per chat and done by SQLite (fast however many rows match): for every
    word, how many pieces of the chat contain it and whether its note or title does.
    Second pass, only for the best RANK_DEPTH chats: score each matching piece (a piece
    with several of the words beats several pieces with one each) and keep the best
    pieces for the snippets."""
    total_rows = conn.execute("SELECT coalesce(sum(rows), 0) FROM chats").fetchone()[0] or 1
    per = []
    for t in terms:
        q = fts_term(t)
        try:
            counts = conn.execute("SELECT rowid / %d, count(*), min(rowid %% %d) FROM docs "
                                  "WHERE docs MATCH ? GROUP BY 1" % (SPAN, SPAN), (q,)).fetchall()
            meta = set(r[0] // SPAN for r in conn.execute(
                "SELECT rowid FROM docs WHERE docs MATCH ?", ("{title topics} : " + q,)))
        except sqlite3.OperationalError:
            continue
        df = sum(c for _, c, _ in counts)
        idf = math.log(1.0 + (total_rows + 1.0) / (df + 0.5))
        per.append((idf, q, dict((n, (c, m == 0)) for n, c, m in counts), meta))
    if not per:
        return []
    idf_sum = sum(p[0] for p in per)
    first = {}
    for i, (idf, q, counts, meta) in enumerate(per):
        for n, (c, note_hit) in counts.items():
            if n in excl:
                continue
            w = META_WEIGHT if n in meta else (NOTE_WEIGHT if note_hit else 1.0)
            got = first.setdefault(n, [0.0, set()])
            got[0] += idf * w * (1.0 + 0.15 * min(c - 1, 3))
            got[1].add(i)
    if not first:
        return []
    today = (now or datetime.datetime.now()).date()
    # (score, day, hm, chat, n, coverage, multiplier, in range): tuples, for speed
    cands = []
    for n, day, hm, chat in conn.execute("SELECT n, day, hm, chat FROM chats"):
        got = first.get(n)
        if got is None:
            continue
        cov = sum(per[i][0] for i in got[1]) / idf_sum
        d = _day(day, today)
        inr = (th is None) or th["start"] <= d <= th["end"]
        mult = (2.5 if inr else 0.4) if th else 1.0
        mult *= 1.0 + 0.25 * 0.5 ** (max(0, (today - d).days) / 21.0)
        cands.append((got[0] * (0.35 + 0.65 * cov) * mult, day or "", hm or "", chat, n, cov, mult, inr))
    if th and any(c[7] for c in cands):
        cands = [c for c in cands if c[7]]
    if not cands:
        return []
    cands.sort(key=lambda c: (-c[0], c[3]))
    if recency:
        # "last time": the newest of the good first-pass matches is always looked at
        good = [c for c in cands if c[0] >= 0.5 * cands[0][0]]
        newest = max(good, key=lambda c: (c[1], c[2], c[3]))
        cands.remove(newest)
        cands.insert(0, newest)
    info = _chat_info(conn, [c[4] for c in cands[:RANK_DEPTH]])
    top = []
    for sc, day, hm, chat, n, cov, mult, inr in cands[:RANK_DEPTH]:
        r = info[n]
        top.append({"n": n, "chat": chat, "loc": r[2], "day": r[3], "hm": r[4] or "",
                    "title": r[5] or "Chat", "note": bool(r[6]), "cov": cov, "in_range": inr,
                    "mult": mult, "score": sc, "rows": []})
    # second pass: the matching pieces of the top chats only
    ranges = " OR ".join("rowid BETWEEN %d AND %d" % (c["n"] * SPAN, c["n"] * SPAN + SPAN - 1)
                         for c in top)
    rows = {}
    for idf, q, counts, meta in per:
        for (r,) in conn.execute("SELECT rowid FROM docs WHERE docs MATCH ? AND (%s)" % ranges, (q,)):
            n = r // SPAN
            w = META_WEIGHT if (r % SPAN == 0 and n in meta) else (NOTE_WEIGHT if r % SPAN == 0 else 1.0)
            rows[r] = rows.get(r, 0.0) + idf * w
    by_chat = {}
    for r, sc in rows.items():
        by_chat.setdefault(r // SPAN, []).append((sc, r))
    for c in top:
        lst = sorted(by_chat.get(c["n"], []), key=lambda x: (-x[0], x[1]))
        c["rows"] = lst
        if lst:
            s = lst[0][0] + 0.3 * (lst[1][0] if len(lst) > 1 else 0) + 0.15 * (lst[2][0] if len(lst) > 2 else 0)
            c["score"] = s * (0.35 + 0.65 * c["cov"]) * c["mult"]
    out = sorted(top, key=lambda c: (-c["score"], c["chat"]))
    best = out[0]
    linked = set()
    for a, b in conn.execute("SELECT a, b FROM links WHERE a = ? OR b = ?", (best["chat"], best["chat"])):
        linked.add(b if a == best["chat"] else a)
    for c in out[1:]:
        if c["chat"] in linked:
            c["score"] *= 1.15
    out.sort(key=lambda c: (-c["score"], c["chat"]))
    top_s = out[0]["score"]
    out = [c for c in out if c["score"] >= KEEP_RATIO * top_s]
    if recency:
        good = [c for c in out if c["score"] >= 0.5 * top_s]
        if good:
            newest = max(good, key=lambda c: (c["day"] or "", c["hm"], c["chat"]))
            out.remove(newest)
            out.insert(0, newest)
    return out


_DAYS = {}


def _day(s, default):
    d = _DAYS.get(s)
    if d is None:
        try:
            d = datetime.datetime.strptime(s, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return default
        if len(_DAYS) > 5000:
            _DAYS.clear()
        _DAYS[s] = d
    return d


def _chat_info(conn, ns):
    info = {}
    for i in range(0, len(ns), 500):
        part = ns[i:i + 500]
        for r in conn.execute("SELECT n, chat, loc, day, hm, title, note FROM chats WHERE n IN (%s)"
                              % ",".join("?" * len(part)), part):
            info[r[0]] = r
    return info


def _recent(conn, excl, th, limit):
    """The most recent chats (in the time range, if any) that have something to quote.
    Skipped: chats that only asked about earlier chats (none of their turns are indexed,
    and their note is the lookup note) and chats whose words were all forgotten."""
    sql = ("SELECT n, chat, loc, day, hm, title, note FROM chats "
           "WHERE (rows > 1 OR (note > 0 AND title != ?))")
    args = [LOOKUP_TITLE]
    if th:
        sql += " AND day BETWEEN ? AND ?"
        args += [th["start"].isoformat(), th["end"].isoformat()]
    if excl:
        sql += " AND n NOT IN (%s)" % ",".join("?" * len(excl))
        args += sorted(excl)
    rows = conn.execute(sql + " ORDER BY day DESC, chat DESC LIMIT ?", args + [limit]).fetchall()
    return [{"n": r[0], "chat": r[1], "loc": r[2], "day": r[3], "hm": r[4] or "", "title": r[5] or "Chat",
             "note": bool(r[6]), "score": 1.0, "rows": [], "cov": 0.0, "in_range": True}
            for r in rows]


def _overview_rows(conn, n, k=4):
    """For a chat quoted without matching words ("the last chat"): the first piece of its
    first two and last two turns, i.e. how it began (the first message names the topic)
    and where it ended."""
    first = {}
    for (r,) in conn.execute("SELECT rowid FROM docs WHERE rowid BETWEEN ? AND ?",
                             (n * SPAN + 1, n * SPAN + SPAN - 1)):
        t = (r % SPAN - 1) // 100
        if t not in first or r < first[t]:
            first[t] = r
    turns = sorted(first)
    if len(turns) > k:
        turns = turns[:k // 2] + turns[-(k - k // 2):]
    return [first[t] for t in turns]


def _window(text, matcher, max_words):
    """The part of text (max_words words) with the most query words."""
    toks = text.split()
    if len(toks) <= max_words:
        return text, False, False
    if not matcher:
        return " ".join(toks[:max_words]), False, True
    hits = _hits(matcher, text, toks)
    best, best_i, cur = -1, 0, sum(hits[:max_words])
    best, best_i = cur, 0
    for i in range(1, len(toks) - max_words + 1):
        cur += hits[i + max_words - 1] - hits[i - 1]
        if cur > best:
            best, best_i = cur, i
    if best_i > 0 and best > 0:
        best_i = max(0, best_i - 3)       # a little context before the first hit
    end = min(len(toks), best_i + max_words)
    return " ".join(toks[best_i:end]), best_i > 0, end < len(toks)


def _hits(matcher, text, toks):
    """1/0 per word of text: does it match a query word (cached per text: _fit asks again
    with shorter windows)."""
    key = ("\x00text", text)
    got = matcher.memo.get(key)
    if got is None:
        ftoks = fold(text).split()          # one fold for the whole text, not per word
        if len(ftoks) != len(toks):
            ftoks = [fold(t) for t in toks]
        hits = matcher.hits
        got = matcher.memo[key] = [1 if hits(_NONWORD_RE.sub("", t)) else 0 for t in ftoks]
    return got


_NONWORD_RE = re.compile(r"[^\w]")


def _snip(text, matcher, max_words):
    w, cut_l, cut_r = _window(squash(text), matcher, max_words)
    return ("\u2026" if cut_l else "") + w + ("\u2026" if cut_r else "")


def _contained(text, seen_words, share=0.75):
    """Already said: most of its words were quoted above (a note line repeating a turn)."""
    ws = set(w for w in WORD_RE.findall(fold(text)) if w not in STOP and len(w) > 2)
    if not ws:
        return True
    return len(ws & seen_words) / float(len(ws)) >= share


# What the model should say when recall finds nothing. The exact sentence: told only
# "say you can't find it", the 0.8B answered "No." to "what's happening in the last session?"
_SAY = {
    "en": {"none": "I don't have any earlier chats saved yet.",
           "about": "I couldn't find an earlier chat about \u201c%s\u201d.",
           "from": "I couldn't find a chat from %s.",
           "ask": "Ask me again with another word from that chat, or the day we talked.",
           "ask_word": "Ask me again with a word from that chat.",
           # recap of the most recent chat(s): the start of the answer (a small model
           # continues it instead of echoing the instructions or answering "No.")
           "last": "Last time we talked about", "lasts": "Recently we talked about",
           "recap": '(Answer only from these notes. Begin your answer with: "%s")',
           "match": ("(Answer from these notes; if several chats fit, combine them and name the chat for "
                     "each part. If they don't cover the question, say so instead of guessing.)")},
    "ro": {"none": "Nu am \u00eenc\u0103 nicio conversa\u021bie anterioar\u0103 salvat\u0103.",
           "about": "Nu am g\u0103sit nicio conversa\u021bie anterioar\u0103 despre \u201e%s\u201d.",
           "from": "Nu am g\u0103sit nicio conversa\u021bie din %s.",
           "ask": "\u00centreab\u0103-m\u0103 din nou cu alt cuv\u00e2nt din ea sau cu ziua \u00een care "
                  "am vorbit.",
           "ask_word": "\u00centreab\u0103-m\u0103 din nou cu un cuv\u00e2nt din ea.",
           "last": "Ultima dat\u0103 am vorbit despre", "lasts": "Recent am vorbit despre",
           "recap": "(R\u0103spunde \u00een rom\u00e2n\u0103, doar din aceste note. \u00cencepe "
                    "r\u0103spunsul cu: \u201e%s\u201d)",
           "match": ("(R\u0103spunde \u00een rom\u00e2n\u0103, din aceste note; dac\u0103 se potrivesc mai "
                     "multe conversa\u021bii, combin\u0103-le \u0219i nume\u0219te conversa\u021bia pentru "
                     "fiecare parte. Dac\u0103 nu acoper\u0103 \u00eentrebarea, spune asta \u00een loc "
                     "s\u0103 ghice\u0219ti.)")},
}
_RO_HINTS = set("""ce am ai ati despre ultima ultimul data oara vorbit discutat cand unde care si sau
pe la din cu nu mi mai este sunt s-a intamplat conversatie conversatia conversatii sesiune sesiunea
ieri azi aseara saptamana trecuta zis spus tii minte iti amintesti cum noi tu eu asta acum""".split())
_EN_HINTS = set("""what did we you the about last time talk talked when where which and or on in with
is was were chat session conversation yesterday today remember happened happening how our my
your this that recap tell said""".split())


def lang_of(text):
    """'ro' or 'en': which language to put the "nothing found" sentence in."""
    t = text or ""
    if re.search(u"[\u0103\u00e2\u00ee\u0219\u021b\u015f\u0163\u0102\u00c2\u00ce\u0218\u021a]", t):
        return "ro"
    words = WORD_RE.findall(fold(t))
    ro = sum(1 for w in words if w in _RO_HINTS)
    en = sum(1 for w in words if w in _EN_HINTS)
    return "ro" if ro > en else "en"


_EN_NAMES = re.compile(r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|january|"
                       r"february|march|april|may|june|july|august|september|october|november|"
                       r"december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b")


def bare_time(label):
    """'on wednesday' -> 'Wednesday', 'in march' -> 'March': to follow "from"."""
    s = re.sub(r"^(?:on|in|at|during|pe|in|din|la)\s+", "", (label or "").strip(), flags=re.I)
    return _EN_NAMES.sub(lambda m: m.group(0).capitalize(), s)


def _not_found(terms, th, n_chats, lang="en", asked=True):
    """The block when nothing matches, with the sentence to say. asked: the message is
    about earlier chats (else the Recall chip was on for an ordinary question: say it,
    then answer as usual)."""
    say = _SAY.get(lang) or _SAY["en"]
    if n_chats == 0:
        first, why = say["none"], "none saved yet"
    elif terms:
        first = say["about"] % " ".join(terms[:4])
        why = 'none of the %d earlier chats is about "%s"%s' % (
            n_chats, ", ".join(terms), (" (" + th["label"] + ")") if th else "")
    else:
        first = say["from"] % bare_time(th["label"] if th else "")
        why = "none from %s" % (bare_time(th["label"]) if th else "then")
    if not asked:
        return '(Earlier chats: %s. Start your answer with "%s", then answer as usual.)' % (why, first)
    if n_chats == 0:
        return '(Earlier chats: %s. Reply exactly: "%s")' % (why, first)
    return '(Earlier chats: %s. Reply exactly: "%s %s")' % (why, first, say["ask"] if terms else say["ask_word"])


def _compose(conn, mem_dir, chosen, terms, th, n_chats, budget, est, now, mode="match", lang="en",
             asked=True):
    """The block and the page's sources. mode: 'match' (chats about the words), 'recent'
    (the most recent chats: no words, e.g. "what did we talk about last time?"), 'fallback'
    (recent too, after the words found nothing in a "last time" question)."""
    matcher = Matcher(terms) if terms and mode == "match" else None
    label = ", ".join(terms)
    if not chosen:
        return _not_found(terms, th, n_chats, lang, asked), []
    ids = set()
    for c in chosen:
        n = c["n"]
        ids.add(n * SPAN)
        turn_rows = [r for s, r in c["rows"] if r % SPAN][:4]
        if not turn_rows:
            turn_rows = _overview_rows(conn, n)
        c["turn_rows"] = turn_rows
        for r in turn_rows:
            ids.add(r)
            ids.add(n * SPAN + 1 + ((r % SPAN - 1) // 100) * 100)
    texts = {}
    idl = sorted(ids)
    for i in range(0, len(idl), 500):
        part = idl[i:i + 500]
        for r in conn.execute("SELECT rowid, title, topics, q, a FROM docs WHERE rowid IN (%s)"
                              % ",".join("?" * len(part)), part):
            texts[r[0]] = r
    what = ' about "%s"' % label if terms else ""
    when = " (%s)" % th["label"] if th else ""
    say = _SAY.get(lang) or _SAY["en"]
    if mode == "match" or (mode == "recent" and th):
        head = "Notes from earlier chats%s%s:" % (what if mode == "match" else "", when)
        tail = say["match"]
    elif mode == "recent":
        head = "Notes from the most recent earlier chat%s:" % ("s" if len(chosen) > 1 else "")
        tail = say["recap"] % say["last" if len(chosen) == 1 else "lasts"]
    else:
        head = ('No earlier chat is about "%s". Notes from the most recent earlier chat:' % label)
        tail = ('(If these notes answer the question, answer from them and name the chat. If not, '
                'reply exactly: "%s %s")' % (say["about"] % " ".join(terms[:4]), say["ask"]))
    headers = []
    for c in chosen:
        t = squash(c["title"]).replace('"', "'")
        if len(t) > 60:
            t = t[:59].rsplit(" ", 1)[0] + "\u2026"
        headers.append('[Chat "%s" \u00b7 %s]' % (t, human_day(c["day"], c["hm"], now)))
    while True:
        room = budget - est(head + "\n" + tail) - sum(est(h + "\n") for h in headers) - 2
        if len(chosen) == 1 or room >= 45 * len(chosen):
            break
        chosen, headers = chosen[:-1], headers[:-1]     # small budget: fewer chats, not none
    shares = {1: [1.0], 2: [0.6, 0.4], 3: [0.45, 0.33, 0.22]}.get(len(chosen), [1.0 / len(chosen)] * len(chosen))
    seen = set()
    groups = []
    carry = 0
    for ci, c in enumerate(chosen):
        allow = int(room * shares[ci]) + carry
        items = _items(c, texts, matcher, whole=len(chosen) == 1)
        lines, used = [], 0
        for kind, text, q in items:
            left = allow - used
            if left < 12:
                break
            line = _fit(kind, text, q, matcher, left, est)
            if not line or _contained(line, seen, 0.75 if kind == "note" else 0.9):
                continue
            lines.append(line)
            used += est(line + "\n")
            seen |= set(w for w in WORD_RE.findall(fold(line)) if w not in STOP and len(w) > 2)
            if len(lines) >= (3 if len(chosen) > 1 else 5):
                break
        carry = max(0, allow - used)
        groups.append(lines)
    parts = [head]
    sources = []
    for c, h, lines in zip(chosen, headers, groups):
        if not lines:
            continue
        parts.append(h)
        parts.extend(lines)
        first = lines[0][2:] if lines[0].startswith("- ") else lines[0]
        cid = resolve_id(mem_dir, c["chat"], c["loc"])
        sources.append({"id": cid, "chat": c["chat"], "title": c["title"], "date": c["day"],
                        "when": human_day(c["day"], c["hm"], now), "snippet": short_text(first, 30, 160),
                        "note": c["note"], "archived": bool(cid and cid.startswith("archive/"))})
    if not sources:
        return _compose(conn, mem_dir, [], terms, th, n_chats, budget, est, now, lang=lang, asked=asked)
    parts.append(tail)
    block = "\n".join(parts)
    while est(block) > budget:
        # never over budget: drop the last content line
        idx = [i for i, p in enumerate(parts) if p.startswith("- ")]
        if len(idx) <= 1:
            break
        parts.pop(idx[-1])
        block = "\n".join(parts)
    return block, sources


def _items(c, texts, matcher, whole=False):
    """What can be quoted from a chat, best first: note lines and turn snippets.
    Note lines (short, written for this) go first: the lines that contain the words asked
    about, then the start of the summary for context; lines that match nothing beyond the
    first two are left out. The best turn snippet comes after one or two note lines, or
    first when the turns match much better than the note.
    whole: the only chat quoted, so the whole note fits: its other lines (the facts and
    decisions, which rarely repeat the words asked about) come before the turn snippets."""
    n = c["n"]
    note = texts.get(n * SPAN)
    note_lines = []
    if note and c["note"] and note[4]:
        ls = [l for l in note[4].split("\n") if l.strip()]
        if matcher:
            counted = [(len(matcher.count(l)), i, l) for i, l in enumerate(ls)]
            hit = sorted([x for x in counted if x[0]], key=lambda x: (-x[0], x[1]))
            rest = [x for x in counted if not x[0] and (whole or x[1] < 2)]
            note_lines = [l for _, _, l in hit + rest]
        else:
            note_lines = ls
    snippets = []
    done = set()
    for r in c["turn_rows"]:
        turn = (r % SPAN - 1) // 100
        if turn in done or r not in texts:
            continue
        done.add(turn)
        row = texts[r]
        q = row[3] or (texts.get(n * SPAN + 1 + turn * 100) or ("", "", "", "", ""))[3]
        snippets.append(("turn", row[4], q))
    note_score = dict((r, s) for s, r in c["rows"]).get(n * SPAN, 0.0)
    best_turn = max([s for s, r in c["rows"] if r % SPAN] or [0.0])
    notes = [("note", l, "") for l in note_lines[:5 if whole else 4]]
    out = []
    if whole and notes and not (snippets and best_turn > 1.5 * note_score):
        return notes + snippets
    if snippets and (best_turn > 1.5 * note_score or not notes):
        out.append(snippets.pop(0))
    else:
        out.extend(notes[:2])
        notes = notes[2:]
    while notes or snippets:
        if snippets:
            out.append(snippets.pop(0))
        if notes:
            out.append(notes.pop(0))
    return out


def _fit(kind, text, q, matcher, left_tokens, est):
    """One '- ' line for a note line or a turn, cut to fit left_tokens."""
    if kind == "note":
        words = squash(text).split()
        line = "- " + squash(text)
        while words and est(line + "\n") > left_tokens:
            words = words[:-max(1, len(words) // 6)]
            line = "- " + " ".join(words) + "\u2026"
        return line if words else None
    qw, aw = 18, 45
    for _ in range(12):
        qs = _snip(q, matcher, qw) if q else ""
        a_s = _snip(text, matcher, aw) if text else ""
        bits = (["User: " + qs] if qs else []) + (["Nano: " + a_s] if a_s else [])
        line = "- " + " \u2192 ".join(bits)
        size = est(line + "\n")
        if size <= left_tokens:
            return line
        if qw <= 4 and aw <= 8:
            return None
        # shrink both in proportion (one or two rounds instead of many small steps)
        ratio = max(0.3, min(0.9, left_tokens / float(size) * 0.97))
        aw = max(8, int(aw * ratio))
        qw = max(4, int(qw * ratio)) if aw <= 12 or qw > 8 else qw
    return None


def search(mem_dir, text, exclude=(), force=False, history=None, now=None,
           budget=BUDGET_TOKENS, est=None, max_chats=MAX_CHATS, log=None):
    """Recall for one message. Returns a dict:
      triggered  False for an ordinary message (nothing else was done: fast)
      reason     'phrase' | 'title' | 'manual'
      block      text for the NEWEST user message (never the system prompt), within budget
      tokens     its estimated size
      sources    [{id, chat, title, date, when, snippet, note, archived}] for the page
      searched   how many earlier chats were searched; found: how many were quoted
      mode       'match' (chats about the words) | 'recent' (no words: the most recent
                 chats, or that day's) | 'fallback' ("last time" and nothing about the
                 words: the most recent chat) | None
      terms, time, ms
    exclude: chat ids not to search (the current chat, the chat it continues)."""
    t0 = time.time()
    q = Query(text, history=history, force=force, now=now)
    res = q.result()
    if not os.path.isdir(mem_dir):
        return q.done(res, t0)
    if q.reason is None:
        # Ordinary message: only a cheap read-only look for a named past chat.
        if q.maybe_named():
            conn = open_existing(mem_dir)
            if conn is not None:
                try:
                    q.reason = _title_trigger(conn, q.folded, q.terms)
                except sqlite3.DatabaseError:
                    q.reason = None
                finally:
                    conn.close()
        if q.reason is None:
            return q.done(res, t0)
    try:
        got = _with_index(mem_dir, lambda conn: search_in(conn, mem_dir, q, exclude, budget, est,
                                                          max_chats), log)
    except (sqlite3.DatabaseError, RecallError, OSError) as e:
        if log:
            log("recall: search failed: %s" % e)
        got = ("(Earlier chats could not be searched right now. Tell the user; don't guess.)", [], 0)
    block, sources, n = got
    res.update(triggered=True, reason=q.reason, block=block, tokens=(est or est_tokens)(block),
               sources=sources, searched=n, found=len(sources), mode=q.mode)
    if q.th and getattr(q, "th_used", q.th) is None:
        res["time"] = None
    return q.done(res, t0)


class Query(object):
    """A message read for recall: trigger, content words, time hint."""

    def __init__(self, text, history=None, force=False, now=None):
        self.text = text or ""
        self.now = now or datetime.datetime.now()
        self.folded = fold(self.text)
        self.th = parse_time(self.text, self.now)
        self.trig = detect(self.text, history)
        spans = (self.trig["spans"] if self.trig else []) + (self.th["spans"] if self.th else [])
        self.terms = query_terms(self.text, spans)
        self.recency = bool(self.trig and self.trig["recency"])
        self.reason = "manual" if force else ("phrase" if self.trig else None)
        self.lang = lang_of(self.text)
        self.mode = None

    def maybe_named(self):
        return bool(self.terms) and len(self.text) <= 400 and bool(
            CHAT_REF.search(self.folded) or len(self.terms) >= 3)

    def result(self):
        th = self.th
        return {"triggered": False, "reason": None, "block": "", "tokens": 0, "sources": [],
                "searched": 0, "found": 0, "terms": self.terms, "mode": None,
                "time": ({"from": th["start"].isoformat(), "to": th["end"].isoformat(),
                          "label": th["label"]} if th else None), "ms": 0}

    @staticmethod
    def done(res, t0):
        res["ms"] = int((time.time() - t0) * 1000)
        return res


def search_in(conn, mem_dir, q, exclude=(), budget=BUDGET_TOKENS, est=None, max_chats=MAX_CHATS,
              live_sync=True):
    """(block, sources, chats searched) for a triggered Query, on an open index."""
    est = est or est_tokens
    if live_sync:
        _sync(conn, mem_dir, live_only=True)
    excl = set()
    for s in set(x for x in (chat_stem(e) for e in exclude or ()) if x):
        r = conn.execute("SELECT n FROM chats WHERE chat = ?", (s,)).fetchone()
        if r:
            excl.add(r[0])
    n_chats = max(0, conn.execute("SELECT count(*) FROM chats").fetchone()[0] - len(excl))
    th = q.th
    mode = "match"
    if q.terms:
        chosen = _rank(conn, q.terms, excl, th, q.recency, q.now)
        if th and chosen and not any(c.get("in_range") for c in chosen[:max_chats]):
            # no chat about these words is from then: "the Japan trip in April" names the
            # trip's month, not when we talked. Don't label the block (or the page) with it.
            th = None
        if not chosen and q.recency:
            # "what did we say about X last time?" and no chat is about X: the last chat
            # (the model is told to say it found nothing about X if that one doesn't fit)
            chosen = _recent(conn, excl, th, 1)
            mode = "fallback" if chosen else "match"
    else:
        # "what did we talk about last time?", "what happened in the last session?": the
        # previous chat alone, with the whole budget; "...yesterday?": that day's chats
        chosen = _recent(conn, excl, th, 1 if q.recency and not th else max_chats)
        mode = "recent"
    q.th_used = th
    q.mode = mode
    block, sources = _compose(conn, mem_dir, chosen[:max_chats], q.terms, th, n_chats, budget,
                              est, q.now, mode=mode, lang=q.lang, asked=bool(q.trig))
    return block, sources, n_chats


# ---------------------------------------------------------------------------
# For the Memory tab (nano_chat.py, phase B)
# ---------------------------------------------------------------------------
def list_notes(mem_dir, now=None):
    out = []
    for n in load_notes(mem_dir):
        day = n.get("date") or chat_day(n["id"])[0]
        out.append({"chat": n["id"], "id": resolve_id(mem_dir, n["id"]), "date": day,
                    "when": human_day(day, "", now), "title": n.get("title") or "Chat",
                    "topics": n.get("topics") or [], "summary": (n.get("summary") or [""])[0],
                    "related": n.get("related") or [], "source": n.get("source") or ""})
    return out


def read_note(mem_dir, stem):
    path = note_path(mem_dir, stem)
    text = _read(path)
    note = parse_note(text, chat_stem(stem))
    note["text"] = text
    note["chat_id"] = resolve_id(mem_dir, note["id"])
    return note


def backfill_notes(mem_dir, limit=200, log=None):
    """Fallback notes (no model) for archived chats that have none."""
    transcripts, notes = scan(mem_dir)
    made, all_forgets = [], None
    for stem in sorted(transcripts):
        rel, path = transcripts[stem]
        if not rel.startswith("archive/") or stem in notes or len(made) >= limit:
            continue
        text = _read(path)
        if not any(not command(u) for u, _ in parse_transcript(text)["turns"]):
            continue
        if all_forgets is None:
            all_forgets = _all_forgets(mem_dir, transcripts)
        made.append(compose_note(stem, text, forgets=[q for q, fs, ft in all_forgets
                                                      if position(fs, ft) > position(stem, -1)]))
    if made:
        existing = load_notes(mem_dir)
        for note in made:
            note["related"] = find_related(note, existing)
            write_note(mem_dir, note)
            existing.append(note)
        write_index_md(mem_dir)
        if log:
            log("recall: wrote %d fallback note(s)" % len(made))
    return [n["id"] for n in made]


def _all_forgets(mem_dir, transcripts):
    out = []
    for stem in sorted(transcripts):
        try:
            turns = parse_transcript(_read(transcripts[stem][1]))["turns"]
        except OSError:
            continue
        for i, (u, _) in enumerate(turns):
            c = command(u)
            if c and c[0] == "forget" and c[1]:
                out.append((c[1], stem, i))
    return out


# ---------------------------------------------------------------------------
def _cli(argv):
    import argparse
    p = argparse.ArgumentParser(description="Nano Chat recall index (memory across chats).")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--sync", action="store_true", help="index new or changed transcripts and notes")
    g.add_argument("--rebuild", action="store_true", help="rebuild recall.sqlite from the Markdown files")
    g.add_argument("--search", metavar="TEXT", help="show what the model would get for this message")
    g.add_argument("--notes", action="store_true", help="fallback notes for archived chats without one")
    g.add_argument("--index-md", action="store_true", help="write memory/index.md again")
    g.add_argument("--stats", action="store_true")
    p.add_argument("--force", action="store_true", help="--search: search even without a recall phrase")
    p.add_argument("--exclude", action="append", default=[], help="--search: chat id to leave out")
    a = p.parse_args(argv)
    home = os.path.abspath(os.path.expanduser(os.environ.get("NANO_HOME") or "~/nano-chat"))
    mem = os.path.join(home, "memory")
    if not os.path.isdir(mem):
        print("no memory folder at %s" % mem)
        return 1

    def log(msg):
        out = sys.stdout
        try:
            out.write(msg + "\n")
        except UnicodeEncodeError:
            # an ASCII stdout (Python 3.6 with LANG=C, ssh, systemd): the bytes as UTF-8
            out.flush()
            buf = getattr(out, "buffer", None)
            if buf is None:
                enc = getattr(out, "encoding", None) or "ascii"
                out.write(msg.encode(enc, "backslashreplace").decode(enc) + "\n")
            else:
                buf.write((msg + "\n").encode("utf-8"))
                buf.flush()

    if a.sync:
        log("%d change(s)" % sync(mem, log))
    elif a.rebuild:
        rebuild(mem, log)
    elif a.notes:
        log("notes written: %s" % (", ".join(backfill_notes(mem, log=log)) or "none"))
    elif a.index_md:
        log("index.md %s" % ("written" if write_index_md(mem) else "unchanged"))
    elif a.stats:
        log(repr(stats(mem)))
    else:
        r = search(mem, a.search, exclude=a.exclude, force=a.force, log=log)
        if not r["triggered"]:
            log("(not a question about earlier chats; try --force)  %d ms" % r["ms"])
        else:
            log(r["block"])
            log("--- %s, %d token(s), %d of %d chat(s), %d ms" % (r["reason"], r["tokens"], r["found"],
                                                               r["searched"], r["ms"]))
            for s in r["sources"]:
                log("    %s  %s  %s" % (s["when"], s["title"], s["id"]))
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
