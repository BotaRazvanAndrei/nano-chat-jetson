#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Nano Chat: the web chat server for a private, headless ChatGPT-style box
(a Jetson board running llama.cpp's llama-server in router mode; written on a
Jetson Nano 2GB).

One file, standard library only, runs on Python 3.6 (Ubuntu 18.04).

Environment:
  LLAMA_URL            llama-server base URL           default http://127.0.0.1:8080
  NANO_PORT            port of the chat page            default 8000 (listens on 0.0.0.0)
  NANO_HOME            data folder (memory/, chats)     default ~/nano-chat
  NANO_DEFAULT_MODEL   model a new chat starts with     default qwen3.5-0.8b
  NANO_CONTEXT_TOKENS  llama-server --ctx-size          default 4096
  NANO_IMAGE_TOKENS    tokens one photo costs           default 420 (--image-max-tokens 384 + 36)
  NANO_BOARD_NAME      board name shown on the page     default from /proc/device-tree/model,
                                                        else "Jetson Nano 2GB"
  NANO_WARM            1: read the memory part of the   default 1 (0 turns it off)
                       prompt in advance when idle (warm start, see "Warm start" below)
The systemd unit (jetson/systemd/nano-chat.service.in) sets the first three from the
board profile (jetson/profile.sh); the defaults are the Jetson Nano 2GB values.

Run:  python3 nano_chat.py     then open http://nano.local:8000
"""

import base64
import datetime
import errno
import hashlib
import http.client
import json
import os
import queue
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer

# ---------------------------------------------------------------------------
# Models. The list itself comes from llama-server (GET /v1/models). This table
# adds a friendly name, a note and whether the model can see photos (the catalog
# in jetson/board.sh). Whether a model can see photos also comes from the engine:
# the router lists each model's input modalities ("image" = it has a vision
# projector) or its arguments (--mmproj), see engine_photos below. A model
# that is not in the table gets a name made from its id; it can see photos only
# if the engine says so.
# ---------------------------------------------------------------------------
MODELS = OrderedDict([
    # id                   (name,           photos, note shown in the picker)
    ("qwen3.5-0.8b",       ("Qwen 0.8B",    True,  "photos, best all-rounder")),
    ("lfm2.5-vl-450m",     ("LFM 450M",     True,  "photos, fastest")),
    ("qwen3.5-2b-text",    ("Qwen 2B",      False, "text only, smartest")),
    # larger boards (jetson/board.sh profiles 4gb..32gb)
    ("lfm2.5-vl-1.6b",     ("LFM 1.6B",     True,  "photos, fast")),
    ("qwen3.5-4b",         ("Qwen 4B",      True,  "photos, smart")),
    ("qwen3.5-9b",         ("Qwen 9B",      True,  "photos, smarter")),
    ("qwen3.5-35b-a3b",    ("Qwen 35B-A3B", True,  "photos, smartest")),
])
# The models of the 2gb profile: what the picker shows while the engine is offline
# (plus the default model if it is another one).
BASE_MODELS = ("qwen3.5-0.8b", "lfm2.5-vl-450m", "qwen3.5-2b-text")
# Models too small to be given the user's notes (core.md): LFM2.5-VL 450M, given any
# notes about the user, at times answered as the user ("I am <name> ..."), even with the
# notes framed as the user's and in the third person (tested on the Nano 2GB). It still
# gets recall and web results in the message; only the standing notes are left out.
NO_NOTES_MODELS = ("lfm2.5-vl-450m",)
# Models larger than Qwen 2B: when one of them is listed, Qwen 2B is no longer "smartest".
LARGER_THAN_2B = ("qwen3.5-4b", "qwen3.5-9b", "qwen3.5-35b-a3b")


def env_int(name, default, low=1):
    """Whole number from the environment; the default when unset or not a number."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
    except ValueError:
        sys.stderr.write("%s=%r is not a whole number; using %d\n" % (name, raw, default))
        return default
    return v if v >= low else default


DEFAULT_MODEL = (os.environ.get("NANO_DEFAULT_MODEL") or "").strip() or "qwen3.5-0.8b"

# ---------------------------------------------------------------------------
# Budget. The model context (4096 tokens on the Nano 2GB) is for EVERYTHING: memory
# + chat history + search results + photo + the answer. Token counts are estimated
# conservatively from characters (no tokenizer call, so nothing gets loaded).
# ---------------------------------------------------------------------------
CTX_TOKENS = env_int("NANO_CONTEXT_TOKENS", 4096, 1024)   # llama-server --ctx-size
MAX_ANSWER_TOKENS = 700    # ~500 words; at 2-9 words/s that is already 1-4 minutes
PROMPT_MARGIN = 64         # slack for chat-template tokens we do not count exactly
CHARS_PER_TOKEN = 3.2      # conservative (English is ~4, Romanian/code ~3)
MSG_OVERHEAD = 6           # template tokens per message
CORE_MAX_TOKENS = 1000     # memory/core.md in the prompt (target is ~600)
IMAGE_TOKENS = env_int("NANO_IMAGE_TOKENS", 420)   # photos: --image-max-tokens (384) + 36
SEARCH_MAX_RESULTS = 5
SNIPPET_CHARS = 280
SEARCH_TIMEOUT = 8
WIKI_LANG = "en"
# Web research (app/research.py, docs/SEARCH.md): code searches several queries, ranks
# the results, reads the best 3-4 pages and builds a numbered evidence block; the model only
# plans the queries (one short call, when a photo or the conversation has to be understood)
# and answers. Evidence tokens per model: reading them is most of the cost (measured on the
# Nano: qwen3.5-0.8b reads ~7 tok/s, the LFM ~8-17, the 2B ~3.4), so the slower models get less.
RESEARCH_EVIDENCE = {"qwen3.5-0.8b": 450, "lfm2.5-vl-450m": 600, "qwen3.5-2b-text": 300}
RESEARCH_EVIDENCE_DEFAULT = 450
RESEARCH_MIN_EVIDENCE = 150     # below this the message is too long to add web results
PLAN_TIMEOUT = 300              # s: the plan call (a photo on the 0.8B took 222 s under load)
READ_PASTED_LINKS = True        # read http(s) links in a message even with Search off
STREAM_TIMEOUT = 600       # max silence from llama-server (photo + model load can be ~2 min)
MAX_TEXT_CHARS = 30000
MAX_IMAGE_CHARS = 6000000
MAX_BODY = 8000000
MEMORY_WORD_TARGET = 400
ARCHIVE_LIST_MAX = 60

# ---------------------------------------------------------------------------
# Board name, for the page and the model instructions. From /proc/device-tree/model
# ("NVIDIA Jetson Nano 2GB Developer Kit" -> "Jetson Nano 2GB"), or NANO_BOARD_NAME.
# Read once at start, so the system prompt stays byte-identical between messages
# (the prompt cache). Off a Jetson (the Mac preview) it says "Jetson Nano 2GB".
# ---------------------------------------------------------------------------
BOARD_FALLBACK = "Jetson Nano 2GB"


def board_name_from_model(raw):
    """Device-tree model string -> short board name ("" if there is nothing usable)."""
    s = (raw or "").replace("\x00", " ").strip()
    s = re.sub(r"^NVIDIA\s+", "", s)
    s = re.sub(r"\s+Engineering Reference\b", "", s)
    s = re.sub(r"\s+Developer Kit\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if s.lower() == "jetson-agx":          # the AGX Xavier's device tree says only this
        s = "Jetson AGX Xavier"
    return s[:60]


def board_names(name):
    """(name, family, nick): "Jetson Nano 2GB" -> ("Jetson Nano 2GB", "Jetson Nano", "Nano").
    The family drops the memory size; the nick also drops "Jetson "."""
    family = re.sub(r"\s+\d+\s?GB\b", "", name, flags=re.I).strip() or name
    nick = re.sub(r"^Jetson[\s-]+", "", family).strip() or family
    return name, family, nick


def detect_board_name():
    over = (os.environ.get("NANO_BOARD_NAME") or "").strip()
    if over:
        return over[:60]
    try:
        with open("/proc/device-tree/model", "rb") as f:
            raw = f.read(200).decode("utf-8", "replace")
    except (IOError, OSError):
        raw = ""
    return board_name_from_model(raw) or BOARD_FALLBACK


BOARD_NAME, BOARD_FAMILY, BOARD_NICK = board_names(detect_board_name())
# Timings in status texts were measured on the Jetson Nano: shown on that board only.
BOARD_IS_NANO = BOARD_FAMILY == "Jetson Nano"


def nano_timing(text):
    return text if BOARD_IS_NANO else ""


# The system prompt: who the assistant is, then the user's notes (core.md), then how to
# answer. core.md is written by and about the user, often in the first person ("My name
# is ..."), and a tiny model (LFM2.5-VL 450M on the Nano 2GB) that met those lines first
# took them as its own identity ("I am <name> ...") or recited the instructions as its
# greeting. So the identity comes first and the notes are framed as the user's.
IDENTITY = (
    "You are Nano, a private AI assistant running on a small computer (%s %s) "
    % ("an" if BOARD_FAMILY[:1].lower() in "aeiou" else "a", BOARD_FAMILY) +
    "in the user's home. You are not the user."
)
NOTES_INTRO = (
    "Notes about the user (the person you are talking to), from earlier chats. "
    "In these notes, \"I\", \"me\" and \"my\" mean the user, not you:"
)
INSTRUCTIONS = (
    "Use the notes only when they are relevant, never invent facts about the user, and "
    "never repeat these instructions. Reply in the language the user writes in. Be clear "
    "and concise, and use Markdown (short paragraphs, lists, bold, code blocks) when it "
    "helps. If you are not sure about something, say so."
)
INSTRUCTIONS_NO_NOTES = INSTRUCTIONS.replace(
    "Use the notes only when they are relevant, never invent facts about the user, and "
    "never repeat these instructions.",
    "Never invent facts about the user and never repeat these instructions.")


_FIXED_PAST = set("got had made went came bought left took saw met began found sold built "
                  "did said told gave kept lost won ran wrote read paid sent spent".split())
_NO_S = set("can will would should could must may might don't didn't can't won't "
            "cannot shall".split())


def third_person(line):
    """One core.md bullet as the model reads it: English first-person words turned into
    "the user" ("- I live in Lisbon" -> "- The user lives in Lisbon", "my" -> "the
    user's"). The file keeps the user's own words; only the prompt copy changes. Even
    with the notes framed as the user's, Qwen3.5 0.8B answered "I am <name>" to "who are
    you?" when they said "My name is <name>"; in the third person it answered as Nano."""
    m = re.match(r"^(\s*[-*] (?:\[[^\]]*\] )?)(.*)$", line)
    if not m:
        return line
    head, t = m.groups()
    t = re.sub(r"\bI am\b|\bI'm\b|\bI\u2019m\b", "the user is", t)
    t = re.sub(r"\bI have\b|\bI've\b|\bI\u2019ve\b", "the user has", t)
    t = re.sub(r"\bI was\b", "the user was", t)

    def verb(mv):
        v = mv.group(1)
        if v in _NO_S or v.endswith("ed") or v in _FIXED_PAST:
            return "the user " + v
        if v == "do":
            return "the user does"
        if v == "go":
            return "the user goes"
        if re.search(r"(s|sh|ch|x|z|o)$", v):
            return "the user " + v + "es"
        if re.search(r"[^aeiou]y$", v):
            return "the user " + v[:-1] + "ies"
        return "the user " + v + "s"
    t = re.sub(r"\bI ([a-z']+)", verb, t)
    t = re.sub(r"\b[Mm]y\b", "the user's", t)
    t = re.sub(r"\bmyself\b", "the user", t)
    t = re.sub(r"\bme\b", "the user", t)
    t = re.sub(r"(^|[.!?] )the user", lambda mc: mc.group(1) + "The user", t)
    return head + t


def system_prompt(core, model=""):
    """The system message: identity, the user's notes (core_for_prompt, in the third
    person), instructions. Models in NO_NOTES_MODELS get the identity and the
    instructions only."""
    if model in NO_NOTES_MODELS:
        return IDENTITY + "\n\n" + INSTRUCTIONS_NO_NOTES
    notes = "\n".join(third_person(l) for l in core.split("\n"))
    return IDENTITY + "\n\n" + NOTES_INTRO + "\n" + notes + "\n\n" + INSTRUCTIONS


# ---------------------------------------------------------------------------
# Configuration and paths
# ---------------------------------------------------------------------------
LLAMA_URL = (os.environ.get("LLAMA_URL") or "http://127.0.0.1:8080").strip().rstrip("/")
if LLAMA_URL.endswith("/v1"):
    LLAMA_URL = LLAMA_URL[:-3]
PORT = int(os.environ.get("NANO_PORT") or 8000)
HOME = os.path.abspath(os.path.expanduser(os.environ.get("NANO_HOME") or "~/nano-chat"))
MEM_DIR = os.path.join(HOME, "memory")
CORE_PATH = os.path.join(MEM_DIR, "core.md")
CHATS_DIR = os.path.join(MEM_DIR, "chats")
ARCHIVE_DIR = os.path.join(MEM_DIR, "archive")   # owned by compact.py: read only here
# Sent photos, outside memory/ (a git repo whose chats/ compact.py moves to archive/):
# photos/<transcript file name>/<turn>.<ext>. The file name stays the same when a
# transcript is archived, so archived chats still find their photos.
PHOTOS_DIR = os.path.join(HOME, "photos")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_HTML = os.path.join(APP_DIR, "static", "index.html")

# Live system monitor for the "How it works" screen (app/sysmon.py, GET /api/system).
# It reads /proc and /sys only when that screen asks (every 2 s while it is open), with
# no thread and no helper process; demo data on a Mac/PC. The file hooks in this module
# are one-line calls marked "sysmon:" -- sysmon.note(path, action, by) and
# sysmon.ai_done(...) -- that only append to a small in-memory list and never raise.
# Other modules (recall.py, ...) can call sysmon.note() the same way; see its docstring.
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
import sysmon  # noqa: E402
sysmon.configure(HOME)

# Recall across chats (app/recall.py, docs/MEMORY.md): an SQLite FTS5 index over the
# transcripts and the nightly notes, searched by plain code (no model call) when a message
# asks about earlier chats or the Recall chip is on. Optional: without recall.py, or with a
# broken index, chats work as before. Its files are memory/recall.sqlite (rebuildable,
# not in git), memory/notes/*.md and memory/index.md (written at night by compact.py).
try:
    import recall  # noqa: E402
    RECALL_ERROR = None
except Exception as _e:     # a missing or broken recall.py must not stop the chat
    recall = None
    RECALL_ERROR = "%s: %s" % (_e.__class__.__name__, _e)
# Web research: plan, multi-query search, page reading, evidence (app/research.py). Optional:
# without it the old single-query DuckDuckGo snippets are used.
try:
    import research  # noqa: E402
    RESEARCH_ERROR = None
except Exception as _e:
    research = None
    RESEARCH_ERROR = "%s: %s" % (_e.__class__.__name__, _e)
NOTES_DIR = os.path.join(MEM_DIR, "notes")
INDEX_MD = os.path.join(MEM_DIR, "index.md")
RECALL_DB = os.path.join(MEM_DIR, "recall.sqlite")

_u = urllib.parse.urlsplit(LLAMA_URL)
LLAMA_HTTPS = _u.scheme == "https"
LLAMA_HOST = _u.hostname or "127.0.0.1"
LLAMA_PORT = _u.port or (443 if LLAMA_HTTPS else 80)
LLAMA_PREFIX = _u.path.rstrip("/")

SKELETON = (
    "# Memory\n"
    "\n"
    "## Remembered\n"
    "## About me\n"
    "## Preferences\n"
    "## Ongoing projects\n"
    "## Recent things\n"
)

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]


