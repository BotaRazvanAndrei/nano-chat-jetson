# -*- coding: utf-8 -*-
"""Tests for compact.py against a mock llama-server and a temporary NANO_HOME.

Run from app/:  python3 -m unittest discover -s tests -p "test_compact*.py" -v
Works on Python 3.6 (the Jetson) and newer. Needs git. Leaves nothing running.
"""

import contextlib
import datetime
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock as umock

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)
sys.path.insert(0, HERE)

import compact  # noqa: E402
import mock_llama_compact as fake  # noqa: E402


def day(offset):
    return (datetime.date.today() + datetime.timedelta(days=offset)).isoformat()


CORE = (
    "# Memory\n"
    "\n"
    "## Remembered\n"
    "- I like my coffee black   \n"
    "- Ziua mea e pe 3 mai (ține minte)\n"
    "## About me\n"
    "- Name is Ana\n"
    "- Works as a nurse in Cluj\n"
    "- Has a dog called Rex\n"
    "- Speaks Romanian and English\n"
    "## Preferences\n"
    "- Prefers short answers\n"
    "- Likes examples in Python\n"
    "## Ongoing projects\n"
    "- Building a Jetson chat server\n"
    "## Recent things\n"
    "- [{recent}] Went to a concert in Sibiu\n"
)

CHAT_A = (
    "# Chat {date} 21:05\n"
    "model: qwen3.5-0.8b\n"
    "\n"
    "## User\n"
    "Hi! I'm training for a half marathon in April. What should I eat before a long run?\n"
    "\n"
    "## Assistant\n"
    "Before a long run, eat easily digestible carbohydrates such as oatmeal or a banana "
    "about two hours before. Your coach Mihai and the Berlin Marathon guide also say so.\n"
    "\n"
    "## User\n"
    "I prefer answers with bullet points.\n"
    "\n"
    "## Assistant\n"
    "Sure, here they are.\n"
)

CHAT_B = (
    "# Chat {date} 09:30\n"
    "model: qwen3.5-2b-text\n"
    "\n"
    "## User\n"
    "remember that my sister is called Ioana\n"
    "\n"
    "## Assistant\n"
    "OK, I will remember that your sister is called Ioana.\n"
    "\n"
    "## User\n"
    "My cat is called Pisu. Can you suggest toys for her? [photo]\n"
    "\n"
    "## Assistant\n"
    "Here are some toy ideas for Pisu.\n"
)


def remembered_block(data):
    """Raw bytes of the ## Remembered section (heading up to the next heading)."""
    out, inside = [], False
    for line in data.splitlines(True):
        if line.startswith(b"#"):
            if inside:
                break
            inside = line.strip() == b"## Remembered"
        if inside:
            out.append(line)
    return b"".join(out)


