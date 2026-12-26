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


class Plugin(unittest.TestCase):
    def test_it_writes_times_and_the_functions_seen_and_leaves_the_run_alone(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "work.py").write_text("import time\n\ndef slow():\n    time.sleep(0.25)\n")
            (d / "test_work.py").write_text("import work, pytest\n\ndef test_slow():\n    work.slow()\n\ndef test_bad():\n    assert 0\n\n"
                                            "@pytest.mark.skip\ndef test_off():\n    pass\n")
            env = {**os.environ, "PYTHONPATH": str(HERE / "pytest-plugin"), "BUILDTRACE_TESTS_DIR": str(d / "out"), "BUILDTRACE_TESTS_OFF": "1"}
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