def log(msg, *args):
    """Log to stderr. ASCII-safe: under systemd on 18.04 Python 3.6 may run with an ASCII locale."""
    try:
        if args:
            msg = msg % args
        line = "%s %s\n" % (time.strftime("%H:%M:%S"), msg)
        sys.stderr.write(line.encode("ascii", "backslashreplace").decode("ascii"))
        sys.stderr.flush()
    except Exception:
        pass


def est_tokens(s):
    return int(len(s) / CHARS_PER_TOKEN) + 1


def ascii_fold(s):
    """For git commit messages: argv must be ASCII-safe under an ASCII locale on 3.6."""
    s = unicodedata.normalize("NFKD", s)
    return s.encode("ascii", "ignore").decode("ascii")


def now_text():
    n = datetime.datetime.now()
    return "%s %d %s %d, %02d:%02d" % (DAYS[n.weekday()], n.day, MONTHS[n.month - 1],
                                       n.year, n.hour, n.minute)


def read_file(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# What the engine said about photos, per model id: True / False (from the last model
# list, see fetch_models). Missing = the engine said nothing either way.
ENGINE_PHOTOS = {}
_QUANT_RE = re.compile(r"[-_.](?:UD[-_])?(?:I?Q\d[A-Z0-9_]*|F16|F32|BF16|MXFP4\w*)$", re.I)


def generic_model_name(mid):
    """A readable name for a model the table doesn't know: the id without a folder,
    ".gguf" and a quantization suffix ("models/Foo-7B-Q4_K_M.gguf" -> "Foo-7B")."""
    s = re.split(r"[/\\]", mid)[-1].split(":")[0]     # "org/Foo-GGUF:Q4_K_M" -> "Foo-GGUF"
    if s.lower().endswith(".gguf"):
        s = s[:-5]
    if s.lower().endswith("-gguf"):
        s = s[:-5]
    short = _QUANT_RE.sub("", s)
    s = short if short else s
    return s if len(s) <= 40 else s[:39] + "\u2026"


def engine_photos(m):
    """Can this model (one entry of the engine's model list) see photos? True / False, or
    None when the entry doesn't say. The router of llama.cpp v1.2.0 gives every model
    "architecture": {"input_modalities": ["text", "image"]}, read from its mmproj file
    even while the model is not loaded. Other builds give "modalities" ({"vision": true})
    or "capabilities" (["multimodal"]), or only the arguments a loaded model was started
    with (status.args, a vision projector is "--mmproj <file>"). Arguments without
    --mmproj are not taken as a "no": they may not list everything."""
    arch = m.get("architecture")
    if isinstance(arch, dict) and isinstance(arch.get("input_modalities"), list):
        return any(str(x).lower() in ("image", "vision") for x in arch["input_modalities"])
    mod = m.get("modalities")
    if isinstance(mod, dict) and "vision" in mod:
        return bool(mod.get("vision"))
    if isinstance(mod, list):
        return any(str(x).lower() in ("vision", "image") for x in mod)
    caps = m.get("capabilities")
    if isinstance(caps, list) and caps:
        return any(str(x).lower() in ("multimodal", "vision", "image") for x in caps)
    st = m.get("status")
    args = []
    for a in (m.get("args"), st.get("args") if isinstance(st, dict) else None):
        if isinstance(a, list):
            args += [str(x) for x in a]
    for a in args:
        flag = a.split("=", 1)[0]
        if flag == "--no-mmproj":
            return False
        if flag in ("--mmproj", "-mm", "--mmproj-url", "-mmu"):
            return True
    return None


def model_info(mid):
    seen = ENGINE_PHOTOS.get(mid)
    if mid in MODELS:
        name, photos, note = MODELS[mid]
        # the table knows these; the engine can only add photos (a newer projector)
        return {"id": mid, "name": name, "photos": photos or bool(seen), "note": note, "known": True}
    photos = bool(seen)
    return {"id": mid, "name": generic_model_name(mid), "photos": photos,
            "note": "photos" if photos else "", "known": False}


def photo_model_names(infos):
    """ "Qwen 0.8B or LFM 450M": the photo models of a model list, for hints."""
    names = [m["name"] for m in infos if m.get("photos")]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " or " + names[-1]


# ---------------------------------------------------------------------------
# Memory: core.md + git
# ---------------------------------------------------------------------------
MEM_LOCK = threading.RLock()
GIT_BIN = shutil.which("git")
GIT_OK = [False]


def ensure_memory():
    os.makedirs(CHATS_DIR, exist_ok=True)
    with MEM_LOCK:
        if not os.path.isfile(CORE_PATH):
            write_atomic(CORE_PATH, SKELETON)
            sysmon.note(CORE_PATH, "created", by="app")   # sysmon: first start
            log("created %s", CORE_PATH)


def read_core():
    with MEM_LOCK:
        if not os.path.isfile(CORE_PATH):
            ensure_memory()
        return read_file(CORE_PATH).replace("\r\n", "\n")


def text_hash(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def git(args, timeout=20):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    p = subprocess.run([GIT_BIN, "-C", MEM_DIR] + list(args), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout, env=env)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def git_setup():
    """Make memory/ a git repo (with a local identity if none is set) so every change
    to core.md is a commit. Quietly does nothing if git is not installed."""
    if not GIT_BIN:
        log("git not installed: memory changes are not versioned")
        return
    try:
        if not os.path.isdir(os.path.join(MEM_DIR, ".git")):
            code, out = git(["init", "-q"])
            if code != 0:
                log("git init failed: %s", out.strip())
                return
            log("created a git repository in %s", MEM_DIR)
        code, out = git(["config", "user.email"])
        if code != 0 or not out.strip():
            git(["config", "user.name", "Nano Chat"])
            git(["config", "user.email", "nano-chat@localhost"])
        GIT_OK[0] = True
        git_ignore(GIT_IGNORE)
        git_commit("Memory: current version")
    except Exception as e:
        log("git setup skipped: %s", e)


# The recall index and its helper files live in memory/ but are not history: keep them
# out of git (compact.py adds the same lines, plus chats/ and archive/, at night).
GIT_IGNORE = ["recall.sqlite*", ".recall.lock", ".forgets"]


def git_ignore(lines):
    path = os.path.join(MEM_DIR, ".gitignore")
    try:
        existing = read_file(path)
    except OSError:
        existing = ""
    missing = [l for l in lines if l not in existing.splitlines()]
    if missing:
        text = existing + ("\n" if existing and not existing.endswith("\n") else "")
        write_atomic(path, text + "".join(l + "\n" for l in missing))


def git_commit(message, paths=("core.md",)):
    """Commit these paths of memory/ (core.md; notes/ and index.md after a forget)."""
    if not GIT_OK[0]:
        return False
    paths = [p for p in paths if os.path.exists(os.path.join(MEM_DIR, p))]
    if not paths:
        return False
    try:
        git(["add", "--"] + paths)
        code, out = git(["commit", "-q", "-m", ascii_fold(message)[:120] or "Memory update",
                         "--"] + paths)
        if code != 0 and "nothing" not in out and "no changes" not in out:
            log("git commit failed: %s", out.strip()[:200])
        return code == 0
    except Exception as e:
        log("git commit failed: %s", e)
        return False


def core_for_prompt():
    """core.md as it goes at the very top of the system prompt: empty sections and
    blank lines dropped (fewer tokens), capped at CORE_MAX_TOKENS. Deterministic, so
    the same file always gives the same bytes."""
    lines = [l.rstrip() for l in read_core().split("\n")]
    out, section = [], None

    def flush(sec):
        if sec and any(x.strip() for x in sec[1:]):
            out.append(sec[0])
            out.extend(x for x in sec[1:] if x.strip())

    for l in lines:
        if re.match(r"^##(\s|$)", l):
            flush(section)
            section = [l]
        elif section is None:
            if l.strip():
                out.append(l)
        else:
            section.append(l)
    flush(section)
    if not any(re.match(r"^##(\s|$)", l) for l in out):
        out = [l for l in out if l.startswith("#")] or ["# Memory"]
        out.append("(Nothing saved yet.)")
    text = "\n".join(out)
    if est_tokens(text) > CORE_MAX_TOKENS:
        kept, used = [], 0
        for l in out:
            used += est_tokens(l + "\n")
            if used > CORE_MAX_TOKENS - 10:
                break
            kept.append(l)
        kept.append("(Memory truncated: it is too long.)")
        text = "\n".join(kept)
        log("core.md is longer than %d tokens: truncated in the prompt", CORE_MAX_TOKENS)
    return text


def memory_info():
    text = read_core()
    return {
        "text": text,
        "hash": text_hash(text),
        "words": len(re.findall(r"\S+", re.sub(r"(?m)^#+.*$|^\s*[-*]\s", " ", text))),
        "tokens": est_tokens(core_for_prompt()),
        "limit_words": MEMORY_WORD_TARGET,
        "git": GIT_OK[0],
        "path": CORE_PATH,
    }


def memory_save(text, base_hash):
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > 100000:
        return 400, {"error": "That is far too long for the memory file."}
    if text and not text.endswith("\n"):
        text += "\n"
    with MEM_LOCK:
        current = read_core()
        if base_hash and base_hash != text_hash(current):
            info = memory_info()
            info["error"] = ("Memory changed since you opened it (a remember/forget command "
                             "or the nightly compaction).")
            return 409, info
        if text != current:
            write_atomic(CORE_PATH, text)
            sysmon.note(CORE_PATH, "updated", by="memory")   # sysmon: saved in the Memory tab
            git_commit("Memory: edited by hand")
            reset_snapshots()
    return 200, memory_info()


_BULLET_RE = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")
_STOP = set("""a an the that this these those i me my mine myself you your yours is am are was
were be been to of in on at for and or about with what which who whom it its as by from
please all any some do does did not no""".split())


def _norm(s):
    return " ".join(re.findall(r"[^\W_]+", s.lower()))


def _keywords(q):
    words = [w.replace("'s", "").replace("\u2019s", "") for w in re.findall(r"[^\W_]+(?:['\u2019][^\W_]+)?", q.lower())]
    return [w for w in words if len(w) >= 2 and w not in _STOP]


def _matches(bullet_text, query):
    """A bullet matches when the query phrase is in it, or when every keyword of the
    query starts one of its words. Deterministic and conservative."""
    nb, nq = _norm(bullet_text), _norm(query)
    if nq and (" " + nq + " ") in (" " + nb + " "):
        return True
    kws = _keywords(query)
    if not kws:
        return False
    words = nb.split()
    return all(any(w.startswith(k) for w in words) for k in kws)


def clean_fact(s):
    s = " ".join(s.split()).strip()
    s = re.sub(r"^(that|:)\s*", "", s, flags=re.I).strip()
    if s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def mem_remember(fact):
    """'remember that X' -> append '- X' under '## Remembered'. Returns (reply, saved_fact)."""
    fact = clean_fact(fact)
    if not fact:
        return "What should I remember? Try: *remember that I prefer short answers*.", None
    if len(fact) > 300:
        return ("That is long for one memory note (max 300 characters). Shorten it, "
                "or add it in the Memory tab."), None
    with MEM_LOCK:
        lines = read_core().split("\n")
        for l in lines:
            m = _BULLET_RE.match(l)
            if m and _norm(m.group(1)) == _norm(fact):
                return "I already remember that.", None
        idx = None
        for i, l in enumerate(lines):
            if l.strip().lower() == "## remembered":
                idx = i
                break
        if idx is None:
            # No section yet: add it after the '# ...' title line (or at the top).
            at = 0
            for i, l in enumerate(lines):
                if l.startswith("# "):
                    at = i + 1
                    break
            lines[at:at] = ["## Remembered"]
            idx = at
        pos, j = idx + 1, idx + 1
        while j < len(lines) and not lines[j].startswith("#"):
            if lines[j].strip():
                pos = j + 1
            j += 1
        lines.insert(pos, "- " + fact)
        text = "\n".join(lines)
        if not text.endswith("\n"):
            text += "\n"
        write_atomic(CORE_PATH, text)
        sysmon.note(CORE_PATH, "updated", by="chat")   # sysmon: "remember that ..."
        git_commit("Remember: " + fact[:80])
    return "Got it, I'll remember that:\n\n> " + fact, fact


def mem_forget(query):
    """'forget X' -> remove matching bullet lines from any section. Returns (reply, removed)."""
    q = " ".join(query.split()).strip().rstrip(".!?").strip()
    q = re.sub(r"^(that|about|the fact that)\s+", "", q, flags=re.I)
    if not q or (not _keywords(q) and len(_norm(q)) < 3):
        return "What should I forget? Try: *forget that I live in Cluj*.", []
    with MEM_LOCK:
        lines = read_core().split("\n")
        hits = []
        for i, l in enumerate(lines):
            m = _BULLET_RE.match(l)
            if m and _matches(m.group(1), q):
                hits.append(i)
        if not hits:
            return ("Nothing in memory matched \u201c%s\u201d. You can check the Memory tab." % q), []
        if len(hits) > 5:
            shown = "\n".join("- " + _BULLET_RE.match(lines[i]).group(1) for i in hits[:8])
            return ("That matches %d notes, so I did not remove anything. Be more specific, "
                    "or edit them in the Memory tab:\n\n%s" % (len(hits), shown)), []
        removed = [_BULLET_RE.match(lines[i]).group(1) for i in hits]
        keep = [l for i, l in enumerate(lines) if i not in set(hits)]
        text = "\n".join(keep)
        if not text.endswith("\n"):
            text += "\n"
        write_atomic(CORE_PATH, text)
        sysmon.note(CORE_PATH, "updated", by="chat")   # sysmon: "forget ..."
        git_commit("Forget: " + q[:80])
    reply = "Forgot %d note%s:\n\n%s" % (len(removed), "" if len(removed) == 1 else "s",
                                          "\n".join("- " + r for r in removed))
    return reply, removed


def parse_memory_command(text):
    t = text.strip()
    m = re.match(r"(?is)^(?:please\s+)?remember\s*(?:that\b|:)\s*(.*)$", t)
    if m:
        return ("remember", m.group(1))
    m = re.match(r"(?is)^(?:please\s+)?forget\b\s*(?:that\b|about\b|:)?\s*(.*)$", t)
    if m:
        return ("forget", m.group(1))
    return None


# ---------------------------------------------------------------------------
# Per-chat state (in RAM only, small): the core.md snapshot that keeps the start
# of the prompt byte-identical for the whole chat, facts remembered during the
# chat, the exact user text sent each turn (so llama.cpp can reuse its cache),
# the last photo for follow-up questions, and where history trimming starts.
# ---------------------------------------------------------------------------
STATES = OrderedDict()
STATES_LOCK = threading.Lock()


def get_state(cid):
    with STATES_LOCK:
        st = STATES.pop(cid, None)
        if st is None:
            st = {"core": None, "notes": [], "start": 0, "photos": {}, "sent": {}, "answers": {},
                  "extra": [], "pre": {}}
        STATES[cid] = st
        while len(STATES) > 12:
            STATES.popitem(last=False)
    if st["core"] is None:
        st["core"] = core_for_prompt()
        sysmon.note(CORE_PATH, "read", by="chat")   # sysmon: core.md read into the prompt
    return st


def find_state(cid):
    with STATES_LOCK:
        return STATES.get(cid)


def drop_state(cid):
    with STATES_LOCK:
        STATES.pop(cid, None)


def reset_snapshots(forget_query=None):
    """After 'forget' or a manual edit: every open chat re-reads core.md on its next message."""
    with STATES_LOCK:
        for st in STATES.values():
            st["core"] = None
            if forget_query:
                st["notes"] = [n for n in st["notes"] if not _matches(n, forget_query)]
                st["sent"] = {}   # earlier messages may carry the fact in "Noted during this chat"
            else:
                st["notes"] = []


# ---------------------------------------------------------------------------
# Transcripts: memory/chats/YYYY-MM-DD_HHMM.md
# ---------------------------------------------------------------------------
TR_LOCK = threading.Lock()
_ID_RE = re.compile(r"^(chats|archive)(/[A-Za-z0-9][A-Za-z0-9._ -]*)+$")
_HEAD_RE = re.compile(r"(?m)^#{1,2}(?=[ \t]|$)")


def id_to_path(cid):
    if not isinstance(cid, str) or not _ID_RE.match(cid) or ".." in cid:
        return None
    path = os.path.join(MEM_DIR, cid + ".md")
    base = os.path.realpath(os.path.join(MEM_DIR, cid.split("/")[0]))
    if not os.path.realpath(path).startswith(base + os.sep):
        return None
    return path


def safe_block(s):
    """Content goes under '## User' / '## Assistant': demote '#'/'##' headings inside it
    so the transcript structure stays unambiguous for parsers (ours and compact.py)."""
    s = s.replace("\r\n", "\n").strip()
    return _HEAD_RE.sub("###", s) if s else "(empty)"


def new_transcript(model):
    os.makedirs(CHATS_DIR, exist_ok=True)
    now = datetime.datetime.now()
    base = now.strftime("%Y-%m-%d_%H%M")
    for n in range(1, 1000):
        name = base if n == 1 else "%s_%d" % (base, n)
        path = os.path.join(CHATS_DIR, name + ".md")
        if os.path.exists(os.path.join(ARCHIVE_DIR, name + ".md")):
            continue
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("# Chat %s\nmodel: %s\n\n" % (now.strftime("%Y-%m-%d %H:%M"), model))
        sysmon.note(path, "created", by="chat")   # sysmon: new transcript
        return "chats/" + name, path
    raise IOError("could not create a transcript file")


def append_turn(cid, path, model, user_text, answer):
    """Append one finished turn. If compaction moved the file away meanwhile, start a
    new transcript instead of recreating a headerless one. Returns (cid, path, turn)."""
    with TR_LOCK:
        if not os.path.isfile(path):
            cid, path = new_transcript(model)
        block = "## User\n%s\n\n## Assistant\n%s\n\n" % (safe_block(user_text), safe_block(answer))
        with open(path, "a", encoding="utf-8") as f:
            f.write(block)
        sysmon.note(path, "appended", by="chat", delta=len(block.encode("utf-8")))   # sysmon
        turns = len(parse_transcript_text(read_file(path))["turns"])
    return cid, path, turns - 1


def remove_if_empty(path):
    with TR_LOCK:
        try:
            if "## User" not in read_file(path):
                os.remove(path)
                sysmon.note(path, "removed", by="chat")   # sysmon: chat that never got an answer
        except OSError:
            pass


def parse_transcript_text(text):
    when, model, msgs, cur = "", "", [], None
    for line in text.replace("\r\n", "\n").split("\n"):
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
    return {"when": when, "model": model, "messages": messages, "turns": turns}


def strip_photo(text):
    if text.startswith("[photo]"):
        return True, text[7:].strip()
    return False, text


def chat_title(messages):
    for m in messages:
        if m["role"] == "user":
            photo, t = strip_photo(m["text"])
            t = " ".join(t.split())
            if t:
                return t[:70] + ("\u2026" if len(t) > 70 else "")
            return "Photo" if photo else "Chat"
    return "Empty chat"


def chat_summary(path, cid, archived):
    try:
        st = os.stat(path)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(6000)
    except OSError:
        return None
    info = parse_transcript_text(head)
    return {"id": cid, "title": chat_title(info["messages"]), "when": info["when"],
            "model": info["model"], "archived": archived, "mtime": int(st.st_mtime)}


def list_chats():
    out = []
    try:
        names = [n for n in os.listdir(CHATS_DIR) if n.endswith(".md")]
    except OSError:
        names = []
    for n in names:
        s = chat_summary(os.path.join(CHATS_DIR, n), "chats/" + n[:-3], False)
        if s:
            out.append(s)
    out.sort(key=lambda x: x["mtime"], reverse=True)
    archived = []
    if os.path.isdir(ARCHIVE_DIR):
        for root, dirs, files in os.walk(ARCHIVE_DIR):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                if fn.endswith(".md"):
                    rel = os.path.relpath(os.path.join(root, fn), MEM_DIR)[:-3].replace(os.sep, "/")
                    if _ID_RE.match(rel):
                        archived.append((fn, rel))
        archived.sort(reverse=True)
        for fn, rel in archived[:ARCHIVE_LIST_MAX]:
            s = chat_summary(os.path.join(MEM_DIR, rel + ".md"), rel, True)
            if s:
                out.append(s)
    return out


def find_archived(name):
    if not os.path.isdir(ARCHIVE_DIR):
        return None
    for root, dirs, files in os.walk(ARCHIVE_DIR):
        if name + ".md" in files:
            return os.path.join(root, name + ".md")
    return None


# ---------------------------------------------------------------------------
# Photos: PHOTOS_DIR/<transcript file name>/<turn>.<ext>, served at
# api/photos/<name>/<turn>.<ext>. The transcript keeps its "[photo]" marker as before.
# ---------------------------------------------------------------------------
_PHOTO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,120}$")
_PHOTO_FILE_RE = re.compile(r"^(\d{1,5})\.(jpg|png|webp|gif)$")
PHOTO_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}


