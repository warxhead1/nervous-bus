import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_receipt as gr


def sh(d, *args):
    return subprocess.run(["git", "-C", d, *args], check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = root / "store"
        self.repo = str(root / "demo")
        os.makedirs(self.repo)
        sh(self.repo, "init", "-q", "-b", "main")
        sh(self.repo, "config", "user.email", "t@t")
        sh(self.repo, "config", "user.name", "t")
        Path(self.repo, "a.txt").write_text("one\n")
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-qm", "one")
        self.old_store = os.environ.get("GATE_RECEIPT_STORE")
        os.environ["GATE_RECEIPT_STORE"] = str(self.store)

    def tearDown(self):
        if self.old_store is None:
            os.environ.pop("GATE_RECEIPT_STORE", None)
        else:
            os.environ["GATE_RECEIPT_STORE"] = self.old_store
        self.tmp.cleanup()

    def call(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = gr.main(list(argv))
        return rc, json.loads(buf.getvalue())

    def commit(self, text, msg):
        Path(self.repo, "a.txt").write_text(text)
        sh(self.repo, "commit", "-qam", msg)


class WriteCheck(Base):
    def test_write_then_check_covers_same_tree(self):
        rc, out = self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.assertEqual(rc, 0)
        self.assertEqual(out["tree"], sh(self.repo, "rev-parse", "HEAD^{tree}"))
        rc, out = self.call("check", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.assertEqual((rc, out["covered"]), (0, True))

    def test_squash_commit_with_same_tree_is_covered(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        tree = sh(self.repo, "rev-parse", "HEAD^{tree}")
        squash = sh(self.repo, "commit-tree", tree, "-m", "squash")
        sh(self.repo, "reset", "-q", "--hard", squash)
        rc, out = self.call("check", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.assertEqual((rc, out["covered"]), (0, True))

    def test_changed_tree_is_not_covered(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.commit("two\n", "two")
        rc, out = self.call("check", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.assertEqual((rc, out["covered"]), (1, False))

    def test_other_suite_is_not_covered(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        rc, _ = self.call("check", "--suite", "codeql", "--repo", "demo", "--dir", self.repo)
        self.assertEqual(rc, 1)

    def test_dirty_tree_refuses_write(self):
        Path(self.repo, "a.txt").write_text("edited\n")
        rc, out = self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.assertEqual(rc, 2)
        self.assertFalse(self.store.exists())

    def test_untracked_file_refuses_write(self):
        Path(self.repo, "new.txt").write_text("x\n")
        rc, _ = self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        self.assertEqual(rc, 2)

    def test_expect_tree_refuses_moved_head(self):
        before = sh(self.repo, "rev-parse", "HEAD^{tree}")
        self.commit("two\n", "two")
        rc, out = self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo, "--expect-tree", before)
        self.assertEqual(rc, 2)

    def test_bad_names_rejected(self):
        rc, _ = self.call("check", "--suite", "../x", "--repo", "demo", "--tree", "0" * 40)
        self.assertEqual(rc, 2)

    def test_default_repo_name_from_origin(self):
        sh(self.repo, "remote", "add", "origin", "git@github.com:someone/widget.git")
        rc, out = self.call("write", "--suite", "gate", "--dir", self.repo)
        self.assertEqual(out["repo"], "widget")


class Run(Base):
    def test_run_writes_on_pass(self):
        rc, out = self.call("run", "--suite", "gate", "--repo", "demo", "--dir", self.repo, "--", "true")
        self.assertEqual((rc, out["ok"]), (0, True))
        self.assertEqual(self.call("check", "--suite", "gate", "--repo", "demo", "--dir", self.repo)[0], 0)

    def test_run_writes_nothing_on_fail(self):
        rc, out = self.call("run", "--suite", "gate", "--repo", "demo", "--dir", self.repo, "--", "false")
        self.assertEqual(rc, 1)
        self.assertEqual(self.call("check", "--suite", "gate", "--repo", "demo", "--dir", self.repo)[0], 1)

    def test_run_refuses_when_gate_commits(self):
        script = "echo three > a.txt && git commit -qam three"
        rc, out = self.call("run", "--suite", "gate", "--repo", "demo", "--dir", self.repo, "--", "sh", "-c", script)
        self.assertEqual(rc, 2)
        self.assertEqual(self.call("check", "--suite", "gate", "--repo", "demo", "--dir", self.repo)[0], 1)


class Ci(Base):
    def env(self, event, sha, tree=None, **extra):
        ev = Path(self.tmp.name, "event.json")
        ev.write_text(json.dumps({"head_commit": {"id": sha, "tree_id": tree}} if tree else {}))
        out = Path(self.tmp.name, "gh_out")
        out.write_text("")
        e = {"GITHUB_EVENT_NAME": event, "GITHUB_REPOSITORY": "owner/demo", "GITHUB_SHA": sha,
             "GITHUB_EVENT_PATH": str(ev), "GITHUB_OUTPUT": str(out)}
        e.update(extra)
        return e, out

    def run_ci(self, env, *suites):
        saved = dict(os.environ)
        os.environ.update(env)
        try:
            argv = ["ci"]
            for s in suites:
                argv += ["--suite", s]
            return self.call(*argv)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_push_with_receipt_skips(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        sha, tree = sh(self.repo, "rev-parse", "HEAD"), sh(self.repo, "rev-parse", "HEAD^{tree}")
        env, out = self.env("push", sha, tree)
        rc, res = self.run_ci(env, "gate")
        self.assertEqual((rc, res["skip"]), (0, True))
        self.assertIn("skip=true", out.read_text())
        self.assertIn("skip_gate=true", out.read_text())

    def test_push_without_receipt_runs(self):
        sha, tree = sh(self.repo, "rev-parse", "HEAD"), sh(self.repo, "rev-parse", "HEAD^{tree}")
        env, out = self.env("push", sha, tree)
        rc, res = self.run_ci(env, "gate")
        self.assertFalse(res["skip"])
        self.assertIn("skip=false", out.read_text())

    def test_pull_request_reads_tree_from_workspace(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        env, _ = self.env("pull_request", sh(self.repo, "rev-parse", "HEAD"), GITHUB_WORKSPACE=self.repo)
        rc, res = self.run_ci(env, "gate")
        self.assertEqual((res["skip"], res["tree_source"]), (True, "workspace"))

    def test_schedule_and_dispatch_always_run(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        sha, tree = sh(self.repo, "rev-parse", "HEAD"), sh(self.repo, "rev-parse", "HEAD^{tree}")
        for event in ("schedule", "workflow_dispatch"):
            env, _ = self.env(event, sha, tree)
            self.assertFalse(self.run_ci(env, "gate")[1]["skip"], event)

    def test_skip_needs_every_suite(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        sha, tree = sh(self.repo, "rev-parse", "HEAD"), sh(self.repo, "rev-parse", "HEAD^{tree}")
        env, out = self.env("push", sha, tree)
        rc, res = self.run_ci(env, "gate", "codeql")
        self.assertFalse(res["skip"])
        self.assertIn("skip_gate=true", out.read_text())
        self.assertIn("skip_codeql=false", out.read_text())

    def test_unresolvable_tree_runs(self):
        self.call("write", "--suite", "gate", "--repo", "demo", "--dir", self.repo)
        env, _ = self.env("push", "f" * 40)
        rc, res = self.run_ci(env, "gate")
        self.assertEqual((rc, res["skip"]), (0, False))


if __name__ == "__main__":
    unittest.main()
