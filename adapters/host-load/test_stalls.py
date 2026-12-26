"""Findings, verdicts and briefs over a small recorded history; the meter's names and disk figures over a fake /proc."""
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import hl_brief  # noqa: E402
import hl_playbook  # noqa: E402
import hl_space  # noqa: E402
import hl_stalls  # noqa: E402
import hl_work  # noqa: E402

# A test database waits for the disk at every commit, and on a busy disk that made 6 s of tests take 4 minutes.
tempfile.tempdir = "/dev/shm"

H = hl_work.HOME
NOW = 1_800_000_000.0


def minute(ts, use, mem_full=0.0, io_full=0.0, cpu=0.0, agents=4, jobs=(), disks=(), wrote=(), gpu_busy=0.0, spill=0.0):
    return {"ts": ts, "busy_s": 60, "seen_s": 60, "cpu_some": cpu, "memory_some": mem_full, "memory_full": mem_full, "io_some": io_full,
            "io_full": io_full, "swapin_mb": 0, "spill_mb": spill, "avail_mb": 1, "gpu_mb": 0, "agents": agents, "gpu_busy_s": gpu_busy, "use": [(*u, 0.0)[:10] for u in use], "jobs": list(jobs),
            "disks": list(disks), "wrote": list(wrote), "cmds": [("game", "node shot.mjs", "node /x/shot.mjs --all", "/x")]}


def job(ts, lane, seconds, suite="cargo test -p core", who="claude#1", kind="test"):
    return {"start": ts - seconds, "end": ts, "pid": int(ts * 10) % 99999 + hash(lane) % 999, "project": "game", "lane": lane, "who": who,
            "kind": kind, "what": "cargo test -p core", "suite": suite, "ops": {"build": 100}, "rss": 0, "against": set()}