def photo_dir(cid_or_name):
    name = str(cid_or_name).rsplit("/", 1)[-1]
    if not _PHOTO_NAME_RE.match(name) or ".." in name:
        return None
    return os.path.join(PHOTOS_DIR, name)


def photo_file(cid, turn):
    """(path, ext) of the stored photo of a turn, or None."""
    d = photo_dir(cid)
    if d is None:
        return None
    for ext in PHOTO_TYPES:
        p = os.path.join(d, "%d.%s" % (turn, ext))
        if os.path.isfile(p):
            return p, ext
    return None


def photo_url(cid, turn):
    found = photo_file(cid, turn)
    if not found:
        return None
    try:
        v = int(os.stat(found[0]).st_mtime)
    except OSError:
        return None
    name = cid.rsplit("/", 1)[-1]
    return "api/photos/%s/%d.%s?v=%d" % (urllib.parse.quote(name, safe=""), turn, found[1], v)


def save_photo(cid, turn, image):
    """Store the photo the page sent (already resized there). Never fatal."""
    try:
        head, b64 = image.split(",", 1)
        ext = head[len("data:image/"):].split(";", 1)[0].lower()
        ext = "jpg" if ext in ("jpeg", "jpg") else ext
        if ext not in PHOTO_TYPES:
            return None
        data = base64.b64decode(b64)
        d = photo_dir(cid)
        if d is None:
            return None
        os.makedirs(d, exist_ok=True)
        drop_photo((cid, turn))
        path = os.path.join(d, "%d.%s" % (turn, ext))
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        sysmon.note(path, "created", by="photos", delta=len(data))   # sysmon
        return (cid, turn, ext)
    except (ValueError, OSError) as e:
        log("could not save the photo: %s", e)
        return None


def move_photo(saved, cid, turn):
    """The turn got another number or transcript than expected (rare): move the photo."""
    old_cid, old_turn, ext = saved
    if (old_cid.rsplit("/", 1)[-1], old_turn) == (cid.rsplit("/", 1)[-1], turn):
        return
    src, d = os.path.join(photo_dir(old_cid), "%d.%s" % (old_turn, ext)), photo_dir(cid)
    try:
        if d is not None:
            os.makedirs(d, exist_ok=True)
            drop_photo((cid, turn))
            dst = os.path.join(d, "%d.%s" % (turn, ext))
            os.replace(src, dst)
            sysmon.note(dst, "moved", by="photos")   # sysmon
    except OSError as e:
        log("could not move the photo: %s", e)


def drop_photo(saved):
    found = photo_file(saved[0], saved[1])
    if found:
        try:
            os.remove(found[0])
            sysmon.note(found[0], "removed", by="photos")   # sysmon
        except OSError:
            pass


def drop_photos(cid):
    d = photo_dir(cid)
    if d and os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
        sysmon.note(d, "removed", by="photos")   # sysmon: the chat was deleted


def with_photo_urls(cid, messages):
    """Add a "photo" URL to user messages whose photo is stored. Turn numbers count
    user+assistant pairs, the same way append_turn numbers them."""
    turn, pending = 0, False
    for m in messages:
        if m["role"] == "user":
            if m["text"].startswith("[photo]"):
                url = photo_url(cid, turn)
                if url:
                    m["photo"] = url
            pending = True
        elif pending:
            turn += 1
            pending = False
    return messages


# ---------------------------------------------------------------------------
# Recall: earlier chats (app/recall.py). The index is optional and rebuilt from the
# Markdown files when needed, so every call here is guarded: a failure is logged and
# the chat goes on without it. The recalled block goes in the NEWEST user message only
# (like web search results), so the cached prefix of the prompt stays byte-identical.
# ---------------------------------------------------------------------------
def _recall_log(msg):
    log("%s", msg)


def recall_sync():
    """At start-up, in a background thread: index transcripts and notes that are new or
    changed (compaction ran, files were copied in); builds the index the first time."""
    if recall is None:
        log("recall is not available (%s): chats work without it", RECALL_ERROR)
        return
    try:
        existed = os.path.exists(RECALL_DB)
        t0 = time.time()
        n = recall.sync(MEM_DIR, log=_recall_log)
        if n or not existed:
            sysmon.note(RECALL_DB, "updated", by="app")   # sysmon: index built or synced
            log("recall: index ready (%d change(s) in %.1f s)", n or 0, time.time() - t0)
    except Exception as e:
        log("recall: start-up sync failed: %s", e)


def recall_update(cid):
    """After a turn was saved: index it (a few ms). Before the start-up sync has built the
    index this does nothing; that sync picks the turn up."""
    if recall is None or not cid:
        return
    try:
        if recall.update_chat(MEM_DIR, cid, log=_recall_log):
            sysmon.note(RECALL_DB, "updated", by="chat")   # sysmon: new turn indexed
    except Exception as e:
        log("recall: turn not indexed: %s", e)


def recall_remove(cid):
    """After a chat was deleted: its turns leave the index."""
    if recall is None:
        return
    try:
        if recall.remove_chat(MEM_DIR, cid, log=_recall_log):
            sysmon.note(RECALL_DB, "updated", by="chat")   # sysmon: deleted chat unindexed
    except Exception as e:
        log("recall: deleted chat not removed from the index: %s", e)


