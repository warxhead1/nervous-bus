"""What costs the lanes the most time or disk, one finding per cause, each with what is known about its fix.

Costs come from the work meter (hl_work.py) and the disk walk (hl_space.py). No threshold decides what counts:
findings are ranked by cost, and a finding's own history says whether it got better.

key       <resource>/<project>/<op>            what is charged as a group
          <resource>/<project>/<op>/<command>  one command of it, once somebody settled it on its own

resource  unit     how the cost is charged
memory    lane-s   seconds in which every task waited for memory (PSI full) x agents at work in that minute, split
                   over what held more memory than it does in calm minutes
disk      lane-s   seconds in which every task waited for a disk, less those that memory explains (a machine that
                   swaps waits for its disk), x agents, split by the MB each command moved. Traffic on the disks
                   that no command accounts for keeps its share, and nobody is charged for it.
cpu       s        seconds in which some task waited for a core, split by the core-seconds used. Not multiplied:
                   one task that waits does not stop the lanes.
gpu       s        seconds the graphics chip with a counter worked, split by each command's own graphics time. Every
                   other page waits its turn meanwhile. Not multiplied, like cpu.
time      lane-s   how long lanes waited for their own test, build and gate commands
repeat    lane-s   the part of `time` in which a lane ran the very command that another lane also ran
space     GB       what the lanes hold on disk

A verdict is an event in stalls.sqlite3. The newest one gives the state:
  open     nobody looked yet
  taken    somebody is on it
  fixed    with what was done and the size expected after it. `check` compares the meter's sizes from before and
           after: proven, not yet seen, or back (then the finding opens again).
  limit    with why it cannot be better, the best size measured and what was tried. It opens again only when the
           size goes above what was normal on the day of the verdict.
  wrong    the charge went to the wrong cause, with the real one
"""
import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from statistics import median

import hl_space
import hl_work

STATE_DB = Path(os.environ.get("NERVOUS_HOST_STALLS_DB",
                               str(Path.home() / ".local/state/nervous-bus/host-load/stalls.sqlite3")))
UNIT = {"memory": "lane-s", "disk": "lane-s", "cpu": "s", "gpu": "s", "time": "lane-s", "repeat": "lane-s", "space": "GB"}
# The size that a verdict is judged by. It does not depend on how often the command ran.
SIZE = {"memory": ("MB held, 90th percentile of its minutes", 0.9), "disk": ("MB moved per minute, 90th percentile", 0.9),
        "cpu": ("cores in use, median of its minutes", 0.5), "gpu": ("share of the chip, 90th percentile of its minutes", 0.9), "time": ("seconds per run, median", 0.5),
        "repeat": ("lanes that ran the same command, median", 0.5), "space": ("GB held", 0.5)}
WAITED = ("test", "build", "gate")


def pct(values, q):
    v = sorted(values)
    return round(v[min(len(v) - 1, int(q * len(v)))], 2) if v else None


