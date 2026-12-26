"""Which lane holds how much disk, what kind of bytes they are, and which files several lanes each keep a copy of.

A full walk of a work disk costs an hour of reads, so this one is incremental: a unit (one lane's folder, one
evidence folder, one build pool slot) is walked once, and again only when the work meter saw that lane write
since, or after a week. `refresh` stops at its time budget and goes on where it left off at the next call.

kind  build  compiler output (`target`, any folder with a CACHEDIR.TAG)
      deps   node_modules, virtual environments
      scratch  below a folder named scratch or tmp
      git, files  the rest
Bytes are disk blocks divided by the number of hard links, so a shared file is not counted twice.
Read-only: it names what can be shared or removed, and never removes anything.
"""
import glob
import hashlib
import json
import os
import sqlite3
import time
from collections import defaultdict
from fnmatch import fnmatch
from pathlib import Path

import hl_procs
import hl_work

HOME = hl_procs.HOME
DEFAULT_DB = Path(os.environ.get("NERVOUS_HOST_SPACE_DB",
                                 str(Path.home() / ".cache/nervous-bus/host-load/space.sqlite3")))
# Which timer or script empties which folder: [{"match": "<path glob>", "by": "<unit>", "rule": "<when>"}].
# It names this machine's folders, so it stays out of the repo.
CLEANERS = Path(os.path.expanduser("~/.config/nervous-bus/host-load/cleaners.json"))
# Most specific first: a folder below an earlier pattern is no part of a later one.
UNITS = ["/data?/orca*/*/_evidence/*/*", "/data?/worktrees/*/*", "/data?/orca/*/*", "/data?/cargo-build/*/*",
         "/data?/forge-out/*/*", "/data?/actions-runners/*", "/data?/cache/*", "/data?/*",
         "/.cache/*", "/projects/*"]