class Base(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nano-compact-test-")
        self.home = os.path.join(self.tmp, "nano-chat")
        self.memory = os.path.join(self.home, "memory")
        self.chats = os.path.join(self.memory, "chats")
        self.archive = os.path.join(self.memory, "archive")
        self.core = os.path.join(self.memory, "core.md")
        os.makedirs(self.chats)
        self.env = {
            "NANO_HOME": self.home,
            "HOME": self.tmp,                 # keep the user's git config out
            "GIT_CONFIG_NOSYSTEM": "1",
            "NANO_COMPACT_RETRY_WAIT": "0",
            "NANO_COMPACT_TIMEOUT": "20",
        }
        self.output = ""

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers -------------------------------------------------------------
    def write(self, path, text, age_minutes=None):
        with io.open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if age_minutes is not None:
            t = time.time() - age_minutes * 60
            os.utime(path, (t, t))

    def write_core(self, text=None):
        self.write(self.core, text if text is not None else CORE.format(recent=day(-3)))

    def write_chat(self, name, text, age_minutes=60):
        path = os.path.join(self.chats, name)
        self.write(path, text, age_minutes)
        return path

    def standard_setup(self):
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)), CHAT_A.format(date=day(-1)))
        self.write_chat("{}_0930.md".format(day(0)), CHAT_B.format(date=day(0)), 30)

    def run_compact(self, server=None, args=(), env=None, url=None):
        full = dict(self.env)
        full["LLAMA_URL"] = url or server.url
        full.update(env or {})
        out = io.StringIO()
        with umock.patch.dict(os.environ, full), contextlib.redirect_stdout(out):
            code = compact.main(list(args) + ["--verbose"])
        self.output = out.getvalue()
        return code

    def files(self):
        """Every file under memory/ except git internals and the lock, with bytes."""
        snap = {}
        for root, dirs, names in os.walk(self.memory):
            dirs[:] = [d for d in dirs if d != ".git"]
            for n in names:
                if n == ".compact.lock":
                    continue
                p = os.path.join(root, n)
                with open(p, "rb") as f:
                    snap[os.path.relpath(p, self.memory)] = f.read()
        return snap

    def git(self, *args):
        env = dict(os.environ, HOME=self.tmp, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.check_output(["git"] + list(args), cwd=self.memory,
                                       env=env).decode("utf-8")

    def head(self):
        if not os.path.isdir(os.path.join(self.memory, ".git")):
            return None
        return self.git("rev-parse", "HEAD").strip()

    def read_core(self):
        with io.open(self.core, encoding="utf-8", newline="") as f:
            return f.read()

    def core_bytes(self):
        with open(self.core, "rb") as f:
            return f.read()

    def init_repo(self):
        with umock.patch.dict(os.environ, {"HOME": self.tmp, "GIT_CONFIG_NOSYSTEM": "1"}):
            compact.Git(self.memory).ensure_repo(compact.Log(stream=io.StringIO()))

    def assertUntouched(self, before_files, before_head):
        self.assertEqual(self.files(), before_files)
        self.assertEqual(self.head(), before_head)
        self.assertFalse(os.path.exists(self.archive) and os.listdir(self.archive))


# --------------------------------------------------------------------------

class TestGoodRuns(Base):

    def test_good_output_is_merged_committed_and_archived(self):
        self.standard_setup()
        old = self.core_bytes()
        with fake.MockLlama() as server:
            code = self.run_compact(server)
            self.assertEqual(code, 0, self.output)
            self.assertTrue(all(r.body["model"] == "qwen3.5-2b-text" for r in server.requests))
            self.assertEqual(len(server.of_kind("merge")), 1)
        new = self.core_bytes()
        text = new.decode("utf-8")
        # new facts merged into the right sections
        self.assertIn("## Preferences\n- Prefers short answers\n- Likes examples in Python\n"
                      "- Prefers answers with bullet points\n", text)
        self.assertIn("- Is training for a half marathon in April\n", text)
        self.assertIn("- Cat is called Pisu\n", text)
        # the "remember that ..." turn was not sent again
        self.assertNotIn("Ioana", text)
        for r in server.requests:
            self.assertNotIn("Ioana", r.user)
        # Remembered byte for byte, everything old still there
        self.assertEqual(remembered_block(new), remembered_block(old))
        for line in old.decode("utf-8").splitlines():
            self.assertIn(line, text)
        self.assertLessEqual(compact.count_words(text), 400)
        # transcripts archived, chats/ empty
        self.assertEqual(os.listdir(self.chats), [])
        self.assertEqual(sorted(os.listdir(self.archive)),
                         sorted(["{}_0930.md".format(day(0)), "{}_2105.md".format(day(-1))]))
        # committed in one commit: core.md, the chat notes and their index; transcripts,
        # archive/ and the recall index stay out of git
        self.assertEqual(sorted(self.git("ls-files").split()),
                         [".gitignore", "core.md", "index.md",
                          "notes/{}_2105.md".format(day(-1)), "notes/{}_0930.md".format(day(0))])
        self.assertEqual(sorted(self.git("show", "--name-only", "--format=", "HEAD").split()),
                         ["core.md", "index.md", "notes/{}_2105.md".format(day(-1)),
                          "notes/{}_0930.md".format(day(0))])
        self.assertEqual(self.git("status", "--porcelain"), "")
        subject = self.git("log", "-1", "--format=%s").strip()
        self.assertTrue(subject.startswith("Compact memory: 2 chat(s), +3 -0 facts"), subject)
        body = self.git("log", "-1", "--format=%B")
        self.assertIn("\nAdded:\n- Is training for a half marathon in April\n", body)
        self.assertIn("\n- Prefers answers with bullet points\n", body)
        with io.open(os.path.join(self.memory, ".gitignore"), encoding="utf-8") as f:
            gitignore = f.read()
        self.assertIn("chats/\n", gitignore)
        self.assertIn("archive/\n", gitignore)
        # journald summary
        self.assertRegex(self.output, r"done: 2 transcript\(s\) processed, 2 piece\(s\), "
                                      r"3 model call\(s\) in \d+ s, 3 new fact\(s\), \+3 -0 lines, "
                                      r"core.md \d+ -> \d+ words \(limit 400\)")

    def test_core_is_created_from_the_skeleton_when_missing(self):
        self.write_chat("{}_2105.md".format(day(-1)), CHAT_A.format(date=day(-1)))
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        text = self.core_bytes().decode("utf-8")
        self.assertTrue(text.startswith("# Memory\n\n## Remembered\n## About me\n"), text)
        self.assertIn("## Preferences\n- Prefers answers with bullet points\n", text)
        self.assertEqual(self.git("log", "--format=%s").splitlines()[-1], "Start memory history")

    def test_thinking_and_code_fences_are_tolerated(self):
        self.standard_setup()
        with fake.MockLlama(fake.merge_only(fake.wrapped_in_think)) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(len(server.of_kind("merge")), 1)
        self.assertIn("- Prefers answers with bullet points", self.core_bytes().decode("utf-8"))

    def test_invented_fact_is_dropped_and_the_rest_saved(self):
        self.standard_setup()
        with fake.MockLlama(fake.merge_only(fake.with_invented_fact)) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        text = self.core_bytes().decode("utf-8")
        self.assertNotIn("Bogdan", text)
        self.assertIn("- Cat is called Pisu", text)
        self.assertIn("dropped invented line", self.output)

    def test_assistant_claims_are_not_kept(self):
        # The mock "model" also reports the coach and Berlin from the assistant's text.
        def behaviour(kind, user, index, mock):
            if kind == "extract":
                return {"content": "- Has a coach called Mihai\n- Runs the Berlin Marathon\n"
                                   "- Assistant says to eat oatmeal"}
            return fake.good(kind, user, index, mock)
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)),
                        "## User\nWhat should I eat before a run?\n\n## Assistant\n"
                        + "Eat light. " * 80 + "Your coach Mihai and the Berlin guide agree.\n")
        with fake.MockLlama(behaviour) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(server.of_kind("merge"), [])   # nothing new to merge
        self.assertNotIn("Mihai", self.core_bytes().decode("utf-8"))
        self.assertNotIn("Berlin", self.core_bytes().decode("utf-8"))

    def test_facts_guessed_from_questions_searches_and_photos_are_dropped(self):
        # The real 2B model did this: a weather question became "lives in
        # <that city>", a product search became "is interested in <product>".
        def behaviour(kind, user, index, mock):
            if kind == "extract":
                return {"content": "- Lives in Graz, Austria\n"
                                   "- Is interested in finding running shoes under 120 euros\n"
                                   "- Owns a blue backpack\n- Owns a red backpack"}
            return fake.good(kind, user, index, mock)
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)),
                        "## User\nwhat's the weather right now in graz?\n\n"
                        "## Assistant\nIt is 3 degrees in Graz, Austria.\n\n"
                        "## User\n[photo] Can you search sites for these running shoes under 120eur. "
                        "also paste the links. there is a red backpack next to them\n\n"
                        "## Assistant\nHere are some running shoes shops. The backpack looks "
                        "blue.\n")
        with fake.MockLlama(behaviour) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(server.of_kind("merge"), [])   # nothing new to merge
        text = self.core_bytes().decode("utf-8")
        for word in ("Graz", "running", "backpack"):
            self.assertNotIn(word, text)

    def test_what_the_user_says_about_themselves_is_kept(self):
        said = compact.SelfStatements(
            "User: I live in Porto and I work as a nurse. Can you tell me the weather?\n\n"
            "Assistant: Sunny in Porto, good for gardening.\n\n"
            "User: i have a green bike, what lock fits it?\n\n"
            "User: I want you to find boots under 90. Please help me pick")
        self.assertEqual(said.clauses, ["I live in Porto and I work as a nurse",
                                        "i have a green bike"])
        source = compact.Source("Porto nurse green bike gardening boots 90")
        for fact in ("Lives in Porto", "Works as a nurse", "Owns a green bike"):
            self.assertEqual(compact.screen_fact(fact, source, said), (fact, None))
        for fact in ("Likes gardening", "Wants boots under 90"):
            self.assertIsNone(compact.screen_fact(fact, source, said)[0], fact)
        ro = compact.SelfStatements("User: sunt din Sibiu și am o pisică. Unde mă duc?")
        self.assertEqual(ro.clauses, ["sunt din Sibiu și am o pisică"])
        self.assertIsNone(ro.problem("Has a cat"))          # translated: words not checked
        self.assertIsNotNone(ro.problem("Lives in Brasov"))
        self.assertEqual(compact.SelfStatements("User: show me boots\n\nAssistant: I like boots")
                         .problem("Likes boots"), "the user said nothing about themselves")

    def test_romanian_chat_facts_are_kept_but_invented_names_are_not(self):
        def behaviour(kind, user, index, mock):
            if kind == "extract":
                return {"content": "- Is a nurse at a hospital in Cluj\n- Has a cat named Pisu\n"
                                   "- Has a brother named Bogdan"}
            return fake.good(kind, user, index, mock)
        self.write_chat("{}_2105.md".format(day(-1)),
                        "## User\nSunt asistentă medicală la spital în Cluj și am o pisică pe "
                        "nume Pisu. Ce să-i gătesc diseară?\n\n## Assistant\nCe frumos! Iată "
                        "câteva idei de mâncare.\n")
        with fake.MockLlama(behaviour) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        text = self.read_core()
        self.assertIn("- Is a nurse at a hospital in Cluj\n", text)
        self.assertIn("- Has a cat named Pisu\n", text)
        self.assertNotIn("Bogdan", text)

    def test_source_check(self):
        english = compact.Source("User: I like hiking in the mountains with my dog. What "
                                 "boots should I buy for the trip?")
        self.assertIsNone(english.problem("Likes hiking in the mountains"))
        self.assertEqual(english.problem("Enjoys painting watercolors"),
                         "none of its words are in the source")
        self.assertEqual(english.problem("Hikes with a dog named Rex"),
                         "'Rex' is not in the source")
        self.assertEqual(english.problem("Hikes 3 times a week"), "'3' is not in the source")
        romanian = compact.Source("User: Îmi place să merg pe munte cu câinele meu, iar "
                                  "săptămâna viitoare plec în Retezat.")
        self.assertIsNone(romanian.problem("Likes hiking with the dog"))
        self.assertIsNone(romanian.problem("Is going to Retezat next week"))
        self.assertEqual(romanian.problem("Has a dog named Rex"), "'Rex' is not in the source")

    def test_bad_answer_is_retried_then_accepted(self):
        self.standard_setup()
        with fake.MockLlama(fake.sequence(fake.bad_garbage, fake.bad_missing_heading,
                                          fake.good_merge_answer)) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            merges = server.of_kind("merge")
            self.assertEqual(len(merges), 3)
            self.assertEqual([m.body["temperature"] for m in merges], [0.2, 0.5, 0.7])
            self.assertIn("Your previous answer was rejected: heading '## Preferences' is "
                          "missing", merges[2].user)
        self.assertIn("- Prefers answers with bullet points", self.core_bytes().decode("utf-8"))

    def test_forget_and_remember_commands_are_not_applied_again(self):
        self.write_core()
        self.write_chat("{}_1000.md".format(day(-1)),
                        "## User\nI live in Brasov with my family.\n\n## Assistant\nNice!\n\n"
                        "## User\nforget that I live in Brasov\n\n## Assistant\nDone, I "
                        "forgot that you live in Brasov.\n\n## User\nRemember: I am vegetarian"
                        "\n\n## Assistant\nNoted, you are vegetarian.\n\n## User\nI'm "
                        "building a birdhouse.\n")
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            sent = "\n".join(r.user for r in server.of_kind("extract"))
        text = self.core_bytes().decode("utf-8")
        self.assertNotIn("Brasov", text)          # forgotten: not re-added
        self.assertNotIn("vegetarian", text)      # remembered by the app, not duplicated
        self.assertNotIn("forget that", sent)
        self.assertNotIn("vegetarian", sent)
        self.assertIn("- Is building a birdhouse", text)

    def test_archive_never_overwrites(self):
        self.standard_setup()
        name = "{}_2105.md".format(day(-1))
        os.makedirs(self.archive)
        self.write(os.path.join(self.archive, name), "older chat with the same name\n")
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        with open(os.path.join(self.archive, name)) as f:
            self.assertEqual(f.read(), "older chat with the same name\n")
        self.assertIn("{}_2105-2.md".format(day(-1)), os.listdir(self.archive))

    def test_command_filter_matches_the_chat_app(self):
        turns = [("user", "remember that I like tea"), ("assistant", "Got it"),
                 ("user", "Please remember: my PIN is secret"), ("assistant", "Got it"),
                 ("user", "forget about the Cluj flat"), ("assistant", "Forgot 1 note"),
                 ("user", "[photo] remember that this is my car"), ("assistant", "Nice car"),
                 ("user", "Remember when we talked about Rome?"), ("assistant", "Yes")]
        kept, forgets = compact.drop_commands(turns)
        self.assertEqual(kept, turns[6:])     # not commands in the app either
        self.assertEqual(forgets, ["the Cluj flat"])

    def test_dry_run_writes_nothing(self):
        self.standard_setup()
        before = self.files()
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server, ["--dry-run"]), 0, self.output)
        self.assertEqual(self.files(), before)
        self.assertIsNone(self.head())
        self.assertIn("would archive: ", self.output)
        self.assertIn("+- Prefers answers with bullet points", self.output)
        self.assertIn("new fact: [{}] Cat is called Pisu".format(day(0)), self.output)

    def test_messy_hand_edited_core(self):
        messy = ("# Memory\r\n"
                 "## Remembered\r\n"
                 "- Keep this exactly   \r\n"
                 "  * odd indented line\r\n"
                 "\r\n"
                 "### About Me:\n"
                 "* Name is Ana\n"
                 "1. Works as a nurse in Cluj\n"
                 "Has a dog called Rex\n"
                 "   who is 3 years old\n"
                 "## Notes\n"
                 "Free text the user wrote, not a fact list.\n"
                 "## Preferences\n"
                 "- Prefers short answers")
        self.write_core(messy)
        self.write_chat("{}_2105.md".format(day(-1)), CHAT_A.format(date=day(-1)))
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        new = self.core_bytes()
        self.assertEqual(remembered_block(new), remembered_block(messy.encode("utf-8")))
        self.assertTrue(new.startswith(b"# Memory\r\n## Remembered\r\n- Keep this exactly   "
                                       b"\r\n  * odd indented line\r\n\r\n## About me\n"))
        text = new.decode("utf-8")
        self.assertIn("## About me\n- Name is Ana\n- Works as a nurse in Cluj\n"
                      "- Has a dog called Rex who is 3 years old\n", text)
        self.assertIn("## Notes\nFree text the user wrote, not a fact list.\n## Preferences\n",
                      text)
        self.assertTrue(text.endswith("## Ongoing projects\n## Recent things\n"), text)

    def test_big_remembered_squeezes_learned_sections_with_a_warning(self):
        remembered = "".join("- Remembered fact number {} about something the user said "
                             "once\n".format(i) for i in range(40))
        self.write_core("# Memory\n\n## Remembered\n" + remembered +
                        "## About me\n- Name is Ana\n## Preferences\n- Prefers short answers\n")
        old = self.core_bytes()
        self.write_chat("{}_2105.md".format(day(-1)), CHAT_A.format(date=day(-1)))
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            merge = server.of_kind("merge")[0]
            self.assertIn("- ...", merge.user)                # Remembered context was cut
            self.assertIn("at most 72 words", merge.system)   # 90% of the 80-word floor
        self.assertIn("WARNING: ## Remembered and the fixed parts use", self.output)
        self.assertEqual(remembered_block(self.core_bytes()), remembered_block(old))
        self.assertIn("- Prefers answers with bullet points", self.core_bytes().decode("utf-8"))

    def test_recent_things_age_out_without_transcripts(self):
        self.write_core("# Memory\n\n## Remembered\n## About me\n- Name is Ana\n"
                        "## Preferences\n## Ongoing projects\n## Recent things\n"
                        "- [{}] Went to Vienna\n- [{}] Visited my parents\n".format(
                            day(-30), day(-2)))
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(server.requests, [])
        text = self.core_bytes().decode("utf-8")
        self.assertNotIn("Vienna", text)
        self.assertIn("- [{}] Visited my parents".format(day(-2)), text)
        self.assertTrue(self.git("log", "-1", "--format=%s").startswith("Age out old recent"))

    def test_nothing_to_do(self):
        self.write_core()
        before = self.files()
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(server.requests, [])
        self.assertIn("nothing to do", self.output)
        self.assertEqual(self.files(), before)
        self.assertIsNone(self.head())


