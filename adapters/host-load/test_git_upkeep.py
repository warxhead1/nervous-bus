"""git-upkeep: a dead lock goes, a live one stays, and no object is lost."""
import importlib.machinery
import importlib.util
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_loader = importlib.machinery.SourceFileLoader("git_upkeep", str(Path(__file__).with_name("git-upkeep")))
gu = importlib.util.module_from_spec(importlib.util.spec_from_loader("git_upkeep", _loader))
_loader.exec_module(gu)

# A test database waits for the disk at every commit, and on a busy disk that made 6 s of tests take 4 minutes.
tempfile.tempdir = "/dev/shm"


def git(folder, *args, **kw):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {f"GIT_{who}_{what}": "t@example.invalid" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True, env=env, **kw).stdout.strip()


def lock(repo, hours):
    at = repo / ".git" / "objects" / "maintenance.lock"
    at.touch()
    os.utime(at, (time.time() - hours * 3600,) * 2)
    return at


def tend(repo, dry=False):
    return gu.tend(str(repo / ".git"), gu.held(), dry)


class Upkeep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "work" / "repo"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "maintenance.auto", "false")           # a commit starts one, and that takes the lock file away
        (self.repo / "f").write_text("one")
        git(self.repo, "add", "f")
        git(self.repo, "commit", "-qm", "one")

    def test_a_dead_lock_goes_and_the_objects_are_packed(self):
        repo = self.repo
        lost = git(repo, "hash-object", "-w", "--stdin", input="no commit has this")
        dead = lock(repo, 48)
        with mock.patch.object(gu, "LOOSE", 0), mock.patch.object(gu, "loose", lambda g: int(git(repo, "count-objects").split()[0])):
            self.assertEqual(tend(repo, dry=True)["dead_lock_days"], 2)
            self.assertTrue(dead.exists())
            self.assertEqual(tend(repo), {"repository": str(repo / ".git"), "dead_lock_days": 2.0, "loose_before": 4, "loose_after": 0})
            self.assertFalse(dead.exists())
            self.assertEqual(git(repo, "cat-file", "-p", lost), "no commit has this")
            self.assertEqual(git(repo, "show", "HEAD:f"), "one")
            self.assertIsNone(tend(repo))

    def test_a_lock_that_is_held_or_young_stays(self):
        with open(lock(self.repo, 48)):
            self.assertIn("skipped", tend(self.repo))
        young = lock(self.repo, 1)
        self.assertIn("skipped", tend(self.repo))
        self.assertTrue(young.exists())

    def test_each_repository_is_found_once(self):
        git(self.repo, "worktree", "add", "-q", str(self.tmp / "trees" / "a" / "lane"))
        git(self.tmp, "init", "-q", "--bare", "work/bare.git")
        (self.tmp / "work" / "plain").mkdir()
        self.assertEqual(gu.repositories([str(self.tmp / "work"), str(self.tmp / "trees"), "/no/such/root"]),
                         sorted([str(self.repo / ".git"), str(self.tmp / "work" / "bare.git")]))


if __name__ == "__main__":
    unittest.main()