BIG = 4 << 20
WEEK = 7 * 86400
KINDS = {"target": "build", "build-dir": "build", "__pycache__": "build", "node_modules": "deps", ".venv": "deps",
         "venv": "deps", "site-packages": "deps", ".git": "git", "scratch": "scratch", "tmp": "scratch"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS unit(path TEXT PRIMARY KEY, project TEXT, lane TEXT, seen REAL, took REAL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS held(path TEXT, kind TEXT, mb REAL, files INTEGER, newest REAL,
  PRIMARY KEY(path, kind)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS big(unit TEXT, path TEXT, kind TEXT, name TEXT, size INTEGER, ino TEXT, links INTEGER,
  mtime REAL, sample TEXT, PRIMARY KEY(unit, path)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS big_same ON big(size, name);
"""


def connect(path=DEFAULT_DB, readonly=False):
    if readonly:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def units(home=HOME):
    """folder -> (project, lane), each real folder once and none inside another."""
    out, inside = {}, set()
    for pattern in UNITS:
        for p in glob.glob(home + pattern):
            real = os.path.realpath(p)
            if os.path.islink(p) or not os.path.isdir(real) or real in out or real in inside:
                continue
            if os.path.basename(p) in ("_evidence", "lost+found"):
                continue
            rel = os.path.relpath(p, home).split("/")
            where = hl_work.lane_of(p)
            if rel[1:2] and rel[1] in ("cargo-build", "forge-out", "actions-runners"):
                where = (rel[2], "/".join(rel[1:2] + rel[3:]))
            out[real] = where or (rel[1] if rel[0].startswith("data") else rel[-1], rel[-1])
            up = os.path.dirname(real)
            while len(up) > len(home):
                inside.add(up)
                up = os.path.dirname(up)
    return {p: w for p, w in out.items() if p not in inside}


def walk(top, deadline=None, start="files"):
    """({kind: [bytes, files, newest]}, [big files]) or None when the deadline passed."""
    held, big, seen = defaultdict(lambda: [0.0, 0, 0.0]), [], 0
    todo = [(top, start)]
    while todo:
        folder, kind = todo.pop()
        seen += 1
        if deadline and seen % 64 == 0 and time.monotonic() > deadline:
            return None
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        if kind in ("files", "scratch") and any(e.name == "CACHEDIR.TAG" for e in entries):
            kind = "build"
        h = held[kind]
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    todo.append((e.path, KINDS.get(e.name, kind) if kind in ("files", "scratch") else kind))
                    continue
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            h[0] += st.st_blocks * 512 / max(1, st.st_nlink)
            h[1] += 1
            h[2] = max(h[2], st.st_mtime)
            if st.st_size >= BIG and st.st_blocks:
                big.append((e.path, kind, e.name, st.st_size, f"{st.st_dev}:{st.st_ino}", st.st_nlink, st.st_mtime))
    return held, big


def written_since(work_db):
    """[(ts, project, lane, MB)] of every minute a lane wrote 10 MB or more. [] without a meter."""
    try:
        db = hl_work.connect(work_db, readonly=True)
        return db.execute("SELECT ts, project, lane, sum(write_mb) FROM use GROUP BY ts, project, lane "
                          "HAVING sum(write_mb) >= 10").fetchall()
    except sqlite3.Error:
        return []


def refresh(db, budget=120.0, home=HOME, work_db=hl_work.DEFAULT_DB, now=time.time):
    """Walk the units that need it, the lanes that wrote most first. {"walked", "left", "took_s"}."""
    begin, have = time.monotonic(), units(home)
    known = {p: (seen, took) for p, seen, took in db.execute("SELECT path, seen, took FROM unit")}
    for p in set(known) - set(have):
        for t, col in (("unit", "path"), ("held", "path"), ("big", "unit")):
            db.execute(f"DELETE FROM {t} WHERE {col} = ?", (p,))
    wrote, need = written_since(work_db), []
    for p, (project, lane) in have.items():
        seen = known.get(p, (0, 0))[0]
        mb = sum(w[3] for w in wrote if w[0] > seen and (w[1], w[2]) == (project, lane))
        if seen == 0 or mb >= 100 or now() - seen > WEEK:
            need.append((-mb, seen, p, project, lane))
    need.sort(key=lambda n: n[:2])                         # equal ones stay in the order of UNITS: lanes first
    walked = 0
    for _, _, p, project, lane in need:
        if time.monotonic() - begin >= budget:
            break
        t0 = time.monotonic()
        at = os.path.relpath(p, home).split("/")
        start = {"cargo-build": "build", "tmp": "scratch"}.get(at[1] if len(at) > 1 else "", "files")
        got = walk(p, begin + max(budget, 60) * 3, start)   # one very large unit may use three budgets
        took = time.monotonic() - t0
        db.execute("INSERT OR REPLACE INTO unit VALUES(?,?,?,?,?)", (p, project, lane, now(), round(took, 2)))
        walked += 1
        if got is None:
            db.commit()
            continue
        old = dict(db.execute("SELECT path || ':' || size || ':' || mtime, sample FROM big WHERE unit=?", (p,)))
        db.execute("DELETE FROM held WHERE path=?", (p,))
        db.execute("DELETE FROM big WHERE unit=?", (p,))
        db.executemany("INSERT INTO held VALUES(?,?,?,?,?)",
                       [(p, k, round(v[0] / 1e6, 1), v[1], v[2]) for k, v in got[0].items() if v[1]])
        db.executemany("INSERT OR REPLACE INTO big VALUES(?,?,?,?,?,?,?,?,?)", [
            (p, f, k, n, s, i, links, m, old.get(f"{f}:{s}:{m}")) for f, k, n, s, i, links, m in got[1]])
        db.commit()
    wasted = sum(c["wasted_mb"] for c in copies(db, read_s=max(10.0, budget - (time.monotonic() - begin))))
    return {"walked": walked, "left": len(need) - walked, "units": len(have), "copies_gb": round(wasted / 1000, 1),
            "took_s": round(time.monotonic() - begin, 1)}


def sample(path, size):
    """A hash of the first, middle and last 64 KB. With the same size and name that is a copy."""
    h = hashlib.blake2b(digest_size=12)
    try:
        with open(path, "rb") as f:
            for at in (0, max(0, size // 2), max(0, size - 65536)):
                f.seek(at)
                h.update(f.read(65536))
    except OSError:
        return "gone"
    return h.hexdigest()


def copies(db, project=None, limit=300, read_s=0.0):
    """Files that lie on the disk more than once: [{name, mb, copies, wasted_mb, kind, lanes, paths}], most waste first.
    `project` keeps the groups in which that project has a copy. A file counts once its sample is known: `refresh` reads
    the samples, for `read_s` seconds, so that a question about them does not wait for a busy disk."""
    end = time.monotonic() + read_s
    rows = db.execute(
        "SELECT size, name FROM big GROUP BY size, name HAVING count(DISTINCT ino) > 1 "
        "ORDER BY size * (count(DISTINCT ino) - 1) DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for size, name in rows:
        same = defaultdict(dict)
        for unit, path, kind, ino, known, proj, lane in db.execute(
                "SELECT b.unit, b.path, b.kind, b.ino, b.sample, u.project, u.lane FROM big b JOIN unit u ON u.path = b.unit "
                "WHERE b.size=? AND b.name=?", (size, name)).fetchall():
            if known is None and time.monotonic() < end:
                known = sample(path, size)
                db.execute("UPDATE big SET sample=? WHERE unit=? AND path=?", (known, unit, path))
                db.commit()
            if known not in (None, "gone"):
                same[known].setdefault(ino, (proj, lane, kind, path))
        for group in same.values():
            if len(group) < 2 or (project and project not in {g[0] for g in group.values()}):
                continue
            g = sorted(group.values())
            out.append({"name": name, "mb": round(size / 1e6, 1), "copies": len(g), "wasted_mb": round(size * (len(g) - 1) / 1e6, 1),
                        "kind": g[0][2], "lanes": sorted({f"{x[0]}/{x[1]}" for x in g}), "paths": [x[3] for x in g][:6]})
    return sorted(out, key=lambda r: -r["wasted_mb"])


def folders(db, unit, top=5):
    """[(folder, MB)]: where the large files of a unit lie. A folder that holds nearly all of it is opened further."""
    files, at = db.execute("SELECT path, size FROM big WHERE unit=?", (unit,)).fetchall(), unit
    while True:
        held = defaultdict(float)
        for path, size in files:
            if path.startswith(at + "/"):
                held[at + "/" + path[len(at) + 1:].split("/", 1)[0]] += size / 1e6
        best = sorted(held.items(), key=lambda x: -x[1])[:top]
        if not best or best[0][1] < 0.7 * sum(held.values()) or not any(p.startswith(best[0][0] + "/") for p, _ in files):
            return [(p, round(mb)) for p, mb in best]
        at = best[0][0]


def cleaners(path=CLEANERS):
    try:
        return [(r["match"], r["by"], r.get("rule", "")) for r in json.loads(Path(path).read_text())]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def kept(path):
    """Why a cleaner must leave this folder alone: the first line of its .reap-keep file, or "" without one."""
    try:
        with open(os.path.join(path, ".reap-keep"), encoding="utf-8", errors="replace") as fh:
            return fh.readline().strip()[:200] or "no reason given"
    except OSError:
        return ""


def holdings(db, now=time.time, rules=None):
    """(project, kind) -> {"mb", "files", "idle_mb" by days untouched, "units": [largest], "no_cleaner_mb"}."""
    rules, out = cleaners() if rules is None else rules, {}
    for path, project, lane, seen, kind, mb, files, newest in db.execute(
            "SELECT u.path, u.project, u.lane, u.seen, h.kind, h.mb, h.files, h.newest FROM unit u JOIN held h ON h.path = u.path"):
        r = out.setdefault((project, kind), {"mb": 0.0, "files": 0, "idle_mb": {1: 0.0, 3: 0.0, 7: 0.0}, "units": [], "no_cleaner_mb": 0.0})
        days = (now() - newest) / 86400
        by = next((f"{by}: {rule}" for match, by, rule in rules if fnmatch(f"{path}/{kind}", match) or fnmatch(path, match)), None)
        r["mb"] += mb
        r["files"] += files
        for d in r["idle_mb"]:
            r["idle_mb"][d] += mb if days >= d else 0
        r["no_cleaner_mb"] += 0 if by else mb
        r["units"].append({"path": path, "lane": lane, "mb": mb, "untouched_days": round(days, 1), "cleaner": by})
    for r in out.values():
        r["units"].sort(key=lambda u: -u["mb"])
        r["mb"], r["no_cleaner_mb"] = round(r["mb"]), round(r["no_cleaner_mb"])
        r["idle_mb"] = {d: round(v) for d, v in r["idle_mb"].items()}
    return out