# --------------------------------------------------------------------------

class TestBadOutputs(Base):
    """Every bad answer leaves core.md, chats/ and git exactly as they were."""

    BAD_MERGES = [
        ("garbage", fake.bad_garbage, "none of the headings"),
        ("empty", fake.bad_empty, "empty answer"),
        ("over the word limit", fake.bad_over_limit, "too long"),
        ("missing heading", fake.bad_missing_heading, "'## Preferences' is missing"),
        ("dropped facts", fake.bad_dropped_facts, "existing facts were dropped"),
        ("unknown heading", fake.bad_unknown_heading, "unknown heading '## Hobbies'"),
        ("cut off", fake.bad_truncated, "cut off"),
        ("rambling", fake.bad_rambling, "lines are not '- ' facts"),
        ("HTTP 500", fake.bad_http_500, "HTTP 500"),
        ("not JSON", fake.bad_json, "unexpected answer"),
    ]

    def check_untouched(self, behaviour, expected, env=None, url=None):
        self.standard_setup()
        self.init_repo()
        before, head = self.files(), self.head()
        old = self.core_bytes()
        if url:
            code = self.run_compact(url=url, env=env)
            server = None
        else:
            with fake.MockLlama(behaviour) as server:
                code = self.run_compact(server, env=env)
        self.assertEqual(code, 1, self.output)
        self.assertIn(expected, self.output)
        self.assertIn("core.md and the transcripts were left as they were", self.output)
        self.assertUntouched(before, head)
        self.assertEqual(remembered_block(self.core_bytes()), remembered_block(old))
        return server

    def test_bad_merge_answers(self):
        for name, bad, expected in self.BAD_MERGES:
            with self.subTest(name):
                self.tearDown()      # a fresh NANO_HOME for every case
                self.setUp()
                env = {"NANO_CORE_WORD_LIMIT": "150"} if bad is fake.bad_over_limit else None
                server = self.check_untouched(fake.merge_only(bad), expected, env)
                self.assertEqual(len(server.of_kind("merge")), 3)   # bounded retries

    def test_garbage_extraction_leaves_the_transcript(self):
        server = self.check_untouched(fake.extract_garbage, "no transcript could be processed")
        self.assertEqual(len(server.of_kind("extract")), 6)    # 3 tries x 2 transcripts
        self.assertEqual(server.of_kind("merge"), [])

    def test_hung_server_times_out(self):
        start = time.time()
        server = self.check_untouched(fake.merge_only(fake.hang(30)), "no answer within 1 s",
                                      env={"NANO_COMPACT_TIMEOUT": "1",
                                           "NANO_COMPACT_ATTEMPTS": "2"})
        self.assertLess(time.time() - start, 15)
        self.assertEqual(len(server.of_kind("merge")), 2)

    def test_connection_refused(self):
        start = time.time()
        self.check_untouched(None, "cannot reach llama-server", url=fake.closed_port_url())
        self.assertLess(time.time() - start, 15)

    def test_git_commit_failure_restores_core(self):
        self.standard_setup()
        self.init_repo()
        hook = os.path.join(self.memory, ".git", "hooks", "pre-commit")
        self.write(hook, "#!/bin/sh\necho refusing >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        before, head = self.files(), self.head()
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 1, self.output)
        self.assertIn("git commit failed; core.md restored", self.output)
        self.assertUntouched(before, head)

    def test_one_failing_transcript_does_not_block_the_others(self):
        def behaviour(kind, user, index, mock):
            if kind == "extract" and "Pisu" in user:
                return {"content": "blah\nblah\nblah\nblah"}
            return fake.good(kind, user, index, mock)
        self.standard_setup()
        with fake.MockLlama(behaviour) as server:
            self.assertEqual(self.run_compact(server), 1, self.output)  # partial = non-zero
        self.assertEqual(os.listdir(self.chats), ["{}_0930.md".format(day(0))])
        self.assertIn("- Prefers answers with bullet points", self.core_bytes().decode("utf-8"))
        self.assertIn("1 failed and left for the next run", self.output)


