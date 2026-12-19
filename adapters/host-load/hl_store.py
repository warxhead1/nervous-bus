"""One sample window -> attributed result; bounded sqlite history of those results."""
import json
import os
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

import hl_cgmem
import hl_detect
import hl_agents
import hl_gpu
import hl_gpw
import hl_interval
import hl_paging
import hl_procs
import hl_services

DEFAULT_DB = Path(os.environ.get("NERVOUS_HOST_LOAD_DB",
                                 str(Path.home() / ".cache/nervous-bus/host-load/history.sqlite3")))
MIN_CORES, MIN_RSS = 0.01, 64 * 1024 * 1024
OTHER = "~other"


def zram_bytes(sys_block="/sys/block"):
    """RAM held by zram swap devices (mm_stat mem_used_total). No cgroup is charged for it."""
    total = 0
    try:
        names = [n for n in os.listdir(sys_block) if n.startswith("zram")]
    except OSError:
        return 0
    for n in names:
        try:
            total += int((Path(sys_block) / n / "mm_stat").read_text().split()[2])
        except (OSError, ValueError, IndexError):
            pass
    return total


def uptime(proc_root):
    try:
        return float((Path(proc_root) / "uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def sample(proc_root="/proc", psi_root=None, interval=3.0, docker=None, sleep=time.sleep,
           cfg=None, exists=os.path.exists, prev=None, now=time.time, inspect=None, service_probe=None,
           cg_root=None, env_reader=None, priority=None, gpu=None, sys_block=None):
    """Two scans `interval` apart. `cores` is the mean over that window ("instant"); `cores_int`
    is the mean over the whole gap since the `prev` snapshot (None without one). RSS/swap are the 2nd scan."""
    psi_root = psi_root or os.path.join(proc_root, "pressure")
    if cg_root is None and proc_root == "/proc":
        cg_root = hl_paging.CG_ROOT
    before = hl_procs.scan(proc_root)
    mem0 = hl_procs.read_mem(proc_root)
    cg0 = hl_paging.read_cgroups(cg_root) if cg_root else {}
    t0 = time.monotonic()
    sleep(interval)
    after = hl_procs.scan(proc_root)
    wall = max(time.monotonic() - t0, 1e-6) if sleep is time.sleep else interval
    mem1 = hl_procs.read_mem(proc_root)
    cg_tree = hl_paging.read_cgroups(cg_root, tree=True) if cg_root else {}
    cg1 = hl_paging.leaves(cg_tree)
    if docker is None:
        docker = hl_procs.docker_containers()
    elif inspect is None:
        inspect = _no_inspect          # a caller that supplied the container map gets no docker calls
    hl_procs.attribute(after, docker, inspect)
    env_reader = env_reader or (lambda pid: hl_agents.read_env(pid, proc_root))
    agent_info = hl_agents.assign(after, env_reader)
    cores = hl_procs.cpu_deltas(before, after, wall)
    majflt_s = {pid: max(0, p.majflt - before[pid].majflt) / wall for pid, p in after.items()
                if pid in before and before[pid].key == p.key}
    io_delta = {pid: p.io_bytes - before[pid].io_bytes for pid, p in after.items()
                if pid in before and before[pid].key == p.key and p.io_bytes >= 0
                and before[pid].io_bytes >= 0}
    ts, up = now(), uptime(proc_root)
    boot, busy = hl_interval.boot_id(proc_root), hl_interval.busy_ticks(proc_root)
    integ, integ_info = hl_interval.integrate(prev, after, ts, up, boot, busy)
    gap = integ_info.get("interval_s")
    vm_int = hl_paging.vm_rates((prev or {}).get("vm"), mem1, gap) if gap and integ is not None else None
    cg_int = hl_paging.cgroup_deltas((prev or {}).get("cg"), cg1, gap) if gap and integ is not None else None
    paging = hl_paging.report(after, majflt_s,
                              {pid: v["majflt_s"] for pid, v in integ.items()} if integ is not None else None,
                              hl_paging.vm_rates(mem0, mem1, wall), vm_int,
                              hl_paging.cgroup_deltas(cg0, cg1, wall), cg_int)
    projects = defaultdict(lambda: {"cores": 0.0, "cores_int": None, "rss": 0, "anon": 0, "swap": 0,
                                    "nproc": 0, "majflt_s": 0.0, "majflt_int": None, "top": [],
                                    "mem": 0, "cache": 0, "cg_swap": 0, "gpu_mb": 0, "containers": set()})
    for p in after.values():
        row = projects[p.project]
        row["cores"] += cores.get(p.pid, 0.0)
        row["rss"] += p.rss_bytes
        row["anon"] += p.anon_bytes if p.anon_bytes >= 0 else p.rss_bytes
        row["swap"] += p.swap_bytes
        row["nproc"] += 1
        row["majflt_s"] += majflt_s.get(p.pid, 0.0)
        if integ is not None:
            row["cores_int"] = (row["cores_int"] or 0.0) + integ.get(p.pid, {}).get("cores", 0.0)
            row["majflt_int"] = (row["majflt_int"] or 0.0) + integ.get(p.pid, {}).get("majflt_s", 0.0)
        row["top"].append((cores.get(p.pid, 0.0), p.pid, p.comm))
        if p.container:
            row["containers"].add(p.container)
    mem_rows, mem_info = hl_cgmem.attribute(cg_tree, after) if cg_tree else ({}, None)
    for name, m in mem_rows.items():
        projects[name].update(mem=m["mem"], cache=m["cache"], cg_swap=m["swap"])
    if mem_info:
        u = projects[hl_cgmem.UNATTRIBUTED]
        u.update(mem=sum(r["mem"] for r in mem_info["unattributed_by_slice"].values()),
                 cache=sum(r["cache"] for r in mem_info["unattributed_by_slice"].values()),
                 cg_swap=mem_info["unattributed_swap"])
        mem_info.update(zram_bytes=zram_bytes(sys_block or "/sys/block") if (sys_block or proc_root == "/proc") else 0,
                        mem_total=mem1.get("mem_total", 0), mem_available=mem1.get("mem_available", 0),
                        swap_used=mem1.get("swap_total", 0) - mem1.get("swap_free", 0),
                        swap_total=mem1.get("swap_total", 0),
                        top_cgroups=hl_cgmem.top_cgroups(cg_tree))
    if gpu is None:
        gpu = hl_gpu.query(after) if proc_root == "/proc" else {"state": "unavailable", "reason": "not collected"}
    gpu_rows, gpu_unatt = hl_gpu.attribute(gpu, after)
    for name, mb in gpu_rows.items():
        projects[name]["gpu_mb"] = mb
    gpu_info = {k: v for k, v in gpu.items() if k != "procs"}
    if gpu_unatt is not None:
        gpu_info["unattributed_mb"] = gpu_unatt
    for name, row in projects.items():
        row["group"] = hl_procs.group_of(name)
        row["containers"] = sorted(row["containers"])
    for row in projects.values():
        row["top"] = [{"pid": pid, "comm": comm, "cores": round(c, 3)}
                      for c, pid, comm in sorted(row["top"], reverse=True)[:3]]
        for k in ("cores", "cores_int", "majflt_s", "majflt_int"):
            if row[k] is not None:
                row[k] = round(row[k], 4)
    psi = hl_procs.read_psi(psi_root)
    if service_probe is None and proc_root == "/proc":
        service_probe = lambda cands: hl_services.probe(after, cands, now=ts, uptime_s=up)  # noqa: E731
    notes = {}
    findings = hl_detect.detect(after, cores, io_delta, up, mem1, mem0, wall, psi,
                                {k: v["cores"] for k, v in projects.items()}, cfg, exists,
                                probe=service_probe, notes=notes, paging=paging)
    flagged = {pid for f in findings for pid in f.get("pids", [])}
    hl_agents.enrich(after, agent_info, flagged, env_reader)
    for f in findings:
        f["agents"] = f["evidence"].get("agents") or hl_agents.retally(f, after)
    agents = hl_agents.summarize(
        after, agent_info, cores, {pid: v["cores"] for pid, v in integ.items()} if integ is not None else None)
    top_projects = {k for k, v in sorted(projects.items(), key=lambda kv: (-kv[1]["cores"], -kv[1]["rss"]))[:25]}
    if priority is None and proc_root == "/proc":
        priority = lambda: hl_gpw.annotate(after, top_projects)  # noqa: E731
    return {"ts": ts, "wall_s": round(wall, 3), "psi": psi, "mem": mem1,
            "projects": dict(projects), "findings": findings, "nprocs": len(after),
            "unknown_share": _unknown_share(projects), "unknown": unknown_detail(after, cores), "interval": integ_info,
            "excused_services": notes.get("excused", []), "paging": paging, "memory": mem_info, "gpu": gpu_info, "agents": agents[:25], "priority": priority() if priority else None,
            "_procs": after, "_cores": cores,
            "_cores_int": {pid: v["cores"] for pid, v in integ.items()} if integ is not None else {},
            "_snapshot": {**hl_interval.snapshot(after, ts, up, boot, busy), "cg": cg1,
                          "vm": {k: mem1.get(k, 0) for k in ("pswpin", "pswpout", "pgmajfault")}}}


def _no_inspect(_cid):
    raise RuntimeError("inspect disabled")


def unknown_detail(after, cores):
    """What the residual 'unknown' bucket is made of, so its size is a measurement not a worry."""
    rows = [p for p in after.values() if p.project == "unknown"]
    reasons = defaultdict(lambda: {"nproc": 0, "cores": 0.0})
    for p in rows:
        why = ("no cgroup unit" if not p.cgroup else "cgroup without a project") + \
              (", cwd unreadable" if not p.cwd else ", cwd outside known roots")
        reasons[why]["nproc"] += 1
        reasons[why]["cores"] += cores.get(p.pid, 0.0)
    return {"nproc": len(rows), "cores": round(sum(cores.get(p.pid, 0.0) for p in rows), 3),
            "rss": sum(p.rss_bytes for p in rows),
            "by_reason": {k: {"nproc": v["nproc"], "cores": round(v["cores"], 3)} for k, v in reasons.items()},
            "comms": sorted({p.comm for p in rows})[:8]}


def _unknown_share(projects):
    total = sum(r["cores"] for r in projects.values())
    return round(projects["unknown"]["cores"] / total, 3) if total and "unknown" in projects else 0.0


def public(s):
    """The JSON-safe view of a sample (drops private _-prefixed live objects)."""
    return {k: v for k, v in s.items() if not k.startswith("_")}


def load_snapshot_ro(path=DEFAULT_DB):
    """The last --record snapshot, read-only, so an interactive run gets an AVG without moving the baseline."""
    if not Path(path).exists():
        return None
    try:
        h = History.__new__(History)
        h.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        return h.load_snapshot()
    except sqlite3.Error:
        return None


def cores_avg_ro(since, path=DEFAULT_DB):
    if not Path(path).exists():
        return {}
    try:
        h = History.__new__(History)
        h.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        return h.cores_avg(since)
    except sqlite3.Error:
        return {}


class History:
    def __init__(self, path=DEFAULT_DB):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS psi (ts REAL PRIMARY KEY, cpu_some10 REAL, cpu_some60 REAL,
          mem_some10 REAL, mem_full10 REAL, io_some10 REAL, io_full10 REAL,
          swap_used INTEGER, mem_available INTEGER);
        CREATE TABLE IF NOT EXISTS project (ts REAL NOT NULL, project TEXT NOT NULL, cores REAL,
          rss INTEGER, swap INTEGER, nproc INTEGER, PRIMARY KEY(ts, project));
        CREATE TABLE IF NOT EXISTS finding (ts REAL NOT NULL, kind TEXT, severity TEXT, project TEXT,
          summary TEXT, cpu_cores REAL, rss_bytes INTEGER, evidence TEXT);
        CREATE INDEX IF NOT EXISTS finding_ts ON finding(ts);
        CREATE TABLE IF NOT EXISTS snapshot_meta (id INTEGER PRIMARY KEY CHECK (id=1), ts REAL,
          uptime REAL, boot TEXT, busy INTEGER);
        CREATE TABLE IF NOT EXISTS proc_snapshot (pid INTEGER, start_ticks INTEGER, cpu_ticks INTEGER,
          majflt INTEGER, read_bytes INTEGER, project TEXT, agent TEXT, child_ticks INTEGER DEFAULT 0, ppid INTEGER DEFAULT 0,
          PRIMARY KEY(pid, start_ticks));
        CREATE TABLE IF NOT EXISTS agent (ts REAL NOT NULL, agent TEXT NOT NULL, kinds TEXT, cores REAL,
          cores_int REAL, rss INTEGER, nproc INTEGER, orphans INTEGER, PRIMARY KEY(ts, agent));
        CREATE INDEX IF NOT EXISTS agent_ts ON agent(ts);
        CREATE TABLE IF NOT EXISTS cg_snapshot (path TEXT PRIMARY KEY, pgmajfault INTEGER, refault_anon INTEGER,
          refault_file INTEGER, high INTEGER, mem_current INTEGER, swap_current INTEGER);
        CREATE TABLE IF NOT EXISTS vm_snapshot (id INTEGER PRIMARY KEY CHECK (id=1), pswpin INTEGER,
          pswpout INTEGER, pgmajfault INTEGER);
        CREATE TABLE IF NOT EXISTS interval_stat (ts REAL PRIMARY KEY, interval_s REAL, observed_cores REAL,
          system_busy_cores REAL, coverage REAL, unattributed_cores REAL, unknown_cores REAL,
          unknown_nproc INTEGER, swap_in_s REAL, swap_out_s REAL);
        CREATE TABLE IF NOT EXISTS host_mem (ts REAL PRIMARY KEY, cgroup_mem INTEGER, cgroup_swap INTEGER,
          unattributed_mem INTEGER, zram INTEGER, mem_total INTEGER, mem_available INTEGER, swap_used INTEGER,
          gpu_used_mb INTEGER, gpu_total_mb INTEGER);
        CREATE TABLE IF NOT EXISTS cgroup_top (ts REAL NOT NULL, cg TEXT NOT NULL, mem INTEGER, swap INTEGER,
          PRIMARY KEY(ts, cg));""")
        for col, typ in (("child_ticks", "INTEGER DEFAULT 0"), ("ppid", "INTEGER DEFAULT 0")):
            have = {r[1] for r in self.db.execute("PRAGMA table_info(proc_snapshot)")}
            if col not in have:
                self.db.execute(f"ALTER TABLE proc_snapshot ADD COLUMN {col} {typ}")
        for col, typ in (("cores_int", "REAL"), ("anon", "INTEGER"), ("majflt_s", "REAL"), ("majflt_int", "REAL"),
                         ("mem", "INTEGER"), ("cache", "INTEGER"), ("cg_swap", "INTEGER"), ("gpu_mb", "INTEGER"),
                         ("grp", "TEXT")):
            have = {r[1] for r in self.db.execute("PRAGMA table_info(project)")}
            if col not in have:
                self.db.execute(f"ALTER TABLE project ADD COLUMN {col} {typ}")

    def record(self, s, retention_days=7):
        p, m, ts = s["psi"], s["mem"], s["ts"]
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO psi VALUES (?,?,?,?,?,?,?,?,?)", (
                ts, p.get("cpu_some_avg10"), p.get("cpu_some_avg60"), p.get("memory_some_avg10"),
                p.get("memory_full_avg10"), p.get("io_some_avg10"), p.get("io_full_avg10"),
                m.get("swap_total", 0) - m.get("swap_free", 0), m.get("mem_available")))
            cols = "(ts,project,cores,rss,swap,nproc,cores_int,anon,majflt_s,majflt_int,mem,cache,cg_swap,gpu_mb,grp)"
            ins = f"INSERT OR REPLACE INTO project {cols} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            fold = {"cores": 0.0, "rss": 0, "swap": 0, "nproc": 0, "cores_int": 0.0, "anon": 0,
                    "majflt_s": 0.0, "majflt_int": 0.0, "mem": 0, "cache": 0, "cg_swap": 0, "gpu_mb": 0}
            for name, r in s["projects"].items():
                if (r["cores"] >= MIN_CORES or r["rss"] >= MIN_RSS or name in ("unknown", "kernel", "unattributed")
                        or (r.get("mem") or 0) + (r.get("cg_swap") or 0) >= MIN_RSS or r.get("gpu_mb")):
                    self.db.execute(ins, (ts, name, r["cores"], r["rss"], r["swap"], r["nproc"],
                                          r.get("cores_int"), r.get("anon"), r.get("majflt_s"),
                                          r.get("majflt_int"), r.get("mem"), r.get("cache"), r.get("cg_swap"),
                                          r.get("gpu_mb"), r.get("group")))
                else:
                    for k in fold:
                        fold[k] += r.get(k) or 0
            if fold["nproc"] or fold["mem"]:
                self.db.execute(ins, (ts, OTHER, fold["cores"], fold["rss"], fold["swap"], fold["nproc"],
                                      fold["cores_int"], fold["anon"], fold["majflt_s"], fold["majflt_int"],
                                      fold["mem"], fold["cache"], fold["cg_swap"], fold["gpu_mb"], "system"))
            mi, gp = s.get("memory") or {}, s.get("gpu") or {}
            if mi:
                self.db.execute("INSERT OR REPLACE INTO host_mem VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    ts, mi.get("total_mem"), mi.get("total_swap"), mi.get("unattributed_mem"), mi.get("zram_bytes"),
                    mi.get("mem_total"), mi.get("mem_available"), mi.get("swap_used"), gp.get("used_mb"),
                    gp.get("total_mb")))
                self.db.executemany("INSERT OR REPLACE INTO cgroup_top VALUES (?,?,?,?)",
                                    [(ts, c["cg"], c["mem"], c["swap"]) for c in mi.get("top_cgroups", [])])
            for f in s["findings"]:
                self.db.execute("INSERT INTO finding VALUES (?,?,?,?,?,?,?,?)", (
                    ts, f["kind"], f["severity"], f["project"], f["summary"], f["cpu_cores"],
                    f["rss_bytes"], json.dumps(f["evidence"], default=str)))
            for a in s.get("agents", []):
                if a["cores"] >= MIN_CORES or a["orphans"] or (a["cores_int"] or 0) >= MIN_CORES:
                    self.db.execute("INSERT OR REPLACE INTO agent VALUES (?,?,?,?,?,?,?,?)", (
                        ts, a["agent"], ",".join(a["kinds"]), a["cores"], a["cores_int"], a["rss"],
                        a["nproc"], a["orphans"]))
            iv = s.get("interval") or {}
            unk = s["projects"].get("unknown", {})
            self.db.execute("INSERT OR REPLACE INTO interval_stat VALUES (?,?,?,?,?,?,?,?,?,?)", (
                ts, iv.get("interval_s"), iv.get("observed_cores"), iv.get("system_busy_cores"),
                iv.get("coverage"), iv.get("unattributed_cores"), unk.get("cores", 0.0), unk.get("nproc", 0),
                (s.get("paging") or {}).get("swap_in_pages_s"), (s.get("paging") or {}).get("swap_out_pages_s")))
            if s.get("_snapshot"):
                self.save_snapshot(s["_snapshot"], s.get("_procs") or {})
            cut = time.time() - retention_days * 86400
            for t in ("psi", "project", "finding", "interval_stat", "agent", "host_mem", "cgroup_top"):
                self.db.execute(f"DELETE FROM {t} WHERE ts < ?", (cut,))

    def save_snapshot(self, snap, procs):
        """Keep only the latest per-process counters; they exist to be diffed by the next run."""
        self.db.execute("DELETE FROM proc_snapshot")
        self.db.execute("DELETE FROM cg_snapshot")
        vm = snap.get("vm") or {}
        self.db.execute("INSERT OR REPLACE INTO vm_snapshot VALUES (1,?,?,?)",
                        (vm.get("pswpin"), vm.get("pswpout"), vm.get("pgmajfault")))
        self.db.executemany(
            "INSERT OR REPLACE INTO cg_snapshot VALUES (?,?,?,?,?,?,?)",
            [(path, c["pgmajfault"], c["refault_anon"], c["refault_file"], c["high"], c["mem_current"],
              c["swap_current"]) for path, c in (snap.get("cg") or {}).items()])
        self.db.execute("INSERT OR REPLACE INTO snapshot_meta VALUES (1,?,?,?,?)",
                        (snap["ts"], snap["uptime"], snap["boot"], snap["busy"]))
        self.db.executemany(
            "INSERT OR REPLACE INTO proc_snapshot (pid,start_ticks,cpu_ticks,majflt,read_bytes,child_ticks,ppid,project,agent)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            [(pid, start, t, mf, rb, ct, pp, getattr(procs.get(pid), "project", None),
              getattr(procs.get(pid), "agent", None))
             for (pid, start), (t, mf, rb, ct, pp) in snap["rows"].items()])

    def load_snapshot(self):
        meta = self.db.execute("SELECT ts,uptime,boot,busy FROM snapshot_meta WHERE id=1").fetchone()
        if not meta:
            return None
        rows = {(pid, start): (t, mf, rb, ct or 0, pp or 0)
                for pid, start, t, mf, rb, ct, pp in self.db.execute(
                    "SELECT pid,start_ticks,cpu_ticks,majflt,read_bytes,child_ticks,ppid FROM proc_snapshot")}
        vmr = self.db.execute("SELECT pswpin,pswpout,pgmajfault FROM vm_snapshot WHERE id=1").fetchone()
        cg = {path: dict(zip(("pgmajfault", "refault_anon", "refault_file", "high", "mem_current",
                              "swap_current"), vals)) for path, *vals in self.db.execute(
            "SELECT path,pgmajfault,refault_anon,refault_file,high,mem_current,swap_current FROM cg_snapshot")}
        return {"ts": meta[0], "uptime": meta[1], "boot": meta[2], "busy": meta[3], "rows": rows,
                "vm": dict(zip(("pswpin", "pswpout", "pgmajfault"), vmr)) if vmr else {}, "cg": cg}

    def psi_series(self, since):
        cur = self.db.execute("SELECT ts,cpu_some10,cpu_some60,mem_some10,mem_full10,io_some10,io_full10 "
                              "FROM psi WHERE ts>=? ORDER BY ts", (since,))
        keys = ["ts", "cpu_some10", "cpu_some60", "mem_some10", "mem_full10", "io_some10", "io_full10"]
        return [dict(zip(keys, r)) for r in cur]

    def project_series(self, since, prefer_interval=True):
        """{project: [(ts, cores, rss)]}. cores is the interval mean when recorded, else the 3s window."""
        out = defaultdict(list)
        for ts, name, cores, ci, rss in self.db.execute(
                "SELECT ts,project,cores,cores_int,rss FROM project WHERE ts>=? ORDER BY ts", (since,)):
            use = ci if (prefer_interval and ci is not None) else cores
            out[name].append((ts, use or 0.0, rss or 0))
        return dict(out)

    def agent_totals(self, since, limit=15):
        """Agents ranked by core-seconds (sum of per-sample cores x 60s cadence) over the window."""
        cur = self.db.execute(
            "SELECT agent, GROUP_CONCAT(DISTINCT kinds), SUM(COALESCE(cores_int, cores)), MAX(COALESCE(cores_int, cores)),"
            " MAX(rss), MAX(orphans), COUNT(*), MIN(ts), MAX(ts) FROM agent WHERE ts>=? GROUP BY agent"
            " ORDER BY 3 DESC LIMIT ?", (since, limit))
        keys = ("agent", "kinds", "core_samples", "peak_cores", "peak_rss", "peak_orphans", "samples", "first", "last")
        return [dict(zip(keys, r)) for r in cur]

    def latest(self):
        """Newest recorded sample as {"ts", "projects": {name: row}} or None."""
        row = self.db.execute("SELECT MAX(ts) FROM project").fetchone()
        if not row or row[0] is None:
            return None
        ts = row[0]
        keys = ("cores", "cores_int", "rss", "anon", "swap", "nproc", "majflt_s", "majflt_int")
        projects = {name: dict(zip(keys, vals)) for name, *vals in self.db.execute(
            "SELECT project,cores,cores_int,rss,anon,swap,nproc,majflt_s,majflt_int FROM project WHERE ts=?", (ts,))}
        findings = [dict(zip(("kind", "severity", "project", "summary", "cpu_cores"), r)) for r in self.db.execute(
            "SELECT kind,severity,project,summary,cpu_cores FROM finding WHERE ts=?", (ts,))]
        psi = self.psi_series(ts)[-1:] or [{}]
        return {"ts": ts, "projects": projects, "findings": findings, "psi": psi[0]}

    def cores_avg(self, since):
        """{project: mean cores} over the recorded samples since `since`; a sample without the project counts 0."""
        n = self.db.execute("SELECT COUNT(DISTINCT ts) FROM project WHERE ts>=?", (since,)).fetchone()[0]
        if not n:
            return {}
        return {name: (total or 0.0) / n for name, total in self.db.execute(
            "SELECT project, SUM(COALESCE(cores_int, cores)) FROM project WHERE ts>=? GROUP BY project", (since,))}

    def recent_findings(self, since, limit=30):
        cur = self.db.execute("SELECT ts,kind,severity,project,summary,cpu_cores FROM finding "
                              "WHERE ts>=? ORDER BY ts DESC LIMIT ?", (since, limit))
        return [dict(zip(("ts", "kind", "severity", "project", "summary", "cpu_cores"), r)) for r in cur]
