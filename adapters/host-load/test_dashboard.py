"""Container attribution, cgroup memory aggregation, GPU, and the bus.host.load.projects.v1 table."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

import jsonschema

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hl_cgmem
import hl_emit
import hl_gpu
import hl_paging
import hl_procs
import hl_store
from test_host_load import Base

REPO = Path(__file__).resolve().parents[2]
PROJECTS_SCHEMA = json.loads((REPO / "schemas/bus.host.load.projects.v1.json").read_text())["properties"]["data"]
KNOWN = frozenset({"tachyonac-engine", "hearth", "hearth-dj", "hearthsite", "comet", "deer-flow"})
PG = "a" * 64
GIB = 1 << 30
MIB = 1 << 20


class TestContainerOwner(unittest.TestCase):
    def owner(self, name, label="", workdir="", owners=()):
        return hl_procs.container_owner(name, label, workdir, KNOWN, owners)

    def test_hand_named_container_belongs_to_the_repo_its_name_starts_with(self):
        # Measured 2026-12-19: tachyonac-pg is defined in another repo's compose file.
        self.assertEqual(self.owner("tachyonac-pg", "temple-stuart-accounting",
                                    "/home/eric/projects/temple-stuart-accounting"), "tachyonac-engine")
        self.assertEqual(self.owner("tachyonac-lab-runner-1797554616"), "tachyonac-engine")
        self.assertEqual(self.owner("hearthsite-pg"), "hearthsite")
        self.assertEqual(self.owner("hearth-dj-lavalink", "lavalink"), "hearth-dj")   # longest exact repo wins

    def test_compose_generated_name_defers_to_the_compose_directory(self):
        self.assertEqual(self.owner("deploy-postgres-1", "deploy", "/home/eric/projects/hearth/deploy"), "hearth")
        self.assertEqual(self.owner("zilean", "deployment", "/home/eric/projects/comet/deployment"), "comet")

    def test_label_then_container_name_when_nothing_else_matches(self):
        self.assertEqual(self.owner("redis-1", "redis", "/srv/elsewhere"), "redis")
        self.assertEqual(self.owner("buildx_buildkit_x0"), "container:buildx_buildkit_x0")

    def test_ambiguous_prefix_is_not_guessed(self):
        known = frozenset({"deer-flow", "deer-sim"})
        self.assertEqual(hl_procs.container_owner("deer-cache", "", "", known, ()), "container:deer-cache")

    def test_local_override_wins(self):
        self.assertEqual(self.owner("tachyonac-pg", owners=[("tachyonac-*", "hearth")]), "hearth")

    def test_docker_ps_parse_keeps_names(self):
        out = (f"{PG}\ttachyonac-pg\ttemple-stuart-accounting\t/home/eric/projects/temple-stuart-accounting\n"
               "bbb\tdeploy-postgres-1\tdeploy\t/home/eric/projects/hearth/deploy\n")
        got = hl_procs.docker_containers(lambda: out, KNOWN, [])
        self.assertEqual(got[PG], {"name": "tachyonac-pg", "project": "tachyonac-engine"})
        self.assertEqual(got["bbb"]["project"], "hearth")
        self.assertEqual(hl_procs.docker_containers(lambda: (_ for _ in ()).throw(OSError()), KNOWN, []), {})


class TestGroups(Base):
    def test_model_servers_are_their_own_group_whatever_their_cwd(self):
        app = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
        self.fp.add(20, "llama-server", ppid=1145, cwd="/home/eric",
                    argv=["/home/eric/projects/llama.cpp/build/bin/llama-server", "-m", "x.gguf"],
                    cgroup=app + "everos-llm.service\n")
        self.fp.add(21, "ollama", ppid=1145, cwd="/home/eric", cgroup=app + "ollama-cpu.service\n")
        self.fp.add(22, "python3", ppid=1145, cwd="/home/eric/projects/hearth", cgroup=app + "vllm-serve.service\n")
        self.fp.add(23, "python3", ppid=1145, cwd="/home/eric/projects/hearth", cgroup=app + "hearth-everos.service\n")
        procs = hl_procs.attribute(hl_procs.scan(str(self.fp.root)), {})
        self.assertEqual([procs[p].project for p in (20, 21, 22, 23)],
                         ["model:everos-llm", "model:ollama-cpu", "model:vllm-serve", "hearth"])
        self.assertEqual(hl_procs.group_of("model:everos-llm"), "model")

    def test_group_of(self):
        self.assertEqual([hl_procs.group_of(n) for n in ("hearth", "unit:app-steam-app", "unit:valkey",
                                                          "container:x", "unattributed", "~other")],
                         ["project", "game", "service", "service", "system", "system"])


class FakeCgroups:
    """Writes a miniature /sys/fs/cgroup: memory.current/swap.current/stat per node."""

    def __init__(self, root):
        self.root = Path(root)

    def node(self, rel, current, swap=0, inactive=0):
        d = self.root / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "memory.current").write_text(f"{current}\n")
        (d / "memory.swap.current").write_text(f"{swap}\n")
        (d / "memory.stat").write_text(f"anon 0\ninactive_file {inactive}\npgmajfault 0\n")
        (d / "memory.events").write_text("high 0\n")


SYS = "system.slice"
APP = "user.slice/user-1000.slice/user@1000.service/app.slice"
PG_SCOPE = f"{SYS}/docker-{PG}.scope"


class TestCgroupMemory(Base):
    def setUp(self):
        super().setUp()
        self.cg = FakeCgroups(os.path.join(self.tmp.name, "cg"))
        # 3 GiB of Postgres shared buffers: each of 3 backends maps all of it, so RSS sums to 9+ GiB.
        for pid in (31, 32, 33):
            self.fp.add(pid, "postgres", ppid=1, uid=999, cgroup=f"0::/{PG_SCOPE}\n",
                        rss_pages=3 * GIB // hl_procs.PAGE, swap_kb=1024)
        self.fp.add(40, "cargo", ppid=1145, cwd="/home/eric/projects/hearth",
                    cgroup=f"0::/{APP}/shell.scope\n", rss_pages=GIB // hl_procs.PAGE)
        self.fp.add(41, "node", ppid=1145, cwd="/home/eric/projects/comet",
                    cgroup=f"0::/{APP}/shell.scope\n", rss_pages=GIB // hl_procs.PAGE, swap_kb=4096)
        self.fp.add(42, "go", ppid=1145, cwd="/home/eric/projects/deer-flow",
                    cgroup=f"0::/{APP}/deer.service/build.scope\n")
        self.fp.add(50, "dockerd", ppid=1, uid=0, cgroup=f"0::/{SYS}/docker.service\n")
        self.cg.node(SYS, 3 * GIB + 300 * MIB, swap=64 * MIB)
        self.cg.node(f"{SYS}/docker.service", 50 * MIB)
        self.cg.node(PG_SCOPE, 3 * GIB + 200 * MIB, swap=64 * MIB, inactive=100 * MIB)
        self.cg.node("user.slice", 5 * GIB, swap=40 * MIB)
        self.cg.node("user.slice/user-1000.slice", 5 * GIB, swap=40 * MIB)
        self.cg.node("user.slice/user-1000.slice/user@1000.service", 5 * GIB, swap=40 * MIB)
        self.cg.node(APP, 4 * GIB, swap=40 * MIB)
        self.cg.node(f"{APP}/shell.scope", 2 * GIB, swap=40 * MIB)
        self.cg.node(f"{APP}/deer.service", 1 * GIB + 256 * MIB)          # 256 MiB reparented to the unit itself
        self.cg.node(f"{APP}/deer.service/build.scope", 1 * GIB)
        self.cg.node(f"{APP}/empty.scope", 128 * MIB)                       # no process: unattributed
        self.procs = hl_procs.attribute(hl_procs.scan(str(self.fp.root)), {PG: {"name": "tachyonac-pg",
                                                                               "project": "tachyonac-engine"}})
        self.tree = hl_paging.read_cgroups(str(self.cg.root), tree=True)

    def test_shared_memory_counts_once(self):
        rows, _ = hl_cgmem.attribute(self.tree, self.procs)
        rss = sum(p.rss_bytes for p in self.procs.values() if p.project == "tachyonac-engine")
        self.assertEqual(rss, 9 * GIB)                                       # what the RSS view used to show
        self.assertEqual(rows["tachyonac-engine"], {"mem": 3 * GIB + 100 * MIB, "cache": 100 * MIB, "swap": 64 * MIB})

    def test_rows_plus_unattributed_equal_cgroup_totals(self):
        rows, info = hl_cgmem.attribute(self.tree, self.procs)
        self.assertEqual(info["total_mem"], 8 * GIB + 300 * MIB)
        self.assertEqual(info["attributed_mem"] + info["unattributed_mem"], info["total_mem"])
        self.assertEqual(info["attributed_swap"] + info["unattributed_swap"], info["total_swap"])
        self.assertEqual((info["residual_mem"], info["residual_swap"]), (0, 0))

    def test_shared_leaf_splits_by_rss_and_parents_go_to_their_only_project(self):
        rows, info = hl_cgmem.attribute(self.tree, self.procs)
        self.assertEqual(rows["hearth"]["mem"], GIB)                        # half of shell.scope by RSS
        self.assertEqual(rows["comet"]["mem"], GIB)
        self.assertEqual(rows["comet"]["swap"], 40 * MIB)                   # swap follows VmSwap, hearth has none
        self.assertEqual(rows["deer-flow"]["mem"], GIB + 256 * MIB)          # the unit's own residue included
        # app.slice's own 640 MiB, the empty scope's 128 MiB and user@1000.service's own 1 GiB each sit above
        # several projects: unattributed, itemised by top-level slice. system.slice keeps its own 50 MiB.
        self.assertEqual(info["unattributed_by_slice"]["user.slice"]["mem"], 1792 * MIB)
        self.assertEqual(info["unattributed_by_slice"]["system.slice"]["mem"], 50 * MIB)

    def test_child_read_after_growth_is_clamped_not_negative(self):
        tree = dict(self.tree)
        tree[f"{APP}/shell.scope"] = dict(tree[f"{APP}/shell.scope"], mem_current=5 * GIB)
        own = hl_cgmem.own_charges(tree)
        self.assertTrue(all(v >= 0 for c in own.values() for v in c))

    def test_sample_rows_carry_memory_gpu_group_and_containers(self):
        gpu = {"state": "ok", "total_mb": 8192, "used_mb": 3000, "procs": {41: 2000, 99999: 300}}
        s = self.fp.sample(cg_root=str(self.cg.root), gpu=gpu, sys_block=os.path.join(self.tmp.name, "nope"),
                           docker={PG: {"name": "tachyonac-pg", "project": "tachyonac-engine"}})
        pg = s["projects"]["tachyonac-engine"]
        self.assertEqual((pg["mem"], pg["group"], pg["containers"]), (3 * GIB + 100 * MIB, "project", ["tachyonac-pg"]))
        self.assertEqual(s["projects"]["comet"]["gpu_mb"], 2000)
        self.assertEqual(s["gpu"]["unattributed_mb"], 1000)                 # unseen pid + driver
        self.assertEqual(s["projects"]["unattributed"]["group"], "system")
        payload = hl_emit.projects_payload(s, "cacheman", {"tachyonac-engine": 0.25})
        jsonschema.validate(payload, PROJECTS_SCHEMA)
        total = sum(r["mem"] + r["cache"] for r in payload["projects"])
        self.assertEqual(total, payload["memory"]["cgroup_mem"])
        self.assertEqual((payload["memory"]["swap_total"], payload["memory"]["swap_used"]), (100 * 1024, 50 * 1024))
        self.assertLess(len(json.dumps(payload)), 16384)


class TestPayload(unittest.TestCase):
    def sample(self, n):
        projects = {f"p{i}": {"cores": 0.0, "cores_int": None, "rss": 0, "nproc": 1, "majflt_s": 0.0, "mem": (i + 1) * MIB,
                              "cache": 0, "cg_swap": 0, "gpu_mb": 0, "group": "project", "containers": []}
                    for i in range(n)}
        return {"ts": 1797700000.0, "projects": projects, "findings": [], "memory": {"total_mem": sum(
            r["mem"] for r in projects.values())}, "gpu": {"state": "unavailable", "reason": "x"}}

    def test_small_rows_fold_into_other_and_the_sum_holds(self):
        s = self.sample(200)
        payload = hl_emit.projects_payload(s, "h")
        jsonschema.validate(payload, PROJECTS_SCHEMA)
        self.assertLessEqual(len(payload["projects"]), hl_emit.MAX_ROWS + 1)
        self.assertEqual(payload["projects"][-1]["name"], "~other")
        self.assertEqual(sum(r["mem"] for r in payload["projects"]), s["memory"]["total_mem"])

    def test_publish_uses_the_projects_channel(self):
        sent = []
        with tempfile.TemporaryDirectory() as d:
            em = hl_emit.Emitter(os.path.join(d, "s.json"), lambda c, p: sent.append((c, p)), host="h")
            em.publish_projects(self.sample(3), {})
        self.assertEqual(sent[0][0], "bus.host.load.projects.v1")


class TestGpu(unittest.TestCase):
    REPORT = """
