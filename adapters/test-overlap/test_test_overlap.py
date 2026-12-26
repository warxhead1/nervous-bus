"""Tests for test-overlap. Run: python3 -m unittest discover -s adapters/test-overlap -p 'test_*.py'"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

import testoverlap as to

TOOL = Path(__file__).resolve().parent / "testoverlap.py"


def cov_of(tests):
    return {"lang": "go", "tests": {t: {"seconds": s, "status": "pass", "units": u, "def": f"x_test.go:{i}"}
                                    for i, (t, (s, u)) in enumerate(tests.items(), 1)}}


class AnalyzeTest(unittest.TestCase):
    def test_a_subset_test_is_dominated_and_removable(self):
        rep = to.analyze(cov_of({"big": (1.0, ["a:1", "a:2", "a:3"]), "small": (2.0, ["a:1", "a:2"])}))
        self.assertEqual(rep["dominated"]["count"], 1)
        self.assertEqual(rep["removable_set"]["top"][0]["test"], "small")
        self.assertEqual(rep["removable_set"]["top"][0]["dominated_by"], "big")
        self.assertEqual(rep["removable_set"]["seconds"], 2.0)

    def test_two_identical_tests_lose_only_one_of_them(self):
        rep = to.analyze(cov_of({"a": (1.0, ["f:1"]), "b": (3.0, ["f:1"])}))
        self.assertEqual(rep["zero_unique"]["count"], 2)
        self.assertEqual([r["test"] for r in rep["removable_set"]["top"]], ["b"])
        self.assertTrue(rep["removable_set"]["top"][0]["identical"])

    def test_a_test_covered_only_by_the_union_of_others_is_removable_but_not_dominated(self):
        rep = to.analyze(cov_of({"x": (1.0, ["f:1"]), "y": (1.0, ["f:2"]), "xy": (5.0, ["f:1", "f:2"])}))
        self.assertEqual(rep["dominated"]["count"], 2)
        top = rep["removable_set"]["top"]
        self.assertEqual([r["test"] for r in top], ["xy"])
        self.assertNotIn("dominated_by", top[0])
        self.assertAlmostEqual(rep["removable_set"]["share_of_seconds"], 5 / 7, places=3)

    def test_failing_tests_are_left_out(self):
        cov = cov_of({"a": (1.0, ["f:1"]), "b": (1.0, ["f:1"])})
        cov["tests"]["b"]["status"] = "fail"
        rep = to.analyze(cov)
        self.assertEqual(rep["tests_passing"], 1)
        self.assertEqual(rep["removable_set"]["count"], 0)


class ParseTest(unittest.TestCase):
    def test_go_profile_keeps_hit_blocks_and_strips_the_module(self):
        text = "mode: set\nex.com/m/p/a.go:3.10,5.2 2 1\nex.com/m/p/a.go:6.1,7.2 1 0\nex.com/m/p/a_test.go:1.1,2.2 1 1\n"
        units = to.parse_go_profile(text, "ex.com/m", lambda rel, ln: not to.is_test_path(rel))
        self.assertEqual(units, {"p/a.go:3-5"})

    def test_lcov_maps_a_remapped_root_back_and_leaves_registry_crates_out(self):
        d = Path(tempfile.mkdtemp(prefix="to-remap-"))
        self.addCleanup(shutil.rmtree, d)
        for f in ("src/lib.rs", "src/a.rs", "crates/x/src/b.rs"):
            (d / f).parent.mkdir(parents=True, exist_ok=True)
            (d / f).write_text("")
        text = "".join(f"SF:{p}\nDA:1,1\nend_of_record\n" for p in (
            "/ws-src/src/lib.rs", "/ws-src/src/a.rs", "/ws-src/crates/x/src/b.rs",
            "/cargo-registry/src/index/dep-1.0/src/lib.rs"))
        units = to.parse_lcov(text, d, lambda rel, ln: True)
        self.assertEqual(units, {"src/lib.rs:1", "src/a.rs:1", "crates/x/src/b.rs:1"})

    def test_lcov_keeps_hit_lines_under_the_root(self):
        root = Path("/r")
        text = "SF:/r/src/a.rs\nDA:1,3\nDA:2,0\nend_of_record\nSF:/elsewhere/b.rs\nDA:1,1\nend_of_record\n"
        self.assertEqual(to.parse_lcov(text, root, lambda r, l: True), {"src/a.rs:1"})

    def test_rust_cfg_test_module_lines_count_as_test_code(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "lib.rs"
            f.write_text("pub fn a() -> u8 {\n    1\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        assert_eq!(super::a(), 1);\n    }\n}\n")
            keep = to.TestCodeFilter(Path(d))
            self.assertFalse(keep("lib.rs", 2))
            self.assertTrue(keep("lib.rs", 9))
            self.assertEqual(to.rust_test_ranges(f), [(5, 11)])

    @unittest.skipUnless(shutil.which("git"), "git is needed")
    def test_a_file_pulled_in_by_cfg_test_mod_is_test_code(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src" / "work"
            src.mkdir(parents=True)
            (src / "mod.rs").write_text("pub fn f() {}\n#[cfg(test)]\nmod tests_wait;\n")
            (src / "tests_wait.rs").write_text("use super::*;\nfn t() { f(); }\n")
            (src / "model.rs").write_text("pub struct M;\n")
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            subprocess.run(["git", "add", "-A"], cwd=d, check=True)
            keep = to.TestCodeFilter(Path(d))
            self.assertTrue(keep("src/work/tests_wait.rs", 2))
            self.assertFalse(keep("src/work/model.rs", 1))
            self.assertFalse(keep("src/work/mod.rs", 1))

    def test_cost_reads_go_json_junit_pytest_and_nextest(self):
        with tempfile.TemporaryDirectory() as d:
            g = Path(d) / "g.json"
            g.write_text('{"Action":"pass","Package":"m/p","Test":"TestA","Elapsed":0.5}\n'
                         '{"Action":"pass","Package":"m/p","Test":"TestA/sub","Elapsed":0.4}\n')
            self.assertEqual(to.parse_cost(g), {"m/p::TestA": 0.5})
            j = Path(d) / "j.xml"
            j.write_text('<testsuites><testsuite><testcase classname="c" name="n" time="1.5"/></testsuite></testsuites>')
            self.assertEqual(to.parse_cost(j), {"c::n": 1.5})
            p = Path(d) / "p.txt"
            p.write_text("2.00s call     tests/t.py::test_a\n0.50s setup    tests/t.py::test_a\n"
                         "        PASS [   0.012s] crate::bin mod::case\n")
            self.assertEqual(to.parse_cost(p), {"tests/t.py::test_a": 2.5, "crate::bin::mod::case": 0.012})

    def test_dry_pairs_cluster_into_one_group_per_copied_form(self):
        edn = textwrap.dedent('''\
            {:candidates [
             {:score 1.0 :language "go"
              :left {:file "a_test.go", :start-line 1, :end-line 10}
              :right {:file "b_test.go", :start-line 5, :end-line 14}}
             {:score 0.9 :language "go"
              :left {:file "b_test.go", :start-line 5, :end-line 14}
              :right {:file "c_test.go", :start-line 1, :end-line 10}}
            ]}''')
        groups = to.cluster_pairs(to.parse_dry_edn(edn))
        self.assertEqual(len(groups), 1)
        self.assertEqual((groups[0]["forms"], groups[0]["files"], groups[0]["dup_lines"]), (3, 3, 20))


class MatrixTest(unittest.TestCase):
    def test_unique_killers_and_removal_keep_every_killed_mutant(self):
        cov = cov_of({"a": (1.0, ["f:1"]), "b": (2.0, ["f:1"]), "c": (3.0, ["f:1"]), "d": (4.0, ["f:1"])})
        recs = [
            {"file": "f", "lines": [1], "original": ["x"], "mutant": ["y"], "status": "killed", "killers": ["a"], "covering": ["a", "b", "c", "d"]},
            {"file": "f", "lines": [1], "original": ["x"], "mutant": ["z"], "status": "killed", "killers": ["b", "c"], "covering": ["a", "b", "c", "d"]},
            {"file": "f", "lines": [2], "original": ["p"], "mutant": ["q"], "status": "survived", "killers": [], "covering": ["a"]},
        ]
        rep = to.matrix_report(cov, recs)
        self.assertEqual(rep["single_killer_mutants"], 1)
        self.assertEqual(list(rep["unique_killers"]), ["a"])
        self.assertEqual(rep["tests_covering_no_kill"], 1)
        self.assertEqual(rep["removable_set"]["ids"], ["d", "c"])
        self.assertEqual(rep["survivors"], ["f:2 q"])


    def test_a_mutant_whose_run_is_cut_off_is_reported_and_its_tests_stay(self):
        with tempfile.TemporaryDirectory() as d:
            root, copy = Path(d) / "root", Path(d) / "copy"
            for at, line in ((root, "a < b"), (copy, "a <= b")):
                at.mkdir()
                (at / "f.py").write_text(line + "\n")
            cov = cov_of({"t1": (1.0, ["f.py:1"]), "t2": (2.0, ["f.py:1"])})
            (root / "cov.json").write_text(json.dumps(cov))
            state = {"root": str(root), "cov": str(root / "cov.json"), "files": ["f.py"], "lang": "python", "matrix": str(root / "m.jsonl")}
            (root / "state.json").write_text(json.dumps(state))
            cut_off = subprocess.TimeoutExpired("cargo test", 600)
            with unittest.mock.patch.object(to.Path, "cwd", return_value=copy), unittest.mock.patch.object(to, "run_selected", side_effect=[({"t1"}, "ok"), cut_off]):
                self.assertEqual(to.killrun(root / "state.json"), 1)
                self.assertRaises(subprocess.TimeoutExpired, to.killrun, root / "state.json")
            rep = to.matrix_report(cov, to.read_matrix(root / "m.jsonl"))
        self.assertEqual((rep["mutants"], rep["status"]["killed"], rep["status"]["unfinished"]), (2, 1, 1))
        self.assertEqual(rep["unfinished"], ["f.py:1 a <= b"])
        self.assertEqual(rep["removable_set"]["ids"], [])


class RustTargetsTest(unittest.TestCase):
    def test_a_mutant_builds_only_the_targets_that_hold_its_tests(self):
        self.assertEqual(to.rust_targets(["p/test:it::a::b", "p/lib:p::c"]), ["--lib", "--test", "it"])
        self.assertEqual(to.rust_targets(["p/bin:p-cli::d"]), ["--bin", "p-cli"])
        self.assertEqual(to.rust_targets(["p/cdylib:p::e", "p/lib:p::f"]), [])
        self.assertEqual(to.rust_targets(["no-shape"]), [])

    def test_a_mutant_build_drops_the_offline_flag_ub_gate_sets(self):
        with unittest.mock.patch.dict(os.environ, {"CARGO_NET_OFFLINE": "true"}):
            args, env = to.rust_test_cmd({"target": "/t"}, ["p/lib:p::a"])
        self.assertNotIn("CARGO_NET_OFFLINE", env)
        self.assertEqual(args, ["cargo", "test", "--no-fail-fast", "-p", "p", "--lib"])


class FoldTest(unittest.TestCase):
    def test_only_a_test_whose_target_file_was_mutated_is_judged(self):
        cov = {"lang": "go", "tests": {
            "a": {"seconds": 1.0, "status": "pass", "units": ["m.go:1-1", "m.go:2-2"], "def": None},
            "b": {"seconds": 2.0, "status": "pass", "units": ["m.go:1-1", "m.go:2-2"], "def": None},
            "c": {"seconds": 3.0, "status": "pass", "units": ["o.go:1-1", "o.go:2-2", "o.go:3-3", "m.go:1-1"], "def": None},
            "d": {"seconds": 0.5, "status": "pass", "units": ["o.go:1-1", "o.go:2-2", "o.go:3-3"], "def": None},
            "e": {"seconds": 0.1, "status": "pass", "units": ["z.go:1-1"], "def": None},
            "f": {"seconds": 0.1, "status": "pass", "units": ["z.go:2-2"], "def": None},
        }}
        rep = to.analyze(cov)
        mut = {"files": ["m.go"], "unique_killers": {"a": {"unique": 1}}, "tests_killing": 2,
               "zero_unique_kill_tests": ["b", "c"], "removable_set": {"ids": ["b", "c"]}}
        f = to.fold_mutation(cov, rep, [mut], 10)
        self.assertEqual([t["test"] for t in f["confirmed"]["tests"]], ["b"])
        self.assertEqual(f["incidental_coverage_candidates"], 1)
        self.assertEqual(f["confirmed"]["by_target"]["m.go"]["confirmed"], 1)
        # c's target is o.go. Its zero unique kills in m.go's run say nothing about o.go.
        other = {"files": ["o.go"], "unique_killers": {}, "tests_killing": 1, "zero_unique_kill_tests": ["d"]}
        f = to.fold_mutation(cov, rep, [mut, other], 10)
        self.assertNotIn("c", [t["test"] for t in f["confirmed"]["tests"]])
        # The same run with no kills at all is no evidence, so nothing is confirmed.
        dead = dict(mut, unique_killers={}, tests_killing=0, zero_unique_kill_tests=["a", "b", "c"])
        f = to.fold_mutation(cov, rep, [dead], 10)
        self.assertEqual(f["confirmed"]["count"], 0)
        self.assertEqual(f["skipped_reports_with_no_kills"], [["m.go"]])


def have(tool):
    return shutil.which(tool) is not None


@unittest.skipUnless(have("go") and have("git"), "go and git are needed")
class GoEndToEndTest(unittest.TestCase):
    """A tiny module where TestAbsNegative repeats TestAbsBoth, added after the base commit."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="to-go-"))
        (self.d / "go.mod").write_text("module ex.com/m\n\ngo 1.21\n")
        (self.d / "abs.go").write_text("package m\n\nfunc Abs(x int) int {\n\tif x < 0 {\n\t\treturn -x\n\t}\n\treturn x\n}\n")
        (self.d / "abs_test.go").write_text(
            "package m\n\nimport \"testing\"\n\nfunc TestAbsBoth(t *testing.T) {\n\tif Abs(-2) != 2 || Abs(3) != 3 {\n\t\tt.Fatal()\n\t}\n}\n")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        self.env = env
        for c in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "base"]):
            subprocess.run(["git", *c], cwd=self.d, env=env, check=True)
        with open(self.d / "abs_test.go", "a") as fh:
            fh.write("\nfunc TestAbsNegative(t *testing.T) {\n\tif Abs(-5) != 5 {\n\t\tt.Fatal()\n\t}\n}\n")
        subprocess.run(["git", "commit", "-qam", "dup"], cwd=self.d, env=env, check=True)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def cli(self, *args):
        p = subprocess.run([sys.executable, str(TOOL), *args], cwd=self.d, capture_output=True, text=True, timeout=300)
        return p.returncode, json.loads(p.stdout)

    def test_cover_overlap_and_check_flag_the_repeated_test(self):
        work = self.d.parent / (self.d.name + "-work")
        rc, out = self.cli("cover", "--work", str(work), "--out", str(work / "cov.json"))
        self.assertEqual(rc, 0, out)
        cov = json.loads((work / "cov.json").read_text())
        self.assertEqual(sorted(cov["tests"]), [".::TestAbsBoth", ".::TestAbsNegative"])
        self.assertEqual(cov["tests"][".::TestAbsNegative"]["def"], "abs_test.go:11")
        rc, rep = self.cli("overlap", str(work / "cov.json"))
        self.assertEqual(rep["dominated"]["count"], 1)
        self.assertEqual(rep["removable_set"]["top"][0]["dominated_by"], ".::TestAbsBoth")
        rc, chk = self.cli("check", "--base", "HEAD~1", "--cov", str(work / "cov.json"), "--strict")
        self.assertEqual(rc, 1)
        self.assertEqual([w["test"] for w in chk["warnings"]], [".::TestAbsNegative"])
        self.assertEqual(chk["warnings"][0]["dominated_by"], [".::TestAbsBoth"])
        # An uncommitted test file counts as added too.
        (self.d / "more_test.go").write_text("package m\n\nimport \"testing\"\n\nfunc TestAbsZero(t *testing.T) {\n\tif Abs(0) != 0 {\n\t\tt.Fatal()\n\t}\n}\n")
        rc, chk = self.cli("check", "--base", "HEAD", "--work", str(work / "w2"))
        self.assertEqual(rc, 0, chk)
        self.assertEqual(chk["new_tests"], 1)
        self.assertEqual([(w["test"], w["def"]) for w in chk["warnings"]], [(".::TestAbsZero", "more_test.go:5")])
        # Parallel runs give each test its own profile, so the units match the serial run.
        rc, out = self.cli("cover", "--jobs", "3", "--work", str(work / "w3"), "--out", str(work / "cov3.json"))
        self.assertEqual(rc, 0, out)
        par = json.loads((work / "cov3.json").read_text())["tests"]
        self.assertEqual(sorted(par), [".::TestAbsBoth", ".::TestAbsNegative", ".::TestAbsZero"])
        for t in (".::TestAbsBoth", ".::TestAbsNegative"):
            self.assertEqual(par[t]["units"], cov["tests"][t]["units"], t)
        shutil.rmtree(work, ignore_errors=True)