def recall_search(text, exclude, turns, force, budget):
    """recall.search() for one message, or None when nothing was recalled (an ordinary
    message: a regex check plus, for some, one read-only query; a few ms)."""
    if recall is None or not text or budget < 60:
        return None
    try:
        res = recall.search(MEM_DIR, text, exclude=[e for e in exclude if e], history=turns,
                            force=force, est=est_tokens, budget=budget, log=_recall_log)
    except Exception as e:      # search() itself never raises; this is a last guard
        log("recall: search failed: %s", e)
        return None
    if not res.get("triggered"):
        return None
    sysmon.note(RECALL_DB, "read", by="chat")   # sysmon: "Recall index searched"
    log("recall (%s, %s): %d of %d earlier chats, %d tokens, %d ms, terms %s", res["reason"],
        res.get("mode") or "-", res["found"], res["searched"], res["tokens"], res["ms"],
        ", ".join(res["terms"]) or "-")
    return res


def recall_event(res):
    """What the page shows: "Searched N earlier chats" (or "Your last chat", "Nothing about
    X in N earlier chats") and a card per chat used. mode: see recall.search()."""
    label = (res.get("time") or {}).get("label")
    return {"type": "recall", "reason": res["reason"], "mode": res.get("mode") or "match",
            "searched": res["searched"], "found": res["found"], "terms": res["terms"],
            "time": recall.bare_time(label) if label else None, "tokens": res["tokens"],
            "items": [{"id": s.get("id"), "chat": s.get("chat"), "title": s.get("title") or "Chat",
                       "when": s.get("when") or "", "date": s.get("date") or "",
                       "snippet": s.get("snippet") or "", "archived": bool(s.get("archived")),
                       "note": bool(s.get("note"))} for s in res.get("sources") or []]}


def recall_forget(query, cid, turn):
    """'forget X' for earlier chats: matching lines leave their notes (committed to git with
    index.md) and matching turns before the command leave the index. Transcripts stay as
    they are. Returns recall.forget()'s dict, or None."""
    if recall is None:
        return None
    try:
        out = recall.forget(MEM_DIR, query, chat=cid, turn=turn, log=_recall_log)
    except Exception as e:
        log("recall: forget not applied to the notes: %s", e)
        return None
    for rel in out["notes"]:
        sysmon.note(os.path.join(MEM_DIR, rel), "updated", by="chat")   # sysmon: note edited
    if out["notes"]:
        sysmon.note(INDEX_MD, "updated", by="chat")   # sysmon: index.md rewritten
        git_commit("Forget in chat notes: " + " ".join(query.split())[:60], paths=["notes", "index.md"])
    if out["notes"] or out["hidden"]:
        sysmon.note(RECALL_DB, "updated", by="chat")   # sysmon: rows hidden
    return out


def forget_reply(reply, removed, rf):
    """The confirmation of 'forget X', with what happened to the notes of earlier chats."""
    if not rf or not (rf["lines"] or rf["hidden"]):
        return reply
    lines, n = rf["lines"], len(rf["notes"])
    shown = "\n".join("- " + l for l in lines[:8]) + ("\n- \u2026" if len(lines) > 8 else "")
    where = "the notes of %d earlier chat%s" % (n, "" if n == 1 else "s")
    if lines and not removed and reply.startswith("Nothing in memory matched"):
        return "Nothing in core.md matched, but I removed it from %s:\n\n%s" % (where, shown)
    if lines:
        return reply + "\n\n%s from %s:\n\n%s" % ("Also removed" if removed else "Removed", where, shown)
    if reply.startswith("Nothing in memory matched"):
        return (reply.replace(" You can check the Memory tab.", "") +
                " Earlier messages that mention it won't be recalled any more.")
    return reply + "\n\nEarlier messages that mention it won't be recalled any more."


def api_notes():
    """GET /api/notes: the chat notes for the Memory tab (newest first) and index.md."""
    if recall is None:
        return {"available": False, "error": RECALL_ERROR, "notes": [], "index": ""}
    notes = recall.list_notes(MEM_DIR)
    if notes:
        sysmon.note(NOTES_DIR, "read", by="memory")   # sysmon: notes listed in the Memory tab
    try:
        index = read_file(INDEX_MD)
        sysmon.note(INDEX_MD, "read", by="memory")    # sysmon: "Notes index read"
    except OSError:
        index = ""
    return {"available": True, "notes": notes, "index": index}


def api_note(name):
    """GET /api/notes/<chat>: one note, parsed, with its file text."""
    stem = recall.chat_stem(name) if recall is not None else None
    if not stem:
        return 404, {"error": "No such note."}
    try:
        note = recall.read_note(MEM_DIR, stem)
    except (OSError, UnicodeError):
        return 404, {"error": "That note is gone (the nightly job may have rewritten it)."}
    sysmon.note(recall.note_path(MEM_DIR, stem), "read", by="memory")   # sysmon: "Note x.md read"
    note["when"] = recall.human_day(note.get("date") or recall.chat_day(stem)[0])
    return 200, note


# ---------------------------------------------------------------------------
# Web search: DuckDuckGo HTML endpoint, Wikipedia API as fallback
# ---------------------------------------------------------------------------
UA = "Mozilla/5.0 (X11; Linux aarch64; rv:128.0) Gecko/20100101 Firefox/128.0"


class SearchError(Exception):
    pass


def _http(url, data=None, headers=None, timeout=SEARCH_TIMEOUT):
    h = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(3000000)


def _cut(s, n):
    s = " ".join((s or "").split())
    if len(s) <= n:
        return s
    return s[:n].rsplit(" ", 1)[0] + "\u2026"


def _domain(url):
    d = urllib.parse.urlsplit(url).netloc.lower()
    return d[4:] if d.startswith("www.") else d


def _ddg_url(href):
    if href.startswith("//"):
        href = "https:" + href
    u = urllib.parse.urlsplit(href)
    if (not u.netloc or u.netloc.endswith("duckduckgo.com")) and u.path.startswith("/l/"):
        return urllib.parse.parse_qs(u.query).get("uddg", [""])[0]
    if u.netloc.endswith("duckduckgo.com"):
        return ""     # ads (y.js) and internal links
    return href if u.scheme in ("http", "https") else ""


class _DDGParser(HTMLParser):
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
        if tag == "a" and "result__a" in cls:
            self.results.append({"title": "", "url": _ddg_url(a.get("href") or ""), "snippet": ""})
            self._begin("title", tag)
        elif "result__snippet" in cls and self.results and not self.results[-1]["snippet"]:
            self._begin("snippet", tag)

    def _begin(self, field, tag):
        self._field, self._tag, self._depth, self._buf = field, tag, 0, []

    def handle_endtag(self, tag):
        if self._field and tag == self._tag:
            if self._depth:
                self._depth -= 1
                return
            self.results[-1][self._field] = " ".join("".join(self._buf).split())
            self._field = None

    def handle_data(self, data):
        if self._field:
            self._buf.append(data)


def search_ddg(q):
    data = urllib.parse.urlencode({"q": q, "kl": "wt-wt"}).encode("utf-8")
    raw = _http("https://html.duckduckgo.com/html/", data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": "https://html.duckduckgo.com/"})
    page = raw.decode("utf-8", "replace")
    p = _DDGParser()
    p.feed(page)
    p.close()
    out, seen = [], set()
    for r in p.results:
        if r["url"] and r["title"] and r["url"] not in seen:
            seen.add(r["url"])
            out.append(r)
    if not out and ("anomaly" in page or "challenge" in page.lower()):
        raise SearchError("DuckDuckGo refused the automated request")
    return out


def search_wikipedia(q):
    params = urllib.parse.urlencode({
        "action": "query", "format": "json", "formatversion": "2", "generator": "search",
        "gsrsearch": q, "gsrlimit": "3", "prop": "extracts|info", "exintro": "1",
        "explaintext": "1", "exchars": "600", "exlimit": "3", "inprop": "url", "redirects": "1"})
    raw = _http("https://%s.wikipedia.org/w/api.php?%s" % (WIKI_LANG, params),
                headers={"User-Agent": "NanoChat/1.0 (private home assistant)"})
    pages = (json.loads(raw.decode("utf-8")).get("query") or {}).get("pages") or []
    pages.sort(key=lambda p: p.get("index", 99))
    return [{"title": p.get("title", ""), "url": p.get("fullurl", ""), "snippet": p.get("extract", "")}
            for p in pages if p.get("fullurl") and p.get("extract")]


def describe_net_error(e):
    reason = getattr(e, "reason", e)
    if isinstance(reason, socket.gaierror):
        return "no internet (name lookup failed)"
    if isinstance(reason, (socket.timeout,)) or "timed out" in str(reason):
        return "timed out"
    if isinstance(e, urllib.error.HTTPError):
        return "HTTP %d" % e.code
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    if isinstance(reason, OSError) and getattr(reason, "errno", None) in (
            errno.ENETUNREACH, errno.EHOSTUNREACH):
        return "no internet (network unreachable)"
    return str(reason)[:120] or e.__class__.__name__


def web_search(query):
    """Returns (results, engine, error, offline). Never raises. offline means no
    search engine could be reached at all (as opposed to: reached, but no results)."""
    q = " ".join(query.split())[:200]
    errors, reached = [], False
    for name, fn in (("DuckDuckGo", search_ddg), ("Wikipedia", search_wikipedia)):
        try:
            res = fn(q)
        except Exception as e:
            errors.append("%s: %s" % (name, describe_net_error(e)))
            if isinstance(e, (urllib.error.HTTPError, SearchError, ValueError)):
                reached = True
            continue
        reached = True
        if res:
            out = []
            for r in res[:SEARCH_MAX_RESULTS]:
                out.append({"title": _cut(r["title"], 100), "url": r["url"],
                            "domain": _domain(r["url"]), "snippet": _cut(r["snippet"], SNIPPET_CHARS)})
            return out, name, None, False
        errors.append("%s: no results" % name)
    log("web search failed: %s", "; ".join(errors))
    return [], None, "; ".join(errors), not reached


# ---------------------------------------------------------------------------
# llama-server
# ---------------------------------------------------------------------------
def llama_conn(timeout):
    cls = http.client.HTTPSConnection if LLAMA_HTTPS else http.client.HTTPConnection
    return cls(LLAMA_HOST, LLAMA_PORT, timeout=timeout)


def llama_get_json(path, timeout=4):
    conn = llama_conn(timeout)
    try:
        conn.request("GET", LLAMA_PREFIX + path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise IOError("HTTP %d from llama-server" % resp.status)
        return json.loads(body.decode("utf-8"))
    finally:
        conn.close()


def fetch_models():
    """[(id, status)] from llama-server, or (None, error) if it is unreachable.
    Router mode gives status.value = loaded|loading|unloaded|sleeping; a single-model
    server gives no status, which means loaded."""
    try:
        data = llama_get_json("/v1/models", 4)
    except Exception as e:
        return None, describe_exc(e)
    out, seen = [], set()
    for m in data.get("data") or data.get("models") or []:
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or m.get("model") or m.get("name")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        st = m.get("status")
        status = st.get("value") if isinstance(st, dict) else (st if isinstance(st, str) else "loaded")
        out.append((mid, status))
        photos = engine_photos(m)
        if photos is None:
            ENGINE_PHOTOS.pop(mid, None)
        else:
            ENGINE_PHOTOS[mid] = photos
    return out, None


def model_status(mid):
    listed, err = fetch_models()
    if listed is None:
        return None
    for m, status in listed:
        if m == mid:
            return status
    return None


def api_models():
    listed, err = fetch_models()
    online = listed is not None
    if not online:
        listed = [(m, None) for m in offline_models()]
    order = list(MODELS.keys())
    listed.sort(key=lambda x: (order.index(x[0]) if x[0] in order else len(order), x[0]))
    models = []
    larger = any(mid in LARGER_THAN_2B for mid, _ in listed)
    for mid, status in listed:
        info = model_info(mid)
        info["status"] = status
        if larger and mid == "qwen3.5-2b-text":
            info["note"] = "text only"
        models.append(info)
    ids = [m["id"] for m in models]
    default = DEFAULT_MODEL if DEFAULT_MODEL in ids else (ids[0] if ids else DEFAULT_MODEL)
    return {"online": online, "error": err, "default": default, "models": models, "ctx": CTX_TOKENS,
            "board": {"name": BOARD_NAME, "family": BOARD_FAMILY, "nick": BOARD_NICK}}


def offline_models():
    """What the picker lists while the engine is offline: the 2gb models + the default."""
    out = list(BASE_MODELS)
    if DEFAULT_MODEL not in out:
        out.append(DEFAULT_MODEL)
    return out


def photo_hint():
    """ "Qwen 0.8B or LFM 450M": the photo models the engine has (the offline list if it is
    unreachable). Only used when a photo goes to a text model, so one model list call is fine."""
    listed, _ = fetch_models()
    ids = [m for m, _ in listed] if listed is not None else offline_models()
    order = list(MODELS.keys())
    ids.sort(key=lambda x: (order.index(x) if x in order else len(order), x))
    return photo_model_names([model_info(m) for m in ids])


def describe_exc(e):
    if isinstance(e, ConnectionRefusedError):
        return "Can't reach the AI engine at %s. Is llama-server running?" % LLAMA_URL
    if isinstance(e, socket.timeout):
        return "The AI engine stopped responding (timed out)."
    if isinstance(e, (ConnectionResetError, BrokenPipeError, http.client.IncompleteRead)):
        return ("The AI engine closed the connection. It may have crashed or run out of "
                "memory; try again or pick a smaller model.")
    if isinstance(e, socket.gaierror) or (isinstance(e, OSError) and getattr(e, "errno", None) in (
            errno.EHOSTUNREACH, errno.ENETUNREACH)):
        return "Can't reach the AI engine at %s." % LLAMA_URL
    return "AI engine error: %s" % (str(e) or e.__class__.__name__)


def llama_error_text(status, raw, model):
    msg, etype = "", ""
    try:
        obj = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
        err = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(err, dict):
            msg, etype = str(err.get("message") or ""), str(err.get("type") or "")
        elif isinstance(err, str):
            msg = err
    except Exception:
        msg = (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw))[:300]
    low = (msg + " " + etype).lower()
    if "exceed" in low and "context" in low:
        return ("This conversation no longer fits in the model's %d-token context. "
                "Start a new chat." % CTX_TOKENS)
    if "not found" in low and "model" in low:
        return "The AI engine has no model called \u201c%s\u201d." % model
    if ("image" in low or "multimodal" in low or "mmproj" in low) and "support" in low:
        return "This model can't read photos (its photo add-on is not loaded)."
    if "limit reached" in low:
        return "The AI engine is busy switching models. Try again in a moment."
    log("llama-server error %s: %s", status, msg[:300])
    return "The AI engine returned an error (%s): %s" % (status, msg[:300] or "no details")


class ThinkFilter(object):
    """Strips <think>...</think> from a token stream, even when tags are split."""
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self):
        self.buf, self.inside = "", False

    @staticmethod
    def _partial(s, tag):
        for k in range(min(len(s), len(tag) - 1), 0, -1):
            if tag.startswith(s[-k:]):
                return k
        return 0

    def feed(self, s):
        self.buf += s
        out = []
        while self.buf:
            if self.inside:
                i = self.buf.find(self.CLOSE)
                if i < 0:
                    k = self._partial(self.buf, self.CLOSE)
                    self.buf = self.buf[len(self.buf) - k:] if k else ""
                    break
                self.buf = self.buf[i + len(self.CLOSE):]
                self.inside = False
            else:
                i, j = self.buf.find(self.OPEN), self.buf.find(self.CLOSE)
                if j >= 0 and (i < 0 or j < i):        # stray closing tag
                    out.append(self.buf[:j])
                    self.buf = self.buf[j + len(self.CLOSE):]
                    continue
                if i >= 0:
                    out.append(self.buf[:i])
                    self.buf = self.buf[i + len(self.OPEN):]
                    self.inside = True
                    continue
                k = max(self._partial(self.buf, self.OPEN), self._partial(self.buf, self.CLOSE))
                out.append(self.buf[:len(self.buf) - k])
                self.buf = self.buf[len(self.buf) - k:]
                break
        return "".join(out)

    def flush(self):
        rest, self.buf = ("" if self.inside else self.buf), ""
        return rest


