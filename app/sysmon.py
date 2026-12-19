# -*- coding: utf-8 -*-
"""
Live system monitor for Nano Chat (Python 3.6+, stdlib only). Built and measured on a
Jetson Nano 2GB (L4T R32.7.1); on other Jetsons each sensor is looked up in a few known
places and shown as not available when none is found.

Nothing here runs on its own: no thread, no subprocess, no tegrastats. Everything is
computed when the page asks (GET /api/system, about every 2 s, only while the monitor
screen is open and visible). Between requests the module keeps a few small caches:
the previous /proc/stat sample (CPU % is the delta between two requests), the stat()
of the tracked files (to notice writes by other processes such as compact.py), folder
summaries for the big folders, and a ring buffer of the last file events.

Sources on the board (all readable by the unprivileged user, checked on a Nano 2GB with
R32.7.1; Xavier and Orin paths below are from JetPack 4/5/6 kernels, not tested on a board):
  CPU load      /proc/stat (delta between two requests), per core cpuN lines
  CPU clock     /sys/devices/system/cpu/cpuN/cpufreq/scaling_cur_freq (kHz)
                (cpuinfo_cur_freq is root-only), cpuinfo_max_freq
  Cores online  /sys/devices/system/cpu/online, present
  RAM / swap    /proc/meminfo (MemAvailable), /proc/swaps (zram vs swapfile)
  GPU load      <gpu dir>/load (0..1000; reads 0 without waking a rail-gated GPU),
                is_railgated, devfreq cur_freq/max_freq (Hz). <gpu dir> is the first of
                GPU_DIRS that has a "load" file (Nano: /sys/devices/gpu.0; Xavier:
                17000000.gv11b; Orin: 17000000.ga10b or bus@0/17000000.gpu), else the
                device behind a GPU entry in /sys/class/devfreq
  Temperatures  /sys/class/thermal/thermal_zoneN/{type,temp,trip_point_*}; zone names
                differ per board (Nano/Xavier "CPU-therm", Orin "cpu-thermal"), see ZONES
  Fan           /sys/class/hwmon/hwmonN named tegra_pwmfan / pwmfan / pwm-fan, file cur_pwm
                or pwm1 (0..255); Xavier on JetPack 4: /sys/devices/pwm-fan/cur_pwm
  Power mode    /var/lib/nvpmodel/status + names from /etc/nvpmodel.conf
  Processes     /proc/<pid>/{comm,cmdline,stat,statm} for llama-server and itself
  Nightly job   /proc/locks holding the flock of memory/.compact.lock (compact.py)

Every sensor is optional: one that is missing or unreadable is None in the reply (the
page shows it as not available) and is not looked for again until configure().

When /proc/stat does not exist (macOS preview) the module runs in DEMO mode: smoothly
varying values that look like a Jetson Nano 2GB answering chats, a file tree seeded
from the real NANO_HOME, and simulated file events. Every reply says "demo": true.

API used by nano_chat.py:
  configure(home)                          once at start
  note(path, action, by="chat")            when the app writes/reads one of its files
  ai_done(model, tps, words, seconds)      after each answer (last measured speed)
  models_cached(fetch, ttl)                wraps nano_chat.fetch_models (1 request / poll)
  snapshot(since, models, models_error, gen) -> dict for /api/system

Adding a new file or module (e.g. recall.py, notes/, index.md):
  * Code running INSIDE the nano_chat.py process reports what it does with one line,
    right after the write/read:   sysmon.note(path, "updated", by="chat", delta=nbytes)
    (path absolute or relative to NANO_HOME; see note() for the words). It only appends
    to an in-memory list, is thread-safe and never raises, so no try/except is needed.
  * Another PROCESS (compact.py at night) cannot call note(): its writes are found by
    comparing stat() of the paths in TREE between two requests, and are credited to the
    nightly job while it holds memory/.compact.lock (or did in the last 15 s), and to
    the owner in OWNERS otherwise.
  * A new path is shown in the tree once it is listed in TREE (file / db / list /
    summary); describe() has the feed sentence for it (memory/notes/, index.md and
    recall.sqlite are there already).
"""

import collections
import math
import os
import re
import threading
import time

try:
    import resource
    _RUSAGE = getattr(resource, "RUSAGE_THREAD", resource.RUSAGE_SELF)
except ImportError:  # pragma: no cover (not on Linux/macOS)
    resource = None
    _RUSAGE = None

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
EVENTS_MAX = 200          # ring buffer of file events
EVENTS_PER_REPLY = 40     # at most this many events in one reply
LIST_MAX = 40             # a folder with more entries is shown as a summary
RECENT_MAX = 8            # files shown under a summarised folder (recently touched)
SUMMARY_CHECK_S = 30      # big folders: look for changed subfolders this often
SUMMARY_FULL_S = 600      # ...and re-read every file this often (safety net)
PROC_SCAN_S = 30          # look for new llama-server processes this often
CPU_STALE_S = 60          # older CPU sample: still used, but labelled with its window
CLAIM_S = 4.0             # a stat change this close to an app event is that event
NIGHTLY_GRACE_S = 15      # changes just after compact.py finished are still its own
WARM_C = 70.0             # 70 C: GPU hot-surface alert and PLL "DRAM cooling" trips
HOT_C = 87.0              # 10 C before CPU/GPU software throttling (97 / 97.5 C)

# NVIDIA L4T R32.7 "Power Management for Jetson Nano and Jetson TX1 Devices", table
# "Thermal Specifications" (also the trip points read from sysfs on the board):
#   CPU-therm: SW throttle 97.0, HW throttle 100.5, SW shutdown 102.0, HW shutdown 102.5
#   GPU-therm: SW throttle 97.5, HW throttle 101.0, SW shutdown 102.5, HW shutdown 103.0
#   PLL-therm: DRAM cooling 70.  PMIC-Die: HW shutdown 120.  thermal-fan-est: fan on 51.
ZONES = {
    "CPU-therm": ("CPU", "The 4 processor cores. Slows down at 97 °C, shuts down at 102 °C."),
    "GPU-therm": ("GPU", "The graphics processor. Slows down at 97.5 °C, shuts down at 102.5 °C."),
    "PLL-therm": ("Clock generator", "The chip's clock circuits (PLL). Memory cooling starts at 70 °C."),
    "AO-therm": ("Always-on block", "The part of the chip that never sleeps; safety cut-off at 110 °C."),
    "PMIC-Die": ("Power chip", "The power-management chip. Reports only an alarm level "
                               "(50 °C means normal), not a live reading."),
    "thermal-fan-est": ("Fan estimate", "Average of CPU and GPU, used to drive the fan (fan on at 51 °C)."),
}
# Other boards (labels only; their limits come from each zone's trip points in sysfs).
# Xavier (JetPack 4/5) uses the same "-therm" style; Orin (JetPack 5/6) uses "-thermal".
ZONES.update({
    "AUX-therm": ("Auxiliary", "A sensor near the I/O blocks of the chip."),
    "MCPU-therm": ("CPU cluster", "The CPU cluster."),
    "Tboard_tegra": ("Board", "The module's board, near the chip."),
    "Tdiode_tegra": ("Chip diode", "A diode sensor inside the chip."),
    "cpu-thermal": ("CPU", "The processor cores."),
    "gpu-thermal": ("GPU", "The graphics processor."),
    "soc0-thermal": ("SoC 0", "A part of the chip (system on chip)."),
    "soc1-thermal": ("SoC 1", "A part of the chip (system on chip)."),
    "soc2-thermal": ("SoC 2", "A part of the chip (system on chip)."),
    "cv0-thermal": ("Vision 0", "A vision accelerator block."),
    "cv1-thermal": ("Vision 1", "A vision accelerator block."),
    "cv2-thermal": ("Vision 2", "A vision accelerator block."),
    "tj-thermal": ("Chip (hottest)", "The hottest point of the chip; it slows down near its limit."),
    "tboard-thermal": ("Board", "The module's board."),
    "tdiode-thermal": ("Chip diode", "A diode sensor inside the chip."),
})
# The texts above give the Nano's limits; other boards with the same zone names (Xavier,
# TX2) get these plain ones instead. The real limits always come from the trip points.
ZONES_OTHER = {
    "CPU-therm": ("CPU", "The processor cores."),
    "GPU-therm": ("GPU", "The graphics processor."),
    "PLL-therm": ("Clock generator", "The chip's clock circuits (PLL)."),
    "AO-therm": ("Always-on block", "The part of the chip that never sleeps."),
    "PMIC-Die": ("Power chip", "The power-management chip. May report only an alarm level, "
                               "not a live reading."),
    "thermal-fan-est": ("Fan estimate", "An estimate used to drive the fan."),
}
NANO_ZONES = ["CPU-therm", "GPU-therm", "PLL-therm", "AO-therm", "thermal-fan-est", "PMIC-Die"]
ZONE_ORDER = NANO_ZONES + [
              "cpu-thermal", "gpu-thermal", "tj-thermal", "soc0-thermal", "soc1-thermal",
              "soc2-thermal", "cv0-thermal", "cv1-thermal", "cv2-thermal", "MCPU-therm",
              "AUX-therm", "Tdiode_tegra", "Tboard_tegra", "tboard-thermal", "tdiode-thermal"]