@unittest.skipUnless(have("cargo") and have("git"), "cargo and git are needed")
class RustEndToEndTest(unittest.TestCase):
    """A crate whose `neg_only` test repeats part of `both_signs`, and whose binary a test runs."""

    def test_cover_counts_lib_lines_and_leaves_out_the_test_module(self):
        d = Path(tempfile.mkdtemp(prefix="to-rs-"))
        try:
            (d / "src").mkdir()
            (d / "tests").mkdir()
            (d / "Cargo.toml").write_text('[package]\nname = "absr"\nversion = "0.1.0"\nedition = "2021"\n')
            (d / "src" / "lib.rs").write_text(
                "pub fn abs(x: i64) -> i64 {\n    if x < 0 {\n        -x\n    } else {\n        x\n    }\n}\n\n"
                "#[cfg(test)]\nmod tests {\n    #[test]\n    fn both_signs() {\n        assert_eq!(super::abs(-2), 2);\n"
                "        assert_eq!(super::abs(3), 3);\n    }\n    #[test]\n    fn neg_only() {\n"
                "        assert_eq!(super::abs(-5), 5);\n        assert!(std::env::var(\"CARGO_MANIFEST_DIR\").is_ok());\n    }\n}\n")
            (d / "src" / "main.rs").write_text("fn main() {\n    println!(\"{}\", absr::abs(-1));\n}\n")
            (d / "tests" / "cli.rs").write_text(
                "#[test]\nfn runs_the_binary() {\n    let o = std::process::Command::new(env!(\"CARGO_BIN_EXE_absr\")).output().unwrap();\n"
                "    assert_eq!(String::from_utf8_lossy(&o.stdout).trim(), \"1\");\n}\n"
                "#[test]\nfn runs_the_binary_with_a_clean_env() {\n"
                "    let o = std::process::Command::new(env!(\"CARGO_BIN_EXE_absr\")).env_clear().output().unwrap();\n"
                "    assert!(o.status.success());\n}\n")
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            subprocess.run(["git", "add", "-A"], cwd=d, check=True)
            work = d / "work"
            p = subprocess.run([sys.executable, str(TOOL), "cover", "--lang", "rust", "--work", str(work),
                                "--out", str(work / "cov.json")], cwd=d, capture_output=True, text=True, timeout=600)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr[-2000:])
            cov = json.loads((work / "cov.json").read_text())
            t = {k.split("::")[-1]: v for k, v in cov["tests"].items()}
            self.assertEqual(sorted(t), ["both_signs", "neg_only", "runs_the_binary", "runs_the_binary_with_a_clean_env"])
            # A child with a cleared env still counts, and leaves no profile in the checkout.
            self.assertIn("src/main.rs:2", t["runs_the_binary_with_a_clean_env"]["units"])
            self.assertEqual([p for p in d.rglob("default_*.profraw") if work not in p.parents], [])
            # Ids name the package, not the checkout directory (to-rs-XXXX here).
            self.assertTrue(all(k.startswith("absr/") for k in cov["tests"]), list(cov["tests"]))
            self.assertEqual({v["status"] for v in t.values()}, {"pass"})
            self.assertTrue(all(u.startswith("src/") for v in t.values() for u in v["units"]))
            self.assertIn("src/lib.rs:3", t["neg_only"]["units"])
            self.assertNotIn("src/lib.rs:5", t["neg_only"]["units"])
            self.assertIn("src/lib.rs:5", t["both_signs"]["units"])
            self.assertFalse(any(int(u.rsplit(":", 1)[1]) >= 9 for u in t["both_signs"]["units"] if "lib.rs" in u))
            self.assertIn("src/main.rs:2", t["runs_the_binary"]["units"])
            rep = to.analyze(cov)
            # The two binary tests cover the same lines, so the greedy set drops whichever ran slower.
            dropped = sorted(r["test"].split("::")[-1] for r in rep["removable_set"]["top"])
            self.assertEqual(dropped[0], "neg_only")
            self.assertEqual(len(dropped), 2)
            self.assertIn(dropped[1], ("runs_the_binary", "runs_the_binary_with_a_clean_env"))
            if have("ub-gate"):
                p = subprocess.run([sys.executable, str(TOOL), "mutate", "--cov", str(work / "cov.json"), "--workers", "1",
                                    "--lines", "2,3", "src/lib.rs"], cwd=d, capture_output=True, text=True, timeout=900)
                mut = json.loads(p.stdout)
                self.assertEqual(mut["status"]["killed"], 1, mut)
                self.assertEqual(mut["unfinished"], [], mut)
                self.assertEqual(mut["single_killer_mutants"], 0)
                recs = [json.loads(line) for line in Path(mut["matrix"]).read_text().splitlines()]
                killers = [r["killers"] for r in recs if r["status"] == "killed"][0]
                self.assertEqual(sorted(k.split("::")[-1] for k in killers), ["both_signs", "neg_only", "runs_the_binary"])
                self.assertTrue(any(sv.startswith("src/lib.rs:2 ") for sv in mut["survivors"]))
        finally:
            shutil.rmtree(d, ignore_errors=True)


