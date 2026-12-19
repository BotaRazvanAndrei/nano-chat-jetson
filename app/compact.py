#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nano Chat memory compaction (step 4 of "The flow" in docs/MEMORY.md).

Folds finished chat transcripts (memory/chats/*.md) into memory/core.md with
the local llama-server, writes a short note per chat (memory/notes/<chat>.md,
for recall across chats, see recall.py) and memory/index.md, commits them to
git and moves the transcripts to memory/archive/.

    python3 compact.py              normal run (nightly systemd timer, or by hand)
    python3 compact.py --dry-run    show what would change, write nothing
    python3 compact.py --verbose    detailed log (prompts sizes, raw answers)

How it works
  1. Take a lock (flock, released by the kernel if the run crashes).
  2. Skip the whole run if a transcript changed in the last 10 minutes.
  3. Split every transcript into pieces that fit the 4096-token context and
     ask the model for a short list of durable facts per piece ("extract").
     The same answer also gives a title, a summary and topics for the chat's
     note, so a transcript is read only once.
  4. Fold the facts into the four learned sections of core.md, a batch at a
     time ("merge"). "## Remembered" is never sent for rewriting.
  5. The script, not the model, decides what is saved: every answer is
     validated (headings, bullets only, word limit, nothing invented, no
     wholesale loss) and retried a bounded number of times. On failure
     core.md and the transcripts stay exactly as they were.
  6. Write core.md and the notes atomically, commit them, archive the
     transcripts, update the recall index (memory/recall.sqlite).
     A note the model could not help with is written from the transcript
     alone (title from the first message, keywords, first lines).

Exit code: 0 = done, nothing to do, or skipped (chat in progress, another run
holds the lock, user started chatting); 1 = failed (nothing lost, retried on
the next run); 2 = bad command line or settings.

Runs on the Jetson's Python 3.6, standard library only.
"""

import argparse
import datetime
import difflib
import errno
import fcntl
import http.client
import io
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import OrderedDict

try:
    import recall          # recall.py next to this file: chat notes and their index
except ImportError:        # without it compaction still works, just without notes
    recall = None

# --------------------------------------------------------------------------
# Settings: every one can be changed with an environment variable (for
# example in the systemd unit: Environment=NANO_CORE_WORD_LIMIT=500).

SETTINGS = [
    # attribute, environment variable, default, type, meaning
    ("llama_url", "LLAMA_URL", "http://127.0.0.1:8080", str,
     "llama-server base URL"),
    ("home", "NANO_HOME", "~/nano-chat", str,
     "data folder; memory/ lives inside"),
    ("model", "NANO_COMPACT_MODEL", "qwen3.5-2b-text", str,
     "model that compacts"),
    ("read_model", "NANO_COMPACT_READ_MODEL", "", str,
     "model that reads the transcripts (facts and chat notes); empty: the compacting model"),
    ("notes", "NANO_COMPACT_NOTES", 1, int,
     "1: write a short note per chat in memory/notes/ (needs recall.py); 0: no notes"),
    ("word_limit", "NANO_CORE_WORD_LIMIT", 400, int,
     "max words in core.md, all sections together"),
    ("context_tokens", "NANO_CONTEXT_TOKENS", 4096, int,
     "model context size: prompt + answer"),
    ("chars_per_token", "NANO_COMPACT_CHARS_PER_TOKEN", 3.0, float,
     "pessimistic ASCII characters per token (real English is about 4)"),
    ("safety_tokens", "NANO_COMPACT_SAFETY_TOKENS", 256, int,
     "tokens kept free for the chat template and estimate errors"),
    ("chunk_tokens", "NANO_COMPACT_CHUNK_TOKENS", 1800, int,
     "transcript tokens per extraction call (smaller = easier for a 2B model)"),
    ("fresh_minutes", "NANO_COMPACT_FRESH_MINUTES", 10.0, float,
     "a transcript changed this recently is a chat still going on"),
    ("timeout", "NANO_COMPACT_TIMEOUT", 1800.0, float,
     "seconds to wait for one model answer (includes model loading)"),
    ("attempts", "NANO_COMPACT_ATTEMPTS", 3, int,
     "tries per model call before giving up"),
    ("retry_wait", "NANO_COMPACT_RETRY_WAIT", 20.0, float,
     "seconds to wait after a connection error before trying again"),
    ("max_chunks", "NANO_COMPACT_MAX_CHUNKS", 40, int,
     "max extraction calls per run; the rest waits for the next run"),
    ("extract_minutes", "NANO_COMPACT_EXTRACT_MINUTES", 150.0, float,
     "do not start new transcripts after this many minutes"),
    ("recent_days", "NANO_COMPACT_RECENT_DAYS", 14, int,
     "'Recent things' older than this many days are dropped"),
    ("recent_max", "NANO_COMPACT_RECENT_MAX", 6, int,
     "max lines in 'Recent things'"),
    ("language", "NANO_COMPACT_LANGUAGE", "English", str,
     "language the memory is written in"),
]

EXTRACT_MAX_FACTS = 6        # asked for per transcript piece
EXTRACT_KEEP_FACTS = 8       # accepted per piece (a little slack)
EXTRACT_MAX_TOKENS = 220     # answer budget for one extraction
EXTRACT_NOTE_MAX_TOKENS = 340  # ... when the answer also has title, summary, topics
NOTE_SUMMARY_MAX_WORDS = 30
NOTE_TITLE_MAX_WORDS = 8
FACT_MAX_WORDS = 25          # longer "facts" are rambling
MERGE_MAX_TOKENS_CAP = 1200  # answer budget cap for one merge
MIN_FLEX_WORDS = 80          # learned sections never get less than this
FEEDBACK_TOKENS = 100        # room for "your last answer was rejected..."
TEMPERATURES = (0.2, 0.5, 0.7)
NON_ASCII_TOKEN_COST = 1.5   # pessimistic tokens per non-ASCII character
USER_MSG_MAX_CHARS = 3000    # longer user messages are pastes: keep head+tail
ASSISTANT_CONTEXT_CHARS = 300
MATCH = 0.6                  # share of a fact's words that must reappear

REMEMBERED = "Remembered"
ABOUT, PREFS, PROJECTS, RECENT = ("About me", "Preferences",
                                  "Ongoing projects", "Recent things")
LEARNED = [ABOUT, PREFS, PROJECTS, RECENT]
DURABLE = [ABOUT, PREFS, PROJECTS]
SKELETON = ("# Memory\n\n## Remembered\n## About me\n## Preferences\n"
            "## Ongoing projects\n## Recent things\n")
SECTION_NAMES = {
    "remembered": REMEMBERED,
    "about me": ABOUT, "about the user": ABOUT, "about": ABOUT,
    "preferences": PREFS,
    "ongoing projects": PROJECTS, "projects": PROJECTS,
    "recent things": RECENT, "recent": RECENT, "recent events": RECENT,
}
GITIGNORE_LINES = ["chats/", "archive/", ".compact.lock", "*.tmp", "recall.sqlite*",
                   ".recall.lock", ".forgets"]
NOTE_PATHS = ["notes", "index.md"]   # tracked in git with core.md

# --------------------------------------------------------------------------
# Prompts

EXTRACT_SYSTEM = """You help keep a long-term memory about the user of a chat app.
Read the chat excerpt and write down facts about the USER that will still be useful in later chats.

Worth keeping:
- who the user is: name, job, studies, family, pets, where they live, languages
- how the user wants answers: length, tone, language, format
- projects, goals and plans the user is working on
- important events in the user's life

Not worth keeping:
- Only facts the user states about themselves. Never guess them from what the user asked, searched for or showed in a photo: asking about a place does not mean they live there, looking for a product does not mean they own or like it, and a photo shows only what is in it.
- questions the user asked and one-off tasks
- anything the assistant said, general knowledge, web search results
- passwords, PINs, card or account numbers
- messages that start with "remember" or "forget" (already handled)

Format:
- one fact per line, each line starts with "- "
- short notes in {language}, at most 15 words each, for example "- Has a cat called Miso" or "- Is learning Japanese for a trip in May"
- at most {max_facts} lines and nothing else
- if nothing is worth keeping, write only: NONE"""

EXTRACT_USER = """Chat from {date}{part}. Lines starting with "Assistant:" are only context.

{chunk}"""

MERGE_SYSTEM = """You maintain a short memory file about the user of a chat app.
Merge the NEW FACTS into the CURRENT MEMORY and write the updated memory.

Write exactly these four headings, in this order, each followed by its lines:
## About me
## Preferences
## Ongoing projects
## Recent things

Rules:
- Every fact is one line starting with "- ". No other text.
- Keep every current fact unless a new fact updates it or repeats it.
- Put each new fact under the right heading. Merge repeated facts into one line.
- If a new fact contradicts a current one, keep the new one.
- About me: lasting facts about the user. Preferences: how the user wants answers. Ongoing projects: what the user is working on. Recent things: short-lived events.
- Recent things: start each line with the date of its fact, like "- [{today}] ...". At most {recent_max} lines.
- Do not copy lines from REMEMBERED. Do not add anything that is not in the current memory or the new facts.
- Write in {language}. Use at most {words} words in total; shorten lines if needed."""

MERGE_USER = """REMEMBERED (already saved, do not copy):
{remembered}

CURRENT MEMORY:
{current}

NEW FACTS (date of the chat in brackets):
{facts}

Write the updated memory now."""

EXTRACT_NOTE_SYSTEM = """You keep a memory about the user of a chat app.
Read the chat excerpt and answer in exactly this format:

TITLE: 2 to 6 words naming what the chat is about
SUMMARY:
- 1 to 3 lines: what the user asked, what was answered or decided (at most 20 words each)
FACTS:
- facts about the USER that will still be useful in later chats, or NONE
TOPICS: 3 to 8 keywords as written in the chat: names, places, products, projects, subjects

FACTS are only about the user:
- who the user is: name, job, studies, family, pets, where they live, languages
- how the user wants answers: length, tone, language, format
- projects, goals and plans the user is working on
- important events in the user's life
Not FACTS: questions and one-off tasks (they go in SUMMARY), what the assistant said, general knowledge, web search results, messages that start with "remember" or "forget".
FACTS are only what the user states about themselves. Never guess them from what the user asked, searched for or showed in a photo: asking about a place does not mean they live there, looking for a product does not mean they own or like it.
Never write passwords, PINs, card or account numbers anywhere.

Write TITLE, SUMMARY and FACTS in {language}. Each fact is a short note of at most 15 words, for example "- Has a cat called Miso" or "- Is learning Japanese for a trip in May". At most {max_facts} facts."""

EXTRACT_NOTE_USER = """Chat from {date}{part}. "User:" lines are the user; "Assistant:" lines are shortened answers (use them for SUMMARY, never for FACTS).

{chunk}"""

RETRY_NOTE = ("\n\nYour previous answer was rejected: {reason}. "
              "Answer again and follow the rules exactly.")

# Example lines from the extraction prompt; a model that copies them is ignored.
EXAMPLE_FACTS = ["has a cat called miso",
                 "is learning japanese for a trip in may"]


# --------------------------------------------------------------------------
# Errors

class CompactError(Exception):
    """The run failed. Raised before anything was written (or after undoing)."""


class BackendError(CompactError):
    def __init__(self, message, retryable=True):
        CompactError.__init__(self, message)
        self.retryable = retryable


class ContextTooLong(BackendError):
    def __init__(self, message):
        BackendError.__init__(self, message, retryable=False)


class InvalidOutput(CompactError):
    pass


class UserActive(Exception):
    """A transcript changed during the run: the user is chatting."""


# --------------------------------------------------------------------------
# Logging (stdout, picked up by journald)

class Log(object):
    def __init__(self, verbose=False, stream=None):
        self.verbose = verbose
        self.stream = stream

    def _emit(self, text):
        stream = self.stream or sys.stdout
        try:
            stream.write(text + "\n")
        except UnicodeEncodeError:
            # Python 3.6 under systemd may have an ASCII stdout.
            enc = getattr(stream, "encoding", None) or "ascii"
            stream.write(text.encode(enc, "backslashreplace").decode(enc) + "\n")
        stream.flush()

    def info(self, text):
        self._emit(text)

    def warn(self, text):
        self._emit("WARNING: " + text)

    def error(self, text):
        self._emit("ERROR: " + text)

    def debug(self, text):
        if self.verbose:
            self._emit("  " + text.replace("\n", "\n  "))


# --------------------------------------------------------------------------
# Settings

class Settings(object):
    def __init__(self, env=None, overrides=None):
        env = os.environ if env is None else env
        for attr, var, default, kind, _ in SETTINGS:
            value = default
            raw = env.get(var)
            if raw is not None and raw.strip() != "":
                try:
                    value = kind(raw.strip())
                except ValueError:
                    raise CompactError("bad value for {}: {!r}".format(var, raw))
            setattr(self, attr, value)
        for attr, value in (overrides or {}).items():
            if value is not None:
                setattr(self, attr, value)
        self.home = os.path.abspath(os.path.expanduser(self.home))
        if not self.read_model:
            self.read_model = self.model
        problems = []
        if self.word_limit < 50:
            problems.append("word limit must be at least 50")
        if self.context_tokens < 1024:
            problems.append("context must be at least 1024 tokens")
        if self.attempts < 1:
            problems.append("attempts must be at least 1")
        if self.chars_per_token <= 0:
            problems.append("chars per token must be positive")
        if problems:
            raise CompactError("; ".join(problems))

    @property
    def memory_dir(self):
        return os.path.join(self.home, "memory")


# --------------------------------------------------------------------------
# Text helpers

WORD_RE = re.compile(r"[^\W_]+")
WORDCHAR_RE = re.compile(r"[^\W_]")
BULLET_RE = re.compile(r"^\s*(?:[-*+\u2022\u2013]|\d{1,2}[.)])\s+(.*\S)\s*$")
HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
BOLD_HEADING_RE = re.compile(r"^\s*\*\*\s*([^*]+?)\s*:?\s*\*\*\s*:?\s*$")
COLON_HEADING_RE = re.compile(r"^\s*([A-Za-z][A-Za-z ]{2,30}):\s*$")
NONE_LINE_RE = re.compile(r"^\W*(none|nothing|empty|n/a)\W*$", re.I)
THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.S | re.I)
FENCE_RE = re.compile(r"^\s*```")
DATE_PREFIX_RE = re.compile(r"^\s*[\[(]?(\d{4}-\d{2}-\d{2})[\])]?\s*[:\u2013-]?\s*")
USER_PREFIX_RE = re.compile(r"^(?:the\s+)?user(?:'s|\u2019s)?\s+", re.I)
SECRET_RE = re.compile(r"\b(passwords?|passcodes?|parol[aăe]|pin|cvv|iban|seed phrase)\b"
                       r"|(?:\d[ -]?){12,}", re.I)
STOPWORDS = set("""
a an the and or but if of to in on at by for with from as is are was were be
been being am i me my mine you your he she they them their his her it its we
our us this that these those there here has have had having do does did not
no yes so than then too very can could will would should may might must just
also about into over under up down out more most some any all each other such
only own same who what when where which why how user users
""".split())


def estimate_tokens(text, chars_per_token):
    """Pessimistic token count: ASCII at chars_per_token, others 1.5 each."""
    n_ascii = len(text.encode("ascii", "ignore"))
    n_other = len(text) - n_ascii
    return int(math.ceil(n_ascii / float(chars_per_token)
                         + n_other * NON_ASCII_TOKEN_COST))


def count_words(text):
    """Same count as the chat app's Memory tab: headings and bullet marks excluded."""
    return len(re.findall(r"\S+", re.sub(r"(?m)^#+.*$|^\s*[-*]\s", " ", text)))


def squash(text):
    return " ".join(text.split())


def safe_text(text):
    """Replace undecodable bytes (kept as surrogates) before sending to the model."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def stem(word):
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[:-len(suffix)]
            break
    if word.endswith("e") and len(word) > 3:
        word = word[:-1]
    return word


def content_words(text):
    out = []
    for w in WORD_RE.findall(text.lower()):
        if w in STOPWORDS or (len(w) < 2 and not w.isdigit()):
            continue
        out.append(stem(w))
    return out


def containment(text, other_words):
    """Share of text's content words that appear in other_words (a set)."""
    words = set(content_words(text))
    if not words:
        return 1.0
    return len(words & other_words) / float(len(words))


def best_containment(text, others):
    best = 0.0
    for other in others:
        best = max(best, containment(text, set(content_words(other))))
        if best >= 1.0:
            break
    return best


def fact_key(text):
    words = sorted(set(content_words(text)))
    return " ".join(words) if words else squash(text.lower())


def specific_tokens(text):
    """Numbers and capitalised names (not at the start of a sentence)."""
    tokens = set(re.findall(r"\d+", text))
    for i, m in enumerate(re.finditer(r"[^\W\d_][\w'\u2019-]*", text)):
        word = m.group()
        if i == 0 or not word[0].isupper() or word == "I":
            continue
        before = text[:m.start()].rstrip()
        if not before or before[-1] in ".!?:;])(\"'-\u2013":
            continue
        if word.lower() in STOPWORDS:
            continue
        tokens.add(word)
    return tokens


COMMON_ENGLISH = set("the and is to of a in i you it that my for with on what this "
                     "be are have do can how me your was not".split())


def looks_english(text):
    words = WORD_RE.findall(text.lower())
    if len(words) < 8:
        return True
    return sum(1 for w in words if w in COMMON_ENGLISH) / float(len(words)) >= 0.12


class Source(object):
    """Text a model answer may draw on, for the 'nothing invented' check.

    Names and numbers in a fact must appear in the source (any language).
    For an English source, at least one content word must also appear; a
    fact translated from another language cannot be checked that way."""

    def __init__(self, text):
        self.text = text
        self.lower = text.lower()
        self.vocab = set(content_words(text))
        self.english = looks_english(text)

    def problem(self, fact):
        for tok in specific_tokens(fact):
            if tok.isdigit():
                if not re.search(r"(?<!\d)" + tok + r"(?!\d)", self.lower):
                    return "'{}' is not in the source".format(tok)
            elif tok.lower() not in self.lower:
                return "'{}' is not in the source".format(tok)
        words = set(content_words(fact))
        if self.english and words and not (words & self.vocab):
            return "none of its words are in the source"
        return None


# Words a person uses when they say something about themselves. "me" is left
# out on purpose: "tell me", "show me", "help me" are requests, not facts.
SELF_EN = (r"i|i['\u2019](?:m|ve|d|ll)|im|ive|my|mine|myself|"
           r"we|we['\u2019](?:re|ve)|our|ours|ourselves")
SELF_RO = (r"eu|sunt|am|meu|mea|mei|mele|m[aă]|[iî]mi|noi|nostru|noastr[aă]|"
           r"no[sș]tri|noastre")
SELF_EN_RE = re.compile(r"(?<![\w'\u2019])(?:" + SELF_EN + r")(?![\w'\u2019])", re.I)
SELF_ANY_RE = re.compile(r"(?<![\w'\u2019])(?:" + SELF_EN + "|" + SELF_RO +
                         r")(?![\w'\u2019])", re.I)
# A first-person clause that is really a request to the assistant.
SELF_REQUEST_RE = re.compile(
    r"\b(?:can|could|would|will)\s+you\b|\bplease\b|\bhelp\s+me\b|"
    r"\bi(?:['\u2019]d|\s+would)?\s+(?:want|need|like)\s+(?:you|u)\b|"
    r"\bi(?:['\u2019]d|\s+would)?\s+(?:want|need|like)\s+to\s+"
    r"(?:know|see|find|get|search|look|check|ask|compare|read|hear)\b", re.I)
SPEAKER_RE = re.compile(r"^(User|Assistant)(?: \(continued\))?: ", re.M)


def user_text(chunk):
    """Only what the user wrote in a rendered chunk, without the labels."""
    out, speaker, pos = [], None, 0
    for m in SPEAKER_RE.finditer(chunk):
        if speaker == "User":
            out.append(chunk[pos:m.start()])
        speaker, pos = m.group(1), m.end()
    if speaker == "User":
        out.append(chunk[pos:])
    return "\n".join(part.strip() for part in out if part.strip())


class SelfStatements(object):
    """What the user said about themselves in one chunk.

    A fact must come from one of these clauses: a statement (not a question,
    not a request) that uses "I", "my", "we" (or the Romanian forms). Asking
    about a place, searching for a product or sending a photo says nothing
    about the user, so a fact drawn from that is dropped."""

    def __init__(self, chunk):
        said = []
        for m in re.finditer(r"[^,;.!?\n]+([,;.!?\n]|$)", user_text(chunk)):
            clause = m.group(0)
            if clause.rstrip().endswith("?"):
                continue
            if not SELF_ANY_RE.search(clause) or SELF_REQUEST_RE.search(clause):
                continue
            said.append(clause.strip(" ,;.!\n"))
        self.clauses = said
        text = " ".join(said)
        self.source = Source(text) if said else None
        if self.source is not None and not SELF_EN_RE.search(text):
            self.source.english = False   # Romanian: the fact is a translation

    def problem(self, fact):
        if self.source is None:
            return "the user said nothing about themselves"
        problem = self.source.problem(fact)
        if problem:
            return problem.replace("the source", "what the user said about themselves")
        return None


def clean_model_text(text):
    text = THINK_RE.sub("", text or "")
    lines = [line for line in text.splitlines() if not FENCE_RE.match(line)]
    return "\n".join(lines).strip()


FIRST_PERSON = [
    (re.compile(r"^I(?:['\u2019]m| am)\s+", re.I), "Is "),
    (re.compile(r"^I(?:['\u2019]ve| have)\s+", re.I), "Has "),
    (re.compile(r"^I(?:['\u2019]d| would)\s+", re.I), "Would "),
    (re.compile(r"^I(?:['\u2019]ll| will)\s+", re.I), "Will "),
    (re.compile(r"^I(?: don['\u2019]t| do not)\s+", re.I), "Doesn't "),
    (re.compile(r"^I(?: can['\u2019]t| cannot)\s+", re.I), "Can't "),
    (re.compile(r"^I was\s+", re.I), "Was "),
    (re.compile(r"^My\s+", re.I), ""),
]
FIRST_PERSON_VERB = re.compile(
    r"^I\s+((?:also|really|usually|often|always|never|sometimes|still|just|mostly|"
    r"now|currently|recently)\s+)?([a-z]+)\b")
MODALS = {"can", "could", "should", "must", "may", "might"}


def third_person(verb):
    irregular = {"have": "has", "do": "does", "go": "goes", "am": "is"}
    if verb in MODALS:
        return verb
    if verb in irregular:
        return irregular[verb]
    if re.search(r"(s|sh|ch|x|z|o)$", verb):
        return verb + "es"
    if re.search(r"[^aeiou]y$", verb):
        return verb[:-1] + "ies"
    return verb + "s"


def tidy_fact(text):
    """One fact as a short note about the user: 'I prefer X' -> 'Prefers X'.
    Memory is pasted into the chat model's prompt, where 'I' would read as
    the assistant itself."""
    text = squash(text).strip(" \"'\u201c\u201d")
    text = USER_PREFIX_RE.sub("", text)
    for pattern, replacement in FIRST_PERSON:
        new = pattern.sub(replacement, text, count=1)
        if new != text:
            text = new
            break
    else:
        m = FIRST_PERSON_VERB.match(text)
        if m:
            text = (m.group(1) or "") + third_person(m.group(2)) + text[m.end():]
    if text.endswith(".") and not text.endswith(".."):
        text = text[:-1]
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    return text


def split_date(text):
    m = DATE_PREFIX_RE.match(text)
    if m:
        try:
            datetime.datetime.strptime(m.group(1), "%Y-%m-%d")
            return m.group(1), text[m.end():].strip()
        except ValueError:
            pass
    return None, text.strip()


def clip(text, limit=1500):
    text = text or ""
    return text if len(text) <= limit else text[:limit] + " [...]"


# --------------------------------------------------------------------------
# core.md

def canonical_section(title):
    t = re.sub(r"[*_`:]+", " ", title).strip().lower()
    return SECTION_NAMES.get(" ".join(t.split()))


def parse_bullets(lines):
    """Facts from a hand-editable section body: bullets, numbers, plain lines."""
    items = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip() or NONE_LINE_RE.match(line):
            continue
        m = BULLET_RE.match(line)
        if m:
            items.append(squash(m.group(1)))
        elif items and line[:1] in (" ", "\t"):
            items[-1] = items[-1] + " " + squash(line)
        else:
            items.append(squash(line))
    return [i for i in items if i]


class Block(object):
    def __init__(self, kind, name, heading, lines):
        self.kind = kind        # "preamble" or "section"
        self.name = name        # canonical section name, or None if unknown
        self.heading = heading  # raw heading line, with its line ending
        self.lines = lines      # raw body lines, with their line endings

    @property
    def raw(self):
        return self.heading + "".join(self.lines)


class CoreDoc(object):
    """core.md as blocks, so read-only parts can be written back byte for byte."""

    def __init__(self, text):
        self.blocks = [Block("preamble", None, "", [])]
        for line in text.splitlines(True):
            m = HEADING_RE.match(line.rstrip("\r\n"))
            if m:
                level, name = len(m.group(1)), canonical_section(m.group(2))
                if level == 1 and name is None and self.blocks[-1].kind == "preamble":
                    self.blocks[-1].lines.append(line)   # the "# Memory" title
                    continue
                self.blocks.append(Block("section", name, line, []))
            else:
                self.blocks[-1].lines.append(line)

    def sections(self):
        out = OrderedDict((name, []) for name in LEARNED)
        for b in self.blocks:
            if b.name in out:
                out[b.name].extend(parse_bullets(b.lines))
        return out

    def remembered_raw(self):
        return "".join(b.raw for b in self.blocks if b.name == REMEMBERED)

    def remembered_facts(self):
        facts = []
        for b in self.blocks:
            if b.name == REMEMBERED:
                facts.extend(parse_bullets(b.lines))
        return facts

    def render(self, sections):
        parts = []
        done = set()
        has_remembered = any(b.name == REMEMBERED for b in self.blocks)
        for b in self.blocks:
            if b.kind == "preamble":
                if b.raw:
                    parts.append(b.raw)
                if not has_remembered:
                    parts.append("## Remembered\n")
            elif b.name in LEARNED:
                if b.name not in done:
                    done.add(b.name)
                    parts.append(render_section(b.name, sections[b.name]))
            else:
                parts.append(b.raw)       # Remembered and unknown sections
        for name in LEARNED:
            if name not in done:
                parts.append(render_section(name, sections[name]))
        out = ""
        for part in parts:
            if out and not out.endswith("\n"):
                out += "\n"
            out += part
        return out


def render_section(name, items):
    return "## {}\n".format(name) + "".join("- {}\n".format(i) for i in items)


def render_sections_for_prompt(sections):
    out = []
    for name in LEARNED:
        out.append("## " + name)
        out.extend("- " + i for i in sections[name])
        if not sections[name]:
            out.append("(none)")
    return safe_text("\n".join(out))


def read_text(path):
    """File text, or None. Undecodable bytes survive as surrogates."""
    try:
        with io.open(path, "r", encoding="utf-8", errors="surrogateescape",
                     newline="") as f:
            return f.read()
    except IOError as e:
        if e.errno == errno.ENOENT:
            return None
        raise


def atomic_write(path, text):
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".core.", suffix=".tmp", dir=folder)
    try:
        with io.open(fd, "w", encoding="utf-8", errors="surrogateescape",
                     newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def age_recent(items, cutoff):
    kept, expired = [], []
    for item in items:
        date, _ = split_date(item)
        (expired if date is not None and date < cutoff else kept).append(item)
    return kept, expired


# --------------------------------------------------------------------------
# Transcripts

TURN_RE = re.compile(r"^\s{0,3}##\s+(user|assistant)\s*:?\s*$", re.I)
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
# Exactly the chat app's command patterns (nano_chat.py parse_memory_command):
# a turn that matches was applied by the app. Photo turns start with "[photo]",
# so they never match, as in the app.
REMEMBER_CMD_RE = re.compile(r"(?is)^(?:please\s+)?remember\s*(?:that\b|:)\s*(.*)$")
FORGET_CMD_RE = re.compile(r"(?is)^(?:please\s+)?forget\b\s*(?:that\b|about\b|:)?\s*(.*)$")


class Transcript(object):
    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        st = os.stat(path)
        self.size, self.mtime = st.st_size, st.st_mtime
        self.text = None
        self.date = None

    def unchanged(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return False
        return (st.st_size, st.st_mtime) == (self.size, self.mtime)

    def load(self):
        with open(self.path, "rb") as f:
            data = f.read()
        self.text = data.decode("utf-8", "replace")
        m = DATE_RE.search(self.name) or DATE_RE.search(self.text[:200])
        if m:
            self.date = m.group(1)
        else:
            self.date = time.strftime("%Y-%m-%d", time.localtime(self.mtime))
        return self


def list_transcripts(chats_dir):
    if not os.path.isdir(chats_dir):
        return []
    out = []
    for name in sorted(os.listdir(chats_dir)):
        path = os.path.join(chats_dir, name)
        if name.endswith(".md") and not name.startswith(".") and os.path.isfile(path):
            try:
                out.append(Transcript(path))
            except OSError:
                pass    # the chat app removed an empty transcript meanwhile
    return out


def parse_turns(text):
    turns, role, buf = [], None, []
    for line in text.splitlines():
        m = TURN_RE.match(line)
        if m:
            if role and "\n".join(buf).strip():
                turns.append((role, "\n".join(buf).strip()))
            role, buf = m.group(1).lower(), []
        elif role:
            buf.append(line)
    if role and "\n".join(buf).strip():
        turns.append((role, "\n".join(buf).strip()))
    return turns


def drop_commands(turns):
    """Remove 'remember ...'/'forget ...' turns (the chat app applied them)
    and the assistant's reply to them. Returns (turns, forget targets)."""
    kept, forgets, skip_reply = [], [], False
    for role, text in turns:
        if role == "user":
            text = text.strip()
            forget = FORGET_CMD_RE.match(text)
            skip_reply = bool(forget or REMEMBER_CMD_RE.match(text))
            if forget:
                forgets.append(re.sub(r"^(that|about|the fact that)\s+", "",
                                      forget.group(1).strip(), flags=re.I))
            if skip_reply:
                continue
        elif skip_reply:
            skip_reply = False
            continue
        kept.append((role, text))
    return kept, forgets


def render_turn(role, text):
    if role == "user":
        if len(text) > USER_MSG_MAX_CHARS:
            head, tail = int(USER_MSG_MAX_CHARS * 0.8), int(USER_MSG_MAX_CHARS * 0.2)
            text = "{}\n[... {} characters left out ...]\n{}".format(
                text[:head], len(text) - head - tail, text[-tail:])
        return "User: " + text
    short = squash(text)
    if len(short) > ASSISTANT_CONTEXT_CHARS:
        short = short[:ASSISTANT_CONTEXT_CHARS].rsplit(" ", 1)[0] + " [...]"
    return "Assistant: " + short


def split_to_fit(text, max_tokens, cpt):
    """Cut text into parts of at most max_tokens (estimated), at spaces if possible."""
    parts, rest = [], text
    while estimate_tokens(rest, cpt) > max_tokens:
        lo, hi = 1, len(rest)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if estimate_tokens(rest[:mid], cpt) <= max_tokens:
                lo = mid
            else:
                hi = mid - 1
        n = lo
        cut = max(rest.rfind("\n", 0, n), rest.rfind(" ", 0, n))
        if cut > n * 0.7:
            n = cut + 1
        parts.append(rest[:n].rstrip())
        rest = rest[n:].lstrip()
    if rest.strip():
        parts.append(rest)
    return parts


def make_chunks(turns, max_tokens, cpt):
    """Pack rendered turns into chunks that each fit max_tokens."""
    pieces = []
    for role, text in turns:
        rendered = render_turn(role, text)
        parts = split_to_fit(rendered, max_tokens - 8, cpt)
        for i, part in enumerate(parts):
            if i > 0:
                part = "{} (continued): {}".format(role.capitalize(), part)
            pieces.append(part)
    chunks, cur, used = [], [], 0
    for piece in pieces:
        cost = estimate_tokens(piece, cpt) + 1
        if cur and used + cost > max_tokens:
            chunks.append("\n\n".join(cur))
            cur, used = [], 0
        cur.append(piece)
        used += cost
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def halve_chunk(chunk, cpt):
    pieces = chunk.split("\n\n")
    if len(pieces) > 1:
        mid = len(pieces) // 2
        return ["\n\n".join(pieces[:mid]), "\n\n".join(pieces[mid:])]
    return split_to_fit(chunk, max(50, estimate_tokens(chunk, cpt) // 2), cpt)


# --------------------------------------------------------------------------
# llama-server

class Reply(object):
    def __init__(self, content, finish_reason, prompt_tokens, seconds):
        self.content = content
        self.finish_reason = finish_reason
        self.prompt_tokens = prompt_tokens
        self.seconds = seconds


class Backend(object):
    """OpenAI-compatible POST /v1/chat/completions on llama-server (router mode)."""

    def __init__(self, settings, log):
        self.s = settings
        self.log = log
        self.url = settings.llama_url.rstrip("/") + "/v1/chat/completions"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.calls = 0
        self.seconds = 0.0
        self.worst_ratio = None   # real prompt tokens / estimated

    def chat(self, system, user, max_tokens, temperature, label, model=None):
        estimate = estimate_tokens(system + user, self.s.chars_per_token) + 12
        model = model or self.s.model
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
            "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.url, data=data,
                                     headers={"Content-Type": "application/json"})
        self.log.debug("{}: asking {} (prompt ~{} tokens estimated, answer up to {}, "
                       "temperature {})".format(label, model, estimate,
                                                max_tokens, temperature))
        self.calls += 1
        start = time.time()
        try:
            resp = self.opener.open(req, timeout=self.s.timeout)
            try:
                raw = resp.read()
            finally:
                resp.close()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            if e.code == 400 and ("exceed_context" in detail
                                  or "context size" in detail.lower()):
                raise ContextTooLong("prompt too long for the model context: "
                                     + clip(detail, 200))
            raise BackendError("llama-server answered HTTP {}: {}".format(
                e.code, clip(detail, 200)), retryable=e.code >= 500 or e.code in (408, 429))
        except socket.timeout:
            raise BackendError("no answer within {:.0f} s".format(self.s.timeout))
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise BackendError("no answer within {:.0f} s".format(self.s.timeout))
            raise BackendError("cannot reach llama-server at {}: {}".format(
                self.s.llama_url, e.reason))
        except (http.client.HTTPException, OSError) as e:
            raise BackendError("connection to llama-server failed: {}".format(e))
        finally:
            self.seconds += time.time() - start
        seconds = time.time() - start
        try:
            reply = json.loads(raw.decode("utf-8", "replace"))
            choice = reply["choices"][0]
            content = (choice.get("message") or {}).get("content") or ""
            finish = choice.get("finish_reason")
            usage = reply.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise BackendError("unexpected answer from llama-server: " + clip(repr(raw), 200))
        if not isinstance(content, str):
            content = str(content)
        prompt_tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if isinstance(prompt_tokens, int) and prompt_tokens > 0:
            ratio = prompt_tokens / float(estimate)
            if self.worst_ratio is None or ratio > self.worst_ratio:
                self.worst_ratio = ratio
            self.log.debug("{}: answered in {:.0f} s, prompt {} tokens (estimate {}), "
                           "finish {}".format(label, seconds, prompt_tokens, estimate, finish))
        else:
            self.log.debug("{}: answered in {:.0f} s, finish {}".format(label, seconds, finish))
        return Reply(content, finish, prompt_tokens, seconds)


def ask(backend, settings, log, label, system, build_user, max_tokens, validate, guard,
        model=None):
    """One model call with validation and a bounded number of retries."""
    reason = None
    for attempt in range(1, settings.attempts + 1):
        guard()
        temperature = TEMPERATURES[min(attempt - 1, len(TEMPERATURES) - 1)]
        try:
            reply = backend.chat(system, build_user(reason), max_tokens, temperature, label,
                                 model=model)
        except ContextTooLong:
            raise
        except BackendError as e:
            if not e.retryable or attempt >= settings.attempts:
                raise
            log.warn("{}: {} (try {}/{}); trying again in {:.0f} s".format(
                label, e, attempt, settings.attempts, settings.retry_wait))
            time.sleep(settings.retry_wait)
            reason = None
            continue
        result, reason = validate(reply.content, reply.finish_reason)
        if reason is None:
            log.debug("{}: answer accepted:\n{}".format(label, clip(reply.content)))
            return result
        log.warn("{}: answer rejected (try {}/{}): {}".format(
            label, attempt, settings.attempts, reason))
        log.debug("rejected answer:\n" + clip(reply.content))
    raise InvalidOutput("{}: no usable answer after {} tries (last problem: {})".format(
        label, settings.attempts, reason))


# --------------------------------------------------------------------------
# Step 1: extract facts from transcript pieces

class Fact(object):
    def __init__(self, date, text, index):
        self.date = date      # date of the chat, YYYY-MM-DD
        self.text = text
        self.index = index    # position of its transcript in this run

    def line(self):
        return "[{}] {}".format(self.date, self.text)


def parse_fact_list(content, finish_reason):
    if finish_reason == "length":
        return None, "the answer was cut off (too long)"
    text = clean_model_text(content)
    if not text:
        return None, "empty answer"
    facts, junk, saw_none = [], 0, False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if re.match(r"^\W*none\W*$", s, re.I):
            saw_none = True
            continue
        m = BULLET_RE.match(s)
        if m:
            facts.append(m.group(1))
        else:
            junk += 1
    if not facts:
        if saw_none and junk <= 1:
            return [], None
        return None, "no '- ' lines and no NONE"
    if junk > 2:
        return None, "{} lines are not '- ' facts".format(junk)
    if len(facts) > 2 * EXTRACT_MAX_FACTS:
        return None, "{} lines, at most {} asked".format(len(facts), EXTRACT_MAX_FACTS)
    return facts[:EXTRACT_KEEP_FACTS], None


def parse_facts_only(content, finish_reason):
    facts, reason = parse_fact_list(content, finish_reason)
    return (Extracted(facts), None) if reason is None else (None, reason)


class Extracted(object):
    """One extraction answer: facts, plus the note parts when the prompt asked for them."""

    def __init__(self, facts=None):
        self.facts = list(facts or [])
        self.title = None
        self.summary = []
        self.topics = []
        self.structured = False


NOTE_HEADER_RE = re.compile(r"^[#*_\s]*(title|summary|facts?|topics?|keywords?|tags)[*_\s]*"
                            r"(?::|\s*$)[*_\s]*(.*)$", re.I)


def split_topics(text):
    return [t for t in (squash(x).strip(" .\"'`*#-") for x in re.split(r"[,;|]", text)) if t]


def parse_extract_answer(content, finish_reason):
    """TITLE/SUMMARY/FACTS/TOPICS answer -> (Extracted, None) or (None, reason).
    An answer without those headings is read the old way: bullets are facts."""
    if finish_reason == "length":
        return None, "the answer was cut off (too long)"
    text = clean_model_text(content)
    if not text:
        return None, "empty answer"
    if not any(NOTE_HEADER_RE.match(l.strip()) for l in text.splitlines() if l.strip()):
        facts, reason = parse_fact_list(content, finish_reason)
        return (Extracted(facts), None) if reason is None else (None, reason)
    out = Extracted()
    out.structured = True
    section, junk, facts_seen = None, 0, False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = BULLET_RE.match(s)
        if not m:
            h = NOTE_HEADER_RE.match(s)
            if h:
                name = h.group(1).lower()
                section = ("facts" if name.startswith("fact") else
                           "topics" if name[:3] in ("top", "key", "tag") else name)
                rest = h.group(2).strip()
                if section == "facts":
                    facts_seen = True
                if rest and not NONE_LINE_RE.match(rest):
                    if section == "title":
                        out.title = rest
                    elif section == "topics":
                        out.topics.extend(split_topics(rest))
                    elif section == "summary":
                        out.summary.append(rest)
                    else:
                        out.facts.append(rest)
                continue
            if NONE_LINE_RE.match(s) or re.match(r"^\W*none\W*$", s, re.I):
                continue
            if section == "topics":
                out.topics.extend(split_topics(s))
            elif section == "title" and not out.title:
                out.title = s
            else:
                junk += 1
            continue
        item = m.group(1)
        if section in (None, "facts"):
            out.facts.append(item)
        elif section == "summary":
            out.summary.append(item)
        elif section == "topics":
            out.topics.extend(split_topics(item))
        elif section == "title" and not out.title:
            out.title = item
    if not facts_seen and not out.facts:
        return None, "no FACTS section (write FACTS: NONE when there are none)"
    if junk > 2:
        return None, "{} lines are not '- ' lines under a heading".format(junk)
    if len(out.facts) > 2 * EXTRACT_MAX_FACTS:
        return None, "{} facts, at most {} asked".format(len(out.facts), EXTRACT_MAX_FACTS)
    out.facts = out.facts[:EXTRACT_KEEP_FACTS]
    out.summary = out.summary[:6]
    out.topics = out.topics[:12]
    return out, None


def _note_text(raw, max_words):
    text = squash(raw or "").strip(" \"'\u201c\u201d*_`#")
    text = re.sub(r"^(?:title|summary)\s*:\s*", "", text, flags=re.I)
    if text.endswith(".") and not text.endswith(".."):
        text = text[:-1]
    if not text or not WORDCHAR_RE.search(text) or count_words(text) > max_words:
        return None
    if SECRET_RE.search(text):
        return None
    return text[0].upper() + text[1:]


def screen_title(raw, source):
    """A short title, in sentence case, with nothing the chat does not contain.
    A capitalised word the chat lacks is a name the model made up, unless the whole
    title is in Title Case; then it is lowercased like the rest, and (for an English
    chat) at most one content word in five may be missing from the chat."""
    text = _note_text(raw, NOTE_TITLE_MAX_WORDS)
    if not text or len(text) > 70:
        return None
    words = text.split()
    bare = [w.strip(".,:;!?\"'()") for w in words]
    long_words = [b for b in bare[1:] if len(b) >= 4 and b.isalpha()]
    title_case = bool(long_words) and all(b[:1].isupper() for b in long_words)
    for i in range(1, len(words)):
        b = bare[i]
        if not b[:1].isupper() or b.isupper() or b in source.text:
            continue
        if title_case or b.lower() in STOPWORDS or b.lower() in source.lower:
            words[i] = words[i].replace(b, b.lower(), 1)     # Title Case -> Sentence case
        else:
            return None                                       # a name the chat lacks
    text = " ".join(words)
    for tok in re.findall(r"\d+", text):
        if not re.search(r"(?<!\d)" + tok + r"(?!\d)", source.lower):
            return None
    for tok in specific_tokens(text):
        if tok.lower() not in source.lower:
            return None
    mine = set(content_words(text))
    if source.english and mine:
        missing = len(mine - source.vocab)
        if missing > 1 + len(mine) // 5 or missing * 2 > len(mine):
            return None
    return text


def screen_summary_line(raw, source):
    text = _note_text(raw, NOTE_SUMMARY_MAX_WORDS)
    if not text or source.problem(text):
        return None
    return text


def screen_topic(raw, source):
    """A topic is kept only if the chat contains it (any language, without diacritics)."""
    t = squash(raw).strip(" .,:;\"'`*#-()")
    if not t or len(t) > 32 or len(t.split()) > 3 or SECRET_RE.search(t):
        return None
    folded = recall.fold(source.text) if recall else source.lower
    for w in WORD_RE.findall(recall.fold(t) if recall else t.lower()):
        if len(w) >= 2 and w not in folded:
            return None
    if t != t.lower() and t.lower() in source.lower and t not in source.text:
        t = t.lower()
    return t


def screen_fact(raw, source, said=None):
    """Return (fact, None) or (None, reason it was dropped).

    said, a SelfStatements, limits facts to what the user said about
    themselves."""
    fact = tidy_fact(raw)
    if not fact or not WORDCHAR_RE.search(fact):
        return None, "empty"
    if count_words(fact) > FACT_MAX_WORDS:
        return None, "too long"
    if squash(fact.lower()) in EXAMPLE_FACTS:
        return None, "copied from the prompt example"
    if SECRET_RE.search(fact):
        return None, "looks like a secret"
    if re.match(r"^(the\s+)?(assistant|ai|bot|model)\b", fact, re.I):
        return None, "about the assistant"
    problem = source.problem(fact)
    if problem:
        return None, "not supported by the chat: " + problem
    if said is not None:
        problem = said.problem(fact)
        if problem:
            return None, "not something the user said: " + problem
    return fact, None


class NoteMaterial(object):
    """What the model said about one transcript for its note, validated piece by piece."""

    def __init__(self):
        self.title = None
        self.summary = []
        self.topics = []
        self.facts = []
        self.from_model = False


class Extractor(object):
    def __init__(self, settings, log, backend, guard):
        self.s, self.log, self.backend, self.guard = settings, log, backend, guard
        self.notes = bool(settings.notes) and recall is not None
        template, self.user_template = ((EXTRACT_NOTE_SYSTEM, EXTRACT_NOTE_USER) if self.notes
                                        else (EXTRACT_SYSTEM, EXTRACT_USER))
        self.max_tokens = EXTRACT_NOTE_MAX_TOKENS if self.notes else EXTRACT_MAX_TOKENS
        self.system = template.format(language=settings.language, max_facts=EXTRACT_MAX_FACTS)
        self.material = {}    # transcript path -> NoteMaterial
        cpt = settings.chars_per_token
        wrapper = self.user_template.format(date="2026-12-18", part=" (part 99 of 99)", chunk="")
        room = (settings.context_tokens - settings.safety_tokens - self.max_tokens
                - estimate_tokens(self.system, cpt) - estimate_tokens(wrapper, cpt) - 12)
        if room < 200:
            raise CompactError("context of {} tokens is too small to extract facts".format(
                settings.context_tokens))
        self.chunk_budget = min(settings.chunk_tokens, room)
        self.pieces = 0

    def chunks_for(self, transcript):
        turns, forgets = drop_commands(parse_turns(transcript.text))
        if not any(role == "user" for role, _ in turns):
            return [], forgets
        return make_chunks(turns, self.chunk_budget, self.s.chars_per_token), forgets

    def extract(self, transcript, index, chunks):
        facts = []
        material = self.material[transcript.path] = NoteMaterial()
        queue = [(c, 0) for c in chunks]
        total = len(chunks)
        done = 0
        while queue:
            chunk, depth = queue.pop(0)
            done += 1
            part = " (part {} of {})".format(done, total) if total > 1 else ""
            label = "{} piece {}/{}".format(transcript.name, done, total)
            try:
                raw = self._ask(transcript, chunk, part, label)
            except ContextTooLong:
                if depth >= 3:
                    raise
                halves = halve_chunk(chunk, self.s.chars_per_token)
                self.log.warn("{}: too long for the model, splitting it in {}".format(
                    label, len(halves)))
                queue = [(h, depth + 1) for h in halves] + queue
                total += len(halves) - 1
                done -= 1
                continue
            self.pieces += 1
            source = Source(chunk)
            said = SelfStatements(chunk)
            for item in raw.facts:
                fact, why = screen_fact(item, source, said)
                if fact:
                    facts.append(Fact(transcript.date, fact, index))
                    material.facts.append(fact)
                else:
                    self.log.debug("dropped fact {!r}: {}".format(item, why))
            if self.notes and raw.structured:
                self.collect(material, raw, source, label)
        return facts

    def collect(self, material, raw, source, label):
        """Keep the validated note parts of one answer."""
        if raw.title and material.title is None:
            material.title = screen_title(raw.title, source)
            if material.title is None:
                self.log.debug("{}: title {!r} dropped".format(label, raw.title))
        for line in raw.summary:
            ok = screen_summary_line(line, source)
            if ok:
                material.summary.append(ok)
                material.from_model = True
            else:
                self.log.debug("{}: summary line {!r} dropped".format(label, line))
        for t in raw.topics:
            ok = screen_topic(t, source)
            if ok:
                material.topics.append(ok)
            else:
                self.log.debug("{}: topic {!r} dropped".format(label, t))

    def _ask(self, transcript, chunk, part, label):
        user = self.user_template.format(date=transcript.date, part=part, chunk=safe_text(chunk))
        parse = parse_extract_answer if self.notes else parse_facts_only
        return ask(self.backend, self.s, self.log, label, self.system,
                   lambda reason: user, self.max_tokens, parse, self.guard,
                   model=self.s.read_model)


# --------------------------------------------------------------------------
# Step 2: merge facts into the learned sections

def parse_sections_answer(content, finish_reason):
    if finish_reason == "length":
        return None, "the answer was cut off (too long)"
    text = clean_model_text(content)
    if not text:
        return None, "empty answer"
    sections, current, junk, skipping = OrderedDict(), None, 0, False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = HEADING_RE.match(s)
        title = m.group(2) if m else None
        if title is None:
            m2 = BOLD_HEADING_RE.match(s) or COLON_HEADING_RE.match(s)
            if m2 and canonical_section(m2.group(1)):
                title = m2.group(1)
        if title is not None:
            name = canonical_section(title)
            if name == REMEMBERED:
                skipping, current = True, None
            elif name is None:
                if sections:
                    return None, "unknown heading '{}'".format(s)
                skipping, current = True, None   # e.g. "# Updated memory"
            else:
                skipping, current = False, name
                sections.setdefault(name, [])
            continue
        if skipping or NONE_LINE_RE.match(s):
            continue
        m = BULLET_RE.match(s)
        if m and current:
            sections[current].append(m.group(1))
        else:
            junk += 1
    if not sections:
        return None, "none of the headings ## {} were found".format(", ## ".join(LEARNED))
    if junk > 3:
        return None, "{} lines are not '- ' facts under a heading".format(junk)
    return sections, None


def allowed_losses(n_old, old_words, new_words, budget):
    allowed = max(1, int(round(0.3 * n_old)))
    need = old_words + new_words
    if need > budget > 0:
        allowed += int(math.ceil(n_old * (1.0 - budget / float(need))))
    return allowed


class Merger(object):
    def __init__(self, settings, log, backend, guard, doc, today, newest_date):
        self.s, self.log, self.backend, self.guard = settings, log, backend, guard
        self.doc = doc
        self.today = today
        self.cutoff = (datetime.datetime.strptime(today, "%Y-%m-%d")
                       - datetime.timedelta(days=settings.recent_days)).strftime("%Y-%m-%d")
        self.newest_date = newest_date
        self.remembered = doc.remembered_facts()
        empty = OrderedDict((n, []) for n in LEARNED)
        self.fixed_words = count_words(doc.render(empty))
        self.max_total = max(settings.word_limit, self.fixed_words + MIN_FLEX_WORDS)
        self.flex = self.max_total - self.fixed_words
        self.calls = 0

    def budget_warning(self):
        room = self.s.word_limit - self.fixed_words
        if room < 150:
            return ("## Remembered and the fixed parts use {} of {} words; learned facts "
                    "get only {} words{}").format(
                        self.fixed_words, self.s.word_limit, self.flex,
                        " (core.md will be over the limit)" if room < MIN_FLEX_WORDS else "")
        return None

    def total_words(self, sections):
        return count_words(self.doc.render(sections))

    def remembered_context(self):
        lines = ["- " + r for r in self.remembered] or ["(none)"]
        text = "\n".join(lines)
        limit_tokens = 400
        while (estimate_tokens(text, self.s.chars_per_token) > limit_tokens
               and len(lines) > 1):
            lines = lines[:-1]
            text = "\n".join(lines) + "\n- ..."
        return safe_text(text)

    def system_prompt(self):
        return MERGE_SYSTEM.format(today=self.today, recent_max=self.s.recent_max,
                                   language=self.s.language,
                                   words=max(40, int(self.flex * 0.9)))

    def answer_tokens(self):
        return min(MERGE_MAX_TOKENS_CAP, int(self.flex * 2) + 80)

    def room_for_facts(self, current):
        cpt = self.s.chars_per_token
        fixed = MERGE_USER.format(remembered=self.remembered_context(),
                                  current=render_sections_for_prompt(current), facts="")
        return (self.s.context_tokens - self.s.safety_tokens - self.answer_tokens()
                - FEEDBACK_TOKENS - 12 - estimate_tokens(self.system_prompt(), cpt)
                - estimate_tokens(fixed, cpt))

    def merge_all(self, current, facts):
        """Fold all facts into current, a batch at a time."""
        original = current
        pending = list(facts)
        cap = len(pending)
        fold = 0
        while pending:
            room = self.room_for_facts(current)
            if room < 60:
                raise CompactError("core.md is too large to merge within {} tokens".format(
                    self.s.context_tokens))
            batch, used = [], 0
            for f in pending[:cap]:
                cost = estimate_tokens("- " + f.line() + "\n", self.s.chars_per_token)
                if batch and used + cost > room:
                    break
                batch.append(f)
                used += cost
            fold += 1
            label = "merge {}".format(fold)
            try:
                current = self.merge_once(current, batch, label)
            except ContextTooLong:
                if len(batch) == 1:
                    raise
                cap = max(1, len(batch) // 2)
                fold -= 1
                self.log.warn("{}: too long for the model, using {} facts per merge".format(
                    label, cap))
                continue
            pending = pending[len(batch):]
        problem = self.loss_problem(original, current, facts)
        if problem:
            raise InvalidOutput("merged memory rejected: " + problem)
        return current

    def merge_once(self, current, batch, label):
        system = self.system_prompt()
        fixed_user = MERGE_USER.format(
            remembered=self.remembered_context(),
            current=render_sections_for_prompt(current),
            facts=safe_text("\n".join("- " + f.line() for f in batch)))

        def build(reason):
            if reason:
                return fixed_user + RETRY_NOTE.format(reason=reason)
            return fixed_user

        def validate(content, finish_reason):
            parsed, reason = parse_sections_answer(content, finish_reason)
            if reason:
                return None, reason
            return self.check(parsed, current, batch)

        self.calls += 1
        return ask(self.backend, self.s, self.log, label, system, build,
                   self.answer_tokens(), validate, self.guard)

    def check(self, parsed, current, batch):
        """Turn a parsed answer into sections, or return the reason it is rejected."""
        for name in LEARNED:
            if current[name] and name not in parsed:
                return None, "heading '## {}' is missing".format(name)
        source = Source("\n".join(self.remembered + [f.line() for f in batch]
                                  + [i for n in LEARNED for i in current[n]]))
        out = OrderedDict((n, []) for n in LEARNED)
        recent = []
        seen = set()
        for name in LEARNED:
            for raw in parsed.get(name, []):
                date, text = split_date(raw)
                text = tidy_fact(text)
                if not text or not WORDCHAR_RE.search(text):
                    continue
                key = fact_key(text)
                if key in seen:
                    continue
                if self.remembered and best_containment(text, self.remembered) >= 0.8:
                    self.log.debug("dropped {!r}: already in Remembered".format(text))
                    continue
                problem = source.problem(text)
                if problem:
                    self.log.warn("dropped invented line {!r}: {}".format(text, problem))
                    continue
                if SECRET_RE.search(text):
                    self.log.debug("dropped {!r}: looks like a secret".format(text))
                    continue
                seen.add(key)
                if name == RECENT:
                    recent.append((date, text))
                else:
                    out[name].append(text)
        out[RECENT] = self.finish_recent(recent, current, batch)
        if not any(out[n] for n in LEARNED) and (batch or any(current[n] for n in LEARNED)):
            return None, "no facts left in the answer"
        while self.total_words(out) > self.max_total and out[RECENT]:
            out[RECENT] = out[RECENT][:-1]
        words = self.total_words(out)
        if words > self.max_total:
            return None, "too long: the four sections have {} words, at most {} allowed".format(
                words - self.fixed_words, self.flex)
        problem = self.loss_problem(current, out, batch)
        if problem:
            return None, problem
        known = [i for n in LEARNED for i in current[n]] + self.remembered
        novel = [f for f in batch if best_containment(f.text, known) < MATCH]
        everything = [i for n in LEARNED for i in out[n]]
        if novel and not any(best_containment(f.text, everything) >= 0.5 for f in novel):
            return None, "none of the new facts were added"
        return out, None

    def finish_recent(self, items, current, batch):
        """Date every Recent line, drop expired ones, newest first, cap the count."""
        old = [split_date(i) for i in current[RECENT]]
        dated = []
        latest = max(self.today, self.newest_date)
        for date, text in items:
            if date is None or date > latest:     # missing or made-up date
                date = self.guess_date(text, batch, old)
            if date >= self.cutoff:
                dated.append((date, text))
        dated.sort(key=lambda x: x[0], reverse=True)
        return ["[{}] {}".format(d, t) for d, t in dated[:self.s.recent_max]]

    def guess_date(self, text, batch, old):
        best, date = 0.0, None
        words = set(content_words(text))
        for f in batch:
            score = containment(f.text, words)
            if score > best:
                best, date = score, f.date
        for d, t in old:
            if d:
                score = containment(t, words)
                if score > best:
                    best, date = score, d
        return date if best >= 0.5 else self.newest_date

    def loss_problem(self, before, after, facts):
        old = [i for n in DURABLE for i in before[n]]
        if not old:
            return None
        # A fact that moved to Remembered (via "remember that ...") is not lost.
        everything = [i for n in LEARNED for i in after[n]] + self.remembered
        lost = [i for i in old if best_containment(i, everything) < MATCH]
        new_words = sum(count_words(f.text) for f in facts)
        allowed = allowed_losses(len(old), sum(count_words(i) for i in old), new_words,
                                 self.flex)
        if len(lost) > allowed:
            return "{} of {} existing facts were dropped (at most {} allowed), e.g. '{}'".format(
                len(lost), len(old), allowed, lost[0])
        return None


def filter_facts(facts, forgets, known, log):
    """Drop forgotten, already known and repeated facts. Later facts win."""
    out = []
    for f in facts:
        targets = [t for i, t in forgets if i >= f.index and t.strip()]
        # the app's own rule too ("forget Pisu" removes "Cat is called Pisu" from core.md
        # when typed, so the same fact must not come back from an earlier chat)
        if any(containment(f.text, set(content_words(t))) >= MATCH
               or (recall is not None and recall.matches(f.text, t)) for t in targets):
            log.debug("dropped {!r}: the user asked to forget it".format(f.text))
            continue
        if known and best_containment(f.text, known) >= 0.8:
            log.debug("dropped {!r}: already in memory".format(f.text))
            continue
        out = [g for g in out if not (fact_key(g.text) == fact_key(f.text)
                                      or (best_containment(g.text, [f.text]) >= 0.8
                                          and best_containment(f.text, [g.text]) >= 0.8))]
        out.append(f)
    return out


def describe_changes(before, after):
    old = [i for n in LEARNED for i in before[n]]
    new = [i for n in LEARNED for i in after[n]]
    added = [i for i in new if best_containment(split_date(i)[1], old) < MATCH]
    removed = [i for i in old if best_containment(split_date(i)[1], new) < MATCH]
    return added, removed


# --------------------------------------------------------------------------
# git

class Git(object):
    def __init__(self, folder):
        self.folder = folder

    def run(self, args, input_bytes=None, check=True):
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        cmd = ["git", "-c", "commit.gpgsign=false", "-c", "core.quotepath=off"] + args
        kwargs = dict(cwd=self.folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      env=env, timeout=120)
        if input_bytes is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = input_bytes   # Python 3.6: never pass stdin with input
        try:
            p = subprocess.run(cmd, **kwargs)
        except OSError as e:
            raise CompactError("cannot run git: {}".format(e))
        except subprocess.TimeoutExpired:
            raise CompactError("git {} took too long".format(args[0]))
        out = p.stdout.decode("utf-8", "replace")
        if check and p.returncode != 0:
            raise CompactError("git {} failed: {}".format(
                " ".join(args[:2]), clip(p.stderr.decode("utf-8", "replace").strip(), 300)))
        return p.returncode, out

    def ensure_repo(self, log):
        """git init with a local identity and .gitignore; commit outside edits."""
        if not os.path.isdir(os.path.join(self.folder, ".git")):
            self.run(["init", "-q"])
            self.run(["config", "user.name", "Nano Chat"])
            self.run(["config", "user.email", "nano-chat@localhost"])
            log.info("created git repository in {}".format(self.folder))
        else:
            for key, value in (("user.name", "Nano Chat"),
                               ("user.email", "nano-chat@localhost")):
                if self.run(["config", key], check=False)[0] != 0:
                    self.run(["config", key, value])
        path = os.path.join(self.folder, ".gitignore")
        existing = read_text(path) or ""
        missing = [l for l in GITIGNORE_LINES if l not in existing.splitlines()]
        if missing:
            text = existing
            if text and not text.endswith("\n"):
                text += "\n"
            if not existing:
                text += "# Private and unbounded: kept out of git on purpose.\n"
            text += "".join(l + "\n" for l in missing)
            with io.open(path, "w", encoding="utf-8") as f:
                f.write(text)
        first = self.run(["rev-parse", "--verify", "-q", "HEAD"], check=False)[0] != 0
        message = ("Start memory history\n" if first else
                   "Save memory edits made outside compaction\n\n"
                   "Changes by the chat app (remember/forget) or by hand.\n")
        if self.commit(["core.md", ".gitignore"] + NOTE_PATHS, message) and not first:
            log.info("committed earlier edits of core.md or the notes")

    def commit(self, paths, message, tries=4):
        """Commit the paths. The chat app commits core.md too (remember/forget),
        so a busy index.lock is retried for a few seconds."""
        present = [p for p in paths if os.path.exists(os.path.join(self.folder, p))]
        if not present:
            return False
        for attempt in range(tries):
            try:
                self.run(["add", "--"] + present)
                if self.run(["diff", "--cached", "--quiet"], check=False)[0] == 0:
                    return False
                self.run(["commit", "-q", "-F", "-"], input_bytes=message.encode("utf-8"))
                return True
            except CompactError as e:
                if "index.lock" not in str(e) or attempt == tries - 1:
                    raise
                time.sleep(2)
        return False


# --------------------------------------------------------------------------
# Lock

class RunLock(object):
    """flock on memory/.compact.lock. The kernel drops it when a run dies,
    so a crashed run never blocks the next one."""

    def __init__(self, path):
        self.path = path
        self.fd = None

    def acquire(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError) as e:
            os.close(fd)
            if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return False
            raise
        os.ftruncate(fd, 0)
        os.write(fd, "pid {} started {}\n".format(
            os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S")).encode("ascii"))
        self.fd = fd
        return True

    def holder(self):
        try:
            with open(self.path) as f:
                return f.read().strip()
        except (IOError, OSError):
            return "unknown"

    def release(self):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


# --------------------------------------------------------------------------
# The run

def archive_name(name, n):
    stem_, ext = os.path.splitext(name)
    return name if n == 1 else "{}-{}{}".format(stem_, n, ext)


def plan_archive_name(transcript, archive_dir, taken=()):
    """The name move_to_archive will use (the run holds the lock, nobody else
    writes archive/), so a chat's note can be named after it beforehand."""
    n = 1
    while True:
        name = archive_name(transcript.name, n)
        if name not in taken and not os.path.exists(os.path.join(archive_dir, name)):
            return name
        n += 1


def move_to_archive(transcript, archive_dir, planned=None):
    """Move without ever overwriting. A clash gets '-2', '-3'... (characters the
    chat app accepts in chat ids). planned: try this name first."""
    os.makedirs(archive_dir, exist_ok=True)
    n = 0 if planned else 1
    while True:
        name = planned if n == 0 else archive_name(transcript.name, n)
        dest = os.path.join(archive_dir, name)
        if not os.path.exists(dest):
            try:
                os.link(transcript.path, dest)      # never overwrites
                os.unlink(transcript.path)
            except FileExistsError:
                n += 1
                continue
            except OSError:
                os.rename(transcript.path, dest)    # filesystems without hard links
            return name
        n += 1


def chat_snapshot(chats_dir):
    snap = {}
    if os.path.isdir(chats_dir):
        for name in os.listdir(chats_dir):
            if name.endswith(".md"):
                try:
                    st = os.stat(os.path.join(chats_dir, name))
                except OSError:
                    continue
                snap[name] = (st.st_size, st.st_mtime)
    return snap


class NotesPlan(object):
    def __init__(self):
        self.writes = []          # (path relative to memory/, text)
        self.notes = []
        self.archive_names = {}   # transcript path -> name in archive/


class Run(object):
    def __init__(self, settings, log, dry_run):
        self.s, self.log, self.dry_run = settings, log, dry_run
        self.memory = settings.memory_dir
        self.chats = os.path.join(self.memory, "chats")
        self.archive = os.path.join(self.memory, "archive")
        self.core_path = os.path.join(self.memory, "core.md")
        self.started = time.time()
        self.snapshot = {}
        self.extractor = None
        self.forgets = []

    def elapsed(self):
        return time.time() - self.started

    def guard(self):
        """Before each model call: stop if a chat started or continued since
        the run began (the user needs the model, and only one fits in RAM)."""
        for name, stat in chat_snapshot(self.chats).items():
            if self.snapshot.get(name) != stat:
                raise UserActive(name)

    def go(self):
        if not os.path.isdir(self.memory):
            self.log.info("nothing to do: {} does not exist".format(self.memory))
            return 0
        lock = RunLock(os.path.join(self.memory, ".compact.lock"))
        if not lock.acquire():
            self.log.info("skipped: another compaction is running ({})".format(lock.holder()))
            return 0
        try:
            return self.locked()
        except UserActive as e:
            self.log.info("stopped: {} changed during the run, someone is chatting. "
                          "Nothing was written; trying again next run.".format(e))
            return 0
        finally:
            lock.release()

    def locked(self):
        s, log = self.s, self.log
        transcripts = list_transcripts(self.chats)
        self.snapshot = chat_snapshot(self.chats)
        now = time.time()
        fresh = [t for t in transcripts if -86400 < now - t.mtime < s.fresh_minutes * 60]
        if fresh:
            newest = max(fresh, key=lambda t: t.mtime)
            log.info("skipped: {} changed {:.0f} min ago, a chat is probably still going "
                     "on".format(newest.name, max(0.0, now - newest.mtime) / 60))
            return 0
        loaded = []
        for t in transcripts:
            try:
                loaded.append(t.load())
            except (IOError, OSError):
                log.debug("{} disappeared; skipping it".format(t.name))
        transcripts = loaded

        core_text = read_text(self.core_path)
        doc = CoreDoc(core_text if core_text is not None else SKELETON)
        before = doc.sections()
        today = time.strftime("%Y-%m-%d")
        newest_date = max([t.date for t in transcripts] or [today])
        merger = Merger(s, log, None, self.guard, doc, today, newest_date)
        current = OrderedDict((n, list(before[n])) for n in LEARNED)
        current[RECENT], expired = age_recent(before[RECENT], merger.cutoff)
        if expired:
            log.info("{} recent thing(s) older than {} days expire".format(
                len(expired), s.recent_days))

        if not transcripts:
            if not expired:
                log.info("nothing to do: no transcripts in {}".format(self.chats))
                return 0
            if not self.dry_run:
                Git(self.memory).ensure_repo(log)
            return self.finish(core_text, doc, before, current, [], 0, merger)

        log.info("compacting {} transcript(s) with {}{}".format(
            len(transcripts), s.model,
            " (read by {})".format(s.read_model) if s.read_model != s.model else ""))
        warning = merger.budget_warning()
        if warning:
            log.warn(warning)
        log.debug("settings: word limit {} (learned sections {}), context {} tokens, "
                  "{} chars/token, chunk {} tokens, timeout {:.0f} s".format(
                      s.word_limit, merger.flex, s.context_tokens, s.chars_per_token,
                      s.chunk_tokens, s.timeout))
        if not self.dry_run:
            Git(self.memory).ensure_repo(log)

        backend = Backend(s, log)
        merger.backend = backend
        extractor = Extractor(s, log, backend, self.guard)
        self.extractor = extractor
        processed, failed, waiting, facts, forgets = [], [], [], [], []
        self.forgets = forgets
        planned = 0
        for index, t in enumerate(transcripts):
            t.run_index = index
            chunks, t_forgets = extractor.chunks_for(t)
            # The oldest transcript always goes; later ones while time and pieces last.
            if waiting or (index > 0 and (planned + len(chunks) > s.max_chunks
                                          or self.elapsed() > s.extract_minutes * 60)):
                waiting.append(t)
                continue
            planned += len(chunks)
            log.debug("{}: {} piece(s)".format(t.name, len(chunks)))
            try:
                found = extractor.extract(t, index, chunks)
            except InvalidOutput as e:
                log.warn("{}; leaving {} for the next run".format(e, t.name))
                failed.append(t)
                continue
            forgets.extend((index, x) for x in t_forgets)
            facts.extend(found)
            processed.append(t)
            log.debug("{}: {} fact(s): {}".format(t.name, len(found),
                                                  "; ".join(f.text for f in found)))
        if waiting:
            log.info("{} transcript(s) left for the next run (time or piece limit)".format(
                len(waiting)))
        if not processed:
            raise CompactError("no transcript could be processed")

        known = [i for n in LEARNED for i in current[n]] + doc.remembered_facts()
        new_facts = filter_facts(facts, forgets, known, log)
        for f in new_facts:
            (log.info if self.dry_run else log.debug)("new fact: " + f.line())
        result = current
        if new_facts:
            result = merger.merge_all(current, new_facts)
        return self.finish(core_text, doc, before, result, processed, len(failed), merger,
                           backend=backend, pieces=extractor.pieces, n_facts=len(new_facts))

    def finish(self, core_text, doc, before, after, processed, n_failed, merger,
               backend=None, pieces=0, n_facts=0):
        s, log = self.s, self.log
        new_text = doc.render(after)
        old_text = core_text if core_text is not None else ""
        added, removed = describe_changes(before, after)
        words_before = count_words(old_text)
        words_after = count_words(new_text)
        changed = new_text != old_text
        notes = self.plan_notes(processed)
        self.n_notes = len(notes.notes)

        if self.dry_run:
            log.info("dry run: nothing written")
            if processed:
                log.info("would archive: " + ", ".join(t.name for t in processed))
            for rel, text in notes.writes:
                log.info("would write {} ({} words)".format(rel, count_words(
                    text.split("\n---\n", 1)[-1])))
            if changed:
                diff = difflib.unified_diff(old_text.splitlines(), new_text.splitlines(),
                                            "core.md (now)", "core.md (after)", lineterm="")
                log.info("\n".join(diff))
            else:
                log.info("core.md would not change")
            self.summary(processed, n_failed, pieces, added, removed, words_before,
                         words_after, backend, n_facts)
            return 1 if n_failed else 0

        if changed:
            now_text = read_text(self.core_path)
            if now_text != core_text:
                now_doc = CoreDoc(now_text if now_text is not None else SKELETON)
                if now_doc.sections() != doc.sections():
                    raise CompactError("core.md was edited during the run; not overwriting "
                                       "it. The transcripts stay for the next run.")
                log.info("core.md changed during the run (Remembered or hand-written "
                         "parts); keeping those changes")
                doc, core_text = now_doc, now_text
                new_text = doc.render(after)
            if count_words(new_text) > merger.max_total:
                log.warn("core.md has {} words, over the limit of {}".format(
                    count_words(new_text), s.word_limit))
            atomic_write(self.core_path, new_text)
            message = self.commit_message(processed, added, removed, words_before,
                                          count_words(new_text), len(notes.notes))
            undo = None
            try:
                undo = self.write_notes(notes)
                Git(self.memory).commit(["core.md"] + NOTE_PATHS, message)
            except (CompactError, OSError) as e:
                # Undo our writes, unless someone already wrote over them.
                self.undo_notes(undo)
                if read_text(self.core_path) == new_text:
                    if core_text is None:
                        os.unlink(self.core_path)
                    else:
                        atomic_write(self.core_path, core_text)
                    log.error("git commit failed; core.md restored")
                if isinstance(e, CompactError):
                    raise
                raise CompactError("could not write the notes: {}".format(e))
        elif notes.writes:
            undo = None
            try:
                undo = self.write_notes(notes)
                Git(self.memory).commit(NOTE_PATHS, self.notes_message(notes))
            except (CompactError, OSError) as e:
                self.undo_notes(undo)
                log.error("notes not saved; they are written again next run")
                if isinstance(e, CompactError):
                    raise
                raise CompactError("could not write the notes: {}".format(e))

        archived = []
        for t in processed:
            if not t.unchanged():
                log.warn("{} changed during the run; left in chats/ for the next run".format(
                    t.name))
                continue
            archived.append(move_to_archive(t, self.archive, notes.archive_names.get(t.path)))
        if archived or notes.writes:
            self.update_recall_index()
        self.summary(archived, n_failed, pieces, added, removed, words_before,
                     count_words(new_text), backend, n_facts)
        return 1 if n_failed else 0

    def plan_notes(self, processed):
        """Notes for the processed transcripts (named after their archive name) and
        fallback notes for archived chats that have none; index.md to match."""
        plan = NotesPlan()
        if not (self.s.notes and recall is not None and processed):
            return plan
        log = self.log
        try:
            existing = recall.load_notes(self.memory)
            known = recall.known_forgets(self.memory)
        except (OSError, ValueError) as e:
            log.warn("notes skipped: {}".format(e))
            return plan
        by_id = OrderedDict((n["id"], n) for n in existing)
        made, taken = [], set()
        material = self.extractor.material if self.extractor else {}
        for t in sorted(processed, key=lambda t: t.name):
            name = plan_archive_name(t, self.archive, taken)
            taken.add(name)
            plan.archive_names[t.path] = name
            stem_ = name[:-3]
            mat = material.get(t.path)
            if mat is None or not any(not recall.command(u) for u, _ in
                                      recall.parse_transcript(t.text)["turns"]):
                continue
            own = os.path.splitext(t.name)[0]
            later = [q for i, q in self.forgets if i >= getattr(t, "run_index", 0)]
            later += [q for q, fs, ft in known
                      if recall.position(fs, ft) > recall.position(own, -1)]
            note = recall.compose_note(
                stem_, t.text, date=t.date, title=mat.title, summary=mat.summary,
                facts=mat.facts, topics=mat.topics,
                source=self.s.read_model if mat.from_model else None, forgets=later)
            made.append(note)
        # archived chats without a note (from before notes existed, or a failed write)
        try:
            transcripts = recall.scan_archive(self.memory)
            have = recall.scan(self.memory)[1]
        except OSError:
            transcripts, have = {}, {}
        backfill = 0
        for stem_ in sorted(transcripts):
            rel, path = transcripts[stem_]
            if (not rel.startswith("archive/") or stem_ in have or stem_ in by_id
                    or any(n["id"] == stem_ for n in made) or backfill >= 50):
                continue
            text = read_text(path) or ""
            if not any(not recall.command(u) for u, _ in recall.parse_transcript(text)["turns"]):
                continue
            later = [q for q, fs, ft in known
                     if recall.position(fs, ft) > recall.position(stem_, -1)]
            made.append(recall.compose_note(stem_, text, forgets=later))
            backfill += 1
        if backfill:
            log.info("{} archived chat(s) get a note written from the transcript".format(backfill))
        made.sort(key=lambda n: (n["date"], n["id"]))
        for note in made:
            note["related"] = recall.find_related(
                note, [n for n in by_id.values() if (n.get("date") or "") <= note["date"]])
            by_id[note["id"]] = note
            plan.writes.append((recall.NOTES_DIR + "/" + note["id"] + ".md",
                                recall.render_note(note)))
            log.debug("note {}: {} | {} | {}".format(note["id"], note["title"],
                                                    "; ".join(note["summary"]),
                                                    ", ".join(note["topics"])))
        if made:
            plan.writes.append((recall.INDEX_NAME, recall.render_index(list(by_id.values()))))
        plan.notes = made
        return plan

    def write_notes(self, plan):
        """Write the planned files; returns what to restore if the commit fails."""
        undo = []
        for rel, text in plan.writes:
            path = os.path.join(self.memory, rel)
            old = read_text(path)
            undo.append((path, old, text))
            if old == text:
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            atomic_write(path, text)
        return undo

    def undo_notes(self, undo):
        for path, old, new in reversed(undo or []):
            try:
                if read_text(path) != new:
                    continue
                if old is None:
                    os.unlink(path)
                else:
                    atomic_write(path, old)
            except OSError:
                pass

    def notes_message(self, plan):
        lines = ["Notes for {} chat(s)".format(len(plan.notes)), ""]
        lines.extend("- {}: {}".format(n["id"], n["title"]) for n in plan.notes)
        return "\n".join(lines) + "\n"

    def update_recall_index(self):
        """Point the recall index at the archived transcripts and the new notes.
        The index is derived data: a failure here is only a warning."""
        if recall is None:
            return
        try:
            n = recall.sync(self.memory)
            self.log.debug("recall index: {} change(s)".format(n))
        except Exception as e:      # never fail a finished run over the index
            self.log.warn("recall index not updated ({}); it is rebuilt by the chat app".format(e))

    def commit_message(self, processed, added, removed, words_before, words_after, n_notes=0):
        if processed:
            subject = "Compact memory: {} chat(s), +{} -{} facts, {} -> {} words".format(
                len(processed), len(added), len(removed), words_before, words_after)
        else:
            subject = "Age out old recent things: -{} facts, {} -> {} words".format(
                len(removed), words_before, words_after)
        body = []
        if processed:
            body.append("Chats: " + ", ".join(t.name for t in processed))
            body.append("Model: " + self.s.model)
            if n_notes:
                body.append("Notes: {} chat note(s) in notes/, and index.md".format(n_notes))
        if added:
            body.append("")
            body.append("Added:")
            body.extend("- " + a for a in added)
        if removed:
            body.append("")
            body.append("Removed:")
            body.extend("- " + r for r in removed)
        return subject + "\n\n" + "\n".join(body).strip("\n") + "\n"

    def summary(self, archived, n_failed, pieces, added, removed, words_before,
                words_after, backend, n_facts):
        parts = ["{} transcript(s) {}".format(len(archived),
                                               "would be archived" if self.dry_run
                                               else "processed")]
        if n_failed:
            parts.append("{} failed and left for the next run".format(n_failed))
        if backend is not None:
            parts.append("{} piece(s), {} model call(s) in {:.0f} s".format(
                pieces, backend.calls, backend.seconds))
        parts.append("{} new fact(s), +{} -{} lines".format(n_facts, len(added),
                                                            len(removed)))
        parts.append("core.md {} -> {} words (limit {})".format(
            words_before, words_after, self.s.word_limit))
        if getattr(self, "n_notes", 0):
            parts.append("{} chat note(s)".format(self.n_notes))
        if backend is not None and backend.worst_ratio is not None:
            parts.append("token estimate x{:.2f}".format(backend.worst_ratio))
            if backend.worst_ratio > 1.0:
                self.log.warn("the server counted more tokens than estimated; lower "
                              "NANO_COMPACT_CHARS_PER_TOKEN")
        parts.append("{:.0f} s".format(self.elapsed()))
        self.log.info(("dry run: " if self.dry_run else "done: ") + ", ".join(parts))


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Fold Nano Chat transcripts into memory/core.md.",
        epilog="Settings come from environment variables: " + ", ".join(
            "{} ({})".format(var, default) for _, var, default, _, _ in SETTINGS))
    p.add_argument("--dry-run", action="store_true",
                   help="show what would change, write nothing")
    p.add_argument("--verbose", "-v", action="store_true", help="detailed log")
    p.add_argument("--model", help="compacting model (default: NANO_COMPACT_MODEL)")
    p.add_argument("--word-limit", type=int,
                   help="max words in core.md (default: NANO_CORE_WORD_LIMIT)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    log = Log(args.verbose)
    try:
        settings = Settings(overrides={"model": args.model, "word_limit": args.word_limit})
    except CompactError as e:
        log.error(str(e))
        return 2
    run = Run(settings, log, args.dry_run)
    try:
        return run.go()
    except CompactError as e:
        log.error(str(e))
        log.info("failed after {:.0f} s; core.md and the transcripts were left as they "
                 "were".format(run.elapsed()))
        return 1
    except KeyboardInterrupt:
        log.info("interrupted after {:.0f} s".format(run.elapsed()))
        return 130
    except Exception:
        # Writes happen in a safe order (core.md, commit, then archive), so
        # whatever was not archived is simply compacted again next run.
        import traceback
        log.error("unexpected error:\n" + traceback.format_exc())
        log.info("failed after {:.0f} s; transcripts not yet archived stay in chats/ for "
                 "the next run".format(run.elapsed()))
        return 1


if __name__ == "__main__":
    sys.exit(main())
