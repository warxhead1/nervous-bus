"""The map on one small repo per language, and the pytest plugin on a real pytest run. Needs uv (the tool's parser)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = {
    "py/core.py": "LIMIT = 3\n\ndef add(a, b):\n    return a + b\n\ndef other():\n    line = 1\n    return line\n",
    "py/api.py": "import core\n\ndef total(xs):\n    return core.add(*xs)\n",
    "py/noise.py": "def add(a):\n    return a\n",
    "py/test_core.py": "import core\n\ndef test_add():\n    assert core.add(1, 2) == 3\n\ndef test_other():\n    add = 1\n    assert core.other() == add\n",
    "py/test_api.py": "import api\n\nclass TestApi:\n    def test_total(self):\n        assert api.total([1, 2]) == 3\n",
    "py/test_noise.py": "import noise\n\ndef test_noise():\n    assert noise.add(1) == 1\n",
    "rs/Cargo.toml": '[package]\nname = "small-core"\n',
    "rs/src/lib.rs": "pub mod heat;\npub mod cold;\n",
    "rs/src/heat.rs": "pub fn warm(x: i32) -> i32 { x + 1 }\n\n#[cfg(test)]\nmod tests {\n    use super::*;\n    #[test]\n    fn it_warms() { assert_eq!(warm(1), 2); }\n}\n",
    "rs/src/cold.rs": "use crate::heat;\npub fn chill(x: i32) -> i32 { heat::warm(x) - 2 }\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn it_chills() { assert_eq!(super::chill(2), 1); }\n    #[test]\n    fn it_stands_alone() { let warm = 1; assert_eq!(warm, 1); }\n}\n",
    "go/m.go": "package m\n\nfunc Scale(x int) int { return x * 2 }\nfunc Plain() int { var line = 1; return line }\n",
    "go/m_test.go": 'package m\n\nimport "testing"\n\nfunc TestScale(t *testing.T) { if Scale(1) != 2 { t.Fatal() } }\nfunc TestPlain(t *testing.T) { if Plain() != 1 { t.Fatal() } }\n',
    "js/paint.mjs": "export function paint(x) { return x; }\nexport const idle = () => 1;\n",
    "js/paint.test.mjs": 'import { paint } from "./paint.mjs";\nif (paint(1) !== 1) throw 1;\n',
    "js/far.test.mjs": "const paint = 2;\nif (paint !== 2) throw 1;\n",
}


@unittest.skipUnless(shutil.which("uv"), "uv is not installed")
class Map(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.repo, cls.runs = cls.tmp / "repo", cls.tmp / "runs"
        for rel, text in FILES.items():
            (cls.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (cls.repo / rel).write_text(text)
        cls.runs.mkdir()
        for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(cls.repo), *a], check=True, env=cls.env())

    @classmethod
    def env(cls):
        keep = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return {**keep, "TEST_LENS_CACHE": str(cls.tmp / "facts.db"), "BUILDTRACE_TESTS_DIR": str(cls.runs)}

    def lens(self, *a):
        p = subprocess.run([str(HERE / "test-lens"), *a, "--repo", str(self.repo)], capture_output=True, text=True, env=self.env(), timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def reached(self, name):
        return {t["test"]: t["steps"] for t in self.lens("map", name)["picked"]}

    def test_a_name_reaches_its_users_in_files_that_import_it_and_no_local_of_the_same_name(self):
        self.assertEqual(self.reached("py/core.py")["test_total"], 2)
        self.assertEqual(self.reached("warm"), {"it_warms": 1, "it_chills": 2})
        self.assertEqual(self.reached("Scale"), {"TestScale": 1})
        self.assertEqual(self.reached("js/paint.mjs"), {"paint.test.mjs": 1})
        self.assertEqual(set(self.reached("other")), {"test_other"})

    def test_pick_takes_the_changed_lines_and_gives_commands_and_what_it_cannot_map(self):
        core, crate, data = self.repo / "py/core.py", self.repo / "rs/src/heat.rs", self.repo / "data.json"
        run = {"root": str(self.repo), "lang": "python", "unit": "repo", "tests": [["py/test_core.py::test_add", 1500.0, "ok"]], "seen": {}}
        (self.runs / "tests-2030-01-01.jsonl").write_text(json.dumps(run) + "\n")
        try:
            core.write_text(core.read_text().replace("a + b", "b + a"))
            crate.write_text(crate.read_text().replace("x + 1 }", "1 + x }"))
            data.write_text("{}")
            got = self.lens("pick", "--base", "HEAD")
        finally:
            core.write_text(FILES["py/core.py"])
            crate.write_text(FILES["rs/src/heat.rs"])
            data.unlink()
        self.assertEqual(got["changed"], ["py/core.py:add", "rs/src/heat.rs:warm"])
        self.assertEqual({t["test"] for t in got["picked"]}, {"test_add", "test_total", "it_warms", "it_chills"})
        self.assertIn("cargo test -p small-core -- it_chills it_warms", got["run"])
        self.assertEqual((got["known_s"], got["for_the_full_run"], got["of"]), (1.5, ["data.json"], 11))

    def test_top_ranks_the_recorded_times_and_shows_where_a_test_was_seen(self):
        run = {"root": str(self.repo), "lang": "python", "unit": "repo", "tests": [["a.py::slow", 900.0, "ok"], ["a.py::fast", 1.0, "ok"]],
               "seen": {"a.py::slow": ["py/core.py:add"]}}
        (self.runs / "tests-2030-01-02.jsonl").write_text("not json\n" + json.dumps(run) + "\n" + json.dumps({**run, "root": "/nowhere"}) + "\n")
        top = {t["test"]: t for t in self.lens("top")["slowest"]}
        self.assertEqual((top["a.py::slow"]["runs"], top["a.py::slow"]["seen_in"]), (1, ["py/core.py:add"]))
        self.assertIn("test_add", {t["test"] for t in self.lens("map", "add")["picked"]})


@unittest.skipUnless(shutil.which("uv"), "uv is not installed")
class Together(unittest.TestCase):
    """Four lanes on a trunk that has one red test of its own."""
    PY = {"heat.py": "def warm(x):\n    return x + 1\n", "cold.py": "def chill(x):\n    return x - 1\n", "odd.py": "def odd():\n    return 1\n",
          "test_heat.py": "import heat\n\ndef test_warm():\n    assert heat.warm(1) == 2\n",
          "test_cold.py": "import cold\n\ndef test_chill():\n    assert cold.chill(1) == 0\n",
          "test_odd.py": "import odd\n\ndef test_odd():\n    assert odd.odd() == 2\n"}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "shop"
        self.repo.mkdir()
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "TEST_LENS_CACHE": str(self.tmp / "facts.db"),
                    "BUILDTRACE_TESTS_DIR": str(self.tmp / "runs"), "TEST_LENS_TREES": str(self.tmp / "trees"), "TEST_LENS_LOGS": str(self.tmp / "logs"),
                    "PYTHONDONTWRITEBYTECODE": "1", **{f"GIT_{w}_{k}": "t@t" for w in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}}
        self.git("init", "-q", "-b", "main")
        self.save(self.PY)

    def git(self, *a):
        return subprocess.run(["git", "-C", str(self.repo), *a], check=True, env=self.env, capture_output=True, text=True).stdout.strip()

    def save(self, files, lane=None):
        if lane:
            self.git("checkout", "-q", "-b", lane, "main")
        for name, text in files.items():
            (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", lane or "start")
        self.git("checkout", "-q", "main")

    def together(self, *a):
        p = subprocess.run([str(HERE / "test-lens"), "together", *a, "--repo", str(self.repo)], capture_output=True, text=True, env=self.env, timeout=120)
        self.assertTrue(p.stdout, p.stderr)
        return p.returncode, json.loads(p.stdout)

    def test_each_red_test_names_its_lane_and_a_clash_or_a_red_trunk_stops_nobody_else(self):
        self.save({"heat.py": "def warm(x):\n    return x + 2\n"}, "hot")
        self.save({"cold.py": "def chill(x):\n    return -1 + x\n", "test_ice.py": "import cold\n\ndef test_ice():\n    assert cold.chill(0) == 0\n"}, "ice")
        self.save({"heat.py": "def warm(x):\n    return 1 + x\n"}, "clash")
        self.save({"odd.py": "def odd():\n    return 3 - 2\n"}, "strange")
        code, r = self.together("hot", "ice", "clash", "strange", "--full", "python3 -m pytest -q -p no:cacheprovider")
        self.assertEqual((code, [x["lane"] for x in r["joined"]]), (1, ["hot", "ice", "strange"]))
        self.assertEqual([(x["lane"], x["clash"]) for x in r["left_out"]], [("clash", {"heat.py": ["hot"]})])
        self.assertEqual({x["test"]: x["whose"] for x in r["red"]}, {"test_warm": ["hot"], "test_ice": ["ice"]})
        self.assertEqual([(x["test"], x["whose"]) for x in r["red_on_the_trunk_too"]], [("test_odd", ["strange"])])
        self.assertIn("skipped", r["full"])
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_a_test_that_is_red_only_in_the_crowd_is_nobodys_and_a_red_line_without_a_known_test_is_kept(self):
        self.save({"heat.py": "def warm(x):\n    return 1 + x\n", "odd.py": "def odd():\n    return 2\n"}, "warm")
        crowd = "echo 'FAILED test_heat.py::test_warm - timed out'; echo 'FAIL shop_front: the door stays shut'; echo '2 failed'; exit 1"
        code, r = self.together("warm", "--full", crowd)
        self.assertEqual((code, r["red"], [x["test"] for x in r["flaky"]]), (1, [], ["test_warm"]), r)
        self.assertEqual(r["red_lines_of_no_known_test"], ["FAIL shop_front: the door stays shut"])

    def test_good_lanes_pass_the_whole_suite_once_and_the_tree_holds_what_was_judged(self):
        self.save({"odd.py": "def odd():\n    return 2\n"}, "mend")
        self.save({"heat.py": "def warm(x):\n    return 1 + x\n"}, "same")
        full = "python3 -m pytest -q -p no:cacheprovider && echo ran >> ../count"
        code, r = self.together("mend", "same", "--full", full)
        self.assertEqual((code, r["ok"], r["red"], r["full"]["green"]), (0, True, [], True), r)
        self.assertEqual((self.tmp / "trees/shop/count").read_text(), "ran\n")
        self.assertEqual(self.git("-C", r["tree"], "rev-parse", "HEAD"), r["head"])
        (Path(r["tree"]) / "odd.py").write_text("mine\n")
        code, again = self.together("mend")
        self.assertEqual((code, "not committed" in again["error"]), (1, True))


class Plugin(unittest.TestCase):
    def test_it_writes_times_and_the_functions_seen_and_leaves_the_run_alone(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "work.py").write_text("import time\n\ndef slow():\n    time.sleep(0.25)\n")
            (d / "test_work.py").write_text("import work, pytest\n\ndef test_slow():\n    work.slow()\n\ndef test_bad():\n    assert 0\n\n"
                                            "@pytest.mark.skip\ndef test_off():\n    pass\n")
            # A recorder around this very run may hand its plugin to every pytest below it.
            env = {**{k: v for k, v in os.environ.items() if k not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")}, "PYTHONPATH": str(HERE / "pytest-plugin"), "BUILDTRACE_TESTS_DIR": str(d / "out"), "BUILDTRACE_TESTS_OFF": "1"}
            run = lambda *a: subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *a, str(d)], cwd=d, env=env,
                                            capture_output=True, text=True, timeout=60)
            plain, seen = run(), run("-p", "bt_testlens")
            self.assertEqual((plain.returncode, seen.returncode), (1, 1), seen.stderr)
            cut = lambda t: [x for x in t.splitlines() if " in " not in x]
            self.assertEqual(cut(plain.stdout), cut(seen.stdout))
            [line] = [x for f in (d / "out").iterdir() for x in f.read_text().splitlines()]
            r = json.loads(line)
            self.assertEqual([[t[0].split("::")[1], t[2]] for t in r["tests"]], [["test_slow", "ok"], ["test_bad", "FAIL"], ["test_off", "ign"]])
            self.assertGreater(r["tests"][0][1], 240)
            self.assertEqual(r["seen"]["test_work.py::test_slow"], ["work.py:slow"])


if __name__ == "__main__":
    unittest.main()