def coverage_ready():
    try:
        return to.py_coverage_path(sys.executable) is not None
    except (RuntimeError, OSError):
        return False


@unittest.skipUnless(have("git") and coverage_ready(), "git and coverage.py (or a cached install) are needed")
class PythonEndToEndTest(unittest.TestCase):
    def test_cover_splits_lines_per_test_and_counts_a_child_python(self):
        d = Path(tempfile.mkdtemp(prefix="to-py-"))
        try:
            (d / "pytest.ini").write_text("[pytest]\n")
            (d / "absm.py").write_text("def absv(x):\n    if x < 0:\n        return -x\n    return x\n")
            (d / "child.py").write_text("import absm\nprint(absm.absv(-1))\n")
            (d / "test_absm.py").write_text(
                "import subprocess, sys\nimport absm\n\n"
                "def test_both():\n    assert absm.absv(-2) == 2 and absm.absv(3) == 3\n\n"
                "def test_neg():\n    assert absm.absv(-5) == 5\n\n"
                "def test_child():\n    out = subprocess.run([sys.executable, 'child.py'], capture_output=True, text=True).stdout\n"
                "    assert out.strip() == '1'\n")
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            work = d / "work"
            p = subprocess.run([sys.executable, str(TOOL), "cover", "--lang", "python", "--python", sys.executable,
                                "--work", str(work), "--out", str(work / "cov.json")],
                               cwd=d, capture_output=True, text=True, timeout=300)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr[-2000:])
            cov = json.loads((work / "cov.json").read_text())
            t = {k.split("::")[-1]: v for k, v in cov["tests"].items()}
            self.assertEqual(sorted(t), ["test_both", "test_child", "test_neg"])
            self.assertIn("absm.py:4", t["test_both"]["units"])
            self.assertNotIn("absm.py:4", t["test_neg"]["units"])
            self.assertIn("child.py:2", t["test_child"]["units"])
            self.assertEqual(t["test_neg"]["def"], "test_absm.py:7")
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(have("git") and have("ub-gate") and coverage_ready(), "git, ub-gate and coverage.py are needed")
class PythonMutateTest(unittest.TestCase):
    """The tests put the resolved real tree first on sys.path, as arpg's forge helpers do."""

    def test_a_mutant_is_killed_even_when_tests_import_from_the_resolved_tree(self):
        d = Path(tempfile.mkdtemp(prefix="to-pm-"))
        try:
            (d / "pytest.ini").write_text("[pytest]\n")
            (d / "pkg").mkdir()
            (d / "pkg" / "__init__.py").write_text("")
            (d / "pkg" / "absm.py").write_text("def absv(x):\n    if x < 0:\n        return -x\n    return x\n")
            (d / "tests").mkdir()
            (d / "tests" / "test_absm.py").write_text(
                "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
                "from pkg import absm\n\ndef test_neg():\n    assert absm.absv(-5) == 5\n\n"
                "def test_pos():\n    assert absm.absv(4) == 4\n")
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            subprocess.run(["git", "add", "-A"], cwd=d, check=True)
            work = d.parent / (d.name + "-work")
            p = subprocess.run([sys.executable, str(TOOL), "cover", "--lang", "python", "--python", sys.executable,
                                "--work", str(work), "--out", str(work / "cov.json")], cwd=d, capture_output=True, text=True, timeout=300)
            self.assertEqual(p.returncode, 0, p.stderr[-1500:])
            p = subprocess.run([sys.executable, str(TOOL), "mutate", "--cov", str(work / "cov.json"), "--workers", "1",
                                "--python", sys.executable, "pkg/absm.py"], cwd=d, capture_output=True, text=True, timeout=600)
            rep = json.loads(p.stdout)
            self.assertGreater(rep["status"]["killed"], 0, rep)
            self.assertIn("tests/test_absm.py::test_neg", rep["unique_killers"])
            self.assertEqual(list(d.rglob("*outcomes*.jsonl")), [])
        finally:
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(d.parent / (d.name + "-work"), ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