# ---------------------------------------------------------------------------
# Generations: one at a time (llama-server runs one slot on 2 GB)
# ---------------------------------------------------------------------------
GEN_LOCK = threading.Lock()
CUR_LOCK = threading.Lock()
CURRENT = [None]
GENS = {}


class Generation(object):
    def __init__(self):
        self.id = os.urandom(6).hex()
        self.stop = threading.Event()
        self.conn = None
        self.chat_id = None
        self.user_text = ""
        self.t0 = time.time()     # when the message arrived (the page's elapsed counter)
        self.parts = []           # answer so far, for a page that comes back mid-answer
        self.status = ""          # last status line sent to the page
        self.photo = None         # (cid, turn, ext) of the photo saved for this turn
        self.recall = None        # the "recall" event (earlier chats used), for a page that comes back
        self.research = None      # web research progress (stage, queries, pages), for a page that comes back
        self.sources = None       # the "sources" event items, likewise
        # for the "How it works" screen (gen_for_monitor):
        self.model = None
        self.phase = ""           # last status phase: queue | search | load | photo | think
        self.first = None         # when the first piece of the answer arrived (tokens/s)
        self.system = None        # system message sent to the model (warm start), None if not asked

    def abort(self):
        self.stop.set()
        conn = self.conn
        sock = getattr(conn, "sock", None) if conn else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)   # wakes up the reader thread at once
            except OSError:
                pass


class EventStream(object):
    """Newline-delimited JSON to the browser. If the browser goes away (phone locked,
    tab closed) the answer keeps being generated and saved; sends just stop."""

    def __init__(self, wfile):
        self.wfile = wfile
        self.gone = False
        self.gen = None
        self.lock = threading.Lock()    # web research sends from a worker thread too (pings)

    def send(self, obj):
        g, kind = self.gen, obj.get("type")
        if g is not None:
            if kind == "status":
                g.status = obj.get("text") or ""
                g.phase = obj.get("phase") or ""
            elif kind == "research":
                g.research = research_state(g.research, obj)
            elif kind == "sources":
                g.sources = obj.get("items") or []
        with self.lock:
            if self.gone:
                return False
            try:
                self.wfile.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()
            except Exception:
                self.gone = True
                log("browser disconnected; the answer continues and will be saved")
            return not self.gone


def research_state(old, e):
    """The research progress a page needs to redraw after a reload: the last stage and its
    text, the queries, the photo item, the pages being read and how each went."""
    st = dict(old or {"queries": [], "item": "", "pages": []})
    stage = e.get("stage")
    if stage != "page":
        st["stage"], st["text"] = stage, e.get("text") or st.get("text") or ""
    if e.get("queries"):
        st["queries"] = list(e["queries"])
    if e.get("item"):
        st["item"] = e["item"]
    if stage == "reading":
        st["pages"] = [{"domain": d, "state": "reading"} for d in e.get("domains") or []]
    elif stage == "page":
        pages = [dict(p) for p in st.get("pages") or []]
        for p in pages:
            if p["domain"] == e.get("domain") and p["state"] == "reading":
                p["state"] = "ok" if e.get("ok") else "failed"
                break
        st["pages"] = pages
    return st


def compose_user(text, image, results, engine, notes, recalled=None, evidence=None, after_plan=False):
    """The last user message. Everything that changes per message (time, facts remembered
    in this chat, notes recalled from earlier chats, web evidence or search results) lives
    here, AFTER the fixed system prompt. Later turns re-send it byte for byte (st["sent"])."""
    parts = ["(Now: %s.)" % now_text()]
    if notes:
        parts.append("(Noted during this chat: %s)" % "; ".join(notes))
    if recalled:
        parts.append(recalled)
    if evidence:
        parts.append(evidence)
    elif results:
        q = " ".join(text.split())[:120]
        lines = ["Web search results (%s) for \"%s\":" % (engine, q)]
        for i, r in enumerate(results, 1):
            lines.append("[%d] %s (%s): %s" % (i, r["title"], r["domain"], r["snippet"]))
        lines.append("Use these results if they are relevant and cite them like [1]. "
                     "If they do not answer the question, say so.")
        parts.append("\n".join(lines))
    q = text or ("What is in this photo?" if image else "")
    if after_plan:
        q += "\n\n" + research.ANSWER_AFTER_PLAN
    return "\n".join(parts) + "\n\n" + q


# Qwen3.5's chat template renders an earlier assistant turn as "<|im_start|>assistant\n" +
# answer, but the answer was generated after "<|im_start|>assistant\n<think>\n\n</think>\n\n"
# (thinking off). That difference made llama.cpp re-read the whole previous answer on every
# follow-up (~370 tokens, 40+ s on the Nano). Sending the empty think block in the content
# plus a non-empty reasoning_content (llama.cpp drops an empty one) makes the template
# print the content verbatim, so the history matches what is in the cache token for token.
EMPTY_THINK = "<think>\n\n</think>\n\n"


def history_answer(model, st, i, u, a):
    """The assistant message for history turn i: the answer exactly as the model produced
    it when we still have it (the transcript version has "(stopped)" notes and demoted
    headings), shaped so the chat template reproduces the cached tokens."""
    got = st["answers"].get(i)
    qwen35 = model.startswith("qwen3.5")
    if got and got[0] == u:
        a = got[1] if qwen35 else got[2]
    if qwen35:
        return {"role": "assistant", "content": EMPTY_THINK + a, "reasoning_content": " "}
    return {"role": "assistant", "content": a}


def plan_reply(model, raw):
    """The plan call's reply as an assistant message that re-renders to the generated tokens
    (same trick as history_answer)."""
    if model.startswith("qwen3.5"):
        return {"role": "assistant", "content": EMPTY_THINK + raw, "reasoning_content": " "}
    return {"role": "assistant", "content": raw}


def _user_content(text, image):
    if image:
        return [{"type": "image_url", "image_url": {"url": image}}, {"type": "text", "text": text}]
    return text


def build_messages(st, turns, final_text, image, photos_ok, model="", pre=None):
    """System prompt (core.md first, then fixed instructions: byte-identical for the whole
    chat) + as much history as fits + the new message. The messages of the previous request
    are a byte-identical prefix of this one (llama.cpp then only reads the new turn), until
    the oldest turns have to be dropped. Returns (messages, max_tokens, error).

    pre = (plan_text, plan_raw): the turn began with a web-search plan call; the new turn is
    then [user: photo + plan request, assistant: plan reply, user: final_text], so this request
    EXTENDS the plan request (the models on the Nano are hybrid/recurrent: llama.cpp can only
    reuse a cached prompt that this one extends, not roll back to where two prompts diverge).
    History turns that had a plan (st["pre"]) are re-sent the same way, photo on the plan."""
    system = system_prompt(st["core"], model)
    budget = CTX_TOKENS - MAX_ANSWER_TOKENS - PROMPT_MARGIN
    img_cost = IMAGE_TOKENS if image else 0
    pre_cost = (est_tokens(pre[0]) + est_tokens(pre[1]) + 2 * MSG_OVERHEAD) if pre else 0
    fixed = est_tokens(system) + est_tokens(final_text) + img_cost + pre_cost + 2 * MSG_OVERHEAD
    if fixed > budget:
        spare = budget - (fixed - est_tokens(final_text))
        words = max(0, int(spare * CHARS_PER_TOKEN / 6))
        return None, 0, ("That message is too long for this small model: it has room for about "
                         "%d words here (with search results and memory). Shorten it or split it up." % words)
    photos = st["photos"]
    hist = []
    for i, (u, a) in enumerate(turns):
        if parse_memory_command(u) is not None:
            continue    # remember/forget turns were handled by the server, not the model
        # The exact text sent for this turn (with its time/search context), if we still
        # have it and it belongs to this same turn: keeps llama.cpp's cache valid.
        sent = st["sent"].get(i)
        sent = sent[1] if sent and sent[0] == u else None
        photo = photos.get(i) if photos_ok else None
        photo = photo[1] if photo and photo[0] == u else None
        tp = st.get("pre", {}).get(i)
        tp = tp if tp and tp[0] == u else None
        msgs_i, cost = [], 0
        if tp:
            # web-search plan exchange first (the photo, if any, sits on it)
            msgs_i.append({"role": "user", "content": _user_content(tp[1], photo)})
            msgs_i.append(plan_reply(model, tp[2]))
            cost += est_tokens(tp[1]) + est_tokens(tp[2]) + (IMAGE_TOKENS if photo else 0) + 2 * MSG_OVERHEAD
            photo = None
        if photo:
            ut = sent if sent is not None else (strip_photo(u)[1] or "What is in this photo?")
            # A photo stays in the turn it was sent with (image first, then text, same
            # bytes) for as long as that turn is in the history, so it never moves and
            # llama.cpp reuses it from the cache instead of encoding it again.
            msgs_i.append({"role": "user", "content": _user_content(ut, photo)})
            cost += est_tokens(ut) + IMAGE_TOKENS
        else:
            uc = sent if sent is not None else u
            msgs_i.append({"role": "user", "content": uc})
            cost += est_tokens(uc)
        am = history_answer(model, st, i, u, a)
        msgs_i.append(am)
        hist.append((i, msgs_i, cost + est_tokens(am["content"]) + 2 * MSG_OVERHEAD))
    room = budget - fixed
    start = min(st.get("start", 0), len(hist))
    total = sum(h[2] for h in hist[start:])
    if total > room:
        # Drop the oldest turns, down to 70% of the room, so the start of the history
        # then stays the same for a few messages (good for the prompt cache).
        target = room * 0.7
        while start < len(hist) and total > target:
            total -= hist[start][2]
            start += 1
    st["start"] = start
    kept = set(h[0] for h in hist[start:])
    for i in list(photos):
        if i not in kept:
            del photos[i]     # its turn left the history: the photo is not needed any more
    msgs = [{"role": "system", "content": system}]
    for _, msgs_i, _ in hist[start:]:
        msgs.extend(msgs_i)
    if pre:
        msgs.append({"role": "user", "content": _user_content(pre[0], image)})
        msgs.append(plan_reply(model, pre[1]))
        msgs.append({"role": "user", "content": final_text})
    else:
        msgs.append({"role": "user", "content": _user_content(final_text, image)})
    prompt_est = fixed + total
    max_tokens = max(128, min(MAX_ANSWER_TOKENS, CTX_TOKENS - prompt_est - 32))
    return msgs, max_tokens, None


