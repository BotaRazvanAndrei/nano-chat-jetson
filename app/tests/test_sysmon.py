# -*- coding: utf-8 -*-
"""Tests for sysmon.py against a fake /proc + /sys tree (copied from a real Jetson Nano
2GB, L4T R32.7.1) and a temporary NANO_HOME.

Run from app/:  python3 -m unittest discover -s tests -p "test_sysmon*.py" -v
Works on Python 3.6 (the Jetson) and newer. Writes only to a temp folder.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import sysmon  # noqa: E402

STAT1 = """cpu  1000 0 100 8800 100 0 0 0 0 0
cpu0 250 0 25 2200 25 0 0 0 0 0
cpu1 250 0 25 2200 25 0 0 0 0 0
cpu2 250 0 25 2200 25 0 0 0 0 0
cpu3 250 0 25 2200 25 0 0 0 0 0
intr 5038346 0 0
ctxt 1
"""
# +400 ticks per core: core0 100% busy, core1 50%, core2 0%, core3 offline now
STAT2 = """cpu  1700 0 100 9300 100 0 0 0 0 0
cpu0 650 0 25 2200 25 0 0 0 0 0
cpu1 450 0 25 2400 25 0 0 0 0 0
cpu2 250 0 25 2600 25 0 0 0 0 0
intr 5038346 0 0
"""
MEMINFO = """MemTotal:        2027460 kB
MemFree:          264944 kB
MemAvailable:    1074780 kB
Buffers:           18496 kB
Cached:           853028 kB
SwapCached:         5016 kB
SwapTotal:       9402316 kB
SwapFree:        9317140 kB
"""
SWAPS = """Filename\t\t\t\tType\t\tSize\tUsed\tPriority
/swapfile                               file\t\t8388604\t0\t1
/dev/zram0                              partition\t253428\t21308\t5
/dev/zram1                              partition\t253428\t21320\t5
"""
ZONES = [
    ("AO-therm", 40000, [(110000, "critical"), (15000, "active")]),
    ("CPU-therm", 88500, [(66000, "active"), (86000, "active"), (102000, "critical"),
                          (100500, "hot"), (97000, "passive")]),
    ("GPU-therm", 71000, [(102500, "critical"), (101000, "hot"), (97500, "passive"), (70000, "active")]),
    ("PLL-therm", 32500, [(70000, "passive"), (70000, "active")]),
    ("PMIC-Die", 50000, [(120000, "active")]),
    ("thermal-fan-est", 34500, [(0, "active"), (51000, "active")]),
]
NVPMODEL_CONF = "< POWER_MODEL ID=0 NAME=MAXN >\nCPU_ONLINE CORE_0 1\n< POWER_MODEL ID=1 NAME=5W >\n"


def w(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    with open(path, "w") as f:
        f.write(text)


class FakeBoard(object):
    def __init__(self, base):
        self.root = os.path.join(base, "root")
        self.home = os.path.join(base, "home")
        self.rss = {}
        r = self.root
        w(r + "/proc/stat", STAT1)
        w(r + "/proc/meminfo", MEMINFO)
        w(r + "/proc/swaps", SWAPS)
        w(r + "/proc/loadavg", "0.50 0.25 0.10 1/242 15870\n")
        w(r + "/proc/uptime", "4562.91 11287.56\n")
        w(r + "/proc/locks", "1: FLOCK  ADVISORY  WRITE 3273 00:14:17752 0 EOF\n")
        cpu = r + "/sys/devices/system/cpu"
        w(cpu + "/present", "0-3\n")
        w(cpu + "/online", "0-3\n")
        for n in range(4):
            w(cpu + "/cpu%d/cpufreq/scaling_cur_freq" % n, "1224000\n")
            w(cpu + "/cpu%d/cpufreq/cpuinfo_max_freq" % n, "1479000\n")
        gpu = r + "/sys/devices/gpu.0"
        w(gpu + "/load", "537\n")
        w(gpu + "/is_railgated", "no\n")
        w(gpu + "/devfreq/57000000.gpu/cur_freq", "460800000\n")
        w(gpu + "/devfreq/57000000.gpu/max_freq", "921600000\n")
        for i, (t, temp, trips) in enumerate(ZONES):
            z = r + "/sys/class/thermal/thermal_zone%d" % i
            w(z + "/type", t + "\n")
            w(z + "/temp", "%d\n" % temp)
            for j, (tt, kind) in enumerate(trips):
                w(z + "/trip_point_%d_temp" % j, "%d\n" % tt)
                w(z + "/trip_point_%d_type" % j, kind + "\n")
        w(r + "/sys/class/thermal/cooling_device0/type", "pwm-fan\n")
        w(r + "/sys/class/hwmon/hwmon0/name", "thermal-fan-est\n")
        w(r + "/sys/class/hwmon/hwmon1/name", "tegra_pwmfan\n")
        w(r + "/sys/class/hwmon/hwmon1/cur_pwm", "64\n")
        w(r + "/sys/class/hwmon/hwmon1/pwm_cap", "255\n")
        w(r + "/var/lib/nvpmodel/status", "pmode:0000 fmode:fanNull")
        w(r + "/var/lib/nvpmodel/conf_file_path", "/etc/nvpmodel.conf")
        w(r + "/etc/nvpmodel.conf", NVPMODEL_CONF)
        self.proc(11576, "llama-server", ["/usr/local/bin/llama-server", "--port", "8080",
                                          "--models-dir", "/home/x/models"], 100, 4755)
        self.proc(11898, "llama-server", ["/usr/local/bin/llama-server", "--port", "41401",
                                          "--alias", "qwen3.5-0.8b"], 50000, 237665)
        self.proc(777, "bash", ["bash"], 1, 100)
        self.proc("self", "python3", ["python3"], 10, 5700)
        # NANO_HOME
        h = self.home
        w(h + "/memory/core.md", "# Memory\n")
        w(h + "/memory/chats/2026-12-18_2105.md", "## User\nhi\n")
        w(h + "/memory/chats/2026-12-18_2231.md", "## User\nhello\n")
        w(h + "/memory/core.md.tmp", "partial")
        os.makedirs(h + "/memory/.git")
        for i in range(5):
            w(h + "/memory/archive/2026-11/2026-11-%02d_1000.md" % (i + 1), "x" * 100)
        w(h + "/photos/2026-12-18_2105/1.jpg", "j" * 1000)

    def proc(self, pid, comm, cmd, ticks, rss_pages):
        d = self.root + "/proc/%s" % pid
        w(d + "/comm", comm + "\n")
        w(d + "/cmdline", "\0".join(cmd) + "\0")
        self.rss[str(pid)] = rss_pages
        self.ticks(pid, ticks)

    def ticks(self, pid, ticks):
        # name with spaces and ')' like real comm values can have
        w(self.root + "/proc/%s/stat" % pid,
          "%s (llama) server) S 1 1 1 0 -1 4194560 100 0 0 0 %d 0 0 0 20 0 6 0 100 2186796 %d 1844\n"
          % (pid, ticks, self.rss[str(pid)]))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sysmon-test-")
        self.b = FakeBoard(self.tmp)
        sysmon.configure(home=self.b.home, root=self.b.root, demo=None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def snap(self, **kw):
        s = sysmon.snapshot(**kw)
        json.dumps(s)   # always JSON-ready
        return s

    def node(self, tree, path):
        if tree.get("path") == path:
            return tree
        for c in tree.get("children") or []:
            n = self.node(c, path)
            if n:
                return n
        return None


class TestMetrics(Base):
    def test_not_demo_with_proc(self):
        self.assertFalse(sysmon.DEMO)
        self.assertFalse(self.snap()["demo"])

    def test_cpu_delta_and_offline_core(self):
        s1 = self.snap()
        self.assertIsNone(s1["cpu"]["pct"])           # first request: no delta yet
        self.assertEqual(s1["cpu"]["mhz"], 1224)
        self.assertEqual(s1["cpu"]["max_mhz"], 1479)
        w(self.b.root + "/proc/stat", STAT2)
        w(self.b.root + "/sys/devices/system/cpu/online", "0-2\n")
        s2 = self.snap()
        c = s2["cpu"]
        self.assertAlmostEqual(c["pct"], 700.0 / 1200 * 100, places=0)
        self.assertEqual([x["pct"] for x in c["cores"][:3]], [100.0, 50.0, 0.0])
        self.assertFalse(c["cores"][3]["online"])
        self.assertIsNone(c["cores"][3]["pct"])
        self.assertEqual(c["online"], 3)
        self.assertEqual(c["loadavg"], [0.5, 0.25, 0.1])

    def test_parse_stat_ignores_guest_and_iowait_is_idle(self):
        rows = sysmon.parse_stat("cpu 10 0 0 80 10 0 0 0 5 5\nintr 1\n")
        self.assertEqual(rows["cpu"], (100, 90))

    def test_memory_and_swap(self):
        m = self.snap()["mem"]
        self.assertEqual(m["total"], 2027460 * 1024)
        self.assertEqual(m["used"], (2027460 - 1074780) * 1024)
        self.assertEqual(m["swap"]["used"], (9402316 - 9317140) * 1024)
        self.assertEqual(m["swap"]["zram_used"], (21308 + 21320) * 1024)
        self.assertEqual(m["swap"]["file_used"], 0)

    def test_gpu(self):
        g = self.snap()["gpu"]
        self.assertEqual(g, {"pct": 53.7, "sleeping": False, "mhz": 460, "max_mhz": 921})

    def test_temperatures_labels_levels_trips(self):
        t = {z["id"]: z for z in self.snap()["temps"]}
        self.assertEqual(list(t)[:2], ["CPU-therm", "GPU-therm"])
        self.assertEqual(t["CPU-therm"]["label"], "CPU")
        self.assertEqual(t["CPU-therm"]["c"], 88.5)
        self.assertEqual(t["CPU-therm"]["level"], "hot")
        self.assertEqual(t["CPU-therm"]["throttle"], 97.0)
        self.assertEqual(t["CPU-therm"]["shutdown"], 102.0)
        self.assertEqual(t["GPU-therm"]["level"], "warm")
        self.assertEqual(t["GPU-therm"]["throttle"], 97.5)
        self.assertEqual(t["PLL-therm"]["level"], "normal")
        self.assertEqual(t["AO-therm"]["shutdown"], 110.0)
        self.assertTrue(t["PMIC-Die"]["coarse"])
        self.assertEqual(t["thermal-fan-est"]["label"], "Fan estimate")
        self.assertEqual(len(t), 6)

    def test_bad_temperature_is_none(self):
        w(self.b.root + "/sys/class/thermal/thermal_zone1/temp", "garbage\n")
        t = {z["id"]: z for z in self.snap()["temps"]}
        self.assertIsNone(t["CPU-therm"]["c"])
        self.assertIsNone(t["CPU-therm"]["level"])

    def test_fan_power_uptime(self):
        s = self.snap()
        self.assertEqual(s["fan"], {"pct": 25.1})
        self.assertEqual(s["power"], {"id": 0, "name": "MAXN"})
        self.assertEqual(s["uptime"], 4562)

    def test_missing_sources_are_none(self):
        for p in ("sys/devices/gpu.0", "sys/class/hwmon", "var/lib/nvpmodel"):
            shutil.rmtree(os.path.join(self.b.root, p))
        sysmon.configure(home=self.b.home, root=self.b.root, demo=False)
        s = self.snap()
        self.assertIsNone(s["gpu"])
        self.assertIsNone(s["fan"])
        self.assertIsNone(s["power"])

    def test_processes(self):
        s1 = self.snap(models=[("qwen3.5-0.8b", "loaded")])
        roles = [(p["role"], p["model"]) for p in s1["procs"]]
        self.assertEqual(roles, [("model", "qwen3.5-0.8b"), ("router", None), ("app", None)])
        self.assertEqual(s1["procs"][0]["rss"], 237665 * sysmon._PAGE)
        self.assertEqual(s1["ai"]["proc"]["model"], "qwen3.5-0.8b")
        # 2 s later the model process used 400 ticks = 4 s of CPU = 50% of 4 cores
        sysmon._proc["prev"] = {k: (v[0] - 2.0, v[1]) for k, v in sysmon._proc["prev"].items()}
        self.b.ticks(11898, 50000 + 4 * sysmon._TCK)
        s2 = self.snap(models=[("qwen3.5-0.8b", "loaded")])
        self.assertAlmostEqual(s2["procs"][0]["cpu"], 50.0, delta=2.0)

    def test_nightly_job_from_proc_locks(self):
        lock = os.path.join(self.b.home, "memory", ".compact.lock")
        w(lock, "pid 4321\n")
        self.assertIsNone(sysmon.compact_lock_holder())   # file exists, nobody holds it
        ino = os.stat(lock).st_ino
        w(self.b.root + "/proc/locks", "1: FLOCK  ADVISORY  WRITE 3273 00:14:17752 0 EOF\n"
          "2: FLOCK  ADVISORY  WRITE 4321 b3:01:%d 0 EOF\n"
          "2: -> FLOCK  ADVISORY  WRITE 4400 b3:01:%d 0 EOF\n" % (ino, ino))
        self.assertEqual(sysmon.compact_lock_holder(), 4321)
        s = self.snap(models=[("qwen3.5-0.8b", "loaded")])
        self.assertEqual(s["ai"]["state"], "nightly")
        self.assertEqual(s["ai"]["nightly"]["pid"], 4321)


class TestAI(Base):
    def test_offline(self):
        a = self.snap(models=None, models_error="Can't reach")["ai"]
        self.assertEqual((a["online"], a["state"], a["error"]), (False, "offline", "Can't reach"))

    def test_loaded_idle_and_last(self):
        sysmon.ai_done("qwen3.5-0.8b", 9.4, 120, 12.8)
        a = self.snap(models=[("lfm", "unloaded"), ("qwen3.5-0.8b", "loaded")])["ai"]
        self.assertEqual((a["loaded"], a["state"]), ("qwen3.5-0.8b", "idle"))
        self.assertEqual(a["last"]["tps"], 9.4)
        self.assertEqual([m["status"] for m in a["models"]], ["unloaded", "loaded"])

    def test_loading_and_generating(self):
        a = self.snap(models=[("qwen3.5-2b-text", "loading")])["ai"]
        self.assertEqual((a["loaded"], a["state"]), ("qwen3.5-2b-text", "loading"))
        gen = {"model": "qwen3.5-0.8b", "chat": "chats/x", "phase": "writing", "elapsed": 6.0,
               "pieces": 40, "first": time.time() - 4.0, "queued": False}
        a = self.snap(models=[("qwen3.5-0.8b", "loaded")], gen=gen)["ai"]
        self.assertEqual(a["state"], "writing")
        self.assertAlmostEqual(a["gen"]["tps"], 10.0, delta=0.5)
        self.assertNotIn("first", a["gen"])

    def test_models_cached(self):
        calls = []

        def fetch():
            calls.append(1)
            return [("m", "loaded")], None
        sysmon.models_cached(fetch, 10)
        sysmon.models_cached(fetch, 10)
        self.assertEqual(len(calls), 1)
        sysmon.models_cached(fetch, 0)
        self.assertEqual(len(calls), 2)


class TestFiles(Base):
    def test_tree_shape(self):
        s = self.snap()
        tree = s["tree"]
        core = self.node(tree, "memory/core.md")
        self.assertEqual(core["size"], len("# Memory\n"))
        self.assertTrue(core["label"].startswith("Core memory"))
        self.assertFalse(self.node(tree, "memory/index.md")["exists"])
        self.assertFalse(self.node(tree, "memory/recall.sqlite")["exists"])
        self.assertFalse(self.node(tree, "memory/notes")["exists"])
        chats = self.node(tree, "memory/chats")
        self.assertEqual(chats["files"], 2)
        self.assertEqual(sorted(c["name"] for c in chats["children"]),
                         ["2026-12-18_2105.md", "2026-12-18_2231.md"])   # no .tmp, no dot files
        arch = self.node(tree, "memory/archive")
        self.assertEqual((arch["files"], arch["bytes"], arch["folders"]), (5, 500, 1))
        self.assertEqual(arch["children"], [])
        self.assertEqual(self.node(tree, "photos")["files"], 1)
        self.assertEqual(s["events"], [])                 # first request: no fake history

    def test_app_events_and_since(self):
        self.snap()
        path = os.path.join(self.b.home, "memory", "chats", "2026-12-18_2231.md")
        with open(path, "a") as f:
            f.write("## Assistant\nhello there\n")
        sysmon.note(path, "appended", "chat", delta=26)
        sysmon.note(os.path.join(self.b.home, "memory", "core.md"), "read", "chat")
        s = self.snap()
        texts = [e["text"] for e in s["events"]]
        self.assertEqual(texts, ["Transcript 2026-12-18_2231.md appended (+26 B)",
                                 "core.md read into the prompt"])   # stat change claimed by the app
        self.assertEqual(self.snap(since=s["seq"])["events"], [])
        self.assertNotIn("_at", s["events"][0])

    def test_external_writes_detected(self):
        self.snap()
        h = self.b.home
        w(h + "/memory/core.md", "# Memory\n- likes tea\n")
        w(h + "/memory/notes/2026-12-18.md", "- note\n")
        w(h + "/memory/recall.sqlite", "SQLite")
        os.remove(h + "/memory/chats/2026-12-18_2105.md")
        w(h + "/memory/archive/2026-12/2026-12-18_2105.md", "x" * 50)
        s = self.snap()
        by = {e["path"]: (e["action"], e["by"]) for e in s["events"]}
        self.assertEqual(by["memory/core.md"], ("updated", "other"))
        self.assertEqual(by["memory/notes/2026-12-18.md"], ("created", "nightly"))
        self.assertEqual(by["memory/recall.sqlite"], ("created", "nightly"))
        self.assertEqual(by["memory/chats/2026-12-18_2105.md"], ("removed", "other"))
        self.assertEqual(by["memory/archive"], ("added", "nightly"))
        self.assertEqual(self.node(s["tree"], "memory/archive")["files"], 6)
        self.assertEqual(self.node(s["tree"], "memory/notes")["files"], 1)

    def test_nightly_attribution_while_lock_held(self):
        lock = os.path.join(self.b.home, "memory", ".compact.lock")
        w(lock, "")
        w(self.b.root + "/proc/locks", "1: FLOCK  ADVISORY  WRITE 4321 b3:01:%d 0 EOF\n"
          % os.stat(lock).st_ino)
        self.snap()
        w(self.b.home + "/memory/core.md", "# Memory\n- new fact\n")
        os.remove(self.b.home + "/memory/chats/2026-12-18_2105.md")
        s = self.snap()
        texts = [e["text"] for e in s["events"]]
        self.assertIn("core.md updated by the nightly memory job (+11 B)", texts)
        self.assertIn("Transcript 2026-12-18_2105.md moved to the archive", texts)

    def test_big_folder_is_summarised(self):
        d = self.b.home + "/memory/chats"
        for i in range(sysmon.LIST_MAX + 5):
            w(d + "/old_%03d.md" % i, "y")
        s = self.snap()
        chats = self.node(s["tree"], "memory/chats")
        self.assertEqual(chats["files"], sysmon.LIST_MAX + 7)
        self.assertEqual(chats["children"], [])
        self.assertEqual(chats["more"], sysmon.LIST_MAX + 7)
        sysmon.note(d + "/old_003.md", "read", "chat")
        chats = self.node(self.snap()["tree"], "memory/chats")
        self.assertEqual([c["name"] for c in chats["children"]], ["old_003.md"])

    def test_summary_rescans_only_changed_folders(self):
        fs = sysmon.FolderSummary(self.b.home + "/memory/archive")
        fs.check(time.time())
        self.assertEqual(fs.totals()["files"], 5)
        calls = []
        orig = fs._scan_dir
        fs._scan_dir = lambda d, m: calls.append(d) or orig(d, m)
        fs.check(time.time())                                  # nothing due yet
        self.assertEqual(calls, [])
        fs.check(time.time() + sysmon.SUMMARY_CHECK_S + 1)     # due, nothing changed
        self.assertEqual(calls, [])
        sub = self.b.home + "/memory/archive/2026-11"
        w(sub + "/new.md", "z")
        os.utime(sub, (time.time() + 5, time.time() + 5))
        fs.dirty = True
        fs.check(time.time())
        self.assertEqual(calls, [sub])
        self.assertEqual(fs.totals()["files"], 6)

    def test_summary_waits_while_a_model_is_busy(self):
        fs = sysmon.FolderSummary(self.b.home + "/memory/archive")
        t = time.time()
        fs.check(t)
        calls = []
        fs._scan_dir = lambda d, m: calls.append(d)
        later = t + sysmon.SUMMARY_FULL_S + 1
        self.assertFalse(fs.check(later, busy=True))           # periodic + full: postponed
        self.assertEqual(calls, [])
        sub = self.b.home + "/memory/archive/2026-11"
        w(sub + "/new.md", "z")
        os.utime(sub, (t + 5, t + 5))
        fs.dirty = True                                        # an app event still counts,
        fs.check(later, busy=True)
        self.assertEqual(calls, [sub])                         # but only the changed folder

    def test_ring_buffer_and_coalescing(self):
        for i in range(sysmon.EVENTS_MAX + 50):
            sysmon.note("memory/notes/n%d.md" % i, "written", "chat")
        self.assertEqual(len(sysmon._events), sysmon.EVENTS_MAX)
        sysmon.note("memory/core.md", "read")
        sysmon.note("memory/core.md", "read")
        self.assertEqual(sysmon._events[-1]["count"], 2)
        self.assertEqual(sysmon._events[-2]["path"], "memory/notes/n249.md")
        self.assertEqual(len(self.snap(since=0)["events"]), sysmon.EVENTS_PER_REPLY)

    def test_note_outside_home_and_bad_input_ignored(self):
        sysmon.note("/etc/passwd", "read")
        sysmon.note(None, "read")
        self.assertEqual(len(sysmon._events), 0)

    def test_missing_home(self):
        shutil.rmtree(self.b.home)
        s = self.snap()
        self.assertFalse(s["tree"]["exists"])
        self.assertFalse(self.node(s["tree"], "memory/chats")["exists"])


class TestDemo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sysmon-demo-")
        sysmon.configure(home=os.path.join(self.tmp, "home"), root=os.path.join(self.tmp, "noroot"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_demo_when_proc_missing(self):
        self.assertTrue(sysmon.DEMO)
        s = sysmon.snapshot()
        json.dumps(s)
        self.assertTrue(s["demo"])
        self.assertEqual(len(s["cpu"]["cores"]), 4)
        self.assertEqual(len(s["temps"]), 6)
        self.assertGreater(s["mem"]["total"], 2e9)
        self.assertGreaterEqual(s["mem"]["free"], 0)
        self.assertEqual(s["tree"]["children"][0]["path"], "memory")

    def test_demo_simulates_events_over_time(self):
        sysmon.snapshot()
        sysmon._demo["last"] -= sysmon.CYCLE * sysmon.NIGHTLY_EVERY
        s = sysmon.snapshot()
        bys = set(e["by"] for e in s["events"])
        self.assertIn("chat", bys)
        self.assertTrue(any("appended" in e["text"] for e in s["events"]))

    def test_demo_values_change_smoothly(self):
        a = sysmon.snapshot()["temps"][0]["c"]
        b = sysmon.snapshot()["temps"][0]["c"]
        self.assertLess(abs(a - b), 2.0)

    def test_offline_wins_over_the_nightly_window(self):
        # Was flaky (~1 run in 13): the demo's simulated nightly job runs 14 s of every
        # 192 s of wall-clock time and turned an offline engine into "nightly". Pin the
        # clock inside that window; offline must still be offline.
        class Clock(object):
            def __init__(self, t):
                self.t = t

            def __getattr__(self, name):
                return getattr(time, name)

            def time(self):
                return self.t
        real = sysmon.time
        for x in (10.0, 30.0):   # outside / inside the simulated nightly run
            sysmon.time = Clock(sysmon.CYCLE * sysmon.NIGHTLY_EVERY * 100000 + x)
            try:
                s = sysmon.snapshot(models=None, models_error="Can't reach the AI engine")
            finally:
                sysmon.time = real
            self.assertEqual(s["ai"]["state"], "offline", "at x=%s" % x)
        # the real board too: compact.py holding its lock while llama-server is down
        a = sysmon.ai_section(None, "down", None, {"pid": 1, "since": 0}, [], time.time())
        self.assertEqual(a["state"], "offline")
        a = sysmon.ai_section([("m", "loaded")], None, None, {"pid": 1, "since": 0}, [], time.time())
        self.assertEqual(a["state"], "nightly")

    def test_demo_uses_the_real_model_list_and_offline_state(self):
        # a preview against mock_llama.py: its models, and "offline" when it is down
        s = sysmon.snapshot(models=[("a-model", "unloaded"), ("b-model", "loaded")])
        self.assertEqual([m["id"] for m in s["ai"]["models"]], ["a-model", "b-model"])
        self.assertEqual(s["ai"]["loaded"], "b-model")
        s = sysmon.snapshot(models=None, models_error="Can't reach the AI engine")
        self.assertFalse(s["ai"]["online"])
        self.assertEqual(s["ai"]["state"], "offline")
        self.assertEqual(s["ai"]["error"], "Can't reach the AI engine")
        # a real answer running in the app wins over the simulated one
        gen = {"model": "b-model", "chat": "chats/x", "phase": "search", "elapsed": 1.0,
               "pieces": 0, "first": None, "queued": False}
        s = sysmon.snapshot(models=[("b-model", "loaded")], gen=gen)
        self.assertEqual(s["ai"]["state"], "reading")
        self.assertEqual(s["ai"]["gen"]["phase"], "search")

    def test_app_notes_show_in_demo(self):
        sysmon.snapshot()
        seq = sysmon.snapshot()["seq"]
        sysmon.note(os.path.join(sysmon.HOME, "memory", "recall.sqlite"), "read", by="chat")
        s = sysmon.snapshot(since=seq)
        ev = [e for e in s["events"] if e.get("app")]
        self.assertEqual(ev[-1]["path"], "memory/recall.sqlite")
        self.assertEqual(ev[-1]["text"], "Recall index searched")


if __name__ == "__main__":
    unittest.main()