GPU 00000000:01:00.0
    FB Memory Usage
        Total                                          : 8192 MiB
        Reserved                                       : 334 MiB
        Used                                           : 7548 MiB
        Free                                           : 312 MiB
    BAR1 Memory Usage
        Total                                          : 256 MiB
        Used                                           : 9 MiB
    Processes
        Process ID                        : 2456
            Type                          : C+G
            Used GPU Memory               : 39 MiB
        Process ID                        : 2537
            Type                          : G
            Used GPU Memory               : 214 MiB
"""

    def test_parse_reads_graphics_and_compute_and_only_fb_totals(self):
        self.assertEqual(hl_gpu.parse(self.REPORT), {"total_mb": 8192, "used_mb": 7548, "procs": {2456: 39, 2537: 214}})

    def test_stuck_nvidia_smi_skips_the_query(self):
        class P:
            comm, state = "nvidia-smi", "D"
        got = hl_gpu.query({1: P()}, runner=lambda: self.fail("must not run"))
        self.assertEqual(got["state"], "unavailable")


class TestHistory(unittest.TestCase):
    def test_cores_avg_counts_absent_samples_as_zero_and_ro_reads_never_create(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "h.sqlite3")
            self.assertIsNone(hl_store.load_snapshot_ro(db))
            self.assertFalse(os.path.exists(db))
            h = hl_store.History(db)
            h.db.executemany("INSERT INTO project (ts, project, cores, cores_int) VALUES (?,?,?,?)",
                             [(100, "a", 1.0, 2.0), (160, "a", 1.0, None), (160, "b", 0.5, 0.5), (220, "b", 0.5, 0.5)])
            h.db.commit()
            avg = hl_store.cores_avg_ro(0, db)
            self.assertAlmostEqual(avg["a"], (2.0 + 1.0) / 3)
            self.assertAlmostEqual(avg["b"], 1.0 / 3)


@unittest.skipUnless(os.path.exists("/sys/fs/cgroup/cgroup.controllers"), "needs cgroup v2")
class TestLiveInvariant(unittest.TestCase):
    def test_live_rows_plus_unattributed_match_cgroup_totals(self):
        """1% is ~27x the read noise of a live tree and far below any double count."""
        procs = hl_procs.scan()
        hl_procs.attribute(procs, {}, inspect=lambda c: (_ for _ in ()).throw(OSError("no docker in test")))
        tree = hl_paging.read_cgroups(tree=True)
        rows, info = hl_cgmem.attribute(tree, procs)
        got = sum(r["mem"] + r["cache"] for r in rows.values()) + info["unattributed_mem"]
        self.assertLessEqual(abs(info["total_mem"] - got), 0.01 * info["total_mem"])
        got_swap = sum(r["swap"] for r in rows.values()) + info["unattributed_swap"]
        self.assertLessEqual(abs(info["total_swap"] - got_swap), 0.01 * max(info["total_swap"], 1))


if __name__ == "__main__":
    unittest.main()
