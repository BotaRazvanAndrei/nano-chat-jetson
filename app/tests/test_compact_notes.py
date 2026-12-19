# -*- coding: utf-8 -*-
"""compact.py writing per-chat notes (memory/notes/, memory/index.md) and the recall index.

Run from app/:  python3 -m unittest discover -s tests -p "test_compact*.py" -v
Works on Python 3.6 (the Jetson) and newer. Needs git. Leaves nothing running.
The failure paths (dry run, git commit failing) are covered in test_compact.py: they
check that no file under memory/ changed, notes included.
"""

import io
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import recall  # noqa: E402
import mock_llama_compact as fake  # noqa: E402
from test_compact import Base, CHAT_A, CHAT_B, day  # noqa: E402


def structured(kind, user, index, mock, facts=None):
    """A model that follows the note prompt: TITLE / SUMMARY / FACTS / TOPICS."""
    if kind != "extract":
        return fake.good(kind, user, index, mock)
    facts = fake.good_extract(user) if facts is None else facts
    if "half marathon" in user:
        title = "Half Marathon Food In Tokyo"          # Tokyo is not in the chat: dropped
        summary = ["- Asked what to eat before a long run",
                   "- Oatmeal or a banana about two hours before"]
        topics = "half marathon, oatmeal, banana, Narnia"
    elif "Pisu" in user:
        title = "Toys for Pisu"
        summary = ["- Asked for toy ideas for the cat Pisu"]
        topics = "cat, Pisu, toys"
    else:
        title, summary, topics = "Chat", ["- Small talk"], "chat"
    return {"content": "TITLE: {}\nSUMMARY:\n{}\nFACTS:\n{}\nTOPICS: {}".format(
        title, "\n".join(summary), facts, topics)}


def no_new_facts(kind, user, index, mock):
    return structured(kind, user, index, mock, facts="NONE")