def stream_completion(ev, gen, payload, model, loading, image):
    """Runs the llama-server request in a reader thread; this thread forwards tokens,
    sends keep-alive pings, follows model loading, and reacts to Stop at once."""
    q = queue.Queue()
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def reader():
        conn = None
        try:
            conn = llama_conn(5)
            conn.connect()
            conn.sock.settimeout(STREAM_TIMEOUT)
            gen.conn = conn
            if gen.stop.is_set():
                q.put(("end", None))
                return
            conn.request("POST", LLAMA_PREFIX + "/v1/chat/completions", body=body,
                         headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
            resp = conn.getresponse()
            if resp.status != 200:
                q.put(("error", llama_error_text(resp.status, resp.read(200000), model)))
                return
            while True:
                line = resp.readline(1048576)
                if not line:
                    break
                line = line.strip()
                if not line or line.startswith(b":"):
                    continue
                if line.startswith(b"data:"):
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    try:
                        obj = json.loads(data.decode("utf-8"))
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("error"):
                        q.put(("error", llama_error_text(500, data, model)))
                        return
                    q.put(("chunk", obj))
                elif line.startswith(b"error:"):
                    q.put(("error", llama_error_text(500, line[6:].strip(), model)))
                    return
            q.put(("end", None))
        except Exception as e:
            q.put(("exc", e))
        finally:
            gen.conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=reader, name="llama-reader", daemon=True).start()

    think = ThinkFilter()
    parts = gen.parts
    raw = []    # exactly what the model wrote (think tags and all): the cache holds this
    res = {"answer": "", "stopped": False, "error": None, "timings": None, "finish": None,
           "first": None, "last": None}
    t0 = last_ping = last_poll = time.time()
    stop_seen = None
    announced_think = False

    def emit(s):
        if not parts:
            s = s.lstrip()
        if not s:
            return
        if res["first"] is None:
            res["first"] = gen.first = time.time()
        res["last"] = time.time()
        parts.append(s)
        ev.send({"type": "delta", "text": s})

    while True:
        try:
            kind, val = q.get(timeout=1.0)
        except queue.Empty:
            now = time.time()
            if gen.stop.is_set():
                if stop_seen is None:
                    stop_seen = now
                    gen.abort()
                elif now - stop_seen > 3:
                    res["stopped"] = True
                    break
            if now - last_ping >= 10:
                ev.send({"type": "ping"})
                last_ping = now
            if loading and res["first"] is None and now - last_poll >= 3:
                last_poll = now
                s = model_status(model)
                if s == "loaded":
                    loading = False
                    if image:
                        ev.send({"type": "status", "phase": "photo",
                                 "text": "Model loaded. Looking at the photo\u2026" + nano_timing(
                                     " this takes 30\u201390 s on the Nano.")})
                    else:
                        ev.send({"type": "status", "phase": "think", "text": "Model loaded. Reading\u2026"})
            continue
        if kind == "chunk":
            if val.get("timings"):
                res["timings"] = val["timings"]
            for ch in val.get("choices") or []:
                delta = ch.get("delta") or {}
                c = delta.get("content")
                if c:
                    raw.append(c)
                    emit(think.feed(c))
                elif delta.get("reasoning_content") and not announced_think and not parts:
                    announced_think = True
                    ev.send({"type": "status", "phase": "think", "text": "Thinking\u2026"})
                if ch.get("finish_reason"):
                    res["finish"] = ch["finish_reason"]
        elif kind == "end":
            if gen.stop.is_set():
                res["stopped"] = True
            break
        elif kind == "error":
            res["error"] = val
            break
        elif kind == "exc":
            if gen.stop.is_set():
                res["stopped"] = True
            else:
                res["error"] = describe_exc(val)
                log("llama-server stream failed: %r", val)
            break
    emit(think.flush())
    res["answer"] = "".join(parts).strip()
    res["raw"] = "".join(raw)
    res["t0"] = t0
    return res


def open_transcript(chat_id, model):
    """Which transcript a message goes to, and the history before it. A transcript that
    compaction moved to archive/ (or one opened from the archive) continues in a new
    file, with the old turns carried over in RAM. Returns (cid, path, created, file_turns, carried)."""
    path, cid, created, file_turns, carried = None, None, False, [], None
    if chat_id:
        p = id_to_path(chat_id)
        if p and os.path.isfile(p):
            turns = parse_transcript_text(read_file(p))["turns"]
            sysmon.note(p, "read", by="chat")   # sysmon: chat history read for the prompt
            if chat_id.startswith("chats/"):
                path, cid, file_turns = p, chat_id, turns
            else:
                carried = turns
        elif p:
            ap = find_archived(os.path.basename(chat_id))
            if ap:
                carried = parse_transcript_text(read_file(ap))["turns"]
    if path is None:
        cid, path = new_transcript(model)
        created = True
    return cid, path, created, file_turns, carried


def run_memory_command(ev, cmd, text, model, chat_id):
    """'remember that ...' / 'forget ...': done by the server itself, never by the model.
    The command and the confirmation are saved in the transcript like any turn, so
    compact.py sees them (it skips them for learning and honours forget targets)."""
    kind, arg = cmd
    cid, path, created, file_turns, carried = open_transcript(chat_id, model)
    st = get_state(cid)   # snapshot core.md *before* the change
    if carried and not st["extra"]:
        st["extra"] = carried
    if kind == "remember":
        reply, fact = mem_remember(arg)
        if fact:
            st["notes"].append(fact)
    else:
        reply, removed = mem_forget(arg)
        # notes of earlier chats + the recall index; the command will be turn
        # len(file_turns) of this transcript: only what came before it is forgotten
        rf = recall_forget(arg, cid, len(file_turns))
        reply = forget_reply(reply, removed, rf)
        if removed or (rf and (rf["lines"] or rf["hidden"])):
            # open chats re-read core.md, and earlier messages (which may carry the fact
            # in "Noted during this chat" or a recalled block) are re-sent without it
            reset_snapshots(forget_query=arg)
    log("memory command: %s", kind)
    ev.send({"type": "chat", "id": cid, "new": created})
    ev.send({"type": "memory", "text": reply})
    turn = None
    try:
        new_cid, path, turn = append_turn(cid, path, model, text, reply)
        if new_cid != cid:
            drop_state(cid)
            cid = new_cid
    except Exception as e:
        log("could not save the command turn: %s", e)
    ev.send({"type": "done", "memory": True, "id": cid, "turn": turn})
    if turn is not None:
        recall_update(cid)   # after "done": the page doesn't wait for it


def recent_texts(turns, n=2):
    """The last n turns as (role, text) pairs (oldest first), for the code-built search queries
    (research.context_words: it leaves out stopped answers and favours the user's words)."""
    out = []
    for u, a in turns[-n:]:
        if parse_memory_command(u) is not None:
            continue
        out.append(("user", strip_photo(u)[1] or ""))
        out.append(("assistant", a))
    return out


