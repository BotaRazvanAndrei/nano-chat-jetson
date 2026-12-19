# -*- coding: utf-8 -*-
"""Tests for the board-neutral parts of nano_chat.py: the board name, settings from the
environment, model names and photo support from the engine's model list.

Run from app/:  python3 -m unittest discover -s tests -p "test_portability*.py" -v
Works on Python 3.6 (the Jetson) and newer. Each check that needs other settings runs
nano_chat.py in a child Python with its own environment, so nothing is shared.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
sys.path.insert(0, APP)

_TMP = tempfile.mkdtemp(prefix="nano-port-")
os.environ["NANO_HOME"] = _TMP
import nano_chat as nc  # noqa: E402

# The model string in /proc/device-tree/model of each board tier (jetson/board.sh presets)
BOARDS = [
    ("NVIDIA Jetson Nano 2GB Developer Kit", "Jetson Nano 2GB", "Jetson Nano", "Nano"),
    ("NVIDIA Jetson Nano Developer Kit", "Jetson Nano", "Jetson Nano", "Nano"),
    ("NVIDIA Jetson Orin Nano Developer Kit", "Jetson Orin Nano", "Jetson Orin Nano", "Orin Nano"),
    ("NVIDIA Jetson Orin Nano Engineering Reference Developer Kit Super",
     "Jetson Orin Nano Super", "Jetson Orin Nano Super", "Orin Nano Super"),
    ("NVIDIA Jetson Xavier NX Developer Kit", "Jetson Xavier NX", "Jetson Xavier NX", "Xavier NX"),
    ("NVIDIA Jetson Orin NX Engineering Reference Developer Kit", "Jetson Orin NX", "Jetson Orin NX", "Orin NX"),
    ("Jetson-AGX", "Jetson AGX Xavier", "Jetson AGX Xavier", "AGX Xavier"),
    ("NVIDIA Jetson AGX Orin Developer Kit", "Jetson AGX Orin", "Jetson AGX Orin", "AGX Orin"),
    ("NVIDIA Jetson AGX Orin 64GB Developer Kit\x00", "Jetson AGX Orin 64GB", "Jetson AGX Orin", "AGX Orin"),
]

PROBE = r"""
import json, nano_chat as n
print(json.dumps({"board": [n.BOARD_NAME, n.BOARD_FAMILY, n.BOARD_NICK], "nano": n.BOARD_IS_NANO,
                  "ctx": n.CTX_TOKENS, "img": n.IMAGE_TOKENS, "default": n.DEFAULT_MODEL,
                  "instructions": n.system_prompt("# Memory\n- Likes tea.")}))