_ZONES_CI = dict((k.lower(), k) for k in ZONES)   # names in another case still get a label

# Where the GPU's sysfs folder is (the first that has a "load" file wins).
GPU_DIRS = [
    "/sys/devices/gpu.0",                          # Nano, TX1/TX2 (JetPack 4)
    "/sys/devices/17000000.gv11b",                 # Xavier (JetPack 4)
    "/sys/devices/17000000.gp10b",                 # TX2
    "/sys/devices/platform/gpu.0",
    "/sys/devices/platform/17000000.gv11b",        # Xavier (JetPack 5)
    "/sys/devices/platform/17000000.ga10b",        # Orin (JetPack 5)
    "/sys/devices/platform/17000000.gpu",
    "/sys/devices/platform/bus@0/17000000.gpu",    # Orin (JetPack 6)
    "/sys/devices/platform/bus@0/17000000.ga10b",
]
_GPU_NAME_RE = re.compile(r"(gpu|gv11b|ga10b|gp10b|gm20b)", re.I)
# hwmon names of the fan driver, and the files that hold its PWM value (0..255).
FAN_HWMON_NAMES = ("tegra_pwmfan", "pwmfan", "pwm-fan", "pwm_fan")
FAN_PWM_FILES = ("cur_pwm", "pwm1")
FAN_DIRS = ["/sys/devices/pwm-fan", "/sys/devices/platform/pwm-fan"]   # Xavier/TX2 (JetPack 4)

# The tracked tree (relative to NANO_HOME). kind: file | db (file + sqlite side files)
# | list (folder whose files are shown) | summary (folder shown as counts/sizes).
TREE = [
    ("memory", "group", "What the AI remembers", [
        ("memory/core.md", "file", "Core memory, read by every chat"),
        ("memory/index.md", "file", "Index of the notes"),
        ("memory/recall.sqlite", "db", "Search index for recall"),
        ("memory/notes", "list", "Written by the nightly job"),
        ("memory/chats", "list", "Chat transcripts"),
        ("memory/archive", "summary", "Older transcripts, moved nightly"),
    ]),
    ("photos", "summary", "Photos sent in chats", None),
]
# Who changes a file when the app did not say it did.
OWNERS = [("memory/archive", "nightly"), ("memory/notes", "nightly"),
          ("memory/index.md", "nightly"), ("memory/recall.sqlite", "nightly")]
BY_TEXT = {"chat": "", "memory": " in the Memory editor", "nightly": " by the nightly memory job",
           "other": " outside the app", "app": ""}

# ---------------------------------------------------------------------------
# State (module level, guarded by _LOCK)
# ---------------------------------------------------------------------------
_LOCK = threading.RLock()
ROOT = "/"
HOME = os.path.abspath(os.path.expanduser(os.environ.get("NANO_HOME") or "~/nano-chat"))
DEMO = False
_static = {}                       # things read once: zones, paths, max clocks, mode names
_cpu_prev = {}                     # {"t": monotonic, "rows": {name: (total, idle)}}
_proc = {"scan": None, "pids": {}, "prev": {}}
_files = {}                        # rel path -> (size, mtime) seen at the last request
_lists = {}                        # rel dir -> {"mtime": ..., "names": [...], "dirs": [...]}
_summaries = {}                    # rel dir -> FolderSummary
_recent = {}                       # rel path -> last time an event touched it
_events = collections.deque(maxlen=EVENTS_MAX)
_seq = [0]
_last_poll = [0.0]
_nightly = {"running": False, "pid": None, "seen": 0.0, "started": None}
_busy = [False]                    # a model is generating (chat or nightly job) this request
_ai_last = {}
_models_cache = {"t": 0.0, "val": None}
_demo = {}


def P(path):
    """Absolute system path under ROOT (tests point ROOT at a fake tree)."""
    if ROOT == "/":
        return path
    return os.path.join(ROOT, path.lstrip("/"))


def configure(home=None, root="/", demo=None):
    """Call once at start. demo=None: automatic (demo when /proc/stat is missing)."""
    global ROOT, HOME, DEMO
    with _LOCK:
        ROOT = root or "/"
        if home:
            HOME = os.path.abspath(os.path.expanduser(home))
        DEMO = (not os.path.exists(P("/proc/stat"))) if demo is None else bool(demo)
        _static.clear()
        _ttl_cache.clear()
        _cpu_prev.clear()
        _proc.update(scan=None, pids={}, prev={})
        _files.clear()
        _lists.clear()
        _summaries.clear()
        _recent.clear()
        _events.clear()
        _seq[0] = 0
        _last_poll[0] = 0.0
        _nightly.update(running=False, pid=None, seen=0.0, started=None)
        _ai_last.clear()
        _models_cache.update(t=0.0, val=None)
        _demo.clear()