def plan_llm(gen, model):
    """llm(payload) for research.plan_search(): one non-streaming llama-server call that Stop
    can abort (gen.conn), with a generous timeout (a photo plan on the 0.8B can take minutes)."""
    def call(payload):
        conn = llama_conn(5)
        try:
            conn.connect()
            conn.sock.settimeout(PLAN_TIMEOUT)
            gen.conn = conn
            if gen.stop.is_set():
                raise IOError("stopped")
            conn.request("POST", LLAMA_PREFIX + "/v1/chat/completions",
                         body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                raise IOError(llama_error_text(resp.status, raw, model))
            obj = json.loads(raw.decode("utf-8"))
            ch = (obj.get("choices") or [{}])[0]
            return (ch.get("message") or {}).get("content") or "", {"timings": obj.get("timings") or {}}
        finally:
            gen.conn = None
            try:
                conn.close()
            except Exception:
                pass
    return call


def with_pings(ev, gen, fn):
    """Runs fn() in a worker thread; this thread keeps the page's stream alive (a ping every
    10 s: a photo plan can take minutes) and gives up ~3 s after Stop. Returns fn()'s value,
    or None if it failed or was stopped."""
    box = {}

    def work():
        try:
            box["v"] = fn()
        except Exception:
            log("web research failed: %s", traceback.format_exc())

    t = threading.Thread(target=work, name="research", daemon=True)
    t.start()
    last, stopped_at = time.time(), None
    while t.is_alive():
        t.join(1.0)
        now = time.time()
        if now - last >= 10:
            ev.send({"type": "ping"})
            last = now
        if gen.stop.is_set():
            stopped_at = stopped_at or now
            if now - stopped_at > 3:
                return None
    return box.get("v")


RESEARCH_STATUS = {"planning": "search", "searching": "search", "reading": "search"}


def web_research(ev, gen, st, turns, text, photo, model, info, want_search, links, budget,
                 rec_block, plan_body, hist_texts):
    """Plan (model or code), search, read pages, build the evidence block (research.py), with
    live "research" events for the page. Returns (evidence or None, pre or None) where pre =
    (plan_text, plan_reply) when a plan call ran: the answer request must extend it."""
    def on_event(e):
        out = dict(e)
        out["type"] = "research"
        ev.send(out)
        if e.get("stage") in RESEARCH_STATUS:
            txt = e.get("text") or ""
            if e["stage"] == "planning":
                txt += nano_timing(" (1\u20133 min on the Nano)" if e.get("photo") else " (30\u201390 s)")
            ev.send({"type": "status", "phase": RESEARCH_STATUS[e["stage"]], "text": txt})

    plan_s = [None]

    def work():
        plan, pre = None, None
        if not want_search:
            return None, read_links_only()
        msgs = None
        if plan_body:
            # the plan request = this turn's answer request up to the plan message, built with
            # room reserved for the evidence and the plan reply, so the history start (which
            # turns are dropped) is the same for both requests
            reserve = compose_user(text, None, [], None, st["notes"], rec_block,
                                   "x" * int(budget * CHARS_PER_TOKEN), after_plan=True)
            built, _, err = build_messages(st, turns, reserve, photo, info["photos"], model,
                                           (plan_body, "x" * (research.PLAN_MAX_TOKENS * 5)))
            msgs = built[:-2] if built else None
        if msgs:
            s = model_status(model)
            if s is not None and s != "loaded":
                ev.send({"type": "status", "phase": "load", "text": "Loading %s into memory\u2026 then it plans "
                         "the search." % info["name"]})
            plan = research.plan_search(text, hist_texts, photo, plan_llm(gen, model), model,
                                        on_event=on_event, force=True, messages=msgs)
            plan_s[0] = (plan.get("ms") or 0) / 1000.0
            if plan.get("raw"):
                pre = (plan_body, plan["raw"])
        else:
            plan = research.plan_search(text, hist_texts, None, None, model, on_event=on_event)
        if gen.stop.is_set():
            return pre, None
        return pre, research.research(text, plan, on_event, stop=gen.stop, budget_tokens=budget, links=links)

    def read_links_only():
        return research.read_links(links, text, on_event, stop=gen.stop, budget_tokens=budget)

    t0 = time.time()
    got = with_pings(ev, gen, work)
    pre, res = got if got else (None, None)
    if gen.stop.is_set():
        return None, pre
    if res is None:
        ev.send({"type": "notice", "text": "Web search didn't work (internal error). Answering without it."})
        return None, pre
    if res["sources"]:
        ev.send({"type": "sources", "engine": res["engine"], "mode": res["mode"], "items": res["sources"]})
    if res["mode"] == "none":
        if want_search:
            short = "no internet?" if res["offline"] else ("couldn't read the links" if links and not res["queries"]
                                                          else "no results")
            ev.send({"type": "notice", "text": "Web search didn't work (%s). Answering without it." % short,
                     "detail": res["error"]})
        elif res["notice"]:
            ev.send({"type": "notice", "text": res["notice"] + " Answering without it.", "detail": res["error"]})
    elif res["notice"]:
        ev.send({"type": "notice", "text": res["notice"], "detail": res["error"]})
    log("research: mode=%s queries=%s plan=%s engine=%s pages=%d/%d tokens=%d took=%.1fs timings=%s%s",
        res["mode"], len(res["queries"]),
        ("model(%.1fs)" % plan_s[0]) if pre and plan_s[0] is not None else ("model" if pre else "code"),
        res["engine"], res["pages"]["ok"],
        res["pages"]["tried"], res["tokens"], time.time() - t0, res["timings"],
        (" error=" + res["error"][:200]) if res["error"] else "")
    return (res["evidence"] or None), pre


# ---------------------------------------------------------------------------
# Warm start: the memory part of the prompt read in advance
# ---------------------------------------------------------------------------
# Every chat starts with the same system message (identity, core.md, instructions):
# ~430 tokens, ~2 min of reading on the 2B at ~3.5 tokens/s. llama.cpp keeps a checkpoint
# where the first user message starts, so a new chat with the same system message only
# reads its own message (~15 tokens, ~5 s). That state is lost when something else used
# the model (the nightly compaction, a test or a benchmark) or when core.md changed.
# This thread notices it and, while the app is idle and the CPU is free, sends
# [system message, "Hi"] with max_tokens 1, so the next new chat starts in seconds.
# It never runs during an answer, and a message that arrives meanwhile cancels it
# (llama.cpp keeps what it read so far, and the new chat reuses it).
WARM_ON = env_int("NANO_WARM", 1, 0) == 1   # NANO_WARM=0 turns it off
WARM_EVERY = 15          # s between checks
WARM_IDLE = 20           # s without a message before re-reading after another program
WARM_CHAT_IDLE = 600     # s idle before re-reading when the slot may still hold the open
                         # chat (core.md changed, or the app just started): warming throws
                         # that chat's state away, so its next message would re-read it all
WARM_MAX_LOAD = 1.5      # 1-min load average above this: something else is using the CPU
WARM_LOAD_MB = 1300      # MemAvailable needed to load a model that is not in memory
WARM_TIMEOUT = 900
WARM_MODEL_FILE = os.path.join(HOME, ".warm-model")   # model of the last chat (survives restarts)
WARM_PAUSE_FILE = os.path.join(HOME, ".warm-pause")   # a benchmark or test touches it: wait
WARM_PAUSE_MAX = 3 * 3600  # s: an older pause file is ignored (left behind by a crashed script)
WARM = {"model": None, "task": None, "sys": None, "last": 0.0, "conn": None, "cancel": False,
        "slots": True, "retry": 0.0}
WARM_LOCK = threading.Lock()


def _sys_hash(system):
    return hashlib.sha1(system.encode("utf-8")).hexdigest()[:16]


def slot_task(model):
    """(id of the last task in the model's slot, is it busy) from llama-server, or None.
    Call it only for a loaded model: in router mode a request may load the model."""
    try:
        data = llama_get_json("/slots?model=" + urllib.parse.quote(model, safe=""), 4)
    except IOError as e:
        if "HTTP 404" in str(e) or "HTTP 501" in str(e):
            WARM["slots"] = False    # --no-slots, or an engine without /slots: no warm-up
            log("warm-up: off (llama-server does not report its slots: %s)", e)
        return None
    except Exception:
        return None
    s = data[0] if isinstance(data, list) and data else data
    if not isinstance(s, dict) or "is_processing" not in s:
        return None
    # a model loaded a moment ago has run no task yet: no "id_task" (-1 here)
    return s.get("id_task", -1), bool(s.get("is_processing"))


def _mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (IOError, OSError, ValueError):
        pass
    return 0


def _warm_paused():
    """Another program (the GPU benchmarks in gpu-nano/bench) asked the warm start to wait: it
    unloads the model and measures, and a warm-up reloading it would end the measurement."""
    try:
        return time.time() - os.path.getmtime(WARM_PAUSE_FILE) < WARM_PAUSE_MAX
    except OSError:
        return False


def _compaction_running():
    """compact.py writes "pid N started ..." into memory/.compact.lock while it holds it.
    Read the pid instead of touching the lock (a test lock could make the night run skip)."""
    try:
        with open(os.path.join(MEM_DIR, ".compact.lock")) as f:
            m = re.match(r"pid (\d+)", f.read())
        if not m:
            return False
        with open("/proc/%s/cmdline" % m.group(1), "rb") as f:
            return b"compact" in f.read()
    except (IOError, OSError):
        return False


def _last_chat_model():
    """The model of the user's last chat: .warm-model (next to this file), else the "model:" line of
    the newest transcript in chats/ or archive/ (the file names sort by date)."""
    try:
        with open(WARM_MODEL_FILE) as f:
            m = f.read().strip()
        if m:
            return m
    except (IOError, OSError):
        pass
    for d in (CHATS_DIR, ARCHIVE_DIR):
        try:
            names = sorted((n for n in os.listdir(d) if n.endswith(".md")), reverse=True)
        except OSError:
            continue
        for n in names[:5]:
            try:
                with open(os.path.join(d, n), encoding="utf-8") as f:
                    for _ in range(6):
                        mm = re.match(r"^model:\s*(\S+)", f.readline())
                        if mm:
                            return mm.group(1)
            except (IOError, OSError, UnicodeDecodeError):
                continue
    return None


def warm_note(model, system):
    """After a message: the model's slot now holds this chat (and the checkpoint after its
    system message), whatever state it was in before."""
    WARM["last"] = time.time()
    if not WARM_ON or not model:
        return
    if model != WARM["model"]:
        WARM["model"] = model
        try:
            with open(WARM_MODEL_FILE + ".tmp", "w") as f:
                f.write(model + "\n")
            os.replace(WARM_MODEL_FILE + ".tmp", WARM_MODEL_FILE)
        except (IOError, OSError):
            pass
    if system is None or model_status(model) != "loaded":
        return      # the model was not asked, or is not in memory (a GET could load it)
    st = slot_task(model)
    if st:
        WARM["task"], WARM["sys"] = st[0], _sys_hash(system)


def warm_cancel():
    """A message arrived: stop a warm-up at once (its socket is closed)."""
    with WARM_LOCK:
        conn = WARM["conn"]
        if conn is None:
            return
        WARM["cancel"] = True
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def warm_check():
    """One check: returns why a warm-up ran, or None."""
    if not WARM_ON or not WARM["slots"] or time.time() < WARM["retry"]:
        return None
    if GEN_LOCK.locked() or CURRENT[0] is not None:
        return None
    idle = time.time() - WARM["last"]
    if idle < WARM_IDLE or _compaction_running() or _warm_paused():
        return None
    try:
        if os.getloadavg()[0] > WARM_MAX_LOAD:
            return None
    except OSError:
        pass
    listed, err = fetch_models()
    if not listed:
        return None
    status = dict(listed)
    model = WARM["model"]
    if not model:
        # After a restart: the model the user chatted with last (file, else the newest
        # transcript); only as a last resort the model that happens to be in memory,
        # and that one is not remembered (it may have been loaded by another program).
        model = WARM["model"] = _last_chat_model()
        if not model:
            loaded = [m for m, s in listed if s == "loaded"]
            model = loaded[0] if len(loaded) == 1 else None
    if not model or model not in status:
        return None
    system = system_prompt(core_for_prompt(), model)
    h = _sys_hash(system)
    if status[model] == "loaded":
        st = slot_task(model)
        if st is None or st[1]:
            return None
        if WARM["task"] is None:
            # The app just started. Its earlier chats lost their exact sent bytes with the
            # restart, so they re-read from the first user message anyway: nothing to lose.
            # If the slot already holds this system message, this costs ~5 s.
            reason = "after a restart"
        elif st[0] == WARM["task"]:
            if h == WARM["sys"] or idle < WARM_CHAT_IDLE:
                return None
            reason = "the memory changed"
        else:
            reason = "the model was used by another program"
    elif status[model] in ("unloaded", "sleeping") and not any(
            s in ("loaded", "loading") for m, s in listed if m != model):
        if _mem_available_mb() < WARM_LOAD_MB:
            return None
        reason = "the model was not in memory"
    else:
        return None     # another model is in memory (or loading): leave it
    warm_run(model, system, h, reason)
    return reason


def warm_run(model, system, h, reason):
    payload = {"model": model, "stream": True, "max_tokens": 1, "cache_prompt": True,
               "chat_template_kwargs": {"enable_thinking": False},
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": "Hi"}]}
    conn = llama_conn(5)
    with WARM_LOCK:
        if GEN_LOCK.locked():
            return
        WARM["conn"], WARM["cancel"] = conn, False
    t0 = time.time()
    timings, ok = {}, False
    try:
        conn.connect()
        conn.sock.settimeout(WARM_TIMEOUT)
        if WARM["cancel"]:
            raise IOError("cancelled")
        conn.request("POST", LLAMA_PREFIX + "/v1/chat/completions",
                     body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        if resp.status != 200:
            raise IOError(llama_error_text(resp.status, resp.read(), model))
        for raw in resp:
            line = raw.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            try:
                obj = json.loads(data.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("timings"):
                timings = obj["timings"]
        ok = True
    except Exception as e:
        if WARM["cancel"]:
            log("warm-up: stopped after %.0f s, a message came in (it reuses what was read)",
                time.time() - t0)
        else:
            WARM["retry"] = time.time() + 300
            log("warm-up failed (next try in 5 min): %s", describe_exc(e))
    finally:
        with WARM_LOCK:
            WARM["conn"] = None
        try:
            conn.close()
        except Exception:
            pass
    if ok:
        st = slot_task(model)
        WARM["task"], WARM["sys"] = (st[0] if st else None), h
        log("warm-up (%s): %s read %s new tokens in %.1f s (%s were already read); "
            "a new chat now starts without re-reading the memory", reason, model,
            timings.get("prompt_n", "?"), time.time() - t0, timings.get("cache_n", "?"))


def warm_loop():
    time.sleep(WARM_EVERY)
    while True:
        try:
            warm_check()
        except Exception as e:
            log("warm-up: %s", describe_exc(e))
        time.sleep(WARM_EVERY)


def run_chat(ev, text, image, model, want_search, chat_id, want_recall=False):
    gen = Generation()
    gen.model = model
    gen.user_text = ("[photo] " + text).strip() if image else text
    if chat_id and chat_id.startswith("chats/") and id_to_path(chat_id):
        gen.chat_id = chat_id     # so the chat shows as busy while the message waits its turn
    ev.gen = gen
    with CUR_LOCK:
        GENS[gen.id] = gen
    ev.send({"type": "gen", "gen": gen.id})
    try:
        if not GEN_LOCK.acquire(False):
            ev.send({"type": "status", "phase": "queue",
                     "text": "Waiting for another answer to finish\u2026"})
            while not GEN_LOCK.acquire(True, 5):
                if gen.stop.is_set():
                    ev.send({"type": "done", "stopped": True})
                    return
                # A page that went away (phone locked, user opened another chat) does not
                # cancel its waiting message: it is answered and saved like any other.
                ev.send({"type": "ping"})
        warm_cancel()
        WARM["last"] = time.time()
        try:
            with CUR_LOCK:
                CURRENT[0] = gen
            if gen.stop.is_set():
                ev.send({"type": "done", "stopped": True})
                return
            _run_chat(ev, gen, text, image, model, want_search, chat_id, want_recall)
        finally:
            try:
                warm_note(model, gen.system)
            except Exception as e:
                log("warm-up note: %s", describe_exc(e))
            with CUR_LOCK:
                if CURRENT[0] is gen:
                    CURRENT[0] = None
            GEN_LOCK.release()
    finally:
        with CUR_LOCK:
            GENS.pop(gen.id, None)


def _run_chat(ev, gen, text, image, model, want_search, chat_id, want_recall=False):
    info = model_info(model)
    # 1. Which transcript, which history
    cid, path, created, file_turns, carried = open_transcript(chat_id, model)
    st = get_state(cid)
    gen.system = system_prompt(st["core"], model)
    if carried and not st["extra"]:
        st["extra"] = carried
    turns = st["extra"] + file_turns
    gen.chat_id = cid
    ev.send({"type": "chat", "id": cid, "new": created})

    # 2. Budgets. The prompt holds system + history + (plan exchange) + this message with
    # recalled notes and web evidence, inside 4096 tokens with room for the answer.
    use_research = research is not None and bool(text)
    links = research.find_links(text) if use_research and (want_search or READ_PASTED_LINKS) else []
    do_web = bool(text) and (want_search or bool(links))
    photo_ok = bool(image) and info["photos"]
    hist_texts = recent_texts(turns)
    plan_body = None
    if use_research and want_search and research.needs_model_plan(text, photo_ok, hist_texts):
        plan_body = "(Now: %s.)\n%s" % (now_text(), research.plan_text(text, photo_ok))
    pre_cost = (est_tokens(plan_body) + research.PLAN_MAX_TOKENS + 2 * MSG_OVERHEAD) if plan_body else 0
    base = compose_user(text, image, [], None, st["notes"])
    free = (CTX_TOKENS - MAX_ANSWER_TOKENS - PROMPT_MARGIN - est_tokens(system_prompt(st["core"], model))
            - est_tokens(base) - (IMAGE_TOKENS if image else 0) - pre_cost - 2 * MSG_OVERHEAD)
    ev_budget = 0
    if use_research and do_web:
        ev_budget = min(RESEARCH_EVIDENCE.get(model, RESEARCH_EVIDENCE_DEFAULT),
                        free - 150 - (150 if want_recall else 0))
        if ev_budget < RESEARCH_MIN_EVIDENCE:
            ev_budget, plan_body, do_web = 0, None, False
            ev.send({"type": "notice", "text": "This message is too long to also add web results. Answering without them."})

    # The photo is kept on disk (shown again when the chat is reopened). Saved now, under the
    # turn number it will most likely get, so a page that comes back mid-search or mid-answer
    # shows it too (a photo plan can take minutes). Dropped again if the turn is discarded.
    if image:
        gen.photo = save_photo(cid, len(file_turns), image)

    # 3. Earlier chats (recall): when the message asks about them ("what did we say about
    # X last week?", "the camera chat") or the Recall chip is on. Deterministic code, a few
    # ms; the block (max ~300 tokens, less if the message is long) goes in this message only.
    rec = None
    if text and recall is not None:
        room = free - ev_budget - 150
        rec = recall_search(text, [cid, chat_id], turns, want_recall, min(recall.BUDGET_TOKENS, room))
        if rec:
            gen.recall = recall_event(rec)
            ev.send(gen.recall)
        elif want_recall:
            ev.send({"type": "notice", "text": "This message is too long to also look through earlier chats."
                     if room < 60 else "Earlier chats couldn't be searched right now."})
    rec_block = rec["block"] if rec else None

    # 4. Web (optional, never fatal): plan -> search -> read pages -> evidence (research.py),
    # or the old single-query snippets when research.py is missing.
    results, engine, evidence, pre = [], None, None, None
    if do_web and use_research:
        evidence, pre = web_research(ev, gen, st, turns, text, image if photo_ok else None, model, info,
                                     want_search, links, ev_budget, rec_block, plan_body, hist_texts)
    elif want_search and text:
        ev.send({"type": "status", "phase": "search", "text": "Searching the web\u2026"})
        results, engine, err, offline = web_search(text)
        if results:
            ev.send({"type": "sources", "engine": engine,
                     "items": [{"n": i + 1, "title": r["title"], "url": r["url"], "domain": r["domain"]}
                               for i, r in enumerate(results)]})
        else:
            short = "no internet?" if offline else "no results"
            ev.send({"type": "notice", "text": "Web search didn't work (%s). Answering without it." % short,
                     "detail": err})
    if gen.stop.is_set():
        if gen.photo:
            drop_photo(gen.photo)
            gen.photo = None
        if created:
            remove_if_empty(path)
        ev.send({"type": "done", "id": cid, "stopped": True, "discarded": created})
        return

    # 5. Prompt within the 4096-token budget
    answer_image = image
    if pre and not model.startswith("qwen3.5"):
        # LFM2.5-VL 450M repeats its JSON plan when the answer request extends the plan
        # request, even with ANSWER_AFTER_PLAN and ANSWER_GRAMMAR (it writes "[{...}]" or
        # "Here is the search: {...}"). So it answers in a fresh request without the plan,
        # text only: the evidence already says what the plan saw in the photo. Costs one
        # re-read of the prompt (~17 tokens/s on the Nano), not a second look at the photo.
        pre = None
        answer_image = None
    final_text = compose_user(text, image, results, engine, st["notes"], rec_block, evidence,
                              after_plan=bool(pre))
    messages, max_tokens, err = build_messages(st, turns, final_text, answer_image, info["photos"], model, pre)
    if err:
        if gen.photo:
            drop_photo(gen.photo)
            gen.photo = None
        if created:
            remove_if_empty(path)
        ev.send({"type": "error", "text": err})
        ev.send({"type": "done", "id": cid, "error": True, "discarded": created})
        return

    # 6. Tell the page what it is waiting for
    status = model_status(model)
    loading = status is not None and status != "loaded"
    look = answer_image if not pre else None     # after a plan call the photo is already read
    if loading:
        ev.send({"type": "status", "phase": "load",
                 "text": "Loading %s into memory\u2026 the first answer after switching takes 20\u201340 s." % info["name"]})
    elif evidence:
        n = len(gen.sources or [])
        ev.send({"type": "status", "phase": "think", "text": "Reading %s\u2026" % (
            "the sources" if not n else "1 source" if n == 1 else "%d sources" % n)})
    elif look:
        ev.send({"type": "status", "phase": "photo",
                 "text": "Looking at the photo\u2026" + nano_timing(" this takes 30\u201390 s on the Nano.")})
    elif rec and rec["found"]:
        ev.send({"type": "status", "phase": "think", "text": "Reading notes from %s\u2026" % (
            "an earlier chat" if rec["found"] == 1 else "%d earlier chats" % rec["found"])})
    else:
        ev.send({"type": "status", "phase": "think", "text": "Reading\u2026"})

    payload = {"model": model, "messages": messages, "stream": True, "max_tokens": max_tokens,
               "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}
    if pre:
        payload["grammar"] = research.ANSWER_GRAMMAR   # no repeat of the JSON plan as the answer
    res = stream_completion(ev, gen, payload, model, loading, look)

    # 7. Save the turn
    answer = res["answer"]
    record = answer
    if answer and res["stopped"]:
        record = answer + "\n\n(stopped)"
    elif answer and res["error"]:
        record = answer + "\n\n(cut off by an error)"
    turn, discarded = None, False
    if record:
        user_line = ("[photo] " + text).strip() if image else text
        new_cid, path, turn = append_turn(cid, path, model, user_line, record)
        if gen.photo:
            move_photo(gen.photo, new_cid, turn)
        if new_cid != cid:
            drop_state(cid)
            cid = new_cid
            st = get_state(cid)
        else:
            idx, key = len(turns), safe_block(user_line)
            st["sent"][idx] = (key, final_text)
            st["answers"][idx] = (key, res["raw"], answer)
            if image:
                st["photos"][idx] = (key, image)
            if pre:
                st["pre"][idx] = (key, pre[0], pre[1])
    else:
        if gen.photo:
            drop_photo(gen.photo)
        if created:
            remove_if_empty(path)
            discarded = True

    if res["error"]:
        ev.send({"type": "error", "text": res["error"]})
    t = res["timings"] or {}
    words = len(answer.split())
    gen_s = (res["last"] - res["first"]) if res["first"] and res["last"] else 0
    wps = round(words / gen_s, 1) if gen_s >= 0.3 and words >= 3 else None
    wait = round(res["first"] - res["t0"], 1) if res["first"] else None
    ev.send({"type": "done", "id": cid, "turn": turn, "model": model, "words": words,
             "seconds": round(gen_s, 1), "wps": wps, "wait": wait,
             "tps": round(t["predicted_per_second"], 1) if t.get("predicted_per_second") else None,
             "prompt": t.get("prompt_n"), "cached": t.get("cache_n"),
             "stopped": res["stopped"], "finish": res["finish"], "error": bool(res["error"]),
             "discarded": discarded})
    if words or t.get("predicted_per_second"):   # sysmon: last speed on the monitor screen
        sysmon.ai_done(model, tps=round(t["predicted_per_second"], 1) if t.get("predicted_per_second") else None,
                       words=words, seconds=round(gen_s, 1))
    log("answer: model=%s words=%d wps=%s wait=%ss prompt=%s cached=%s stopped=%s%s",
        model, words, wps, wait, t.get("prompt_n"), t.get("cache_n"), res["stopped"],
        " browser-gone" if ev.gone else "")
    if turn is not None:
        recall_update(cid)   # after "done": the page doesn't wait for it


def gen_for_chat(cid):
    """The running (or else waiting) generation for a chat, or None. Call with CUR_LOCK."""
    cur = CURRENT[0]
    if cur is not None and cur.chat_id == cid:
        return cur
    for g in GENS.values():
        if g.chat_id == cid:
            return g
    return None


def api_chats():
    chats = list_chats()
    with CUR_LOCK:
        busy = dict((g.chat_id, g.user_text) for g in GENS.values() if g.chat_id)
        active = len(GENS)
    for c in chats:
        c["busy"] = c["id"] in busy
        if c["busy"] and c["title"] == "Empty chat":   # first answer still running: nothing saved yet
            c["title"] = chat_title([{"role": "user", "text": busy[c["id"]]}])
    # active: answers running or waiting, including a new chat that has no id yet
    return {"chats": chats, "active": active}


def gen_for_monitor():
    """The answer being written (else the first one waiting) for GET /api/system, as
    sysmon.snapshot() wants it, or None."""
    with CUR_LOCK:
        g, queued = CURRENT[0], False
        if g is None:
            for x in GENS.values():
                g, queued = x, True
                break
        if g is None:
            return None
        return {"model": g.model, "chat": g.chat_id, "phase": g.phase,
                "elapsed": round(time.time() - g.t0, 1), "pieces": len(g.parts),
                "first": g.first, "queued": queued}


def api_system(query):
    """GET /api/system?since=<seq>: the "How it works" screen, polled every 2 s while it is
    open. Everything is read on this request (no background thread); llama-server's model
    list is cached 1.5 s. On a Mac/PC (no /proc, /sys) sysmon gives demo data."""
    q = urllib.parse.parse_qs(query)
    listed, err = sysmon.models_cached(fetch_models)
    return sysmon.snapshot(since=(q.get("since") or ["0"])[0], models=listed, models_error=err,
                           gen=gen_for_monitor())


def api_stop(body):
    gid = body.get("gen")
    with CUR_LOCK:
        g = GENS.get(gid) if gid else CURRENT[0]
    if g is None:
        return {"stopped": False}
    g.abort()
    return {"stopped": True}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
_IMAGE_RE = re.compile(r"^data:image/(jpeg|jpg|png|webp|gif);base64,[A-Za-z0-9+/=]")


class Handler(BaseHTTPRequestHandler):
    server_version = "NanoChat/1.0"
    sys_version = ""
    timeout = 120

    def log_message(self, fmt, *args):
        log("%s %s", self.client_address[0], fmt % args)

    def log_request(self, code="-", size="-"):
        # the "How it works" screen polls every 2 s: keep successful polls out of the log
        if code == 200 and self.path.startswith("/api/system"):
            return
        BaseHTTPRequestHandler.log_request(self, code, size)

    # -- helpers --
    def _route(self):
        return urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def read_json(self):
        """Returns a dict, or None after sending an error. JSON content type is required
        on writes, so other web pages cannot post here with a plain form (CORS preflight)."""
        ctype = (self.headers.get("Content-Type") or "").lower()
        if not ctype.startswith("application/json"):
            self.send_json({"error": "Expected application/json"}, 415)
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.send_json({"error": "Request too large"}, 413)
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            self.send_json({"error": "Invalid JSON"}, 400)
            return None
        if not isinstance(obj, dict):
            self.send_json({"error": "Invalid JSON"}, 400)
            return None
        return obj

    def fail(self, e):
        log("error on %s %s: %s", self.command, self.path, traceback.format_exc())
        self.send_json({"error": "Internal error: %s" % e}, 500)

    # -- verbs --
    def do_GET(self):
        p = self._route()
        try:
            if p in ("/", "/index.html"):
                return self.send_page()
            if p == "/api/models":
                return self.send_json(api_models())
            if p == "/api/chats":
                return self.send_json(api_chats())
            if p.startswith("/api/photos/"):
                return self.send_photo(p[len("/api/photos/"):])
            if p.startswith("/api/chats/"):
                return self.get_chat(p[len("/api/chats/"):])
            if p == "/api/memory":
                return self.send_json(memory_info())
            if p == "/api/notes":
                return self.send_json(api_notes())
            if p.startswith("/api/notes/"):
                status, out = api_note(p[len("/api/notes/"):])
                return self.send_json(out, status)
            if p == "/api/system":
                return self.send_json(api_system(urllib.parse.urlsplit(self.path).query))
            if p == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            self.fail(e)

    def do_POST(self):
        p = self._route()
        try:
            if p == "/api/chat":
                return self.chat()
            if p == "/api/stop":
                body = self.read_json()
                if body is not None:
                    self.send_json(api_stop(body))
                return
            if p == "/api/memory":
                return self.put_memory()
            self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            self.fail(e)

    def do_PUT(self):
        try:
            if self._route() == "/api/memory":
                return self.put_memory()
            self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            self.fail(e)

    def do_DELETE(self):
        p = self._route()
        try:
            if p.startswith("/api/chats/"):
                if self.read_json() is None:
                    return
                return self.delete_chat(p[len("/api/chats/"):])
            self.send_json({"error": "Not found"}, 404)
        except Exception as e:
            self.fail(e)

    # -- endpoints --
    def send_page(self):
        try:
            with open(INDEX_HTML, "rb") as f:
                body = f.read()
        except OSError:
            return self.send_json({"error": "static/index.html is missing next to nano_chat.py"}, 500)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def get_chat(self, cid):
        path = id_to_path(cid)
        if not path:
            return self.send_json({"error": "Bad chat id"}, 400)
        try:
            text = read_file(path)
        except OSError:
            return self.send_json({"error": "This chat is no longer here (it may have been archived)."}, 404)
        info = parse_transcript_text(text)
        out = {"id": cid, "title": chat_title(info["messages"]), "when": info["when"],
               "model": info["model"], "archived": cid.startswith("archive/"),
               "messages": with_photo_urls(cid, info["messages"]), "busy": False}
        ph = None
        with CUR_LOCK:
            g = gen_for_chat(cid)
            if g is not None:
                # what a page that comes back mid-answer needs to look like it never left
                out.update(busy=True, pending=g.user_text, gen=g.id, queued=g is not CURRENT[0],
                           elapsed=round(time.time() - g.t0, 1), partial="".join(g.parts),
                           status=g.status, recall=g.recall, research=g.research, sources=g.sources)
                ph = g.photo
        if out["busy"] and ph:
            out["pending_photo"] = photo_url(ph[0], ph[1])
        self.send_json(out)

    def send_photo(self, rest):
        parts = rest.split("/")
        m = _PHOTO_FILE_RE.match(parts[-1]) if len(parts) == 2 else None
        d = photo_dir(parts[0]) if m and parts[0] not in (".", "..") else None
        path = os.path.join(d, parts[1]) if d else None
        if not path or not os.path.realpath(path).startswith(os.path.realpath(PHOTOS_DIR) + os.sep):
            return self.send_json({"error": "Not found"}, 404)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self.send_json({"error": "Not found"}, 404)
        try:
            self.send_response(200)
            self.send_header("Content-Type", PHOTO_TYPES[m.group(2)])
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=604800")   # URLs carry ?v=<mtime>
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def delete_chat(self, cid):
        if not cid.startswith("chats/"):
            return self.send_json({"error": "Archived chats belong to the nightly memory job and "
                                            "can't be deleted here."}, 403)
        path = id_to_path(cid)
        if not path:
            return self.send_json({"error": "Bad chat id"}, 400)
        with CUR_LOCK:
            if gen_for_chat(cid) is not None:
                return self.send_json({"error": "Nano is answering in this chat. Stop the answer first."}, 409)
        with TR_LOCK:
            try:
                os.remove(path)
                gone = False
                sysmon.note(path, "removed", by="chat")   # sysmon: deleted in the sidebar
            except FileNotFoundError:
                gone = True
        drop_state(cid)
        drop_photos(cid)
        if not gone:
            recall_remove(cid)
        log("deleted chat %s", cid)
        self.send_json({"ok": True, "already_gone": gone})

    def put_memory(self):
        body = self.read_json()
        if body is None:
            return
        if not isinstance(body.get("text"), str):
            return self.send_json({"error": "Missing text"}, 400)
        status, out = memory_save(body["text"], body.get("hash"))
        self.send_json(out, status)

    def chat(self):
        body = self.read_json()
        if body is None:
            return
        text = str(body.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        image = body.get("image") or None
        model = str(body.get("model") or DEFAULT_MODEL).strip()
        want_search = bool(body.get("search"))
        want_recall = bool(body.get("recall"))     # the Recall chip: look through earlier chats
        chat_id = body.get("chat_id") or None
        if not isinstance(chat_id, str):
            chat_id = None
        if image is not None:
            if not isinstance(image, str) or not _IMAGE_RE.match(image[:64]) or len(image) > MAX_IMAGE_CHARS:
                return self.send_json({"error": "That photo could not be read. Try another one."}, 400)
            if not model_info(model)["photos"] and model not in MODELS and model not in ENGINE_PHOTOS:
                fetch_models()      # a model the table doesn't know: ask the engine first
            if not model_info(model)["photos"]:
                names = photo_hint()
                return self.send_json({"error": "%s can't see photos. %s." % (
                    model_info(model)["name"], ("Pick " + names) if names else
                    "None of the models here can read photos")}, 400)
        if not text and not image:
            return self.send_json({"error": "Type a message first."}, 400)
        if len(text) > MAX_TEXT_CHARS:
            return self.send_json({"error": "That message is far too long for this small model."}, 400)

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        ev = EventStream(self.wfile)
        try:
            cmd = None if image else parse_memory_command(text)
            if cmd:
                WARM["last"] = time.time()
                return run_memory_command(ev, cmd, text, model, chat_id)
            run_chat(ev, text, image, model, want_search, chat_id, want_recall)
        except Exception as e:
            log("chat failed: %s", traceback.format_exc())
            ev.send({"type": "error", "text": "Nano Chat hit an internal error: %s" % e})
            ev.send({"type": "done", "error": True})


class NanoServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), which can hang for a long
        # time on a box without working DNS. We don't need the name.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = host, port


def main():
    try:
        ensure_memory()
    except OSError as e:
        log("cannot create %s: %s", MEM_DIR, e)
        sys.exit(1)
    git_setup()
    # recall index: synced in the background (the first build reads every transcript)
    threading.Thread(target=recall_sync, name="recall-sync", daemon=True).start()
    if WARM_ON:
        threading.Thread(target=warm_loop, name="warm-start", daemon=True).start()
    if not os.path.isfile(INDEX_HTML):
        log("warning: %s is missing", INDEX_HTML)
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    srv = NanoServer(("0.0.0.0", PORT), Handler)
    log("Nano Chat on http://0.0.0.0:%d  (llama-server %s, data in %s)", PORT, LLAMA_URL, HOME)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