"""


def probe(**env):
    e = dict(os.environ)
    for k in ("NANO_BOARD_NAME", "NANO_CONTEXT_TOKENS", "NANO_IMAGE_TOKENS", "NANO_DEFAULT_MODEL"):
        e.pop(k, None)
    e.update(env)
    out = subprocess.check_output([sys.executable, "-c", PROBE], cwd=APP, env=e,
                                  stderr=subprocess.DEVNULL)
    return json.loads(out.decode("utf-8"))


class BoardName(unittest.TestCase):
    def test_tiers(self):
        for raw, name, family, nick in BOARDS:
            got = nc.board_names(nc.board_name_from_model(raw))
            self.assertEqual(got, (name, family, nick), raw)

    def test_empty_model_gives_nothing(self):
        self.assertEqual(nc.board_name_from_model(""), "")
        self.assertEqual(nc.board_name_from_model("\x00"), "")

    def test_defaults_are_the_nano_2gb(self):
        d = probe()
        if os.path.exists("/proc/device-tree/model"):
            self.skipTest("running on a board: the name comes from its device tree")
        self.assertEqual(d["board"], ["Jetson Nano 2GB", "Jetson Nano", "Nano"])
        self.assertTrue(d["nano"])
        self.assertEqual((d["ctx"], d["img"], d["default"]), (4096, 420, "qwen3.5-0.8b"))
        # identity first, then the user's notes framed as the user's (tiny models took
        # first-person notes as their own identity)
        self.assertTrue(d["instructions"].startswith(
            "You are Nano, a private AI assistant running on a small computer (a Jetson Nano) "
            "in the user's home. You are not the user.\n\nNotes about the user"), d["instructions"][:160])
        self.assertIn("- Likes tea.", d["instructions"])

    def test_override_and_instructions(self):
        d = probe(NANO_BOARD_NAME="Jetson AGX Orin 32GB")
        self.assertEqual(d["board"], ["Jetson AGX Orin 32GB", "Jetson AGX Orin", "AGX Orin"])
        self.assertFalse(d["nano"])
        self.assertIn("(a Jetson AGX Orin) in the user's home", d["instructions"])
        self.assertIn("(an Orange Pi 5)", probe(NANO_BOARD_NAME="Orange Pi 5")["instructions"])

    def test_settings_from_environment(self):
        d = probe(NANO_CONTEXT_TOKENS="32768", NANO_IMAGE_TOKENS="804", NANO_DEFAULT_MODEL="qwen3.5-35b-a3b")
        self.assertEqual((d["ctx"], d["img"], d["default"]), (32768, 804, "qwen3.5-35b-a3b"))
        d = probe(NANO_CONTEXT_TOKENS="lots", NANO_IMAGE_TOKENS="-3", NANO_DEFAULT_MODEL=" ")
        self.assertEqual((d["ctx"], d["img"], d["default"]), (4096, 420, "qwen3.5-0.8b"))


class Models(unittest.TestCase):
    def setUp(self):
        nc.ENGINE_PHOTOS.clear()

    def test_known_names(self):
        self.assertEqual([nc.model_info(m)["name"] for m in nc.MODELS],
                         ["Qwen 0.8B", "LFM 450M", "Qwen 2B", "LFM 1.6B", "Qwen 4B", "Qwen 9B", "Qwen 35B-A3B"])
        self.assertEqual([nc.model_info(m)["photos"] for m in nc.MODELS],
                         [True, True, False, True, True, True, True])

    def test_board_catalog_matches_table(self):
        # every model in jetson/board.sh has a row here, with the same photo flag
        with open(os.path.join(APP, "..", "jetson", "board.sh"), encoding="utf-8") as f:
            text = f.read()
        info = text.split("MODEL_INFO=(", 1)[1].split("\n)", 1)[0]
        rows = [l.strip().strip('"').split("|") for l in info.splitlines() if l.strip().startswith('"')]
        self.assertTrue(rows)
        for r in rows:
            self.assertIn(r[0], nc.MODELS)
            self.assertEqual(nc.MODELS[r[0]][1], r[1] == "yes", r[0])

    def test_generic_names(self):
        for mid, name in [("mystery-model", "mystery-model"),
                          ("pixel-vision-2b-Q4_K_M", "pixel-vision-2b"),
                          ("models/Foo-7B-Instruct-UD-IQ4_XS.gguf", "Foo-7B-Instruct"),
                          ("ggml-org/gemma-3-4b-it-GGUF:Q4_K_M", "gemma-3-4b-it"),
                          ("Q4_K_M", "Q4_K_M")]:
            self.assertEqual(nc.generic_model_name(mid), name)
        self.assertLessEqual(len(nc.generic_model_name("x" * 80)), 40)

    def test_engine_photos(self):
        e = nc.engine_photos
        self.assertIsNone(e({"id": "a"}))
        # llama.cpp v1.2.0 router: from the mmproj file, also for unloaded models
        self.assertTrue(e({"id": "a", "architecture": {"input_modalities": ["text", "image"]},
                           "status": {"value": "unloaded", "args": []}}))
        self.assertFalse(e({"id": "a", "architecture": {"input_modalities": ["text"]}}))
        self.assertIsNone(e({"id": "a", "status": {"value": "unloaded", "args": ["llama-server", "-c", "4096"]}}))
        self.assertTrue(e({"id": "a", "status": {"value": "loaded", "args": ["--mmproj", "/m/mmproj-F16.gguf"]}}))
        self.assertTrue(e({"id": "a", "status": {"args": ["--mmproj=/m/x.gguf"]}}))
        self.assertTrue(e({"id": "a", "args": ["-mm", "x.gguf"]}))
        self.assertFalse(e({"id": "a", "status": {"args": ["--no-mmproj"]}}))
        self.assertTrue(e({"id": "a", "modalities": {"vision": True}}))
        self.assertFalse(e({"id": "a", "modalities": {"vision": False}}))
        self.assertTrue(e({"id": "a", "capabilities": ["completion", "multimodal"]}))
        self.assertFalse(e({"id": "a", "capabilities": ["completion"]}))

    def test_unknown_model_photos_from_engine(self):
        self.assertFalse(nc.model_info("pixel-vision-2b-Q4_K_M")["photos"])
        nc.ENGINE_PHOTOS["pixel-vision-2b-Q4_K_M"] = True
        i = nc.model_info("pixel-vision-2b-Q4_K_M")
        self.assertEqual((i["name"], i["photos"], i["note"], i["known"]), ("pixel-vision-2b", True, "photos", False))
        # the engine can't take photos away from a table model (args may be incomplete)
        nc.ENGINE_PHOTOS["qwen3.5-0.8b"] = False
        self.assertTrue(nc.model_info("qwen3.5-0.8b")["photos"])

    def test_photo_model_names(self):
        infos = [nc.model_info(m) for m in nc.BASE_MODELS]
        self.assertEqual(nc.photo_model_names(infos), "Qwen 0.8B or LFM 450M")
        infos = [nc.model_info(m) for m in ("qwen3.5-0.8b", "lfm2.5-vl-450m", "qwen3.5-2b-text",
                                             "qwen3.5-9b", "qwen3.5-35b-a3b")]
        self.assertEqual(nc.photo_model_names(infos), "Qwen 0.8B, LFM 450M, Qwen 9B or Qwen 35B-A3B")
        self.assertEqual(nc.photo_model_names([nc.model_info("qwen3.5-2b-text")]), "")

    def test_offline_list(self):
        self.assertEqual(nc.offline_models(), ["qwen3.5-0.8b", "lfm2.5-vl-450m", "qwen3.5-2b-text"])


def tearDownModule():
    import shutil
    shutil.rmtree(_TMP, ignore_errors=True)


class SystemPrompt(unittest.TestCase):
    """Real board, 2026-12-19: with core.md lines like "My name is <name>" first in the
    system prompt, LFM2.5-VL 450M greeted as the user or recited its instructions."""

    def test_notes_come_after_the_identity(self):
        sp = nc.system_prompt("# Memory\n## Remembered\n- My name is Sam.", "qwen3.5-0.8b")
        self.assertLess(sp.index("You are Nano"), sp.index("name is Sam"))
        self.assertIn('"my" mean the user, not you', sp)
        self.assertTrue(sp.endswith(nc.INSTRUCTIONS))

    def test_notes_in_the_third_person(self):
        tp = nc.third_person
        self.assertEqual(tp("- My name is Sam. I live in Lisbon."), "- The user's name is Sam. The user lives in Lisbon.")
        self.assertEqual(tp("- [2026-12-19] I moved to Porto"), "- [2026-12-19] The user moved to Porto")
        self.assertEqual(tp("- I'm vegetarian and I try to run"), "- The user is vegetarian and the user tries to run")
        self.assertEqual(tp("- Likes green tea"), "- Likes green tea")
        self.assertEqual(tp("## Preferences"), "## Preferences")
        sp = nc.system_prompt("# Memory\n## Remembered\n- My name is Sam.", "qwen3.5-0.8b")
        self.assertIn("- The user's name is Sam.", sp)
        self.assertNotIn("My name", sp)

    def test_tiny_model_gets_no_notes(self):
        sp = nc.system_prompt("# Memory\n## Remembered\n- My name is Sam.", "lfm2.5-vl-450m")
        self.assertNotIn("Sam", sp)
        self.assertNotIn("notes", sp.lower().replace("never invent facts", ""))
        self.assertTrue(sp.startswith("You are Nano"))


class AnswerAfterPlan(unittest.TestCase):
    """After a plan call LFM2.5-VL 450M repeated its JSON plan as the answer (real board,
    2026-12-19). The answer message then says the search is done, and the request carries
    a grammar that forbids starting with "{"."""

    def test_instruction_only_after_a_plan(self):
        with_plan = nc.compose_user("price of this board", None, [], None, [], None, "[1] x", after_plan=True)
        without = nc.compose_user("price of this board", None, [], None, [], None, "[1] x")
        self.assertTrue(with_plan.endswith(nc.research.ANSWER_AFTER_PLAN))
        self.assertNotIn(nc.research.ANSWER_AFTER_PLAN, without)

    def test_grammar_forbids_json_start(self):
        g = nc.research.ANSWER_GRAMMAR
        self.assertIn("root ::=", g)
        self.assertIn("[^{}", g)


if __name__ == "__main__":
    unittest.main()