# --------------------------------------------------------------------------

class TestLongTranscripts(Base):

    def long_chat(self, turns=60):
        parts = ["# Chat {} 21:05\nmodel: qwen3.5-0.8b\n\n".format(day(-1))]
        for i in range(turns):
            parts.append("## User\nQuestion marker-u{} : ".format(i)
                         + "what about this topic and that other idea " * 9 + "\n\n")
            if i % 20 == 0:
                parts.append("I'm learning topic {} for my exam.\n\n".format(i))
            parts.append("## Assistant\n" + "Here is a long answer with many details. " * 40
                         + "\n\n")
        return "".join(parts)

    def test_long_transcript_is_split_into_pieces_that_fit(self):
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)), self.long_chat())
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            extracts = server.of_kind("extract")
            self.assertGreaterEqual(len(extracts), 5)
            self.assertEqual(server.rejected, [])
            for r in server.requests:     # the mock's own, pessimistic count
                self.assertLessEqual(r.tokens + r.max_tokens, 4096)
            sent = "\n".join(r.user for r in extracts)
            for i in range(60):           # every user message was looked at
                self.assertIn("marker-u{} ".format(i), sent)
            self.assertIn("(part 2 of {})".format(len(extracts)), extracts[1].user)
        text = self.core_bytes().decode("utf-8")
        self.assertIn("Is learning topic 0 for my exam", text)
        self.assertIn("Is learning topic 40 for my exam", text)

    def test_server_context_error_splits_the_piece(self):
        # The server's context is smaller than the script believes: it must
        # get HTTP 400 "exceed_context_size_error", split and carry on.
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)), self.long_chat(24))
        with fake.MockLlama(n_ctx=2600) as server:
            code = self.run_compact(server, env={"NANO_COMPACT_CHUNK_TOKENS": "3000"})
            self.assertEqual(code, 0, self.output)
            self.assertGreater(len(server.rejected), 0)
            sent = "\n".join(r.user for r in server.requests if r not in server.rejected)
            for i in range(24):
                self.assertIn("marker-u{} ".format(i), sent)
        self.assertIn("too long for the model, splitting it", self.output)

    def test_chunker_respects_the_budget_for_non_ascii_text(self):
        text = "Îmi place să gătesc mâncare românească cu mămăliguță. " * 300
        turns = [("user", text), ("assistant", "Bine!"), ("user", "Și eu.")]
        chunks = compact.make_chunks(turns, 500, 3.0)
        self.assertGreaterEqual(len(chunks), 3)
        for c in chunks:
            self.assertLessEqual(compact.estimate_tokens(c, 3.0), 500)
        joined = " ".join(chunks)
        # user messages over USER_MSG_MAX_CHARS keep their head and tail only
        self.assertIn("characters left out", joined)
        self.assertIn("Și eu.", joined)

    def test_facts_become_notes_about_the_user(self):
        cases = [
            ("I prefer short answers.", "Prefers short answers"),
            ("I'm training for a marathon", "Is training for a marathon"),
            ("I am a nurse", "Is a nurse"),
            ("I've two kids", "Has two kids"),
            ("I have a dog", "Has a dog"),
            ("I don't eat meat", "Doesn't eat meat"),
            ("I live in Cluj", "Lives in Cluj"),
            ("I also study Python", "Also studies Python"),
            ("I watch films", "Watches films"),
            ("My name is Ana", "Name is Ana"),
            ("The user works as a nurse", "Works as a nurse"),
            ("User's sister is Ioana", "Sister is Ioana"),
            ("Works at a bank", "Works at a bank"),
            ("Is learning Rust; I think it's hard", "Is learning Rust; I think it's hard"),
        ]
        for raw, expected in cases:
            self.assertEqual(compact.tidy_fact(raw), expected)

    def test_estimate_is_pessimistic(self):
        self.assertEqual(compact.estimate_tokens("abcdef", 3.0), 2)
        self.assertEqual(compact.estimate_tokens("ăîș", 3.0), 5)   # 3 x 1.5, rounded up


