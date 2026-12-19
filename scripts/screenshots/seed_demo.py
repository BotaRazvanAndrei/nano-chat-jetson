#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fill an empty NANO_HOME with fictional demo data for the screenshots.

  python3 seed_demo.py HOME PHOTO.png

Everything here is made up: "Sam" is not a real person. Writes memory/core.md, a few
older chats in memory/archive/ with their notes in memory/notes/ (as the nightly job
would leave them), one chat from yesterday in memory/chats/, and a drawn PNG photo
(a potted plant on a windowsill) to send in the photo chat. Standard library only.
"""
import os
import struct
import sys
import time
import zlib
from datetime import datetime, timedelta

CORE = """# Memory

## Remembered
- Prefers metric units
## About me
- Name is Sam
- Cycles to work, about 8 km each way
- Vegetarian
## Preferences
- Short answers with examples
- Likes examples in Python
## Ongoing projects
- Growing herbs and tomatoes on the balcony
- Learning Python for small scripts at home
## Recent things
- [{recent}] Bought new bike lights
"""

# (archive name, "YYYY-MM-DD HH:MM", model, [(user, assistant), ...], note or None)
ARCHIVED = [
    ("2026-11-28_1840", "2026-11-28 18:40", "qwen3.5-2b-text", [
        ("I cycle 8 km to work and it's dark at 5 pm now. What front and rear lights should I get?",
         "For an 8 km commute on lit and unlit roads:\n\n"
         "- **Front:** 300-400 lumens is plenty. Pick one with a cut-off beam, so you light the "
         "road without dazzling drivers, and USB-C charging.\n"
         "- **Rear:** a red light of 50 lumens or more, flashing by day and steady at night.\n\n"
         "Expect to pay 50-70 euro for a good pair."),
        ("Is 800 lumens better?",
         "Only for unlit country roads at speed. In town it mostly blinds others and the battery "
         "runs out sooner. 400 lumens with a good beam shape is the better buy for your route."),
        ("ok, 400 then",
         "Good choice. Charge both on Sunday evenings and they will last the work week."),
    ], {
        "title": "Bike lights for the winter commute",
        "topics": ["bike lights", "cycling", "commute", "winter"],
        "summary": ["Chose lights for an 8 km commute in the dark.",
                    "800 lumens was rejected as too bright for town."],
        "facts": ["Front: 400 lumens, cut-off beam, USB-C charging",
                  "Rear: red, at least 50 lumens, flashing by day, steady at night",
                  "Budget about 60 euro for both",
                  "Charge both on Sunday evenings"],
        "related": [],
    }),
    ("2026-12-03_2015", "2026-12-03 20:15", "qwen3.5-0.8b", [
        ("Can my balcony herbs survive the winter? I have basil, rosemary and mint.",
         "Rosemary and mint are hardy and can stay outside; move them close to the wall. Basil "
         "dies below about 10 \u00b0C, so bring it inside to your sunniest window."),
        ("How often should I water the basil indoors?",
         "When the top 2 cm of soil are dry, about once or twice a week in winter. Water less "
         "than in summer and never leave it standing in water."),
    ], {
        "title": "Balcony herbs in winter",
        "topics": ["balcony", "basil", "rosemary", "mint", "watering"],
        "summary": ["Planned how to keep the balcony herbs through the winter."],
        "facts": ["Rosemary and mint stay outside, close to the wall",
                  "Basil moves inside to the sunniest window",
                  "Water basil when the top 2 cm of soil are dry"],
        "related": [],
    }),
    ("2026-12-09_1930", "2026-12-09 19:30", "qwen3.5-2b-text", [
        ("What is a Python virtual environment and do I need one?",
         "A virtual environment is a folder with its own Python packages, so one project's "
         "packages don't break another's. Make one per project:\n\n"
         "```bash\npython3 -m venv .venv\nsource .venv/bin/activate\npip install requests\n```\n\n"
         "Leave it with `deactivate`."),
        ("Should I commit the .venv folder to git?",
         "No. Add `.venv/` to `.gitignore` and save the package list instead with "
         "`pip freeze > requirements.txt`."),
    ], {
        "title": "Python virtual environments",
        "topics": ["python", "venv", "pip", "git"],
        "summary": ["Learned what a virtual environment is and how to make one."],
        "facts": ["One venv per project: python3 -m venv .venv",
                  "Don't commit .venv; keep requirements.txt instead"],
        "related": [],
    }),
    ("2026-12-12_2110", "2026-12-12 21:10", "qwen3.5-0.8b", [
        ("Gift ideas for a friend who loves board games, around 30 euro?",
         "A few that fit the budget: a two-player game like *Patchwork*, a party game like "
         "*Just One*, a set of card sleeves and a dice tray, or a puzzle book of logic games."),
    ], {
        "title": "Board game gift ideas",
        "topics": ["gift", "board games", "birthday"],
        "summary": ["Collected gift ideas around 30 euro for a friend who likes board games."],
        "facts": [],
        "related": [],
    }),
]

RECIPE = ("What can I cook tonight with red lentils, carrots, an onion and a can of tomatoes?",
          "A quick **red lentil soup** (4 bowls, 35 minutes):\n\n"
          "1. Fry the chopped onion and 2 sliced carrots in a little oil for 5 minutes.\n"
          "2. Add 1 tsp cumin, 1 tsp paprika and a crushed garlic clove, stir for a minute.\n"
          "3. Add 200 g rinsed red lentils, the tomatoes and 1 litre of stock.\n"
          "4. Simmer for 20 minutes until the lentils fall apart.\n"
          "5. Blend half of it, season with salt and a squeeze of lemon.\n\n"
          "Serve with bread or a spoon of yoghurt.")
RECIPE_2 = ("Can I freeze it?",
            "Yes. Let it cool, then freeze in portions for up to 3 months. Add a splash of water "
            "when you reheat it, because the lentils thicken it.")


def transcript(path, when, model, turns, mtime):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = "# Chat %s\nmodel: %s\n\n" % (when, model)
    for u, a in turns:
        out += "## User\n%s\n\n## Assistant\n%s\n\n" % (u, a)
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    os.utime(path, (mtime, mtime))


def note(path, stem, model, n):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = ["---", "id: " + stem, "date: " + stem[:10], "title: " + n["title"], "model: " + model,
             "topics: " + ", ".join(n["topics"]),
             "related: " + ", ".join("[[%s]]" % r for r in n["related"]),
             "source: qwen3.5-2b-text", "---", "## Summary"]
    lines += ["- " + s for s in n["summary"]]
    if n["facts"]:
        lines.append("## Facts & decisions")
        lines += ["- " + f for f in n["facts"]]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# --- a small drawn photo (PNG, no libraries) ---------------------------------------
def png(path, w, h, pixel):
    rows = []
    for y in range(h):
        row = bytearray(b"\x00")
        for x in range(w):
            row += bytes(pixel(x, y))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", raw) + chunk(b"IEND", b""))


def mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


LEAVES = [  # (centre x, centre y, half length, half width, direction x, direction y)
    (300, 238, 46, 22, -0.8, -0.6), (340, 232, 46, 22, 0.8, -0.6), (318, 196, 40, 19, -0.3, -0.95),
    (282, 286, 42, 20, -0.95, -0.3), (358, 282, 42, 20, 0.95, -0.3), (346, 186, 34, 16, 0.5, -0.87),
    (296, 182, 32, 15, -0.6, -0.8), (322, 262, 36, 18, 0.1, -1.0), (262, 252, 34, 16, -0.9, -0.45),
    (380, 246, 34, 16, 0.9, -0.45),
]


def scene(x, y):
    w, h = 640, 480
    # wall and window
    c = mix((236, 226, 210), (214, 200, 182), y / float(h))
    if 120 <= x < 520 and 40 <= y < 300:
        if 132 <= x < 508 and 52 <= y < 300 and not (314 <= x < 326):
            c = mix((150, 196, 236), (214, 234, 248), (y - 52) / 248.0)
        else:
            c = (248, 246, 240)
    # windowsill
    if 300 <= y < 322 and 100 <= x < 540:
        c = (170, 126, 86) if y < 316 else (140, 100, 66)
    # pot: rim + tapered body
    if 318 <= y < 334 and 262 <= x < 378:
        c = (196, 102, 62)
    elif 334 <= y < 420:
        t = (y - 334) / 86.0
        half = 52 - 14 * t
        if abs(x - 320) < half:
            c = mix((210, 112, 70), (168, 84, 50), (x - 320 + half) / (2 * half))
    # soil
    if 312 <= y < 320 and 266 <= x < 374:
        c = (92, 64, 44)
    # stems
    for sx, top in ((320, 200), (304, 236), (338, 230)):
        if top <= y < 316 and abs(x - sx - (y - 316) * (sx - 320) / 160.0) < 3:
            c = (78, 128, 52)
    # leaves (ellipses along a direction)
    for cx, cy, a, b, dx, dy in LEAVES:
        px, py = x - cx, y - cy
        u = px * dx + py * dy
        v = -px * dy + py * dx
        d = (u / float(a)) ** 2 + (v / float(b)) ** 2
        if d <= 1.0:
            shade = 0.25 + 0.5 * (v / float(b) + 1) / 2
            c = mix((112, 178, 74), (58, 122, 44), shade)
            if abs(v) < 1.2 and u > -a * 0.9:
                c = (150, 200, 110)       # middle vein
    return c


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: seed_demo.py HOME PHOTO.png")
    home, photo = sys.argv[1], sys.argv[2]
    mem = os.path.join(home, "memory")
    now = datetime.now()
    os.makedirs(mem, exist_ok=True)
    with open(os.path.join(mem, "core.md"), "w", encoding="utf-8") as f:
        f.write(CORE.format(recent=(now - timedelta(days=4)).strftime("%Y-%m-%d")))
    for stem, when, model, turns, n in ARCHIVED:
        t = time.mktime(datetime.strptime(when, "%Y-%m-%d %H:%M").timetuple()) + 600
        transcript(os.path.join(mem, "archive", stem + ".md"), when, model, turns, t)
        if n:
            note(os.path.join(mem, "notes", stem + ".md"), stem, model, n)
    y = (now - timedelta(days=1)).replace(hour=19, minute=5, second=0, microsecond=0)
    transcript(os.path.join(mem, "chats", y.strftime("%Y-%m-%d_%H%M") + ".md"), y.strftime("%Y-%m-%d %H:%M"),
               "qwen3.5-0.8b", [RECIPE, RECIPE_2], time.mktime(y.timetuple()) + 300)
    png(photo, 640, 480, scene)
    print("seeded %s (fictional demo data) and drew %s" % (home, photo))


if __name__ == "__main__":
    main()
