# -*- coding: utf-8 -*-
"""Tests for recall.py: memory across chats (notes, index.md, recall.sqlite, search).

Run from app/:  python3 -m unittest discover -s tests -p "test_recall*.py" -v
Works on Python 3.6 (the Jetson) and newer, on Linux and macOS. Standard library only.
"""

import datetime
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)

import recall  # noqa: E402

NOW = datetime.datetime(2026, 12, 18, 21, 0)      # a Friday


def transcript(day, hm, turns, model="qwen3.5-0.8b"):
    out = "# Chat %s %s:%s\nmodel: %s\n\n" % (day, hm[:2], hm[2:], model)
    for u, a in turns:
        out += "## User\n%s\n\n## Assistant\n%s\n\n" % (u, a)
    return out


DESK = [
    ("[photo] What do you think of my desk setup?",
     "Nice desk! The monitor sits a bit low. A monitor arm would bring the top edge to eye "
     "level, and a cable tray would hide the cables."),
    ("Which monitor arm fits a 27 inch screen?",
     "The Ergotron LX holds 27 inch monitors up to 11 kg and has a good range of motion. "
     "A cheaper option is the AmazonBasics arm."),
]
IKEA = [
    ("Make me an IKEA shopping list for my desk corner",
     "Here is a list: SKADIS pegboard, ALEX drawer unit, SIGNUM cable tray, FORSA lamp."),
    ("I bought the SKADIS pegboard and the cable tray",
     "Great choice! Mount the SKADIS above the desk so the cables stay hidden."),
]
RUN_RO = [
    (u"Ce să mănânc înainte de alergare? Mă antrenez pentru semimaratonul din aprilie.",
     u"Ovăz cu banană, cu două ore înainte de alergare. După alergare: proteine."),
]
PYTHON = [("How do I sort a list in Python?", "Use sorted(items) or items.sort().")]


class Base(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nano-recall-test-")
        self.mem = os.path.join(self.tmp, "memory")
        os.makedirs(os.path.join(self.mem, "chats"))
        os.makedirs(os.path.join(self.mem, "archive"))
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, msg):
        self.logs.append(msg)

    def put(self, where, stem, turns, model="qwen3.5-0.8b"):
        path = os.path.join(self.mem, where, stem + ".md")
        if not os.path.isdir(os.path.dirname(path)):
            os.makedirs(os.path.dirname(path))
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(transcript(stem[:10], stem[11:15], turns, model))
        return path

    def note(self, stem, turns, **kw):
        path = os.path.join(self.mem, "archive", stem + ".md")
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        n = recall.compose_note(stem, text, **kw)
        recall.write_note(self.mem, n)
        return n

    def corpus(self, notes=True):
        """Three archived chats (two with notes), the current chat in chats/."""
        self.put("archive", "2026-12-16_2105", DESK)
        self.put("archive", "2026-12-12_1000", IKEA)
        self.put("archive", "2026-12-10_0900", RUN_RO)
        self.put("chats", "2026-12-18_2050", PYTHON)
        if notes:
            self.note("2026-12-16_2105", DESK, title="Desk photo and monitor arm",
                      summary=["Owner sent a desk photo; the monitor sits too low",
                               "Nano suggested the Ergotron LX arm for the 27 inch screen"],
                      facts=["Has a 27 inch monitor"],
                      topics=["desk", "monitor arm", "Ergotron"], source="qwen3.5-2b-text")
            self.note("2026-12-12_1000", IKEA, title="IKEA list for the desk corner",
                      summary=["Shopping list: SKADIS pegboard, ALEX drawers, SIGNUM cable tray",
                               "Owner bought the SKADIS pegboard and the cable tray"],
                      topics=["IKEA", "SKADIS", "desk", "cable tray"], source="qwen3.5-2b-text")
            recall.write_index_md(self.mem)

    def search(self, text, **kw):
        kw.setdefault("now", NOW)
        kw.setdefault("exclude", ["chats/2026-12-18_2050"])
        return recall.search(self.mem, text, **kw)


# --------------------------------------------------------------------------

class TestText(unittest.TestCase):

    def test_fold_and_tokens(self):
        self.assertEqual(recall.fold(u"Îți amintești? ȘȚ ăâî"), "iti amintesti? st aai")
        self.assertEqual(recall.est_tokens(""), 1)
        self.assertGreaterEqual(recall.est_tokens("x" * 320), 100)

    def test_query_terms_drop_phrases_stopwords_and_time(self):
        def terms(t):
            d = recall.detect(t)
            th = recall.parse_time(t, NOW)
            spans = (d["spans"] if d else []) + (th["spans"] if th else [])
            return recall.query_terms(t, spans)
        self.assertEqual(terms("What did we talk about the monitor arm yesterday?"), ["monitor", "arm"])
        self.assertEqual(terms(u"ce am vorbit despre alergare data trecută?"), ["alergare"])
        self.assertEqual(terms("What was the name of the book we discussed?"), ["name", "book"])
        self.assertEqual(terms("summarize our previous conversation"), [])
        self.assertLessEqual(len(terms(" ".join("word%d" % i for i in range(30)))), recall.MAX_TERMS)

    def test_fts_terms_are_prefixes_and_quoted(self):
        self.assertIn('"monitor"*', recall.fts_term("monitor"))
        self.assertEqual(recall.fts_term("arm"), '"arm"')
        # long Romanian words lose their ending so inflections match
        self.assertIn('"semimarato"*', recall.fts_term("semimaratonul"))
        self.assertNotIn('""', recall.fts_term('a"b'))