# --------------------------------------------------------------------------

HOLD_LOCK = (
    "import fcntl, os, sys, time\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "sys.stdout.write('locked\\n'); sys.stdout.flush()\n"
    "time.sleep(60)\n"
)


class TestSchedulingAndSafety(Base):

    def test_fresh_chat_skips_the_whole_run(self):
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)), CHAT_A.format(date=day(-1)), 120)
        self.write_chat("{}_0930.md".format(day(0)), CHAT_B.format(date=day(0)), 3)
        before = self.files()
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(server.requests, [])
        self.assertIn("skipped: {}_0930.md changed 3 min ago".format(day(0)), self.output)
        self.assertEqual(self.files(), before)

    def test_lock_blocks_a_second_run_and_a_crashed_run_does_not(self):
        self.standard_setup()
        lock = os.path.join(self.memory, ".compact.lock")
        holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, lock],
                                  stdout=subprocess.PIPE)
        try:
            self.assertEqual(holder.stdout.readline().strip(), b"locked")
            before = self.files()
            with fake.MockLlama() as server:
                self.assertEqual(self.run_compact(server), 0, self.output)
                self.assertEqual(server.requests, [])
            self.assertIn("skipped: another compaction is running", self.output)
            self.assertEqual(self.files(), before)
        finally:
            holder.kill()            # SIGKILL: a crashed run, lock file left behind
            holder.wait()
            holder.stdout.close()
        self.assertTrue(os.path.exists(lock))
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        self.assertEqual(os.listdir(self.chats), [])

    def test_leftover_lock_file_from_a_dead_process_does_not_block(self):
        self.standard_setup()
        self.write(os.path.join(self.memory, ".compact.lock"),
                   "pid 999999 started 2020-01-01 03:00:00\n")
        with fake.MockLlama() as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        self.assertEqual(os.listdir(self.chats), [])

    def test_user_starts_chatting_during_the_run(self):
        self.standard_setup()
        self.init_repo()
        chat = os.path.join(self.chats, "{}_2105.md".format(day(-1)))

        def user_types(kind, index):
            if kind == "extract" and index == 0:
                with open(chat, "a") as f:
                    f.write("\n## User\nOne more question\n")
        with fake.MockLlama(on_request=user_types) as server:
            before_core, head = self.core_bytes(), self.head()
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(len(server.requests), 1)
        self.assertIn("someone is chatting", self.output)
        self.assertEqual(self.core_bytes(), before_core)
        self.assertEqual(self.head(), head)
        self.assertEqual(len(os.listdir(self.chats)), 2)

    def test_transcript_changed_during_the_last_call_is_not_archived(self):
        self.standard_setup()
        chat_b = os.path.join(self.chats, "{}_0930.md".format(day(0)))

        def user_types(kind, index):
            if kind == "merge":
                with open(chat_b, "a") as f:
                    f.write("\n## User\nI'm back\n")
        with fake.MockLlama(on_request=user_types) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        self.assertEqual(os.listdir(self.chats), ["{}_0930.md".format(day(0))])
        self.assertEqual(os.listdir(self.archive), ["{}_2105.md".format(day(-1))])
        self.assertIn("changed during the run; left in chats/", self.output)

    def test_remembered_line_added_during_the_run_is_kept(self):
        self.standard_setup()

        def app_remembers(kind, index):
            if kind == "extract" and index == 0:
                text = self.read_core()
                text = text.replace("## About me\n", "- Sister is called Ioana\n## About me\n")
                self.write(self.core, text)
        with fake.MockLlama(on_request=app_remembers) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        text = self.core_bytes().decode("utf-8")
        self.assertIn("ține minte)\n- Sister is called Ioana\n## About me\n", text)
        self.assertIn("- Prefers answers with bullet points", text)
        self.assertIn("keeping those changes", self.output)

    def test_learned_section_edited_during_the_run_aborts(self):
        self.standard_setup()
        self.init_repo()
        head = self.head()

        def user_edits(kind, index):
            if kind == "extract" and index == 0:
                text = self.read_core()
                self.write(self.core, text.replace("- Has a dog called Rex\n", ""))
        with fake.MockLlama(on_request=user_edits) as server:
            self.assertEqual(self.run_compact(server), 1, self.output)
        self.assertIn("core.md was edited during the run", self.output)
        self.assertNotIn("Rex", self.core_bytes().decode("utf-8"))     # the user's edit wins
        self.assertNotIn("bullet points", self.core_bytes().decode("utf-8"))
        self.assertEqual(len(os.listdir(self.chats)), 2)
        self.assertEqual(self.head(), head)