# ---------------------------------------------------------------------------
# Small readers
# ---------------------------------------------------------------------------
def _read(path, limit=16384):
    """Whole small file as text, or None. Raw os.open/os.read: about 4x cheaper than
    open() on the Nano (no buffered reader object); /proc and /sys files fit in one read."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except (OSError, ValueError, TypeError):
        return None
    try:
        data = os.read(fd, limit)
        if len(data) == limit and limit >= 4096:      # bigger than expected: read the rest
            parts = [data]
            while True:
                more = os.read(fd, 65536)
                if not more:
                    break
                parts.append(more)
            data = b"".join(parts)
        return data.decode("utf-8", "replace").strip()
    except OSError:
        return None
    finally:
        os.close(fd)


def _int(path):
    s = _read(path, 64)
    try:
        return int(s.split()[0])
    except (AttributeError, ValueError, IndexError):
        return None


def _cpulist(s):
    """'0-3' / '0,2-3' -> [0, 1, 2, 3]."""
    out = []
    for part in (s or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                out.extend(range(int(a), int(b) + 1))
            else:
                out.append(int(part))
        except ValueError:
            pass
    return out


def _r1(x):
    return None if x is None else round(x, 1)


_ttl_cache = {}


def _ttl(key, seconds, fn):
    """fn() at most once per `seconds` (for values that change slowly)."""
    now = time.monotonic()
    hit = _ttl_cache.get(key)
    if hit is not None and now - hit[0] < seconds:
        return hit[1]
    val = fn()
    _ttl_cache[key] = (now, val)
    return val


# ---------------------------------------------------------------------------
# CPU
# ---------------------------------------------------------------------------
def parse_stat(text):
    """/proc/stat -> {"cpu": (total, idle), "cpu0": ...}. idle includes iowait.
    guest/guest_nice are already inside user/nice, so only the first 8 fields count."""
    rows = {}
    for line in (text or "").splitlines():
        if not line.startswith("cpu"):
            break
        parts = line.split()
        try:
            vals = [int(x) for x in parts[1:9]]
        except ValueError:
            continue
        if len(vals) < 4:
            continue
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        rows[parts[0]] = (sum(vals), idle)
    return rows


def cpu_percent(prev, cur):
    """{name: pct} from two parse_stat() results (names missing in either are skipped)."""
    out = {}
    for name, (total, idle) in cur.items():
        p = prev.get(name)
        if not p:
            continue
        dt, di = total - p[0], idle - p[1]
        if dt <= 0:
            continue
        out[name] = max(0.0, min(100.0, 100.0 * (dt - di) / dt))
    return out


def _cpu_static():
    st = _static.get("cpu")
    if st is None:
        present = _cpulist(_read(P("/sys/devices/system/cpu/present"))) or list(range(os.cpu_count() or 1))
        maxes, freq = {}, []
        covered = set()
        base = P("/sys/devices/system/cpu/cpufreq")
        try:
            policies = sorted(n for n in os.listdir(base) if re.match(r"policy\d+$", n))
        except OSError:
            policies = []
        for pol in policies:      # the Nano has one policy for all 4 cores: 1 read, not 4
            d = os.path.join(base, pol)
            cpus = _cpulist((_read(os.path.join(d, "related_cpus"), 256) or "").replace(" ", ","))
            if cpus:
                freq.append((os.path.join(d, "scaling_cur_freq"), cpus))
                covered.update(cpus)
                mx = _int(os.path.join(d, "cpuinfo_max_freq"))
                for n in cpus:
                    maxes[n] = mx
        for n in present:
            if n not in covered:
                d = P("/sys/devices/system/cpu/cpu%d/cpufreq" % n)
                freq.append((os.path.join(d, "scaling_cur_freq"), [n]))
                maxes[n] = _int(os.path.join(d, "cpuinfo_max_freq"))
        st = _static["cpu"] = {"present": present, "max": maxes, "freq": freq,
                               "stat": P("/proc/stat"), "online": P("/sys/devices/system/cpu/online"),
                               "loadavg": P("/proc/loadavg")}
    return st


def read_cpu(now):
    st = _cpu_static()
    cur = parse_stat(_read(st["stat"]))
    prev = _cpu_prev.get("rows")
    window = (now - _cpu_prev["t"]) if prev else None
    pct = cpu_percent(prev, cur) if prev else {}
    _cpu_prev.update(t=now, rows=cur)
    online = set(_cpulist(_read(st["online"], 256)) or st["present"])
    khz_of = {}
    for path, cpus in st["freq"]:
        if any(n in online for n in cpus):
            k = _int(path)
            for n in cpus:
                khz_of[n] = k
    cores = []
    for n in st["present"]:
        on = n in online and ("cpu%d" % n) in cur
        khz = khz_of.get(n) if on else None
        mx = st["max"].get(n)
        cores.append({"id": n, "online": on, "pct": _r1(pct.get("cpu%d" % n)) if on else None,
                      "mhz": int(khz // 1000) if khz else None,
                      "max_mhz": int(mx // 1000) if mx else None})
    mhz = [c["mhz"] for c in cores if c["mhz"]]
    maxs = [c["max_mhz"] for c in cores if c["max_mhz"]]
    load = (_read(st["loadavg"], 256) or "").split()
    try:
        loadavg = [float(x) for x in load[:3]]
    except ValueError:
        loadavg = None
    return {"pct": _r1(pct.get("cpu")), "window": _r1(window), "cores": cores,
            "mhz": max(mhz) if mhz else None, "max_mhz": max(maxs) if maxs else None,
            "loadavg": loadavg or None, "count": len(st["present"]), "online": len(online)}


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------
_MEM_KEYS = ("MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "SwapTotal", "SwapFree")


def parse_meminfo(text, keys=_MEM_KEYS):
    """{key: bytes} for the keys asked (stops reading once it has them all)."""
    out = {}
    want = len(keys)
    for line in (text or "").splitlines():
        k, _, v = line.partition(":")
        if k in keys:
            try:
                out[k] = int(v.split()[0]) * 1024
            except (ValueError, IndexError):
                continue
            if len(out) == want:
                break
    return out


def read_mem():
    m = parse_meminfo(_read(P("/proc/meminfo")))
    total = m.get("MemTotal")
    if not total:
        return None
    avail = m.get("MemAvailable")
    if avail is None:
        avail = m.get("MemFree", 0) + m.get("Buffers", 0) + m.get("Cached", 0)
    stotal = m.get("SwapTotal", 0)
    swap = {"total": stotal, "used": stotal - m.get("SwapFree", 0)}
    swap.update(_ttl("swaps", 10, _read_swaps))
    return {"total": total, "available": avail, "used": total - avail,
            "cached": m.get("Cached", 0) + m.get("Buffers", 0), "free": m.get("MemFree", 0),
            "swap": swap}


def _read_swaps():
    """zram vs swapfile split (from /proc/swaps; refreshed every 10 s)."""
    zram = sfile = 0
    devices = []
    for line in (_read(P("/proc/swaps"), 4096) or "").splitlines()[1:]:
        f = line.split()
        if len(f) < 4:
            continue
        try:
            size, used = int(f[2]) * 1024, int(f[3]) * 1024
        except ValueError:
            continue
        kind = "zram" if "/zram" in f[0] else "file"
        if kind == "zram":
            zram += used
        else:
            sfile += used
        devices.append({"name": f[0].rsplit("/", 1)[-1], "kind": kind, "size": size, "used": used})
    return {"zram_used": zram, "file_used": sfile,
            "zram_size": sum(d["size"] for d in devices if d["kind"] == "zram"),
            "file_size": sum(d["size"] for d in devices if d["kind"] == "file")}


# ---------------------------------------------------------------------------
# GPU, fan, power mode
# ---------------------------------------------------------------------------
def _gpu_static():
    st = _static.get("gpu")
    if st is None:
        base = None
        for d in GPU_DIRS:
            if os.path.exists(P(d + "/load")):
                base = P(d)
                break
        devfreq = None
        if base:
            try:
                for name in sorted(os.listdir(os.path.join(base, "devfreq"))):
                    devfreq = os.path.join(base, "devfreq", name)
                    break
            except OSError:
                pass
        if devfreq is None:
            # /sys/class/devfreq/<addr>.gpu (or .gv11b / .ga10b): the GPU's clock, and
            # its "device" link leads to the GPU folder when GPU_DIRS had none.
            cls = P("/sys/class/devfreq")
            try:
                names = sorted(n for n in os.listdir(cls) if _GPU_NAME_RE.search(n))
            except OSError:
                names = []
            for name in names:
                d = os.path.join(cls, name)
                if base is None:
                    dev = os.path.realpath(os.path.join(d, "device"))
                    if os.path.exists(os.path.join(dev, "load")):
                        base = dev
                if os.path.exists(os.path.join(d, "cur_freq")):
                    devfreq = d
                    break
        mx = _int(os.path.join(devfreq, "max_freq")) if devfreq else None
        st = _static["gpu"] = {"load": os.path.join(base, "load") if base else None, "max": mx,
                               "railgated": os.path.join(base, "is_railgated") if base else None,
                               "freq": os.path.join(devfreq, "cur_freq") if devfreq else None}
    return st


def read_gpu():
    st = _gpu_static()
    load = _int(st["load"]) if st["load"] else None
    if load is None:
        return None
    rg = _read(st["railgated"], 16) if st["railgated"] else None
    hz = _int(st["freq"]) if st["freq"] else None
    return {"pct": _r1(max(0, min(1000, load)) / 10.0),
            "sleeping": (rg == "yes") if rg is not None else None,
            "mhz": int(hz // 1000000) if hz else None,
            "max_mhz": int(st["max"] // 1000000) if st["max"] else None}


def _find_fan():
    """(pwm file, max value) of the fan, or None (no fan, or a board without the driver)."""
    base = P("/sys/class/hwmon")
    try:
        hw = sorted(os.listdir(base))
    except OSError:
        hw = []
    dirs = [os.path.join(base, h) for h in hw
            if (_read(os.path.join(base, h, "name"), 64) or "") in FAN_HWMON_NAMES]
    dirs += [P(d) for d in FAN_DIRS]
    for d in dirs:
        for f in FAN_PWM_FILES:
            path = os.path.join(d, f)
            if _int(path) is not None:
                return (path, _int(os.path.join(d, "pwm_cap")) or 255)
    return None


def read_fan():
    path = _static.get("fan", 0)
    if path == 0:
        path = _static["fan"] = _find_fan()
    if not path:
        return None
    pwm = _int(path[0])
    if pwm is None:
        return None
    return {"pct": _r1(max(0.0, min(100.0, 100.0 * pwm / path[1])))}


def read_power_mode():
    names = _static.get("modes")
    if names is None:
        names = {}
        conf = _read(P("/var/lib/nvpmodel/conf_file_path"), 512) or "/etc/nvpmodel.conf"
        for m in re.finditer(r"<\s*POWER_MODEL\s+ID=(\d+)\s+NAME=([^\s>]+)", _read(P(conf), 1 << 20) or ""):
            names[int(m.group(1))] = m.group(2)
        _static["modes"] = names
    s = _ttl("nvpmodel", 30, lambda: _read(P("/var/lib/nvpmodel/status"), 128))
    m = re.search(r"pmode:(\d+)", s or "")
    if not m:
        return None
    mid = int(m.group(1))
    return {"id": mid, "name": names.get(mid) or ("mode %d" % mid)}


# ---------------------------------------------------------------------------
# Temperatures
# ---------------------------------------------------------------------------
def _thermal_static():
    zones = _static.get("zones")
    if zones is None:
        zones = []
        # Nano (tegra210) or unknown board: keep the Nano texts; any other Jetson: plain ones
        compat = _read(P("/proc/device-tree/compatible"), 1024)
        nano = compat is None or "tegra210" in compat
        base = P("/sys/class/thermal")
        try:
            names = os.listdir(base)
        except OSError:
            names = []
        for name in names:
            m = re.match(r"thermal_zone(\d+)$", name)
            if not m:
                continue
            d = os.path.join(base, name)
            ztype = _read(os.path.join(d, "type"), 64)
            if not ztype:
                continue
            trips = []
            for i in range(32):
                t = _int(os.path.join(d, "trip_point_%d_temp" % i))
                if t is None:
                    if not os.path.exists(os.path.join(d, "trip_point_%d_temp" % i)):
                        break
                    continue
                trips.append((t / 1000.0, _read(os.path.join(d, "trip_point_%d_type" % i), 32) or ""))
            passive = [t for t, k in trips if k == "passive" and t > 0]
            critical = [t for t, k in trips if k == "critical" and t > 0]
            known = _ZONES_CI.get(ztype.lower())
            if known in ZONES_OTHER and not nano:
                known_text = ZONES_OTHER[known]
            else:
                known_text = ZONES.get(known)
            label, about = known_text if known_text else (
                re.sub(r"-therm(al)?$", "", ztype).replace("_", " "), "")
            zones.append({"n": int(m.group(1)), "path": os.path.join(d, "temp"), "id": ztype,
                          "label": label, "about": about,
                          "throttle": min(passive) if passive else None,
                          "shutdown": min(critical) if critical else None,
                          "coarse": ztype == "PMIC-Die"})
        order = dict((z.lower(), i) for i, z in enumerate(ZONE_ORDER))
        zones.sort(key=lambda z: (order.get(z["id"].lower(), 99), z["n"]))
        _static["zones"] = zones
    return zones


def temp_level(c, throttle=None):
    if c is None:
        return None
    if c >= HOT_C or (throttle is not None and throttle >= 90 and c >= throttle):
        return "hot"
    if c >= WARM_C:
        return "warm"
    return "normal"


def read_temps():
    out = []
    for z in _thermal_static():
        mc = _int(z["path"])
        c = None if mc is None or mc < -40000 or mc > 200000 else mc / 1000.0
        out.append({"id": z["id"], "label": z["label"], "about": z["about"], "c": _r1(c),
                    "level": "normal" if z["coarse"] and c is not None and c < 100
                    else temp_level(c, z["throttle"]),
                    "throttle": z["throttle"], "shutdown": z["shutdown"], "coarse": z["coarse"]})
    return out


# ---------------------------------------------------------------------------
# Processes: llama-server (router + model), this app, compact.py
# ---------------------------------------------------------------------------
_TCK = (os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100) or 100
_PAGE = (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096) or 4096


def _proc_ticks_rss(pid):
    """(utime+stime ticks, RSS bytes) from one read of /proc/<pid>/stat."""
    s = _read(P("/proc/%s/stat" % pid), 2048)
    if not s:
        return None
    try:
        rest = s.rsplit(")", 1)[1].split()
        ticks = int(rest[11]) + int(rest[12])       # fields 14, 15 (utime, stime)
        rss = int(rest[21]) * _PAGE                 # field 24 (rss, pages)
    except (IndexError, ValueError):
        return None
    return ticks, rss


def _scan_llama():
    found = {}
    try:
        names = os.listdir(P("/proc"))
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        if _read(P("/proc/%s/comm" % name), 64) != "llama-server":
            continue
        cmd = (_read(P("/proc/%s/cmdline" % name), 8192) or "").split("\0")
        if "--models-dir" in cmd:
            found[name] = {"role": "router", "model": None}
        else:
            alias = None
            if "--alias" in cmd:
                i = cmd.index("--alias")
                alias = cmd[i + 1] if i + 1 < len(cmd) else None
            found[name] = {"role": "model", "model": alias}
    return found


def read_procs(now, want_model=None, extra=None):
    """[{"role", "model", "pid", "rss", "cpu"}]: cpu is % of the whole CPU (4 cores = 100)."""
    pids = _proc["pids"]
    stale = (_proc["scan"] is None or now - _proc["scan"] > PROC_SCAN_S
             or (want_model and not any(v["model"] == want_model for v in pids.values())
                 and now - _proc["scan"] > 3))
    if stale:
        pids = _proc["pids"] = _scan_llama()
        _proc["scan"] = now
    items = dict(pids)
    items["self"] = {"role": "app", "model": None}
    for pid, role in (extra or {}).items():
        items[str(pid)] = {"role": role, "model": None}
    ncpu = max(1, len(_cpu_static()["present"]))
    out, prev = [], _proc["prev"]
    newprev = {}
    for pid, info in items.items():
        tr = _proc_ticks_rss(pid)
        if tr is None:
            if pid in pids:
                _proc["scan"] = None          # a llama-server process went away: rescan next time
            continue
        ticks, rss = tr
        cpu = None
        p = prev.get(pid)
        if p and now > p[0] and ticks >= p[1]:
            cpu = 100.0 * (ticks - p[1]) / _TCK / (now - p[0]) / ncpu
        newprev[pid] = (now, ticks)
        out.append({"role": info["role"], "model": info["model"],
                    "pid": os.getpid() if pid == "self" else int(pid),
                    "rss": rss, "cpu": _r1(min(100.0, cpu)) if cpu is not None else None})
    _proc["prev"] = newprev
    order = {"model": 0, "router": 1, "nightly": 2, "app": 3}
    out.sort(key=lambda x: order.get(x["role"], 9))
    return out


def compact_lock_holder():
    """pid of the process holding memory/.compact.lock (compact.py running), else None.
    Reads /proc/locks; never touches the lock itself."""
    try:
        st = os.stat(os.path.join(HOME, "memory", ".compact.lock"))
    except OSError:
        return None
    for line in (_read(P("/proc/locks"), 1 << 16) or "").splitlines():
        f = line.replace("->", " ").split()
        if len(f) < 6 or f[1] not in ("FLOCK", "POSIX", "OFDLCK"):
            continue
        try:
            ino = int(f[5].rsplit(":", 1)[1])
        except (IndexError, ValueError):
            continue
        if ino == st.st_ino:
            try:
                return int(f[4])
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------------------
# File events
# ---------------------------------------------------------------------------
def _rel(path):
    p = str(path)
    if os.path.isabs(p):
        try:
            p = os.path.relpath(p, HOME)
        except ValueError:
            return None
        if p.startswith(".."):
            return None
    return p.replace(os.sep, "/").strip("/")


def _size_text(n):
    n = abs(n)
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1048576.0)


def describe(rel, action, by, delta=None, count=1):
    """One plain sentence for the activity feed."""
    name = rel.rsplit("/", 1)[-1]
    who = BY_TEXT.get(by, "")
    plus = ""
    if delta and action in ("appended", "updated", "written"):
        plus = " (%s%s)" % ("+" if delta > 0 else "-", _size_text(delta))
    if rel.startswith("memory/chats/"):
        what = {"created": "New transcript %s", "appended": "Transcript %s appended",
                "read": "Transcript %s opened", "removed": "Transcript %s removed",
                "moved": "Transcript %s moved to the archive"}.get(action, "Transcript %s " + action)
        return (what % name) + plus + ("" if action == "moved" else who)
    if rel == "memory/core.md":
        if action == "read":
            return "core.md read into the prompt"
        return "core.md %s%s%s" % ("created" if action == "created" else "updated", who, plus)
    if rel == "memory/notes":
        return "Chat notes %s%s" % ("listed" if action == "read" else action, who)
    if rel.startswith("memory/notes/"):
        if action == "read":
            return "Note %s read" % name
        return "Note %s %s%s%s" % (name, "written" if action in ("created", "written") else action, who, plus)
    if rel == "memory/index.md":
        return "Notes index %s%s" % ("read" if action == "read" else "updated", "" if action == "read" else who)
    if rel.startswith("memory/recall.sqlite"):
        return "Recall index %s%s" % ("searched" if action == "read" else "updated", "" if action == "read" else who)
    if rel == "memory/archive" or rel.startswith("memory/archive/"):
        if count > 1 or rel == "memory/archive":
            return "%d file%s %s the archive%s" % (count, "s" if count != 1 else "",
                                                 "left" if action == "removed" else "added to", who)
        return "%s %s the archive%s" % (name, "removed from" if action == "removed" else "added to", who)
    if rel == "photos" or rel.startswith("photos/"):
        if count > 1 or rel == "photos":
            return "%d photo%s %s%s" % (count, "s" if count != 1 else "",
                                       "removed" if action == "removed" else "saved", who)
        return "Photo %s %s%s" % ("/".join(rel.split("/")[-2:]), "shown" if action == "read" else
                                  ("removed" if action == "removed" else "saved"), who)
    return "%s %s%s%s" % (name, action, who, plus)


def _push(rel, action, by, t=None, delta=None, count=1, text=None):
    now = time.time()
    t = now if t is None else t
    last = _events[-1] if _events else None
    if (last and last["path"] == rel and last["action"] == action and last["by"] == by
            and now - last["_at"] < 1.5):
        last["count"] += count
        last["t"] = max(last["t"], t)
        if delta:
            last["delta"] = (last["delta"] or 0) + delta
        last["text"] = text or describe(rel, action, by, last["delta"], last["count"])
        _seq[0] += 1
        last["seq"] = _seq[0]
        _events.remove(last)
        _events.append(last)
        _recent[rel] = now
        return last
    _seq[0] += 1
    ev = {"seq": _seq[0], "t": t, "_at": now, "path": rel, "action": action, "by": by,
          "delta": delta, "count": count,
          "text": text or describe(rel, action, by, delta, count)}
    _events.append(ev)
    _recent[rel] = now
    return ev


def note(path, action, by="chat", delta=None):
    """The app says it wrote/read one of its files, for the activity feed and the glow in
    the file tree. Cheap (a list append under a lock); safe from any thread; never raises.

    path    absolute, or relative to NANO_HOME ("memory/recall.sqlite"); outside it: ignored
    action  created | appended | written | updated | read | removed | moved
    by      who did it: chat (while answering) | memory (Memory editor) | photos | app |
            nightly (the nightly job, when it runs inside this process)
    delta   bytes added (optional, shown as "+1.2 KB")

    Examples:   sysmon.note(CORE_PATH, "read", by="chat")
                sysmon.note(db_path, "read", by="chat")          # "Recall index searched"
                sysmon.note(note_path, "created", by="nightly")  # "Note x.md written by ..."
    The same path+action+by within 1.5 s is counted once ("x3"), so calling it in a loop
    is fine."""
    try:
        rel = _rel(path) if path else None
        if not rel:
            return
        with _LOCK:
            ev = _push(rel, action, by, delta=delta)
            ev["app"] = True
            if DEMO:
                _demo_touch(rel, action)
    except Exception:
        pass


def ai_done(model, tps=None, words=None, seconds=None):
    """After an answer: remember the last measured speed (from llama.cpp timings)."""
    with _LOCK:
        _ai_last.update(model=model, tps=tps, words=words, seconds=seconds, t=time.time())


def models_cached(fetch, ttl=1.5):
    """Call nano_chat.fetch_models() at most once per ttl seconds, whatever the number of
    open monitor screens. Returns what fetch returned: ([(id, status)], error)."""
    with _LOCK:
        c = _models_cache
        if c["val"] is not None and time.time() - c["t"] < ttl:
            return c["val"]
    val = fetch()
    with _LOCK:
        _models_cache.update(t=time.time(), val=val)
    return val


# ---------------------------------------------------------------------------
# File tree
# ---------------------------------------------------------------------------
class FolderSummary(object):
    """Counts and sizes of a big folder without stat-ing every file on every request.
    Per subfolder it keeps (mtime, files, bytes, newest). A check stats the folders only
    and re-reads just those whose mtime changed (files are added/removed/renamed there;
    archive and photo files are written once). A full re-read runs every SUMMARY_FULL_S."""

    def __init__(self, path):
        self.path = path
        self.dirs = {}           # abs dir -> [mtime, files, bytes, newest_name, newest_mtime, subdirs]
        self.checked = 0.0
        self.full = 0.0
        self.top_mtime = None
        self.dirty = True
        self.cost = 0.0

    def _scan_dir(self, d, st_mtime):
        files = size = 0
        newest, newest_m = None, 0.0
        subdirs = []
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith(".") or e.name.endswith(".tmp"):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            subdirs.append(e.path)
                            continue
                        s = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files += 1
                    size += s.st_size
                    if s.st_mtime > newest_m:
                        newest, newest_m = e.path, s.st_mtime
        except OSError:
            return None
        return [st_mtime, files, size, newest, newest_m, subdirs]

    def check(self, now, force=False, busy=False):
        """Returns True when something was re-read. busy (a model is generating): only
        react to a changed top folder or an app event, postpone the periodic checks."""
        t0 = time.time()
        try:
            top = os.stat(self.path).st_mtime
        except OSError:
            self.dirs.clear()
            self.top_mtime = None
            return False
        changed_top = top != self.top_mtime
        if busy and not (force or self.dirty or changed_top):
            return False
        full = force or (now - self.full > SUMMARY_FULL_S and not busy)
        if not (full or self.dirty or changed_top or now - self.checked > SUMMARY_CHECK_S):
            return False
        self.top_mtime = top
        self.dirty = False
        self.checked = now
        if full:
            self.full = now
        changed = False
        seen = set()
        todo = [self.path]
        while todo:
            d = todo.pop()
            seen.add(d)
            try:
                m = os.stat(d).st_mtime
            except OSError:
                continue
            cur = self.dirs.get(d)
            if full or cur is None or cur[0] != m:
                cur = self._scan_dir(d, m)
                if cur is None:
                    continue
                self.dirs[d] = cur
                changed = True
            todo.extend(cur[5])
        for d in list(self.dirs):
            if d not in seen:
                del self.dirs[d]
                changed = True
        self.cost = time.time() - t0
        return changed

    def totals(self):
        files = sum(v[1] for v in self.dirs.values())
        size = sum(v[2] for v in self.dirs.values())
        newest = max(self.dirs.values(), key=lambda v: v[4]) if self.dirs else None
        return {"files": files, "bytes": size, "folders": max(0, len(self.dirs) - 1),
                "newest": _rel(newest[3]) if newest and newest[3] else None,
                "newest_mtime": newest[4] if newest and newest[3] else None}


def _stat(path):
    try:
        s = os.stat(path)
    except OSError:
        return None
    return (s.st_size, s.st_mtime)


def _db_stat(path):
    """sqlite file + its -wal / -journal (writes show there first)."""
    size, mtime, any_ = 0, 0.0, False
    for suffix in ("", "-wal", "-journal"):
        s = _stat(path + suffix)
        if s:
            any_ = True
            size += s[0]
            mtime = max(mtime, s[1])
    return (size, mtime) if any_ else None


def _owner(rel, nightly_now):
    if nightly_now:
        return "nightly"
    for prefix, who in OWNERS:
        if rel == prefix or rel.startswith(prefix + "/"):
            return who
    return "other"


def _claimed(rel, since):
    """An app event for this path since the last request explains the change."""
    for ev in reversed(_events):
        if ev["_at"] < since - CLAIM_S:
            break
        if ev.get("app") and ev["path"] == rel and ev["action"] != "read":
            return True
    return False


def _diff_file(rel, new, nightly_now, first, since):
    old = _files.get(rel)
    _files[rel] = new
    if first or old == new:
        return
    if old is None and new is None:
        return
    if _claimed(rel, since):
        return
    by = _owner(rel, nightly_now)
    if new is None:
        moved = by == "nightly" and rel.startswith("memory/chats/")
        _push(rel, "moved" if moved else "removed", by)
    elif old is None:
        _push(rel, "created", by, t=new[1], delta=new[0])
    else:
        d = new[0] - old[0]
        action = "appended" if d > 0 and rel.startswith("memory/chats/") else "updated"
        _push(rel, action, by, t=new[1], delta=d or None)


def _node(rel, kind, label, size=None, mtime=None, exists=True):
    return {"path": rel, "name": rel.rsplit("/", 1)[-1], "kind": kind, "label": label,
            "size": size, "mtime": mtime, "exists": exists}


def _list_node(rel, label, now, nightly_now, first, since):
    d = os.path.join(HOME, rel)
    node = _node(rel, "dir", label)
    try:
        m = os.stat(d).st_mtime
    except OSError:
        node["exists"] = False
        node["children"] = []
        node["files"] = 0
        for k in [k for k in _files if k.startswith(rel + "/")]:
            _diff_file(k, None, nightly_now, first, since)
            _files.pop(k, None)
        _lists.pop(rel, None)
        return node
    cache = _lists.get(rel)
    if cache is None or cache["mtime"] != m:
        names, dirs = [], []
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith(".") or e.name.endswith(".tmp"):
                        continue
                    try:
                        (dirs if e.is_dir(follow_symlinks=False) else names).append(e.name)
                    except OSError:
                        pass
        except OSError:
            pass
        cache = _lists[rel] = {"mtime": m, "names": sorted(names), "dirs": sorted(dirs)}
    names = cache["names"]
    big = len(names) > LIST_MAX
    if big:
        summ = _summaries.get(rel)
        if summ is None:
            summ = _summaries[rel] = FolderSummary(d)
        summ.check(now, busy=_busy[0])
        node.update(summ.totals())
        recent = sorted((k for k in _recent if k.startswith(rel + "/") and k.rsplit("/", 1)[-1] in names),
                        key=lambda k: -_recent[k])[:RECENT_MAX]
        shown = [k.rsplit("/", 1)[-1] for k in recent]
        node["more"] = len(names) - len(shown)
    else:
        shown = names
        node["files"] = len(names)
    known = set(k for k in _files if k.startswith(rel + "/") and "/" not in k[len(rel) + 1:])
    children = []
    total = 0
    for n in shown:
        k = rel + "/" + n
        s = _stat(os.path.join(d, n))
        _diff_file(k, s, nightly_now, first, since)
        known.discard(k)
        if s:
            total += s[0]
            children.append(_node(k, "file", None, s[0], s[1]))
    for k in known:   # gone since the last request (or now hidden in a big folder)
        if not big or k.rsplit("/", 1)[-1] not in names:
            _diff_file(k, None, nightly_now, first, since)
        _files.pop(k, None)
    for sub in cache["dirs"][:RECENT_MAX]:
        children.append(_summary_node(rel + "/" + sub, None, now, nightly_now, first, since))
    if not big:
        node["bytes"] = total + sum(c.get("bytes") or 0 for c in children if c["kind"] == "dir")
    children.sort(key=lambda c: (c["kind"] != "dir", -(c.get("mtime") or c.get("newest_mtime") or 0)))
    node["children"] = children
    return node


def _summary_node(rel, label, now, nightly_now, first, since):
    d = os.path.join(HOME, rel)
    summ = _summaries.get(rel)
    if summ is None:
        summ = _summaries[rel] = FolderSummary(d)
    if any(ev.get("app") and ev["path"].startswith(rel + "/") and ev["_at"] >= since
           for ev in list(_events)[-20:]):
        summ.dirty = True
    summ.check(now, busy=_busy[0])
    node = _node(rel, "dir", label, exists=summ.top_mtime is not None)
    node.update(summ.totals())
    key = rel + "/"
    old = _files.get(key)
    new = (node["files"], node["bytes"])
    _files[key] = new
    if not first and old is not None and old != new and node["exists"]:
        dn = new[0] - old[0]
        if dn and not _claimed_prefix(key, since):
            by = _owner(rel, nightly_now)
            _push(rel, "added" if dn > 0 else "removed", by, count=abs(dn), delta=new[1] - old[1])
    # files touched recently (by events) are shown under the summary
    recent = sorted((k for k in _recent if k.startswith(key)), key=lambda k: -_recent[k])[:RECENT_MAX]
    kids = []
    for k in recent:
        s = _stat(os.path.join(HOME, k))
        if s:
            kids.append(_node(k, "file", None, s[0], s[1]))
    node["children"] = kids
    node["more"] = max(0, node["files"] - len(kids))
    return node


def _claimed_prefix(prefix, since):
    for ev in reversed(_events):
        if ev["_at"] < since - CLAIM_S:
            break
        if ev.get("app") and ev["path"].startswith(prefix):
            return True
    return False


def build_tree(now, nightly_now):
    first = _last_poll[0] == 0.0
    since = _last_poll[0]

    def build(spec):
        rel, kind, label, kids = spec
        if kind == "group":
            node = _node(rel, "dir", label, exists=os.path.isdir(os.path.join(HOME, rel)))
            node["children"] = [build(k + (None,) if len(k) == 3 else k) for k in kids]
            node["bytes"] = sum(c.get("bytes") or c.get("size") or 0 for c in node["children"])
            return node
        if kind == "file" or kind == "db":
            path = os.path.join(HOME, rel)
            s = _db_stat(path) if kind == "db" else _stat(path)
            _diff_file(rel, s, nightly_now, first, since)
            return _node(rel, "file", label, s[0] if s else None, s[1] if s else None, s is not None)
        if kind == "list":
            return _list_node(rel, label, now, nightly_now, first, since)
        return _summary_node(rel, label, now, nightly_now, first, since)

    root = {"path": "", "name": os.path.basename(HOME) or HOME, "kind": "dir", "label": "Nano Chat data",
            "exists": os.path.isdir(HOME), "children": [build(s) for s in TREE]}
    root["bytes"] = sum(c.get("bytes") or 0 for c in root["children"])
    return root


# ---------------------------------------------------------------------------
# AI status
# ---------------------------------------------------------------------------
def ai_section(models, error, gen, nightly, procs, now):
    out = {"online": models is not None, "error": error, "models": [], "loaded": None,
           "state": "offline" if models is None else "idle", "gen": None, "nightly": nightly,
           "last": dict(_ai_last) if _ai_last else None, "proc": None}
    for mid, status in (models or []):
        out["models"].append({"id": mid, "status": status or "loaded"})
        if status in (None, "loaded", "loading") and out["loaded"] is None:
            out["loaded"] = mid
            if status == "loading":
                out["state"] = "loading"
    if gen:
        g = dict(gen)
        first = g.pop("first", None)
        pieces = g.get("pieces") or 0
        if first and now - first > 0.5 and pieces > 2:
            g["tps"] = round(pieces / (now - first), 1)
        out["gen"] = g
        out["state"] = "queued" if g.get("queued") else (
            "writing" if pieces else ("loading" if out["state"] == "loading" else "reading"))
    elif nightly and models is not None:
        # an unreachable llama-server stays "offline": the nightly job can't be using it
        out["state"] = "nightly"
    for p in procs or []:
        if p["role"] == "model":
            out["proc"] = {"rss": p["rss"], "cpu": p["cpu"], "model": p["model"]}
            if not out["loaded"] and p["model"]:
                out["loaded"] = p["model"]
            break
    return out


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
_THREAD_CLOCK = getattr(time, "CLOCK_THREAD_CPUTIME_ID", None)


def _cpu_time():
    """CPU seconds of this thread (ns precision; rusage ticks are 4 ms on the Nano)."""
    if _THREAD_CLOCK is not None:
        try:
            return time.clock_gettime(_THREAD_CLOCK)
        except (OSError, AttributeError):
            pass
    if resource is not None:
        r = resource.getrusage(_RUSAGE)
        return r.ru_utime + r.ru_stime
    return time.process_time()


def snapshot(since=0, models=None, models_error=None, gen=None):
    """Everything the monitor screen shows, as a JSON-ready dict. since: the last event
    seq the page has seen (it gets only newer events). models: nano_chat.fetch_models()[0]
    ([(id, status)]) or None if llama-server is unreachable. gen: the running generation
    {"model", "chat", "phase", "elapsed", "pieces" (stream pieces so far), "first"
    (epoch of the first piece), "queued"} or None."""
    c0, w0 = _cpu_time(), time.time()
    with _LOCK:
        if DEMO:
            out = _demo_snapshot(since, gen, models, models_error)
        else:
            out = _real_snapshot(since, models, models_error, gen)
        _last_poll[0] = time.time()
        out["cost"] = {"cpu_ms": round((_cpu_time() - c0) * 1000.0, 2),
                       "wall_ms": round((time.time() - w0) * 1000.0, 2)}
    return out


def _events_since(since):
    try:
        since = int(since or 0)
    except (TypeError, ValueError):
        since = 0
    if since > _seq[0]:
        since = 0          # the server restarted: send what we have
    evs = [e for e in _events if e["seq"] > since][-EVENTS_PER_REPLY:]
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in evs]


def _real_snapshot(since, models, models_error, gen):
    now_m = time.monotonic()
    now = time.time()
    pid = compact_lock_holder()
    if pid:
        if not _nightly["running"]:
            _nightly["started"] = now
        _nightly.update(running=True, pid=pid, seen=now)
    else:
        _nightly.update(running=False, pid=None)
    nightly_now = bool(pid) or (now - _nightly["seen"] < NIGHTLY_GRACE_S)
    loaded = None
    for mid, status in (models or []):
        if status in (None, "loaded"):
            loaded = mid
            break
    _busy[0] = bool(gen) or bool(pid)
    procs = read_procs(now_m, loaded, {pid: "nightly"} if pid else None)
    tree = build_tree(now, nightly_now)
    nightly = {"pid": pid, "since": _nightly["started"]} if pid else None
    return {
        "demo": False, "now": now, "seq": _seq[0],
        "cpu": read_cpu(now_m), "mem": read_mem(), "gpu": read_gpu(), "temps": read_temps(),
        "fan": read_fan(), "power": read_power_mode(), "uptime": _uptime(), "procs": procs,
        "ai": ai_section(models, models_error, gen, nightly, procs, now),
        "tree": tree, "events": _events_since(since),
        "levels": {"warm": WARM_C, "hot": HOT_C},
    }


def _uptime():
    """Seconds since boot: /proc/uptime once, then the monotonic clock (no suspend on the Nano)."""
    base = _static.get("uptime")
    if base is None:
        s = _read(P("/proc/uptime"), 128)
        try:
            base = _static["uptime"] = (float(s.split()[0]), time.monotonic())
        except (AttributeError, ValueError, IndexError):
            return None
    return int(base[0] + time.monotonic() - base[1])


# ---------------------------------------------------------------------------
# Demo mode (macOS preview): smooth fake values for a Jetson Nano 2GB answering chats,
# a virtual tree seeded from the real NANO_HOME, simulated events. Nothing is written.
# ---------------------------------------------------------------------------
CYCLE = 48.0            # one chat answer every 48 s
NIGHTLY_EVERY = 4       # every 4th cycle the nightly job runs (at 26..40 s)
PHOTO_EVERY = 3


def _wave(t, *parts):
    return sum(a * math.sin(t / p + ph) for a, p, ph in parts)


def _demo_busy(t):
    """0..1 CPU busy of the model process at time t (by the cycle)."""
    k, x = divmod(t, CYCLE)
    if x < 1.0:
        return 0.15
    if x < 4.5:
        return 0.97                              # reading the prompt
    if x < 22.0:
        return 0.84 + 0.05 * math.sin(t * 1.7)    # writing
    if int(k) % NIGHTLY_EVERY == 0 and 26.0 <= x < 40.0:
        return 0.9                                # nightly job uses the model
    return 0.0


def _demo_seed():
    """Virtual tree: real file names/sizes from NANO_HOME where they exist, else invented."""
    now = time.time()
    files = {}

    def real(rel):
        s = _stat(os.path.join(HOME, rel))
        return s

    for rel, size in (("memory/core.md", 2140), ("memory/index.md", 860), ("memory/recall.sqlite", 98304)):
        s = _db_stat(os.path.join(HOME, rel)) if rel.endswith(".sqlite") else real(rel)
        files[rel] = list(s) if s else [size, now - 3600 * 7]
    for sub, invent in (("memory/chats", ["2026-12-18_2105.md", "2026-12-18_2231.md"]),
                        ("memory/notes", ["2026-12-16.md", "2026-12-17.md"])):
        names = []
        try:
            names = sorted(n for n in os.listdir(os.path.join(HOME, sub))
                           if not n.startswith(".") and not n.endswith(".tmp"))[-LIST_MAX:]
        except OSError:
            pass
        for i, n in enumerate(names or invent):
            s = real(sub + "/" + n)
            files[sub + "/" + n] = list(s) if s else [1800 + 900 * i, now - 3600 * (len(invent) - i) * 3]
    folders = {}
    for rel, inv in (("memory/archive", (318, 2.6e6)), ("photos", (57, 6.1e6))):
        d = os.path.join(HOME, rel)
        if os.path.isdir(d):
            fs = FolderSummary(d)
            fs.check(now, force=True)
            t = fs.totals()
            folders[rel] = [t["files"], t["bytes"], t["newest"], t["newest_mtime"]]
        else:
            folders[rel] = [inv[0], int(inv[1]), None, now - 86400]
    # start 2 cycles back, so the first reply already shows a few minutes of activity
    _demo.update(files=files, folders=folders, seeded=now, last=now - 2 * CYCLE, cpu_prev=None,
                 chat=sorted(k for k in files if k.startswith("memory/chats/"))[-1], turn=0)


def _demo_touch(rel, action):
    """A real write by the app in a preview: show it in the demo tree with its real size."""
    if not _demo:
        return
    files = _demo["files"]
    if action == "removed":
        for k in [k for k in files if k == rel or k.startswith(rel + "/")]:
            del files[k]
        return
    if action == "read" or (rel not in files and action not in ("created", "written", "moved")):
        return
    if "/" not in rel:
        return
    s = _db_stat(os.path.join(HOME, rel)) if rel.endswith(".sqlite") else _stat(os.path.join(HOME, rel))
    old = files.get(rel)
    files[rel] = [s[0] if s else (old[0] if old else 600), time.time()]


def _demo_events(t0, t1):
    """Scheduled demo actions with times in (t0, t1]."""
    out = []
    if t1 - t0 > CYCLE * 2:
        t0 = t1 - CYCLE * 2
    k0 = int(t0 // CYCLE)
    for k in range(k0, int(t1 // CYCLE) + 1):
        base = k * CYCLE
        plan = [(0.4, "read", "memory/core.md", "chat"),
                (0.6, "read", "memory/recall.sqlite", "chat"),
                (22.0, "appended", "@chat", "chat")]
        if k % PHOTO_EVERY == 1:
            plan.append((0.2, "created", "@photo", "chat"))
        if k % NIGHTLY_EVERY == 0:
            plan += [(28.0, "created", "@note", "nightly"), (31.0, "updated", "memory/index.md", "nightly"),
                     (33.5, "updated", "memory/recall.sqlite", "nightly"),
                     (36.0, "updated", "memory/core.md", "nightly"), (38.5, "moved", "@oldchat", "nightly")]
        if k % NIGHTLY_EVERY == 2:
            plan.append((24.0, "created", "@newchat", "chat"))
        for off, action, rel, by in plan:
            t = base + off
            if t0 < t <= t1:
                out.append((t, action, rel, by, k))
    out.sort()
    return out


def _demo_apply(t, action, rel, by, k):
    files, folders = _demo["files"], _demo["folders"]
    day = time.strftime("%Y-%m-%d", time.localtime(t))
    if rel == "@chat":
        rel = _demo["chat"]
        if rel not in files:
            files[rel] = [0, t]
        delta = 900 + int(500 * (1 + math.sin(k)))
        files[rel][0] += delta
        files[rel][1] = t
        return _push(rel, "appended", by, t=t, delta=delta)
    if rel == "@newchat":
        rel = "memory/chats/%s.md" % time.strftime("%Y-%m-%d_%H%M", time.localtime(t))
        files[rel] = [96, t]
        _demo["chat"] = rel
        return _push(rel, "created", by, t=t, delta=96)
    if rel == "@photo":
        name = _demo["chat"].rsplit("/", 1)[-1][:-3]
        f = folders["photos"]
        f[0] += 1
        f[1] += 140000
        f[2], f[3] = "photos/%s/%d.jpg" % (name, k % 7), t
        return _push(f[2], "created", by, t=t)
    if rel == "@note":
        rel = "memory/notes/%s.md" % day
        new = rel not in files
        files.setdefault(rel, [0, t])
        files[rel][0] += 420
        files[rel][1] = t
        return _push(rel, "created" if new else "updated", by, t=t, delta=420)
    if rel == "@oldchat":
        chats = sorted(x for x in files if x.startswith("memory/chats/") and x != _demo["chat"])
        if not chats:
            return None
        old = chats[0]
        size = files.pop(old)[0]
        f = folders["memory/archive"]
        f[0] += 1
        f[1] += size
        f[2], f[3] = "memory/archive/" + old.rsplit("/", 1)[-1], t
        _recent[f[2]] = time.time()
        return _push(old, "moved", by, t=t)
    if action != "read" and rel in files:
        delta = 64 if rel.endswith(".sqlite") else (37 if rel.endswith("core.md") else 120)
        files[rel][0] += delta
        files[rel][1] = t
        return _push(rel, action, by, t=t, delta=delta)
    return _push(rel, action, by, t=t)


def _demo_tree(now):
    files, folders = _demo["files"], _demo["folders"]

    def fnode(rel, label):
        f = files.get(rel)
        return _node(rel, "file", label, f[0] if f else None, f[1] if f else None, f is not None)

    def lnode(rel, label):
        kids = [fnode(k, None) for k in sorted(files, key=lambda k: -files[k][1])
                if k.startswith(rel + "/")]
        n = _node(rel, "dir", label)
        n.update(children=kids, files=len(kids), bytes=sum(c["size"] or 0 for c in kids))
        return n

    def snode(rel, label):
        f = folders[rel]
        recent = sorted((k for k in _recent if k.startswith(rel + "/")), key=lambda k: -_recent[k])[:RECENT_MAX]
        kids = [_node(k, "file", None, 140000 if k.endswith(".jpg") else 2400,
                      f[3] if k == f[2] else now - 600) for k in recent]
        n = _node(rel, "dir", label)
        n.update(children=kids, files=f[0], bytes=f[1], newest=f[2], newest_mtime=f[3],
                 more=max(0, f[0] - len(kids)), folders=0)
        return n

    labels = {}
    for rel, kind, label, kids in TREE:
        labels[rel] = label
        for k in kids or []:
            labels[k[0]] = k[2]
    mem = _node("memory", "dir", labels["memory"])
    mem["children"] = [fnode("memory/core.md", labels["memory/core.md"]),
                       fnode("memory/index.md", labels["memory/index.md"]),
                       fnode("memory/recall.sqlite", labels["memory/recall.sqlite"]),
                       lnode("memory/notes", labels["memory/notes"]),
                       lnode("memory/chats", labels["memory/chats"]),
                       snode("memory/archive", labels["memory/archive"])]
    mem["bytes"] = sum(c.get("bytes") or c.get("size") or 0 for c in mem["children"])
    photos = snode("photos", labels["photos"])
    root = {"path": "", "name": os.path.basename(HOME) or "nano-chat", "kind": "dir",
            "label": "Nano Chat data", "exists": True, "children": [mem, photos]}
    root["bytes"] = mem["bytes"] + photos["bytes"]
    return root


def _demo_snapshot(since, gen, models=None, models_error=None):
    now = time.time()
    if not _demo or now - _demo["seeded"] > 300:
        keep = dict(_demo) if _demo else None
        _demo_seed()
        if keep:
            _demo.update(last=keep["last"], chat=keep.get("chat", _demo["chat"]))
    for t, action, rel, by, k in _demo_events(_demo["last"], now):
        _demo_apply(t, action, rel, by, k)
    _demo["last"] = now
    t = now
    x = t % CYCLE
    k = int(t // CYCLE)
    busy = _demo_busy(t)
    cores = []
    for i in range(4):
        base = busy * 100.0 * (0.92 + 0.08 * math.sin(t / 3.1 + i * 1.3))
        idle = 2.5 + 2.0 * (1 + math.sin(t / 7.0 + i * 2.1)) + (6.0 if i == 0 else 0.0) * max(0, math.sin(t / 5.0))
        cores.append(max(0.5, min(100.0, base + idle * (1 - busy))))
    mhz = 1479 if busy > 0.5 else (1224 if busy > 0.05 else int(102 + 300 * (1 + math.sin(t / 4.0))))
    # temperatures follow the load with a lag (average busy of the last ~30 s)
    heat = sum(_demo_busy(t - j * 3.0) for j in range(10)) / 10.0
    cpu_c = 37.0 + 13.0 * heat + _wave(t, (0.4, 9.0, 0.0), (0.2, 2.3, 1.0))
    gen_on = 0.4 <= x < 22.0
    # no simulated nightly run while the real engine is down (like the simulated answer)
    nightly_on = k % NIGHTLY_EVERY == 0 and 26.0 <= x < 40.0 and not models_error
    # the real model list when nano_chat passes one (mock llama-server in a preview); a
    # failed fetch (models_error) shows the engine offline, as on the board
    models = models or [("lfm2.5-vl-450m", "unloaded"), ("qwen3.5-0.8b", "loaded"), ("qwen3.5-2b-text", "unloaded")]
    loaded = next((m for m, st in models if st in (None, "loaded")), None) or "qwen3.5-0.8b"
    model_rss = 950e6 + 35e6 * busy
    used = 905e6 + 40e6 * busy + 6e6 * math.sin(t / 11.0)   # weights are mmap'd: page cache
    total = 2027460 * 1024
    temps = []
    vals = {"CPU-therm": cpu_c, "GPU-therm": cpu_c - 0.5, "PLL-therm": cpu_c - 2.0,
            "AO-therm": cpu_c + 5.5, "thermal-fan-est": cpu_c - 0.25, "PMIC-Die": 50.0}
    for zid in NANO_ZONES:
        label, about = ZONES[zid]
        thr = {"CPU-therm": 97.0, "GPU-therm": 97.5, "PLL-therm": 70.0}.get(zid)
        sd = {"CPU-therm": 102.0, "GPU-therm": 102.5, "AO-therm": 110.0}.get(zid)
        c = round(vals[zid] * 2) / 2.0
        temps.append({"id": zid, "label": label, "about": about, "c": c,
                      "level": "normal" if zid == "PMIC-Die" else temp_level(c, thr),
                      "throttle": thr, "shutdown": sd, "coarse": zid == "PMIC-Die"})
    g = None
    if gen:
        g = gen
    elif gen_on and not models_error:
        writing = x >= 4.5
        pieces = int((x - 4.5) * 9.4) if writing else 0
        g = {"model": loaded, "chat": _demo["chat"][len("memory/"):-3], "phase": "writing" if writing else "reading",
             "elapsed": round(x - 0.4, 1), "pieces": pieces, "first": (t - (x - 4.5)) if writing else None,
             "queued": False}
    if not gen_on and not _ai_last:
        _ai_last.update(model=loaded, tps=9.4, words=128, seconds=17.5, t=t - x + 22.0)
    elif x >= 22.0 and (not _ai_last or _ai_last.get("t", 0) < t - x + 22.0):
        _ai_last.update(model=loaded, tps=round(9.1 + 0.6 * math.sin(k), 1), words=110 + (k % 5) * 9,
                        seconds=17.5, t=t - x + 22.0)
    procs = [{"role": "model", "model": loaded, "pid": 11898, "rss": int(model_rss),
              "cpu": round(sum(cores) / 4.0 * (1 if busy else 0.1), 1)},
             {"role": "router", "model": None, "pid": 11576, "rss": 19044 * 1024, "cpu": 0.0},
             {"role": "app", "model": None, "pid": os.getpid(), "rss": 23 * 1048576, "cpu": 0.1}]
    nightly = {"pid": 16004, "since": t - x + 26.0} if nightly_on else None
    if nightly:
        procs.insert(2, {"role": "nightly", "model": None, "pid": 16004, "rss": 17 * 1048576, "cpu": 0.3})
    zram_used = int(85e6 + 3e6 * math.sin(t / 30.0))
    return {
        "demo": True, "now": now, "seq": _seq[0],
        "cpu": {"pct": round(sum(cores) / 4.0, 1), "window": 2.0,
                "cores": [{"id": i, "online": True, "pct": round(c, 1), "mhz": mhz, "max_mhz": 1479}
                          for i, c in enumerate(cores)],
                "mhz": mhz, "max_mhz": 1479, "count": 4, "online": 4,
                "loadavg": [round(3.2 * heat + 0.1, 2), round(2.4 * heat + 0.2, 2), round(1.1, 2)]},
        "mem": {"total": total, "available": int(total - used), "used": int(used),
                "cached": int(870e6), "free": int(max(0, total - used - 870e6)),
                "swap": {"total": 9402316 * 1024, "used": zram_used, "zram_used": zram_used,
                         "file_used": 0, "zram_size": 4 * 253428 * 1024, "file_size": 8388604 * 1024}},
        "gpu": {"pct": 0.0, "sleeping": True, "mhz": 76, "max_mhz": 921},
        "temps": temps, "fan": {"pct": 0.0}, "power": {"id": 0, "name": "MAXN"},
        "uptime": int(4562 + (t % 100000)), "procs": procs,
        "ai": ai_section(None if models_error else models, models_error, g, nightly, procs, now),
        "tree": _demo_tree(now), "events": _events_since(since),
        "levels": {"warm": WARM_C, "hot": HOT_C},
    }


configure(HOME)