class TestNotes(Base):

    def note(self, stem):
        path = os.path.join(self.memory, "notes", stem + ".md")
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        return text, recall.parse_note(text)

    def test_notes_from_the_same_pass_committed_with_core(self):
        self.standard_setup()
        a, b = "{}_2105".format(day(-1)), "{}_0930".format(day(0))
        with fake.MockLlama(structured) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            # one reading pass: no extra model calls for the notes
            self.assertEqual(len(server.of_kind("extract")), 2)
            self.assertIn("TITLE:", server.of_kind("extract")[0].system)
        text, n = self.note(a)
        # the model's title had a place the chat lacks: the title comes from the chat
        self.assertEqual(n["title"], "What should I eat before a long run")
        self.assertEqual(n["summary"], ["Asked what to eat before a long run",
                                        "Oatmeal or a banana about two hours before"])
        self.assertIn("Is training for a half marathon in April", n["facts"])
        self.assertIn("half marathon", n["topics"])
        self.assertNotIn("Narnia", n["topics"])
        self.assertEqual(n["source"], "qwen3.5-2b-text")
        self.assertEqual(n["date"], day(-1))
        _, nb = self.note(b)
        self.assertEqual(nb["title"], "Toys for Pisu")
        self.assertNotIn("Ioana", self.note(b)[0])         # "remember that ..." turn left out
        # index.md: newest first
        with io.open(os.path.join(self.memory, "index.md"), encoding="utf-8") as f:
            idx = f.read()
        self.assertLess(idx.index("[[" + b + "]]"), idx.index("[[" + a + "]]"))
        # one commit with core.md; the recall index is not in git
        self.assertEqual(sorted(self.git("show", "--name-only", "--format=", "HEAD").split()),
                         sorted(["core.md", "index.md", "notes/{}.md".format(a),
                                 "notes/{}.md".format(b)]))
        self.assertIn("Notes: 2", self.git("log", "-1", "--format=%B"))
        self.assertTrue(os.path.isfile(os.path.join(self.memory, "recall.sqlite")))
        self.assertNotIn("recall.sqlite", self.git("ls-files"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        # the chat app finds the archived chat through its note
        r = recall.search(self.memory, "what did we talk about the half marathon?")
        self.assertEqual(r["sources"][0]["id"], "archive/" + a)
        self.assertIn("- Asked what to eat before a long run", r["block"])

    def test_read_model_reads_and_the_main_model_merges(self):
        self.standard_setup()
        with fake.MockLlama(structured) as server:
            code = self.run_compact(server, env={"NANO_COMPACT_READ_MODEL": "qwen3.5-0.8b"})
            self.assertEqual(code, 0, self.output)
            self.assertEqual(set(r.body["model"] for r in server.of_kind("extract")),
                             {"qwen3.5-0.8b"})
            self.assertEqual(set(r.body["model"] for r in server.of_kind("merge")),
                             {"qwen3.5-2b-text"})
        self.assertEqual(self.note("{}_0930".format(day(0)))[1]["source"], "qwen3.5-0.8b")

    def test_notes_only_commit_when_core_does_not_change(self):
        self.standard_setup()
        old = self.core_bytes()
        with fake.MockLlama(no_new_facts) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
            self.assertEqual(server.of_kind("merge"), [])
        self.assertEqual(self.core_bytes(), old)
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "Notes for 2 chat(s)")
        self.assertEqual(sorted(self.git("show", "--name-only", "--format=", "HEAD").split()),
                         sorted(["index.md", "notes/{}_2105.md".format(day(-1)),
                                 "notes/{}_0930.md".format(day(0))]))
        self.assertEqual(os.listdir(self.chats), [])

    def test_plain_bullet_answer_gives_a_note_from_the_transcript(self):
        self.standard_setup()
        with fake.MockLlama() as server:        # answers the old way: facts only
            self.assertEqual(self.run_compact(server), 0, self.output)
        _, n = self.note("{}_2105".format(day(-1)))
        self.assertEqual(n["source"], "fallback")
        self.assertEqual(n["title"], "What should I eat before a long run")
        self.assertTrue(n["summary"][0].startswith("Asked: "))
        self.assertIn("Is training for a half marathon in April", n["facts"])

    def test_forget_in_a_later_chat_reaches_the_note(self):
        self.write_core()
        self.write_chat("{}_0930.md".format(day(-1)), CHAT_B.format(date=day(-1)))
        self.write_chat("{}_1000.md".format(day(0)),
                        "## User\nforget Pisu\n\n## Assistant\nDone.\n\n"
                        "## User\nI'm learning to bake bread.\n\n## Assistant\nFun!\n")
        with fake.MockLlama(structured) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        text, n = self.note("{}_0930".format(day(-1)))
        self.assertNotIn("Pisu", text)
        self.assertNotIn("Pisu", self.read_core())
        self.assertTrue(n["summary"])
        # the forget is in the index too: the old chat is not quoted any more
        r = recall.search(self.memory, "what did we talk about Pisu?",
                          exclude=["archive/{}_1000".format(day(0))])
        self.assertEqual(r["sources"], [])

    def test_archive_clash_names_the_note_after_the_archived_file(self):
        self.standard_setup()
        name = "{}_2105".format(day(-1))
        os.makedirs(self.archive)
        self.write(os.path.join(self.archive, name + ".md"),
                   CHAT_A.format(date=day(-1)).replace("half marathon", "triathlon"))
        with fake.MockLlama(structured) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        self.assertTrue(os.path.isfile(os.path.join(self.archive, name + "-2.md")))
        _, new = self.note(name + "-2")
        self.assertNotEqual(new["source"], "fallback")
        _, old = self.note(name)           # the older archived chat got a fallback note
        self.assertEqual(old["source"], "fallback")
        self.assertIn("triathlon", " ".join(old["summary"]))
        self.assertIn("1 archived chat(s) get a note", self.output)
        r = recall.search(self.memory, "what did we talk about the half marathon?")
        self.assertEqual(r["sources"][0]["id"], "archive/" + name + "-2")

    def test_related_chats_are_linked(self):
        self.write_core()
        os.makedirs(self.archive)
        old = "{}_0800".format(day(-5))
        self.write(os.path.join(self.archive, old + ".md"),
                   "# Chat {} 08:00\nmodel: x\n\n## User\nMy half marathon training plan for "
                   "April?\n\n## Assistant\nRun four times a week.\n".format(day(-5)))
        self.write_chat("{}_2105.md".format(day(-1)), CHAT_A.format(date=day(-1)))
        with fake.MockLlama(structured) as server:
            self.assertEqual(self.run_compact(server), 0, self.output)
        text, n = self.note("{}_2105".format(day(-1)))
        self.assertEqual(n["related"], [old])
        self.assertIn("related: [[{}]]".format(old), text)

    def test_notes_can_be_turned_off(self):
        self.standard_setup()
        with fake.MockLlama() as server:
            code = self.run_compact(server, env={"NANO_COMPACT_NOTES": "0"})
            self.assertEqual(code, 0, self.output)
            self.assertNotIn("TITLE:", server.of_kind("extract")[0].system)
        self.assertFalse(os.path.exists(os.path.join(self.memory, "notes")))
        self.assertFalse(os.path.exists(os.path.join(self.memory, "index.md")))


if __name__ == "__main__":
    unittest.main()