class Meter:
    """The recorded minutes of a window, read once."""

    def __init__(self, since, until=None, work_db=hl_work.DEFAULT_DB, space_db=hl_space.DEFAULT_DB):
        self.since, self.until = since, until or time.time()
        self.host, self.use, self.jobs, self.disks, self.cmd, self.wrote, self.held, self.space = {}, [], [], [], {}, [], {}, None
        span = (self.since, self.until)
        try:
            db = hl_work.connect(work_db, readonly=True)
            db.row_factory = sqlite3.Row
            self.host = {r["ts"]: dict(r) for r in db.execute("SELECT * FROM host WHERE ts>? AND ts<=?", span)}
            self.use = [dict(r) for r in db.execute("SELECT * FROM use WHERE ts>? AND ts<=?", span)]
            self.jobs = [dict(r) for r in db.execute("SELECT * FROM job WHERE end>? AND end<=?", span)]
            self.disks = [dict(r) for r in db.execute("SELECT * FROM disk WHERE ts>? AND ts<=?", span)]
            self.wrote = [dict(r) for r in db.execute("SELECT * FROM wrote WHERE ts>? AND ts<=?", span)]
            self.cmd = {(r["project"], r["what"]): dict(r) for r in db.execute("SELECT * FROM cmd")}
        except sqlite3.Error:
            pass
        try:
            self.space = hl_space.connect(space_db, readonly=True)
            self.held = hl_space.holdings(self.space)
        except sqlite3.Error:
            pass

    def charges(self):
        """[(resource, project, op, what, lane, ts, cost, size)]"""
        out, minutes = [], defaultdict(list)
        for u in self.use:
            minutes[u["ts"]].append(u)
        calm_line = median([h["mem_full"] for h in self.host.values()]) if self.host else 0
        calm = defaultdict(list)
        for ts, rows in minutes.items():
            if ts in self.host and self.host[ts]["mem_full"] <= calm_line:
                for u in rows:
                    calm[(u["project"], u["op"], u["what"])].append(u["mem_mb"])
        base = {k: median(v) for k, v in calm.items()}
        moved = self.moved()
        for ts, rows in minutes.items():
            h = self.host.get(ts)
            if not h:
                continue
            lanes = max(1, h["agents"] or 0)
            stall = {"memory": h["mem_full"] * lanes, "disk": max(0.0, h["io_full"] - h["mem_full"]) * lanes, "cpu": h["cpu_some"], "gpu": h.get("gpu_busy_s") or 0.0}
            size = {"memory": lambda u: u["mem_mb"], "disk": lambda u: u["read_mb"] + u["write_mb"], "cpu": lambda u: u["core_s"] / 60, "gpu": lambda u: (u.get("gpu_s") or 0.0) / 60}
            part = {"memory": lambda u: max(0.0, u["mem_mb"] - base.get((u["project"], u["op"], u["what"]), 0.0)),
                    "disk": size["disk"], "cpu": lambda u: u["core_s"], "gpu": size["gpu"]}
            for res, seconds in stall.items():
                total = sum(part[res](u) for u in rows)
                if res == "disk":
                    total = max(total, moved.get(ts, 0.0))
                for u in rows:
                    cost = seconds * part[res](u) / total if total else 0.0
                    if size[res](u) > 0:
                        out.append((res, u["project"], u["op"], u["what"], u["lane"], ts, cost, size[res](u)))
        same = defaultdict(lambda: defaultdict(float))
        for j in self.jobs:
            if j["kind"] in WAITED and j["who"].split("#")[0] in hl_work.AGENTS:
                out.append(("time", j["project"], j["kind"], j["what"], j["lane"], j["end"], j["end"] - j["start"], j["end"] - j["start"]))
                same[(j["project"], j["kind"], j["what"], j["suite"])][j["lane"]] += j["end"] - j["start"]
        for (project, kind, what, _), lanes in same.items():
            if len(lanes) > 1:
                first = max(lanes, key=lanes.get)
                for lane, s in lanes.items():
                    out.append(("repeat", project, kind, what, lane, self.until, 0.0 if lane == first else s, len(lanes)))
        for (project, kind), r in self.held.items():
            for u in r["units"]:
                out.append(("space", project, kind, "", u["lane"], self.until, u["mb"] / 1000, u["mb"] / 1000))
        return out

    def moved(self):
        """{minute: MB that all disks moved}"""
        out = defaultdict(float)
        for d in self.disks:
            out[d["ts"]] += d["read_mb"] + d["write_mb"]
        return out

    def disk_seen(self):
        """The share of the disks' traffic that the meter can put a name to. Far below 1, it is blind (a sandboxed unit)."""
        total = sum(self.moved().values())
        return round(sum(u["read_mb"] + u["write_mb"] for u in self.use) / total, 2) if total else None

    def disk_state(self):
        """Each disk of the window: how much it moved, how long a write took, how full it is."""
        out, rows = {}, defaultdict(list)
        for d in self.disks:
            rows[d["disk"]].append(d)
        for name, r in rows.items():
            if not any(x["write_mb"] or x["read_mb"] for x in r):
                continue
            out[name] = {"written_gb": round(sum(x["write_mb"] for x in r) / 1000, 1), "read_gb": round(sum(x["read_mb"] for x in r) / 1000, 1),
                         "busy_share": round(sum(x["busy_s"] for x in r) / 60 / len(r), 2), "write_ms": pct([x["write_ms"] for x in r], 0.5),
                         "write_ms_p90": pct([x["write_ms"] for x in r], 0.9), "read_ms": pct([x["read_ms"] for x in r], 0.5), **mounted(name)}
        return out

    def spill(self):
        """MB a minute that no longer fitted in compressed RAM: (in the tenth of the minutes that stalled most, in the others)."""
        rows = sorted((h["mem_full"], h["spill_mb"]) for h in self.host.values() if h.get("spill_mb") is not None)
        cut = len(rows) - max(1, len(rows) // 10)
        return tuple(round(sum(mb for _, mb in part) / max(1, len(part))) for part in (rows[cut:], rows[:cut])) if rows else None


def mounted(disk):
    for line in Path("/proc/mounts").read_text().splitlines():
        dev, where = line.split()[:2]
        if dev.startswith(f"/dev/{disk}"):
            try:
                s = os.statvfs(where)
                return {"mount": where, "full": round(1 - s.f_bavail / s.f_blocks, 3), "free_gb": round(s.f_bavail * s.f_frsize / 1e9)}
            except (OSError, ZeroDivisionError):
                return {"mount": where}
    return {}


# --- verdicts -----------------------------------------------------------------------------------------------

def state_db(path=None):
    path = Path(path or STATE_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS event(ts REAL, key TEXT, verdict TEXT, data TEXT, PRIMARY KEY(key, ts))")
    return db


def events(db, key=None):
    rows = db.execute("SELECT ts, key, verdict, data FROM event" + (" WHERE key=?" if key else "") + " ORDER BY ts",
                      (key,) if key else ()).fetchall()
    return [{"ts": ts, "key": k, "verdict": v, **json.loads(d)} for ts, k, v, d in rows]


NEEDS = {"fixed": ("did", "after"), "limit": ("why", "best", "tried", "unless"), "wrong": ("why", "cause"), "taken": ("by",), "open": ()}


def settle(db, key, verdict, given, meter=None, now=time.time):
    """Write a verdict. The size before it comes from the meter, not from the one who writes."""
    missing = [n for n in NEEDS[verdict] if given.get(n) in (None, "")]
    if missing:
        raise ValueError(f"`{verdict}` needs --{', --'.join(missing)}")
    if not re.match(r"^(%s)/[^/]+/[^/]+(/.+)?$" % "|".join(UNIT), key):
        raise ValueError("a key is <resource>/<project>/<op> or <resource>/<project>/<op>/<command>")
    data = {k: v for k, v in given.items() if v not in (None, "")}
    if verdict in ("fixed", "limit"):
        found = sizes(meter, key) if meter else []
        data.setdefault("before", pct(found, SIZE[key.split("/")[0]][1]))
        data["before_p90"], data["before_n"] = pct(found, 0.9), len(found)
    db.execute("INSERT INTO event VALUES(?,?,?,?)", (now(), key, verdict, json.dumps(data)))
    db.commit()
    return {"key": key, "verdict": verdict, **data}


def sizes(meter, key, after=0.0):
    res, project, op, what = (key.split("/", 3) + [""])[:4]
    got = [c for c in meter.charges() if c[:3] == (res, project, op) and (not what or c[3] == what) and c[5] > after]
    return [sum(c[7] for c in got)] if res == "space" and got else [c[7] for c in got]


def judged(event, found):
    """(state, size now) of a settled finding, from the sizes the meter saw after the verdict."""
    res = event["key"].split("/")[0]
    size = pct(found, SIZE[res][1])
    if event["verdict"] == "limit":
        top = max(float(event["best"]), event.get("before_p90") or 0)
        return ("worse" if size is not None and size > top else "limit"), size
    if event["verdict"] == "fixed":
        if size is None:
            return "fixed, not seen since", None
        before = event.get("before")
        half = (float(before) + float(event["after"])) / 2 if before is not None else float(event["after"]) * 1.25
        return ("fixed, proven" if size <= half else "back"), size
    return event["verdict"], size


def by_command(meter, n=10):
    """The commands that cost the lanes most, memory and disk together: [[command, project, lane-s, {resource: lane-s}]].
    A finding holds one kind of work, so a tool that builds, films and copies is spread over five of them."""
    out = defaultdict(lambda: defaultdict(float))
    for res, project, _, what, _, _, cost, _ in meter.charges():
        if res in ("memory", "disk") and what:
            out[what, project][res] += cost
    rows = sorted(out.items(), key=lambda r: -sum(r[1].values()))[:n]
    return [[what, project, round(sum(c.values()), 1), {k: round(v, 1) for k, v in c.items()}] for (what, project), c in rows]


def findings(meter, db):
    """Every finding of the window with its cost and state, most cost first within each resource."""
    said = {}
    for e in events(db):
        said[e["key"]] = e
    own = {k for k in said if k.count("/") >= 3 and said[k]["verdict"] in ("fixed", "limit", "wrong")}
    rows = {}
    for res, project, op, what, lane, ts, cost, size in meter.charges():
        key = f"{res}/{project}/{op}"
        if f"{key}/{what}" in own:
            key = f"{key}/{what}"
        r = rows.setdefault(key, {"key": key, "cost": 0.0, "what": defaultdict(float), "lanes": defaultdict(float),
                                  "minutes": defaultdict(float), "sizes": [], "big": defaultdict(float), "after": []})
        r["cost"] += cost
        r["what"][what] += cost
        r["lanes"][lane] += cost
        r["minutes"][ts] += cost
        r["sizes"].append(size)
        r["big"][what] = max(r["big"][what], size)
        if key in said and ts > said[key]["ts"]:
            r["after"].append(size)
    total = defaultdict(float)
    for r in rows.values():
        total[r["key"].split("/")[0]] += r["cost"]
    out = []
    for key in set(rows) | {k for k in said if k not in rows}:
        r, res = rows.get(key), key.split("/")[0]
        f = {"key": key, "cost": round(r["cost"], 1) if r else 0.0, "unit": UNIT[res],
             "share": round(r["cost"] / total[res], 3) if r and total[res] else 0.0, "state": "open"}
        if r:
            top = lambda d, n: [[k, round(v, 1)] for k, v in sorted(d.items(), key=lambda x: -x[1])[:n] if v > 0]
            q = SIZE[res][1]
            f.update(size=round(sum(r["sizes"]), 1) if res == "space" else pct(r["sizes"], q), largest=round(max(r["sizes"]), 1),
                     commands=[[w or "(small or unnamed)", c, round(r["big"][w], 1)] for w, c in top(r["what"], 6)],
                     lanes=top(r["lanes"], 6), worst=top(r["minutes"], 5))
        if key in said:
            after = [sum(r["after"])] if res == "space" and r and r["after"] else r["after"] if r else []
            f["state"], f["size_since"] = judged(said[key], after)
            f["verdict"] = {k: v for k, v in said[key].items() if k != "key"}
        out.append(f)
    order = list(UNIT)
    return sorted(out, key=lambda f: (order.index(f["key"].split("/")[0]), -f["cost"]))


def is_open(f):
    return f["state"] in ("open", "back", "worse")


def shared(meter):
    """What several lanes did or keep separately: the same command, the same folder written, the same file kept."""
    same = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
    for j in meter.jobs:
        if j["kind"] in WAITED and j["who"].split("#")[0] in hl_work.AGENTS:
            c = same[(j["project"], j["suite"])][j["lane"]]
            c[0] += 1
            c[1] += j["end"] - j["start"]
    runs = [{"project": p, "command": s, "lanes": {l: {"runs": n, "s": round(t)} for l, (n, t) in lanes.items()},
             "s": round(sum(t for _, t in lanes.values()))} for (p, s), lanes in same.items() if len(lanes) > 1]
    folders = defaultdict(lambda: defaultdict(float))
    for w in meter.wrote:
        folders[w["folder"]][f"{w['project']}/{w['lane']}: {w['what']}"] += w["mb"]
    both = [{"folder": f, "mb": round(sum(who.values())), "writers": {k: round(v) for k, v in sorted(who.items(), key=lambda x: -x[1])[:6]}}
            for f, who in folders.items() if len({k.split(": ")[0] for k in who}) > 1]
    files = hl_space.copies(meter.space) if meter.space else []
    return {"same_command": sorted(runs, key=lambda r: -r["s"])[:20], "same_folder": sorted(both, key=lambda r: -r["mb"])[:20],
            "same_file": {"wasted_gb": round(sum(f["wasted_mb"] for f in files) / 1000, 1), "files": files[:20]}}