class TestChunks(unittest.TestCase):

    def test_long_turns_are_split_and_nothing_is_lost(self):
        self.assertEqual(recall.chunk_turn("short?", "short answer"), [("short?", "short answer")])
        for n in (150, 185, 250, 245, 400, 2000):
            ans = " ".join("a%d" % i for i in range(n))
            rows = recall.chunk_turn("What about this?", ans)
            self.assertEqual(rows[0][0], "What about this?")
            got = " ".join(a for _, a in rows).split()
            if len(rows) < recall.MAX_PARTS:
                self.assertEqual(got, ans.split(), n)
            self.assertTrue(all(len(a.split()) <= recall.CHUNK_WORDS * 4 // 3 + 1 for _, a in rows))
        long_q = " ".join("q%d" % i for i in range(200))
        rows = recall.chunk_turn(long_q, "fine")
        self.assertEqual(" ".join(q for q, _ in rows if q).split(), long_q.split())
        self.assertEqual(rows[-1], ("", "fine"))


class TestDetect(unittest.TestCase):
    POSITIVE = [
        "What did we talk about the monitor arm?",
        "did we ever discuss my running plan?",
        "Remember when we talked about the desk?",
        "in the other chat you said the Ergotron fits",
        "last time what did we decide about the trip?",
        "can you remind me what we decided about the trip?",
        "What was the name of the book we discussed?",
        "Do you remember the IKEA list?",
        u"ce am vorbit despre alergare?",
        u"îți amintești ce am discutat ieri?",
        u"mai ții minte ce mi-ai zis de alergare?",
        u"data trecută mi-ai recomandat un braț pentru monitor",
        u"în alt chat am vorbit despre birou",
        u"ultima dată ce am stabilit?",
    ]
    NEGATIVE = [
        "how do I bake bread?",
        "remember that my sister is called Ioana",
        "forget my cat",
        "what did you say?",
        "I chat with friends a lot",
        "Tell me about the history of Rome",
        "What's the weather like?",
        "Can we chat about cooking?",
        u"ce faci?",
        u"ține minte că sora mea e Ioana",
        u"explică-mi cum funcționează un monitor",
    ]

    def test_positive(self):
        for t in self.POSITIVE:
            self.assertIsNotNone(recall.detect(t), t)
            r = recall.search(tempfile.gettempdir() + "/no-such-memory-dir", t, now=NOW)
            self.assertFalse(r["triggered"])      # no memory folder: nothing to do

    def test_negative(self):
        for t in self.NEGATIVE:
            self.assertIsNone(recall.detect(t), t)

    def test_recency(self):
        self.assertTrue(recall.detect("what did we decide last time?")["recency"])
        self.assertTrue(recall.detect(u"ce am stabilit data trecută?")["recency"])
        self.assertFalse(recall.detect("what did we talk about the desk?")["recency"])

    def test_weak_phrases_need_words_missing_from_this_chat(self):
        t = "you said the Ergotron fits, right?"
        self.assertIsNotNone(recall.detect(t))
        self.assertEqual(recall.detect(t)["strength"], "weak")
        self.assertIsNone(recall.detect(t, history=[("which arm?", "The Ergotron LX fits.")]))
        self.assertIsNotNone(recall.detect(t, history=[("hi", "Hello!")]))
        self.assertIsNone(recall.detect("what did you say?", history=[]))


class TestTime(unittest.TestCase):
    def check(self, text, start, end):
        th = recall.parse_time(text, NOW)
        self.assertIsNotNone(th, text)
        self.assertEqual((th["start"].isoformat(), th["end"].isoformat()), (start, end), text)

    def test_hints(self):
        self.check("what did we talk about yesterday?", "2026-12-17", "2026-12-17")
        self.check(u"ce am vorbit ieri?", "2026-12-17", "2026-12-17")
        self.check(u"alaltăieri", "2026-12-16", "2026-12-16")
        self.check("last night", "2026-12-17", "2026-12-18")
        self.check(u"aseară", "2026-12-17", "2026-12-18")
        self.check("earlier today", "2026-12-18", "2026-12-18")
        self.check("last week", "2026-12-07", "2026-12-13")
        self.check(u"săptămâna trecută", "2026-12-07", "2026-12-13")
        self.check("this week", "2026-12-14", "2026-12-18")
        self.check("on 16 dec", "2026-12-16", "2026-12-16")
        self.check("december 12", "2026-12-12", "2026-12-12")
        self.check("2026-11-03", "2026-11-03", "2026-11-03")
        self.check("3.11.2026", "2026-11-03", "2026-11-03")
        self.check("last month", "2026-11-01", "2026-11-30")
        self.check("in march", "2026-03-01", "2026-03-31")
        self.check("last year", "2025-01-01", "2025-12-31")
        self.check("on wednesday", "2026-12-16", "2026-12-16")
        self.check(u"miercuri", "2026-12-16", "2026-12-16")
        self.check("last weekend", "2026-12-12", "2026-12-13")
        th = recall.parse_time("3 days ago", NOW)
        self.assertTrue(th["start"] <= datetime.date(2026, 12, 15) <= th["end"])
        th = recall.parse_time(u"acum două săptămâni", NOW)
        self.assertTrue(th["start"] <= datetime.date(2026, 12, 4) <= th["end"])

    def test_no_hint(self):
        for t in ["what did we talk about the desk?", "may I ask something", u"luni de zile",
                  "I worked 24/7", "the year of the dragon"]:
            self.assertIsNone(recall.parse_time(t, NOW), t)

    def test_never_in_the_future(self):
        th = recall.parse_time("this month", NOW)
        self.assertEqual(th["end"], NOW.date())


# --------------------------------------------------------------------------

class TestNotes(Base):

    def test_render_parse_roundtrip(self):
        n = {"id": "2026-12-16_2105", "date": "2026-12-16", "title": "Desk photo", "model": "m",
             "topics": ["desk", "monitor arm"], "related": ["2026-12-12_1000"],
             "summary": ["Sent a desk photo", "Got an arm suggestion"], "facts": ["Has a desk"],
             "source": "qwen3.5-2b-text"}
        text = recall.render_note(n)
        self.assertIn("related: [[2026-12-12_1000]]", text)
        back = recall.parse_note(text)
        for k in n:
            self.assertEqual(back[k], n[k], k)
        # hand-edited, sloppy note still reads
        sloppy = "# whatever\ntitle:  My title \n\n## summary\n* one\n- two\n## Facts\n- f\n"
        p = recall.parse_note(sloppy, "2026-01-02_0304")
        self.assertEqual((p["title"], p["summary"], p["facts"], p["id"]),
                         ("My title", ["one", "two"], ["f"], "2026-01-02_0304"))

    def test_fallback_note(self):
        text = transcript("2026-12-16", "2105", [
            ("Hi! I'm training for a half marathon in April. What should I eat before long runs?",
             "Oats with banana two hours before. During runs over 90 minutes take a gel."),
            ("remember that I run on Sundays", "OK."),
            ("And after the run?", "Protein and carbs within an hour.")])
        n = recall.compose_note("2026-12-16_2105", text)
        self.assertEqual(n["title"], "What should I eat before long runs")
        self.assertEqual(n["source"], "fallback")
        self.assertEqual(n["date"], "2026-12-16")
        self.assertTrue(n["summary"][0].startswith("Asked: "))
        self.assertFalse(any("Sundays" in s for s in n["summary"]))   # commands are not notes
        self.assertIn("half marathon", n["topics"])
        greet = recall.compose_note("x", transcript("2026-12-16", "2105", [("hello", "Hi!"),
                                                                           ("sort a list?", "sorted()")]))
        self.assertEqual(greet["summary"], ["Asked: sort a list?"])

    def test_note_is_short_and_forget_applies(self):
        long_lines = ["line %d about the desk " % i + "word " * 25 for i in range(6)]
        n = recall.compose_note("2026-12-16_2105", transcript("2026-12-16", "2105", DESK),
                                title="Desk", summary=long_lines, facts=["Has a cat called Pisu"],
                                topics=["desk", "Pisu"], source="m", forgets=["my cat"])
        self.assertLessEqual(recall._words(n["summary"] + n["facts"]), recall.NOTE_MAX_WORDS)
        self.assertEqual(n["facts"], [])
        self.assertEqual(n["source"], "m")

    def test_index_md_and_related(self):
        self.corpus()
        n = self.note("2026-12-10_0900", RUN_RO)
        a = recall.load_notes(self.mem)
        self.assertEqual(len(a), 3)
        desk = [x for x in a if x["id"] == "2026-12-16_2105"][0]
        self.assertEqual(recall.find_related(desk, a), ["2026-12-12_1000"])
        self.assertEqual(recall.find_related(n, a), [])
        self.assertTrue(recall.write_index_md(self.mem))
        self.assertFalse(recall.write_index_md(self.mem))     # unchanged: not rewritten
        with io.open(os.path.join(self.mem, "index.md"), encoding="utf-8") as f:
            idx = f.read()
        lines = [l for l in idx.splitlines() if l.startswith("- ")]
        self.assertEqual([l.split(" ")[1] for l in lines], ["2026-12-16", "2026-12-12", "2026-12-10"])
        self.assertIn("## December 2026", idx)
        self.assertIn(u"- 2026-12-16 \u2014 Desk photo and monitor arm \u2014 desk, monitor arm, "
                      u"Ergotron", idx)
        self.assertIn("[[2026-12-12_1000]]", idx)

    def test_list_and_read_notes_for_the_page(self):
        self.corpus()
        items = recall.list_notes(self.mem, now=NOW)
        self.assertEqual([i["chat"] for i in items], ["2026-12-16_2105", "2026-12-12_1000"])
        first = items[0]
        self.assertEqual(first["id"], "archive/2026-12-16_2105")
        self.assertEqual(first["when"], "Wed 16 Dec")
        self.assertEqual(first["title"], "Desk photo and monitor arm")
        self.assertTrue(first["summary"])
        note = recall.read_note(self.mem, "2026-12-16_2105")
        self.assertEqual(note["chat_id"], "archive/2026-12-16_2105")
        self.assertIn("## Summary", note["text"])

    def test_backfill_notes(self):
        self.corpus(notes=False)
        made = recall.backfill_notes(self.mem)
        self.assertEqual(sorted(made), ["2026-12-10_0900", "2026-12-12_1000", "2026-12-16_2105"])
        self.assertEqual(recall.backfill_notes(self.mem), [])
        self.assertTrue(os.path.isfile(os.path.join(self.mem, "index.md")))


# --------------------------------------------------------------------------

class TestSearch(Base):

    def test_ordinary_message_does_nothing(self):
        self.corpus()
        r = self.search("how do I bake bread?")
        self.assertFalse(r["triggered"])
        self.assertEqual((r["block"], r["sources"]), ("", []))
        # and never creates the index
        self.assertFalse(os.path.exists(os.path.join(self.mem, recall.DB_NAME)))

    def test_cross_chat_answer_combines_two_chats(self):
        self.corpus()
        r = self.search("What did we talk about my desk and the cable tray in the other chats?")
        self.assertTrue(r["triggered"])
        self.assertEqual(r["reason"], "phrase")
        chats = [s["chat"] for s in r["sources"]]
        self.assertEqual(sorted(chats), ["2026-12-12_1000", "2026-12-16_2105"])
        self.assertIn(u'[Chat "Desk photo and monitor arm" \u00b7 Wed 16 Dec]', r["block"])
        self.assertIn(u'[Chat "IKEA list for the desk corner" \u00b7 Sat 12 Dec]', r["block"])
        self.assertIn("combine them and name the chat", r["block"])
        self.assertLessEqual(recall.est_tokens(r["block"]), recall.BUDGET_TOKENS)
        self.assertEqual(r["tokens"], recall.est_tokens(r["block"]))
        self.assertEqual(r["searched"], 3)          # the current chat is not searched
        self.assertEqual(r["found"], 2)
        for s in r["sources"]:
            self.assertEqual(set(s), {"id", "chat", "title", "date", "when", "snippet", "note",
                                      "archived"})
            self.assertTrue(s["id"].startswith("archive/"))
            self.assertTrue(s["archived"] and s["note"] and s["snippet"])

    def test_notes_rank_and_are_quoted(self):
        self.corpus()
        r = self.search("do you remember which monitor arm you suggested?")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-16_2105")
        self.assertIn("Ergotron", r["block"])
        self.assertIn("- Nano suggested the Ergotron LX arm", r["block"])

    def test_one_chat_quotes_its_whole_note(self):
        # "what did we decide": the decision is a fact line that doesn't repeat the words
        # asked about; with a single chat quoted there is room for the whole note
        self.corpus()
        self.note("2026-12-16_2105", DESK, title="Desk photo and monitor arm",
                  summary=["Owner sent a desk photo; the monitor sits too low",
                           "Nano suggested a monitor arm for the 27 inch screen"],
                  facts=["Picked the Ergotron LX (about 190 euro)", "Ordered it on Friday"],
                  topics=["desk", "monitor arm"], source="qwen3.5-2b-text")
        recall.sync(self.mem)
        r = self.search("what did we decide about the monitor for my desk?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-16_2105"])
        self.assertIn("- Picked the Ergotron LX (about 190 euro)", r["block"])
        self.assertIn("- Ordered it on Friday", r["block"])
        self.assertLessEqual(recall.est_tokens(r["block"]), recall.BUDGET_TOKENS)

    def test_month_that_names_the_topic_is_not_a_label(self):
        # "the desk for April": no desk chat is from April, so it's not when we talked
        self.corpus()
        r = self.search("do you remember the monitor arm for the desk I want by April?")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-16_2105")
        self.assertIsNone(r["time"])
        self.assertNotIn("(April", r["block"])
        r = self.search("what did we talk about the desk on wednesday?")     # still a time
        self.assertEqual(r["time"]["label"], "on wednesday")

    def test_questions_about_earlier_chats_are_not_topics(self):
        # asking twice must find the chat with the answer, not the chat that asked first
        self.corpus()
        ask = [("What did we talk about the monitor arm in the other chat?",
                "In the desk chat you asked about a monitor arm.")]
        self.put("chats", "2026-12-18_1000", ask)
        r = self.search("what did we say about the monitor arm last time?")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-16_2105")
        self.assertNotIn("2026-12-18_1000", [s["chat"] for s in r["sources"]])
        with recall.open_index(self.mem) as conn:
            n = conn.execute("SELECT n FROM chats WHERE chat = '2026-12-18_1000'").fetchone()[0]
            title = conn.execute("SELECT title FROM docs WHERE rowid = ?", (n * recall.SPAN,)).fetchone()[0]
            turns = conn.execute("SELECT count(*) FROM docs WHERE rowid > ? AND rowid < ?",
                                 (n * recall.SPAN, (n + 1) * recall.SPAN)).fetchone()[0]
            shown = conn.execute("SELECT title FROM chats WHERE chat = '2026-12-18_1000'").fetchone()[0]
        self.assertEqual((title, turns), ("", 0))       # not searchable by its question or answer
        self.assertTrue(shown.startswith("What did we talk about"))   # still named on the page
        # its fallback note doesn't turn the question into topics either
        os.rename(os.path.join(self.mem, "chats", "2026-12-18_1000.md"),
                  os.path.join(self.mem, "archive", "2026-12-18_1000.md"))
        n = self.note("2026-12-18_1000", ask)
        self.assertEqual((n["title"], n["summary"], n["topics"]),
                         ("Looked up earlier chats", ["Asked about earlier chats."], []))
        self.assertTrue(recall.recall_question("do you remember the desk chat?"))
        self.assertFalse(recall.recall_question("Which monitor arm fits a 27 inch screen?"))

    def test_transcripts_without_notes_are_searched(self):
        self.corpus()
        r = self.search(u"ce am vorbit despre alergare?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-10_0900"])
        self.assertIn(u"Ovăz cu banană", r["block"])
        self.assertFalse(r["sources"][0]["note"])
        # without diacritics, and an inflected form
        r = self.search("ce am vorbit despre semimaraton?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-10_0900"])

    def test_current_chat_is_excluded(self):
        self.corpus()
        r = self.search("what did we talk about sorting in python?")
        self.assertEqual(r["sources"], [])
        r = self.search("what did we talk about sorting in python?", exclude=[])
        self.assertEqual([s["id"] for s in r["sources"]], ["chats/2026-12-18_2050"])
        self.assertFalse(r["sources"][0]["archived"])

    def test_nothing_found_says_so(self):
        self.corpus()
        r = self.search("what did we talk about quantum gravity?")
        self.assertTrue(r["triggered"])
        self.assertEqual(r["sources"], [])
        self.assertIn('none of the 3 earlier chats is about "quantum, gravity"', r["block"])
        self.assertIn(u'Reply exactly: "I couldn\'t find an earlier chat about \u201cquantum gravity\u201d. '
                      u'Ask me again with another word from that chat, or the day we talked.")', r["block"])
        empty = tempfile.mkdtemp(dir=self.tmp)
        r = recall.search(empty, "what did we talk about the desk?", now=NOW)
        self.assertIn('none saved yet. Reply exactly: "I don\'t have any earlier chats saved yet."', r["block"])

    def test_time_hint_filters(self):
        self.corpus()
        r = self.search("what did we discuss last week?")
        self.assertEqual(r["time"]["label"], "last week")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-12_1000", "2026-12-10_0900"])
        r = self.search("what did we talk about the desk on wednesday?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-16_2105"])
        r = self.search("what did we talk about yesterday?")
        self.assertEqual(r["sources"], [])
        self.assertIn("none from yesterday", r["block"])

    def test_last_time_means_the_newest_match(self):
        self.corpus()
        r = self.search("last time, what did we decide about the desk?")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-16_2105")
        r = self.search("summarize our previous conversation")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-16_2105"])

    # The owner's first real test: "whats happening in the last session?" gave terms
    # ['happening'] and "nothing found", and "what did we talk about last time?" picked the
    # chat that had just asked that (nothing of its own to quote) and said "none from then".
    RECENCY_QUESTIONS = [
        "whats happening in the last session?", "what happened in the last chat?",
        "what did we talk about last time?", "recap my last chat", "What's going on in our previous conversation?",
        "tell me what we discussed in the latest session", u"ce am vorbit ultima dată?",
        u"ce s-a întâmplat în ultima conversație?", "rezumat ultima conversatie", "ce am discutat data trecuta?",
    ]

    def test_generic_verbs_are_never_search_terms(self):
        for t in self.RECENCY_QUESTIONS:
            self.assertEqual(recall.Query(t, now=NOW).terms, [], t)
            self.assertTrue(recall.Query(t, now=NOW).recency, t)
        self.assertEqual(recall.Query("what did we say about the monitor arm?", now=NOW).terms, ["monitor", "arm"])
        self.assertEqual(recall.Query(u"ce ai zis că s-a întâmplat cu laptopul?", now=NOW).terms, ["laptopul"])

    def last_chats(self):
        """corpus() + a live chat from this afternoon and a newer one that only asked
        about earlier chats (the model answered "No.")."""
        self.corpus()
        self.put("chats", "2026-12-18_1500", [
            (u"what’s the weather right now in porto?",
             "Chilly and dry in Porto: around 5°C by day, 0°C at night, no rain."),
            ("and tomorrow?", "Tomorrow stays dry, a bit warmer: up to 7°C.")])
        self.put("chats", "2026-12-18_1900", [("whats happening in the last session?", "No.")])

    def test_recency_questions_quote_the_last_chat(self):
        self.last_chats()
        for t in self.RECENCY_QUESTIONS:
            r = self.search(t)
            self.assertEqual((r["mode"], [s["chat"] for s in r["sources"]]), ("recent", ["2026-12-18_1500"]), t)
            self.assertIn("Notes from the most recent earlier chat:", r["block"], t)
            # a live chat has no note yet: its first message and how it went on
            self.assertIn(u"User: what’s the weather right now in porto?", r["block"], t)
            self.assertIn("up to 7°C", r["block"], t)
            self.assertLessEqual(r["tokens"], recall.BUDGET_TOKENS)

    def test_last_chat_skips_lookups_and_uses_notes(self):
        self.corpus()
        # newest: an archived chat that only asked about earlier chats, with its lookup note
        self.put("archive", "2026-12-17_1000", [("what did we talk about last time?", "The desk.")])
        n = self.note("2026-12-17_1000", [], title="The desk chat", summary=["Talked about the desk"],
                      source="qwen3.5-2b-text")
        self.assertEqual((n["title"], n["summary"], n["source"]),
                         (recall.LOOKUP_TITLE, [recall.LOOKUP_SUMMARY], "fallback"))
        r = self.search("what did we talk about last time?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-16_2105"])
        self.assertTrue(r["sources"][0]["note"])
        for line in ("- Owner sent a desk photo; the monitor sits too low",
                     "- Nano suggested the Ergotron LX arm for the 27 inch screen"):
            self.assertIn(line, r["block"])
        # its lookup note is not found by words either
        self.assertEqual(self.search("looked up", force=True)["sources"], [])

    def test_recap_of_a_long_live_chat_has_its_start_and_its_end(self):
        self.corpus()
        turns = [("Help me plan a birthday party for Ana", "Sure: guests, food, place.")]
        turns += [("Filler question %d about napkins" % i, "Filler answer %d." % i) for i in range(1, 5)]
        turns += [("So the party is on Saturday at the lake house", "Saturday at the lake house it is.")]
        self.put("chats", "2026-12-18_1500", turns)
        r = self.search("recap my last chat")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-18_1500"])
        self.assertIn("birthday party for Ana", r["block"])
        self.assertIn("lake house", r["block"])
        self.assertNotIn("Filler question 2", r["block"])

    def test_last_time_with_words_that_match_nothing_falls_back_to_the_last_chat(self):
        self.last_chats()
        r = self.search("what did we say about the movie last time?")
        self.assertEqual((r["mode"], r["terms"]), ("fallback", ["movie"]))
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-18_1500"])
        self.assertIn('No earlier chat is about "movie". Notes from the most recent earlier chat:', r["block"])
        self.assertIn(u'reply exactly: "I couldn\'t find an earlier chat about \u201cmovie\u201d.', r["block"])
        # without "last time", nothing about the movie is nothing
        r = self.search("what did we say about the movie?")
        self.assertEqual((r["mode"], r["sources"]), ("match", []))

    def test_nothing_found_gives_the_sentence_to_say(self):
        self.corpus()
        r = self.search(u"ce am vorbit despre gravitația cuantică?")
        self.assertIn(u'Reply exactly: "Nu am găsit nicio conversație anterioară despre \u201egravitatia cuantica\u201d. '
                      u'Întreabă-mă din nou', r["block"])
        r = self.search("what did we talk about on monday?")         # 14 Dec: no chat that day
        self.assertEqual((r["mode"], r["sources"]), ("recent", []))
        self.assertIn('none from Monday. Reply exactly: "I couldn\'t find a chat from Monday. Ask me again '
                      'with a word from that chat."', r["block"])
        # the Recall chip on an ordinary question: say it, then answer the question
        r = self.search("which telescope should I buy?", force=True)
        self.assertIn(u'Start your answer with "I couldn\'t find an earlier chat about \u201ctelescope buy\u201d."',
                      r["block"])
        self.assertIn("then answer as usual", r["block"])
        self.assertEqual(recall.lang_of(u"ce am vorbit ieri?"), "ro")
        self.assertEqual(recall.lang_of("what did we talk about yesterday?"), "en")

    def test_manual_toggle_searches_any_message(self):
        self.corpus()
        r = self.search("SKADIS pegboard", force=True)
        self.assertEqual(r["reason"], "manual")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-12_1000")

    def test_named_chat_triggers_without_a_phrase(self):
        self.corpus()
        recall.sync(self.mem)       # the title check only reads an existing index
        r = self.search("In the IKEA list for the desk corner chat, which lamp was it?")
        self.assertTrue(r["triggered"])
        self.assertEqual(r["reason"], "title")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-12_1000")
        self.assertFalse(self.search("give me a shopping list for groceries")["triggered"])
        # a model-written title, written out
        r = self.search("IKEA list for the desk corner: which lamp?")
        self.assertEqual(r["reason"], "title")
        # a title taken from the first message is not one: asking it again is a new question
        self.note("2026-12-10_0900", RUN_RO)
        recall.sync(self.mem)
        self.assertFalse(self.search(u"Ce să mănânc înainte de alergare?")["triggered"])

    def test_budget_is_respected(self):
        colours = "red green blue amber white black".split()
        vocab = ("brass chrome walnut maple linen paper glass steel oak birch cork felt slate "
                 "copper velvet marble bamboo rattan wicker cedar pine teak ash elm").split()
        for i in range(6):
            mine = vocab[i * 4:i * 4 + 4]       # each chat its own words, like real chats
            long_answer = " ".join("The %s desk lamp with a %s %s base is %s." % (
                colours[i], mine[k % 4], mine[(k + 1) % 4], mine[(k + 2) % 4]) for k in range(120))
            self.put("archive", "2026-12-0%d_1000" % (i + 1),
                     [("Tell me about %s desk lamps, part %d" % (colours[i], j), long_answer)
                      for j in range(4)])
        for budget in (120, 300, 600):
            r = self.search("what did we talk about desk lamps?", budget=budget)
            self.assertLessEqual(r["tokens"], budget)
            self.assertLessEqual(len(r["sources"]), recall.MAX_CHATS)
            self.assertTrue(r["sources"])
            if budget >= 300:
                self.assertEqual(len(r["sources"]), recall.MAX_CHATS)
        # with the chat app's own token estimate
        r = self.search("what did we talk about desk lamps?", est=lambda s: len(s) // 2 + 1)
        self.assertLessEqual(len(r["block"]) // 2 + 1, recall.BUDGET_TOKENS)

    def test_speed(self):
        words = ("desk monitor lamp garden tomato bread recipe python sort train marathon "
                 "budget invoice tax holiday flight hotel camera lens battery").split()
        for i in range(150):
            turns = [("Question %d about %s and %s?" % (j, words[(i + j) % 20], words[(i * 3 + j) % 20]),
                      " ".join(words[(i + j + k) % 20] for k in range(80))) for j in range(20)]
            d = datetime.date(2026, 12, 18) - datetime.timedelta(days=i)
            self.put("archive", "%s_1%03d" % (d.isoformat(), i), turns)
        t0 = time.time()
        recall.sync(self.mem)
        build = time.time() - t0
        times = []
        for q in ["what did we talk about the tomato garden?", "remember the camera lens?",
                  "what did we discuss last week about taxes?", u"ce am vorbit despre buget?"]:
            t0 = time.time()
            r = self.search(q)
            times.append(time.time() - t0)
            self.assertTrue(r["triggered"])
        sys.stderr.write("\n  [150 chats x 20 turns: build %.2f s, queries %s ms] " % (
            build, ", ".join("%.0f" % (t * 1000) for t in times)))
        self.assertLess(max(times), 1.0)


# --------------------------------------------------------------------------

class TestIndex(Base):

    def rows(self):
        conn = sqlite3.connect(os.path.join(self.mem, recall.DB_NAME))
        try:
            return (conn.execute("SELECT chat, loc, turns, note FROM chats ORDER BY chat").fetchall(),
                    conn.execute("SELECT count(*) FROM docs").fetchone()[0])
        finally:
            conn.close()

    def test_new_turns_are_found_after_update(self):
        self.corpus()
        path = self.put("chats", "2026-12-18_1200", [("Plant tomatoes in May?", "Yes, after frost.")])
        self.assertEqual(self.search("what did we talk about tomatoes?")["sources"][0]["chat"],
                         "2026-12-18_1200")
        with io.open(path, "a", encoding="utf-8") as f:
            f.write("## User\nAnd basil?\n\n## Assistant\nBasil likes warmth and sun.\n\n")
        recall.update_chat(self.mem, "chats/2026-12-18_1200")
        r = self.search("what did we talk about basil?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-18_1200"])
        # also without update_chat: a search notices changed live chats by itself
        with io.open(path, "a", encoding="utf-8") as f:
            f.write("## User\nAnd rosemary?\n\n## Assistant\nRosemary is hardy.\n\n")
        r = self.search("what did we talk about rosemary?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-18_1200"])

    def test_archive_move_keeps_rows_and_updates_the_id(self):
        self.corpus()
        self.put("chats", "2026-12-18_1200", [("Plant tomatoes in May?", "Yes, after frost.")])
        recall.sync(self.mem)
        before = self.rows()
        os.rename(os.path.join(self.mem, "chats", "2026-12-18_1200.md"),
                  os.path.join(self.mem, "archive", "2026-12-18_1200.md"))
        r = self.search("what did we talk about tomatoes?")
        self.assertEqual(r["sources"][0]["id"], "archive/2026-12-18_1200")
        after = self.rows()
        self.assertEqual(after[1], before[1])
        self.assertIn(("2026-12-18_1200", "archive/2026-12-18_1200", 1, 0), after[0])

    def test_archive_clash_rename_is_a_new_chat(self):
        self.corpus()
        self.put("chats", "2026-12-16_2105", [("Tomatoes?", "Yes.")])
        recall.sync(self.mem)
        # compact.py archives it as -2 because the name is taken
        os.rename(os.path.join(self.mem, "chats", "2026-12-16_2105.md"),
                  os.path.join(self.mem, "archive", "2026-12-16_2105-2.md"))
        recall.sync(self.mem)
        chats = [c for c, _, _, _ in self.rows()[0]]
        self.assertIn("2026-12-16_2105-2", chats)
        r = self.search("what did we talk about tomatoes?")
        self.assertEqual(r["sources"][0]["id"], "archive/2026-12-16_2105-2")
        self.assertEqual(r["sources"][0]["when"], "Wed 16 Dec")

    def test_nested_archive_folders(self):
        self.put("archive/2025", "2025-03-01_1000", [("Garden plan for spring?", "Peas first.")])
        r = self.search("what did we talk about the garden?")
        self.assertEqual(r["sources"][0]["id"], "archive/2025/2025-03-01_1000")

    def test_deleted_chat_and_note_go_away(self):
        self.corpus()
        recall.sync(self.mem)
        os.unlink(os.path.join(self.mem, "archive", "2026-12-12_1000.md"))
        recall.remove_chat(self.mem, "archive/2026-12-12_1000")
        # the note still exists: its summary stays searchable, without a chat to open
        r = self.search("what did we talk about SKADIS?")
        self.assertEqual(r["sources"][0]["chat"], "2026-12-12_1000")
        self.assertIsNone(r["sources"][0]["id"])
        os.unlink(os.path.join(self.mem, "notes", "2026-12-12_1000.md"))
        recall.sync(self.mem)
        self.assertEqual(self.search("what did we talk about SKADIS?")["sources"], [])

    def test_note_edit_is_reindexed(self):
        self.corpus()
        recall.sync(self.mem)
        n = recall.parse_note(recall._read(recall.note_path(self.mem, "2026-12-16_2105")))
        n["summary"].append("Owner chose a walnut desk top")
        recall.write_note(self.mem, n)
        os.utime(recall.note_path(self.mem, "2026-12-16_2105"), (time.time() + 5, time.time() + 5))
        recall.sync(self.mem)
        r = self.search("what did we talk about walnut?")
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-16_2105"])

    def test_rebuild_gives_the_same_index(self):
        self.corpus()
        recall.sync(self.mem)
        q = "what did we talk about the desk?"
        before, r1 = self.rows(), self.search(q)
        recall.rebuild(self.mem)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.search(q)["block"], r1["block"])

    def test_corrupt_or_foreign_db_is_rebuilt(self):
        self.corpus()
        db = os.path.join(self.mem, recall.DB_NAME)
        with open(db, "wb") as f:
            f.write(b"this is not a database" * 100)
        r = self.search("what did we talk about the desk?", log=self.log)
        self.assertTrue(r["sources"])
        self.assertEqual(self.rows()[1] > 0, True)
        # an old schema version is rebuilt too
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA user_version = 0")
        conn.close()
        self.assertTrue(self.search("what did we talk about the desk?")["sources"])
        # a stale lock-less tmp file left by a crash does not matter
        with open(db + ".tmp", "wb") as f:
            f.write(b"junk")
        recall.rebuild(self.mem)
        self.assertTrue(self.search("what did we talk about the desk?")["sources"])

    def test_unreadable_index_never_breaks_a_message(self):
        self.corpus()
        os.makedirs(os.path.join(self.mem, recall.DB_NAME + "-dir"))
        db = os.path.join(self.mem, recall.DB_NAME)
        os.makedirs(db)          # a directory where the database should be
        r = self.search("what did we talk about the desk?", log=self.log)
        self.assertTrue(r["triggered"])
        self.assertTrue(r["block"])
        self.assertLessEqual(r["tokens"], recall.BUDGET_TOKENS)

    def test_stats_and_cli(self):
        self.corpus()
        st = recall.stats(self.mem)
        self.assertEqual(st["chats"], 4)
        env = dict(os.environ, NANO_HOME=self.tmp)
        out = subprocess.check_output([sys.executable, os.path.join(APP, "recall.py"), "--search",
                                       "what did we talk about the desk?"], env=env).decode("utf-8")
        self.assertIn('[Chat "Desk photo and monitor arm"', out)
        out = subprocess.check_output([sys.executable, os.path.join(APP, "recall.py"), "--rebuild"],
                                      env=env).decode("utf-8")
        self.assertIn("4 chat", out)


