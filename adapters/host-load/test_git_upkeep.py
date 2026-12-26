"""git-upkeep: a dead lock goes, a live one stays, and no object is lost."""
import importlib.machinery
import importlib.util
import os
import subprocess
import time
from pathlib import Path

import pytest

_loader = importlib.machinery.SourceFileLoader("git_upkeep", str(Path(__file__).with_name("git-upkeep")))
gu = importlib.util.module_from_spec(importlib.util.spec_from_loader("git_upkeep", _loader))
_loader.exec_module(gu)


def git(folder, *args, **kw):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {f"GIT_{who}_{what}": "t@example.invalid" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True, env=env, **kw).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    at = tmp_path / "work" / "repo"
    at.mkdir(parents=True)
    git(at, "init", "-q", "-b", "main")
    (at / "f").write_text("one")
    git(at, "add", "f")
    git(at, "commit", "-qm", "one")
    return at


def lock(repo, hours):
    at = repo / ".git" / "objects" / "maintenance.lock"
    at.touch()
    os.utime(at, (time.time() - hours * 3600,) * 2)
    return at


def tend(repo, dry=False):
    return gu.tend(str(repo / ".git"), gu.held(), dry)


def test_a_dead_lock_goes_and_the_objects_are_packed(repo, monkeypatch):
    lost = git(repo, "hash-object", "-w", "--stdin", input="no commit has this")
    dead = lock(repo, 48)
    monkeypatch.setattr(gu, "LOOSE", 0)
    monkeypatch.setattr(gu, "loose", lambda g: int(git(repo, "count-objects").split()[0]))
    assert tend(repo, dry=True)["dead_lock_days"] == 2 and dead.exists()
    assert tend(repo) == {"repository": str(repo / ".git"), "dead_lock_days": 2.0, "loose_before": 4, "loose_after": 0}
    assert not dead.exists()
    assert git(repo, "cat-file", "-p", lost) == "no commit has this"
    assert git(repo, "show", "HEAD:f") == "one"
    assert tend(repo) is None


def test_a_lock_that_is_held_or_young_stays(repo):
    old = lock(repo, 48)
    with open(old):
        assert "skipped" in tend(repo)
    young = lock(repo, 1)
    assert "skipped" in tend(repo) and young.exists()


def test_each_repository_is_found_once(repo, tmp_path):
    git(repo, "worktree", "add", "-q", str(tmp_path / "trees" / "a" / "lane"))
    git(tmp_path, "init", "-q", "--bare", "work/bare.git")
    (tmp_path / "work" / "plain").mkdir()
    assert gu.repositories([str(tmp_path / "work"), str(tmp_path / "trees"), "/no/such/root"]) == sorted(
        [str(repo / ".git"), str(tmp_path / "work" / "bare.git")])