class Recorded(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.work, self.space, self.state = self.tmp / "work.db", self.tmp / "space.db", hl_stalls.state_db(self.tmp / "stalls.db")

    def save(self, *minutes):
        db = hl_work.connect(self.work)
        for m in minutes:
            hl_work.save(db, m, keep_days=10 ** 4)
        db.close()

    def meter(self, since=NOW - 86400, until=NOW + 86400):
        return hl_stalls.Meter(since, until, self.work, self.space)

    def found(self, **kw):
        return {f["key"]: f for f in hl_stalls.findings(self.meter(**kw), self.state)}

    def shots(self, start, mb, n=6, stall=30.0):
        """A calm minute with a small browser and a steady service, then `n` minutes with a browser of `mb`."""
        steady = ("svc", "main", "service", "svc", 1.0, 9000.0, 0, 0, 0)
        calm = [minute(start + i, [steady, ("game", "a", "browser", "node shot.mjs", 1, 500.0, 0, 0, 0)]) for i in range(n + 1)]
        loud = [minute(start + 100 + i, [steady, ("game", "a", "browser", "node shot.mjs", 1, float(mb), 0, 0, 0)], mem_full=stall) for i in range(n)]
        self.save(*calm, *loud)

    def test_memory_is_charged_to_what_grew_and_not_to_what_is_always_there(self):
        self.shots(NOW, 9500)
        f = self.found()["memory/game/browser"]
        self.assertEqual((f["cost"], f["share"], f["state"], f["largest"]), (30.0 * 4 * 6, 1.0, "open", 9500.0))
        self.assertEqual(self.found().get("memory/svc/service", {}).get("cost", 0), 0)

    def test_the_memory_brief_tells_what_spilled_to_a_disk_when_it_stalled(self):
        use = [("game", "a", "browser", "node shot.mjs", 1, 900.0, 0, 0, 0)]
        self.save(*(minute(NOW + i, use, mem_full=40 if i == 7 else 1, spill=800 if i == 7 else 2) for i in range(10)))
        self.assertEqual(self.meter().spill(), (800, 2))
        f = self.found()["memory/game/browser"]
        self.assertIn("800 MB a minute in the tenth", hl_brief.brief(f, self.meter(), []))

    def test_a_disk_stall_that_memory_explains_is_no_disk_finding(self):
        use = [("game", "a", "build", "cargo build", 1, 0, 0, 300.0, 100.0), ("game", "b", "git", "git status", 1, 0, 0, 100.0, 0)]
        self.save(minute(NOW, use, mem_full=10, io_full=10), minute(NOW + 60, use, io_full=8, agents=2))
        got = self.found()
        self.assertEqual((got["disk/game/build"]["cost"], got["disk/game/git"]["cost"]), (12.8, 3.2))

    def test_a_command_that_is_spread_over_kinds_of_work_is_added_up(self):
        use = [("game", "a", kind, "python film.py", 1, 0, 0, 100.0, 0) for kind in ("app", "git", "python")] + [("game", "b", "build", "cargo build", 1, 0, 0, 200.0, 0)]
        self.save(minute(NOW, use, io_full=10))
        self.assertEqual(next(iter(self.found())), "disk/game/build")
        self.assertEqual(hl_stalls.by_command(self.meter()), [["python film.py", "game", 24.0, {"disk": 24.0}], ["cargo build", "game", 16.0, {"disk": 16.0}]])

    def test_disk_traffic_that_nobody_accounts_for_is_charged_to_nobody(self):
        use = [("meter", "main", "service", "who-is-loading", 1, 0, 0, 0.0, 5.0)]
        self.save(minute(NOW, use, io_full=20, disks=[("nvme1n1", 900.0, 95.0, 50, 1, 30), ("nvme2n1", 0.0, 0.0, 0, 0, 0)]))
        self.assertEqual(self.found()["disk/meter/service"]["cost"], 0.4)  # 80 lane-s x 5 MB of 995
        self.assertEqual(self.meter().disk_seen(), 0.01)

    def test_the_chip_is_charged_by_each_commands_own_graphics_time(self):
        page = lambda lane, s: ("game", lane, "browser", f"node {lane}.mjs", 1, 100.0, 0, 0, 0, s)
        self.save(minute(NOW, [page("a", 30.0), page("b", 10.0), ("game", "c", "build", "cargo build", 50, 100.0, 0, 0, 0, 0.0)], gpu_busy=48.0))
        f = self.found()["gpu/game/browser"]
        self.assertEqual((f["cost"], f["largest"]), (48.0, 0.5))
        self.assertNotIn("gpu/game/build", self.found())

    def test_a_recording_from_before_the_chip_was_measured_still_reads(self):
        db = sqlite3.connect(self.work)
        db.executescript(hl_work.SCHEMA.replace(", gpu_busy_s REAL,\n  spill_mb REAL", "").replace("gpu_s REAL, ", ""))
        db.execute("INSERT INTO host VALUES(?,60,60,9,0,0,0,0,0,1,0,2)", (NOW,))
        db.execute("INSERT INTO use VALUES(?,'game','a','browser','node a.mjs',1,900,0,0,0)", (NOW,))
        db.commit()
        self.assertEqual(self.found()["cpu/game/browser"]["cost"], 9.0)
        self.save(minute(NOW + 60, [("game", "a", "browser", "node a.mjs", 1, 100.0, 0, 0, 0, 5.0)], gpu_busy=6.0))
        self.assertEqual(self.found()["gpu/game/browser"]["cost"], 6.0)

    def test_time_counts_the_commands_of_agents_and_repeat_the_second_lane(self):
        self.save(minute(NOW, [], jobs=[job(NOW, "a", 40), job(NOW - 1, "b", 30), job(NOW - 2, "b", 5, suite="cargo test -p other"),
                                        job(NOW - 3, "c", 500, who="unit:runner")]))
        got = self.found()
        self.assertEqual((got["time/game/test"]["cost"], got["repeat/game/test"]["cost"]), (75.0, 30.0))
        same = hl_stalls.shared(self.meter())["same_command"]
        self.assertEqual([(r["command"], sorted(r["lanes"])) for r in same], [("cargo test -p core", ["a", "b"])])

    def test_a_fix_is_proven_by_the_meter_and_opens_again_when_the_size_returns(self):
        self.shots(NOW, 9500)
        key = "memory/game/browser/node shot.mjs"
        said = hl_stalls.settle(self.state, key, "fixed", {"did": "one page, reused", "after": 2000}, self.meter(), now=lambda: NOW + 1000)
        self.assertEqual((said["before"], said["before_n"]), (9500.0, 13))
        self.assertEqual(self.found()[key]["state"], "fixed, not seen since")
        self.shots(NOW + 2000, 2100)
        self.assertEqual(self.found()[key]["state"], "fixed, proven")
        self.assertNotIn("memory/game/browser", self.found())            # its cost moved to the settled command
        self.state.execute("DELETE FROM event")
        hl_stalls.settle(self.state, key, "fixed", {"did": "again", "after": 300, "before": 2000}, None, now=lambda: NOW + 1500)
        self.assertEqual(self.found()[key]["state"], "back")
        self.assertTrue(hl_stalls.is_open(self.found()[key]))

    def test_a_limit_stays_quiet_until_it_is_worse_than_it_was(self):
        self.shots(NOW, 5000)
        key = "memory/game/browser"
        hl_stalls.settle(self.state, key, "limit", {"why": "the scene itself", "best": 4800, "tried": "a; b", "unless": "a smaller scene"},
                         self.meter(), now=lambda: NOW + 1000)
        self.shots(NOW + 2000, 4900)
        self.assertEqual(self.found()[key]["state"], "limit")
        self.shots(NOW + 4000, 8000, n=9)
        self.assertEqual(self.found()[key]["state"], "worse")

    def test_a_verdict_without_its_proof_is_refused(self):
        for verdict, given in (("fixed", {"did": "x"}), ("limit", {"why": "x", "best": 1, "tried": "y"}), ("wrong", {"why": "x"}), ("taken", {})):
            with self.assertRaises(ValueError):
                hl_stalls.settle(self.state, "memory/game/browser", verdict, given)
        with self.assertRaises(ValueError):
            hl_stalls.settle(self.state, "speed/game/browser", "open", {})

    def test_the_brief_holds_the_evidence_what_is_known_and_how_to_close_it(self):
        self.shots(NOW, 9500)
        hl_stalls.settle(self.state, "memory/other/browser", "fixed", {"did": "closed idle workers", "after": 1400, "before": 2400}, None)
        hl_stalls.settle(self.state, "memory/other/blender", "limit", {"why": "no", "best": 1, "tried": "x", "unless": "y"}, None)
        text = hl_brief.brief(self.found()["memory/game/browser"], self.meter(), hl_stalls.events(self.state))
        for part in ("node /x/shot.mjs --all", "closed idle workers (2400 to 1400)", "stalls settle 'memory/game/browser' fixed", "limit --why",
                     hl_playbook.BOOK["memory"]["browser"]["look"][0]):
            self.assertIn(part, text)
        self.assertNotIn("memory/other/blender", text)

    def test_every_kind_of_finding_has_advice(self):
        for res in hl_stalls.UNIT:
            self.assertEqual(set(hl_playbook.advice(res, "anything")), {"look", "measure", "try", "limit"})

    def test_the_command_prints_json_and_refuses_half_a_verdict(self):
        self.shots(time.time() - 3000, 9500)
        env = {**os.environ, "NERVOUS_HOST_WORK_DB": str(self.work), "NERVOUS_HOST_SPACE_DB": str(self.space),
               "NERVOUS_HOST_STALLS_DB": str(self.tmp / "cli.db")}
        run = lambda *a: subprocess.run([sys.executable, str(HERE / "stalls"), *a], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(run("list").stdout)["findings"][0]["key"], "memory/game/browser")
        self.assertIn("# Bring down `memory/game/browser`", run("next", "--by", "lane-a").stdout)
        self.assertEqual(run("next").returncode, 1)                      # the only one is taken
        self.assertEqual(run("settle", "memory/game/browser", "fixed", "--did", "x").returncode, 2)


class Space(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.db = hl_space.connect(self.home / "space.db")

    def put(self, rel, size=0, data=b"x"):
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data * size)
        return p

    def test_units_do_not_overlap_and_kinds_are_told_apart(self):
        self.put("data2/worktrees/game/a/target/debug/lib.rlib", 9000)
        self.put("data2/worktrees/game/a/src/main.rs", 100)
        self.put("data2/worktrees/game/a/node_modules/x/i.js", 5000)
        self.put("data2/orca/game/_evidence/2026-01-01/b/scratch/raw.bin", 5000)
        self.put("data2/loose/file", 5000)
        got = {os.path.relpath(p, os.path.realpath(self.home)) for p in hl_space.units(str(self.home))}
        self.assertEqual(got, {"data2/worktrees/game/a", "data2/orca/game/_evidence/2026-01-01/b", "data2/loose"})
        held, _ = hl_space.walk(str(self.home / "data2/worktrees/game/a"))
        self.assertEqual({k: v[1] for k, v in held.items() if v[1]}, {"build": 1, "files": 1, "deps": 1})

    def test_copies_are_found_across_lanes_and_hard_links_are_not_copies(self):
        big = hl_space.BIG + 5
        a = self.put("data2/worktrees/game/a/assets/world.bin", big)
        self.put("data2/worktrees/game/b/assets/world.bin", big)
        self.put("data2/worktrees/game/c/assets/world.bin", big, b"y")   # same name and size, other bytes
        os.makedirs(self.home / "data2/worktrees/game/d")
        os.link(a, self.home / "data2/worktrees/game/d/world.bin")
        got = hl_space.refresh(self.db, 30, str(self.home), self.home / "none.db")
        self.assertEqual((got["walked"], got["left"]), (4, 0))
        [c] = hl_space.copies(self.db)
        self.assertEqual((c["copies"], round(c["wasted_mb"], 1)), (2, round(big / 1e6, 1)))
        self.assertEqual(hl_space.refresh(self.db, 30, str(self.home), self.home / "none.db")["walked"], 0)   # nothing was written

    def test_a_folder_names_its_cleaner_its_keep_mark_and_where_its_bytes_lie(self):
        self.put("data2/worktrees/game/a/scratch/run1/raw.bin", hl_space.BIG + 5)
        self.put("data2/worktrees/game/a/scratch/run1/deep/raw2.bin", hl_space.BIG + 9)
        hl_space.refresh(self.db, 30, str(self.home), self.home / "none.db")
        look = lambda: next(iter(hl_space.holdings(self.db, now=lambda: time.time() + 2 * 86400, rules=[("*/a/scratch", "reap.timer", "hourly")]).values()))
        unit = look()["units"][0]
        self.assertEqual((unit["cleaner"], hl_space.kept(unit["path"]), look()["no_cleaner_mb"]), ("reap.timer: hourly", "", 0))
        Path(unit["path"], ".reap-keep").write_text("the only copy\nmore\n")
        self.assertEqual(hl_space.kept(unit["path"]), "the only copy")
        self.assertEqual({os.path.basename(p) for p, _ in hl_space.folders(self.db, unit["path"])}, {"raw.bin", "deep"})


class Names(unittest.TestCase):
    def test_one_command_has_one_name_in_every_lane(self):
        for argv, want in (
                (["/usr/bin/node", "--test", "a.mjs"], "node --test"),
                (["node", f"{H}/data2/orca/game/x/shot.mjs", "--all"], "node shot.mjs"),
                (["python3.11", "-m", "pytest", "-q"], "python -m pytest"),
                (["python3", "-"], "python -"),
                (["/opt/blender", "-b", "-P", "/x/fit.py", "--", "suit"], "blender fit.py"),
                (["cargo", "+nightly", "test", "-p", "core", "--lib"], "cargo test -p core"),
                (["go", "test", "./..."], "go test"),
                (["npm", "run", "build"], "npm run build"),
                (["/x/target/debug/deps/core-0123456789abcdef"], "core-#")):
            self.assertEqual(hl_work.short_cmd("x", argv), want)

    def test_a_wrapper_is_not_the_job(self):
        ids = {1: hl_work.Ident(10, 1, "claude", ["claude"], f"{H}/projects/game", "")}
        ids = {10: ids[1], 11: hl_work.Ident(11, 10, "timeout", ["timeout", "90", "cargo", "test"], f"{H}/projects/game", ""),
               12: hl_work.Ident(12, 11, "cargo", ["cargo", "test"], f"{H}/projects/game", "")}
        i = hl_work.place(ids[12], ids)
        self.assertEqual((i.job, i.what, i.lane, hl_work.job_kind(i.own, i.argv)), (12, "cargo test", "main", "test"))
        self.assertIsNone(hl_work.place(ids[11], ids).job)

    def test_a_worktree_belongs_to_the_repo_in_its_git_file(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".git").write_text(f"gitdir: {H}/projects/hub/.git/worktrees/x\n")
            self.assertEqual(hl_work.repo_of(d), "hub")
        self.assertEqual(hl_work.lane_of(f"{H}/data2/cache/thumbs/x"), ("thumbs", "cache"))
        self.assertEqual(hl_work.lane_of(f"{H}/data3/orca/game/_evidence/2026-01-01/fit/scratch"), ("game", "fit"))

    def test_a_test_name_stays_readable_and_a_token_does_not(self):
        name = "tests/test_x.py::Served::test_the_two_addresses_have_a_write_at_the_next_read"
        self.assertIn("next_read", hl_work.suite_of("pytest", ["pytest", name]))
        self.assertNotIn("a1b2", hl_work.suite_of("x", ["x", "_".join(["sk", "live", "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"])]))


class Unit(unittest.TestCase):
    def test_the_units_run_where_they_may_look_into_other_processes(self):
        for unit in ("host-work", "host-load"):
            text = (Path(__file__).parent / f"systemd/{unit}.service").read_text()
            self.assertEqual([x for x in text.splitlines() if re.match(r"(Protect|Private|Restrict|Read(Write|Only)Paths|InaccessiblePaths|Temp)", x)], [], unit)

    def test_a_recorder_that_may_not_look_says_so(self):
        def only(*good):
            def cwd(pid):
                if pid not in good:
                    raise PermissionError
                return "/home/x"
            return cwd
        with self.assertRaises(SystemExit) as e:
            hl_work.may_look(only(1), pids=[1, 2, 3])            # itself and its parent are always readable
        self.assertIn("user namespace", str(e.exception))
        hl_work.may_look(only(1, 2), pids=[1, 2, 3])


class FakeProc(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for k in ("cpu", "memory", "io"):
            self.write(f"pressure/{k}", "some avg10=0 avg60=0 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n")
        self.write("stat", "cpu 0 0 0 0 0 0 0 0 0 0\n")
        self.write("meminfo", "MemTotal: 1000 kB\nMemAvailable: 500 kB\nGPUActive: 204800 kB\n")
        self.write("vmstat", "pswpin 0\npswpout 0\n")
        self.write("diskstats", "")

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def proc(self, pid, ppid, comm, argv, ticks=0, child=0, start=1, rss_mb=1, io=(0, 0), anon_mb=0, swap_mb=0):
        f = ["S", str(ppid)] + ["0"] * 9 + [str(ticks), "0", str(child), "0", "0", "0", "1", "0", str(start), "0", str(rss_mb * 10 ** 6 // hl_work.hl_procs.PAGE)]
        self.write(f"{pid}/stat", f"{pid} ({comm}) " + " ".join(f))
        self.write(f"{pid}/cmdline", "\0".join(argv))
        self.write(f"{pid}/io", f"read_bytes: {io[0]}\nwrite_bytes: {io[1]}\n")
        self.write(f"{pid}/status", f"RssAnon: {anon_mb * 1000} kB\nVmSwap: {swap_mb * 1000} kB\nRssShmem: 0 kB\n")
        self.write(f"{pid}/cgroup", "0::/user.slice/a.scope\n")

    def kill(self, pid):
        for f in (self.root / str(pid)).iterdir():
            f.unlink()
        (self.root / str(pid)).rmdir()

    def test_disk_bytes_of_a_child_that_ended_are_charged_once(self):
        self.proc(10, 1, "claude", ["claude"])
        self.proc(11, 10, "node", ["node", "/x/shot.mjs"], rss_mb=600, anon_mb=900, swap_mb=200)
        w = hl_work.Watch(str(self.root), now=lambda: NOW)
        w.tick()
        self.proc(11, 10, "node", ["node", "/x/shot.mjs"], ticks=500, rss_mb=600, anon_mb=900, swap_mb=200, io=(50_000_000, 7_000_000))
        for _ in range(5):
            w.tick()
        self.kill(11)                                                    # it moved 10 MB more, then its parent reaped it
        self.proc(10, 1, "claude", ["claude"], child=500, io=(60_000_000, 7_000_000))
        for _ in range(5):
            w.tick()
        m = w.flush()
        [u] = [u for u in m["use"] if u[3] == "node shot.mjs"]
        self.assertEqual((u[2], u[4], u[7], u[8]), ("node", 5.0, 60.0, 7.0))
        self.assertAlmostEqual(u[5], 1126.4, delta=1)                    # own memory and swap, not the shared file pages
        self.assertEqual((m["gpu_mb"], m["agents"]), (200, 1))

    def test_a_spill_is_what_left_memory_and_did_not_go_to_compressed_ram(self):
        zram = "253 0 zram0 0 0 0 0 {0} 0 {1} 0 0 0 0\n259 0 nvme0n1 0 0 0 0 9 0 999999 0 0 0 0\n"
        self.write("diskstats", zram.format(0, 0))
        w = hl_work.Watch(str(self.root), now=lambda: NOW)
        self.write("vmstat", "pswpin 0\npswpout 5000\n")
        self.write("diskstats", zram.format(3000, 3000 * hl_work.hl_procs.PAGE // 512))
        self.assertEqual(w.flush()["spill_mb"], round(2000 * hl_work.hl_procs.PAGE / 1e6, 1))
        self.assertEqual(w.flush()["spill_mb"], 0)

    def test_a_pool_of_forked_workers_shares_one_bill(self):
        """Four workers with 3 GB each, of which 2.8 GB are their parent's: 3.8 GB in all and not 15 GB."""
        def pool(pids, share_mb):
            for pid in pids:
                self.proc(pid, 10 if pid == 30 else 30, "python3", ["python3", "/x/cloth.py"], rss_mb=3000, anon_mb=3000)
                self.write(f"{pid}/smaps_rollup", f"Pss: 1 kB\nPss_Anon: {share_mb * 1000} kB\nPss_Shmem: 0 kB\nSwapPss: 0 kB\n")
        self.proc(10, 1, "claude", ["claude"])
        pool([30], 3000)
        w = hl_work.Watch(str(self.root), now=lambda: NOW)
        for _ in range(2):
            w.tick()
        w.flush()
        pool(range(30, 35), 760)                                         # it forks between two full looks
        w.tick()
        [u] = [u for u in w.flush()["use"] if u[3] == "python cloth.py"]
        self.assertAlmostEqual(u[5], 5 * 760 * 1.024, delta=1)

    def test_shares_of_real_forks_add_up_to_what_they_hold(self):
        code = ("import os,sys,time\nb=bytearray(os.urandom(1))*120_000_000\n"
                "for _ in range(3):\n    if not os.fork(): break\nprint(os.getpid(), flush=True)\ntime.sleep(30)")
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            pids = [int(p.stdout.readline()) for _ in range(4)]
            each = [hl_work.read_memory(i)[0] for i in pids]
            shares = [hl_work.read_memory(i, forked=True)[0] for i in pids]
        finally:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            p.stdout.close()
        self.assertGreater(sum(each), 480e6)
        self.assertLess(sum(shares), 160e6)
        self.assertGreater(sum(shares), 120e6)

    def test_graphics_time_counts_one_client_once_and_only_what_came_since_the_last_look(self):
        self.proc(20, 1, "chrome", ["chrome", "--type=gpu-process", "--headless"])
        for d in ("fd", "fdinfo"):
            (self.root / "20" / d).mkdir()
        def draw(ns):
            for fd in ("7", "8"):                                 # the same client, open twice
                (self.root / "20/fdinfo" / fd).write_text(f"drm-driver:\tamdgpu\ndrm-client-id:\t5\ndrm-engine-gfx:\t{ns} ns\ndrm-engine-compute:\t0 ns\n")
        for fd in ("7", "8"):
            (self.root / "20/fd" / fd).symlink_to("/dev/dri/renderD128")
        draw(4 * 10 ** 9)
        w = hl_work.Watch(str(self.root), now=lambda: NOW)
        w.tick()
        draw(7 * 10 ** 9)
        for _ in range(5):
            w.tick()
        self.assertEqual([round(u[-1], 1) for u in w.flush()["use"] if u[-1]], [3.0])


if __name__ == "__main__":
    unittest.main()