class TestForget(Base):

    def test_forget_removes_note_lines_and_hides_earlier_turns(self):
        self.corpus()
        recall.sync(self.mem)
        self.put("chats", "2026-12-18_2050", PYTHON + [("forget the Ergotron", "Done.")])
        out = recall.forget(self.mem, "the Ergotron", chat="chats/2026-12-18_2050", turn=1)
        self.assertEqual(out["notes"], ["notes/2026-12-16_2105.md"])
        self.assertEqual(sorted(out["lines"]), ["Ergotron",
                                                "Nano suggested the Ergotron LX arm for the 27 inch screen"])
        self.assertGreater(out["hidden"], 0)
        note = recall._read(recall.note_path(self.mem, "2026-12-16_2105"))
        self.assertNotIn("Ergotron", note)
        r = self.search("what did we talk about the Ergotron?")
        self.assertEqual(r["sources"], [])
        self.assertIn("is about \"ergotron\"", r["block"])
        # the rest of that chat is still there
        self.assertTrue(self.search("what did we talk about my desk photo?")["sources"])
        # a later chat that mentions it again is kept
        self.put("chats", "2026-12-18_2100", [("I ordered the Ergotron arm", "Nice!")])
        r = self.search("what did we talk about the Ergotron?", exclude=[])
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-18_2100"])
        # and the forget survives a rebuild (the command is in the transcript)
        recall.rebuild(self.mem)
        r = self.search("what did we talk about the Ergotron?", exclude=[])
        self.assertEqual([s["chat"] for s in r["sources"]], ["2026-12-18_2100"])
        self.assertEqual(recall.known_forgets(self.mem), [("the Ergotron", "2026-12-18_2050", 1)])

    def test_forget_survives_deleting_the_chat_it_was_said_in(self):
        self.corpus()
        recall.sync(self.mem)
        self.put("chats", "2026-12-18_2050", PYTHON + [("forget the Ergotron", "Done.")])
        recall.forget(self.mem, "the Ergotron", chat="chats/2026-12-18_2050", turn=1)
        os.unlink(os.path.join(self.mem, "chats", "2026-12-18_2050.md"))
        recall.remove_chat(self.mem, "chats/2026-12-18_2050")
        os.unlink(os.path.join(self.mem, recall.DB_NAME))
        r = self.search("what did we talk about the Ergotron?")       # rebuilt from the files
        self.assertEqual(r["sources"], [])
        self.assertEqual(recall.known_forgets(self.mem), [("the Ergotron", "2026-12-18_2050", 1)])

    def test_turn_updates_never_build_the_whole_index(self):
        self.corpus()
        self.assertEqual(recall.update_chat(self.mem, "chats/2026-12-18_2050"), 0)
        self.assertFalse(recall.remove_chat(self.mem, "chats/2026-12-18_2050"))
        self.assertFalse(os.path.exists(os.path.join(self.mem, recall.DB_NAME)))
        recall.sync(self.mem)
        self.assertTrue(os.path.exists(os.path.join(self.mem, recall.DB_NAME)))

    def test_forgotten_words_leave_chat_titles(self):
        self.put("archive", "2026-12-15_1000", [("Plan my trip to Vienna", "Day one: the old town."),
                                                ("What about museums?", "The Albertina and the Belvedere.")])
        self.put("chats", "2026-12-18_2050", [("forget Vienna", "Done.")])
        recall.forget(self.mem, "Vienna", chat="chats/2026-12-18_2050", turn=0)
        r = self.search("what did we talk about museums?")
        self.assertIn(u'[Chat "Chat" \u00b7 Tue 15 Dec]', r["block"])
        self.assertNotIn("Vienna", r["block"])
        recall.rebuild(self.mem)
        r = self.search("what did we talk about museums?")
        self.assertNotIn("Vienna", r["block"])
        self.assertEqual(r["sources"][0]["title"], "Chat")

    def test_too_vague_forget_does_nothing(self):
        self.corpus()
        before = recall.load_notes(self.mem)
        self.assertEqual(recall.forget(self.mem, "it")["notes"], [])
        self.assertEqual(recall.load_notes(self.mem), before)


class TestPortability(unittest.TestCase):

    def test_py36_syntax(self):
        if sys.version_info < (3, 8):
            self.skipTest("the checker needs Python 3.8+; this run is itself the 3.6 check")
        out = subprocess.check_output([sys.executable, os.path.join(HERE, "check_py36.py"),
                                       os.path.join(APP, "recall.py"), os.path.join(APP, "compact.py")])
        self.assertIn(b"0 problem(s)", out)

    def test_fts5_tokenizer_of_the_board(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize = '%s')" % recall.TOKENIZE)
        conn.execute("INSERT INTO t VALUES (?)", (u"Îți amintești de semimaratonul din aprilie?",))
        self.assertEqual(conn.execute("SELECT count(*) FROM t WHERE t MATCH ?",
                                      ('"amintesti" AND "semimarat"*',)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