class TestCommandLine(Base):

    def test_runs_as_a_script(self):
        self.standard_setup()
        with fake.MockLlama() as server:
            env = dict(os.environ, **self.env)
            env["LLAMA_URL"] = server.url
            p = subprocess.Popen([sys.executable, os.path.join(APP, "compact.py")], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertIn(b"done: 2 transcript(s) processed", out)
        self.assertEqual(err, b"")

    def test_ascii_only_stdout_like_systemd_on_python_36(self):
        self.write_core()
        self.write_chat("{}_2105.md".format(day(-1)),
                        "## User\nMy name is Ștefan and I live in Iași.\n\n## Assistant\nSalut!\n")
        with fake.MockLlama() as server:
            env = {k: v for k, v in os.environ.items()
                   if k not in ("PYTHONIOENCODING", "PYTHONUTF8", "LANG", "LC_CTYPE")}
            env.update(self.env)
            env.update({"LLAMA_URL": server.url, "LC_ALL": "C", "LANG": "C"})
            p = subprocess.Popen([sys.executable, os.path.join(APP, "compact.py"), "--verbose"],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertEqual(err, b"")
        self.assertIn("- Name is Ștefan and I live in Iași\n", self.read_core())
        logged = out.decode("utf-8")
        # Python 3.6 + C locale: ASCII stdout, so the log escapes; newer: UTF-8.
        self.assertTrue("new fact: [{}] Name is Ștefan".format(day(-1)) in logged
                        or "Name is \\u0218tefan" in logged, logged)

    def test_bad_setting_exits_2(self):
        code = self.run_compact(url="http://127.0.0.1:1", env={"NANO_CORE_WORD_LIMIT": "lots"})
        self.assertEqual(code, 2)
        self.assertIn("bad value for NANO_CORE_WORD_LIMIT", self.output)


if __name__ == "__main__":
    unittest.main()
