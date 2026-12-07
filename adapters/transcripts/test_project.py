"""project.project_of / project_of_dirname: one cwd -> project answer for every caller.

Hermetic: every path lives under a tmp HOME, so nothing depends on the host layout, nor on
whether pytest's basetemp is under /tmp (ubuntu runners) or not (macOS, a custom TMPDIR).
Classes mirror the differential run over the real runs.db / tokens.db / transcript mirror.

POSIX only, like the resolver: Windows drive paths are 'cannot tell' by design, so the
fixtures built from tmp_path cannot resolve there.
"""
import os
import re
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import project  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX cwd resolver")

HAVE_GIT = shutil.which("git") is not None
needs_git = pytest.mark.skipif(not HAVE_GIT, reason="git not installed")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    for sub in ("projects", "data2/worktrees", "data2/orca"):
        (h / sub).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    for var in ("NBUS_PROJECT_ROOTS", "NBUS_PROJECT_ALIASES", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Production time limits would let host load decide what these tests see; the
    # tests that need a timeout or an expired budget inject it.
    monkeypatch.setattr(project, "GIT_TIMEOUT_S", 600.0)
    monkeypatch.setattr(project, "_PROBE_BUDGET_S", 600.0)
    project.cache_clear()
    yield h
    project.cache_clear()


def _git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   cwd=cwd, check=True, capture_output=True)


def _repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", cwd=path)
    _git("commit", "-q", "--allow-empty", "-m", "x", cwd=path)
    return path


# ── layout, no filesystem needed (deleted worktrees are the common case) ─────────────

@pytest.mark.parametrize("rel, expected", [
    ("projects/kb", "kb"),
    ("projects/kb/src/deep/dir", "kb"),
    ("data2/worktrees/kb/wf_3998f149-2b7-2", "kb"),
    ("data2/worktrees/kb/agent-ab12cd34ef56", "kb"),
    ("data2/orca/app-to-market/wardr", "app-to-market"),
    ("data2/orca/app-to-market", "app-to-market"),
    ("data2/orca/nervous-bus/_evidence/2026-11-08/lane/scratch", "nervous-bus"),
    ("projects/tengine/.claude/worktrees/agent-a3f67d389e54ce3f8", "tengine"),
    ("projects/nervous-bus/.mmx-worktrees/mmxd-20260909-172811-p4168869-x", "nervous-bus"),
    ("projects/hearth.worktrees/feature-x", "hearth"),
    ("projects/orca", "orca"),               # a project literally named like a container
    ("projects/unreal-battlebots-gamedev.git", "unreal-battlebots-gamedev"),
])
def test_layout_under_default_roots(home, rel, expected):
    assert project.project_of(str(home / rel)) == expected


def test_cron_family_replaces_the_per_run_directory(home):
    cwd = home / "data2/worktrees/tachyonac-engine/auto-oxsynth-mmx-sweep-run-5-20260919T1000"
    assert project.project_of(str(cwd)) == "auto-oxsynth-mmx-sweep"
    cwd = home / "data2/orca/sweepers-adventures/auto-sweepers-nightly-gate-run-57-20261025T0730"
    assert project.project_of(str(cwd)) == "auto-sweepers-nightly-gate"


@pytest.mark.parametrize("rel", [
    "", ".codex/memories", ".config/orca/codex-accounts/abc/home/memories", ".gemini/config",
    "data2/claude-tmp/claude-1000/x/scratchpad", "projects", "data2/orca",
])
def test_scratch_and_home_are_misc(home, rel):
    assert project.project_of(str(home / rel) if rel else str(home)) == project.MISC


def test_tmp_is_misc():
    assert project.project_of("/tmp/hearth-codex-proof.S72mfd") == project.MISC
    assert project.project_of("/var/tmp/anything") == project.MISC


def test_a_home_under_tmp_keeps_its_children_while_tmp_elsewhere_stays_scratch(monkeypatch):
    # pytest's basetemp on a stock Linux runner is /tmp/pytest-of-<user>/..., so a tmp HOME
    # lands under /tmp; only the real /tmp layout (HOME outside it) may call /tmp scratch.
    fake = "/tmp/nbus-fake-home"
    monkeypatch.setenv("HOME", fake)
    project.cache_clear()
    assert project.project_of(f"{fake}/projects/kb") == "kb"
    assert project.project_of(f"{fake}/elsewhere/foo/wt-L1-split") == "foo"
    assert project.project_of(f"{fake}/Documents/notes") is None
    for scratch in (fake, f"{fake}/.codex/memories", f"{fake}/data2/claude-tmp/x",
                    "/tmp/other-scratch/x", "/var/tmp/x"):
        assert project.project_of(scratch) == project.MISC, scratch
    munged = re.sub(r"[^A-Za-z0-9]", "-", fake)
    assert project.project_of_dirname(f"{munged}-Documents-notes") is None
    for scratch in (munged, f"{munged}--codex-memories", "-tmp-other-scratch", "-var-tmp-x"):
        assert project.project_of_dirname(scratch) == project.MISC, scratch


def test_home_of_slash_does_not_swallow_tmp(monkeypatch):
    monkeypatch.setenv("HOME", "/")
    project.cache_clear()
    assert project.project_of("/tmp/x") == project.MISC
    assert project.project_of("/var/tmp/x") == project.MISC
    assert project.project_of_dirname("-tmp-x") == project.MISC


@pytest.mark.parametrize("cwd", [
    "", None, "relative/path", "unknown", "/work", "/work/apps/thermoflow",
    "/work/.claude/worktrees/agent-af710ac8d4ef5414c",
])
def test_unresolvable_is_none_never_a_basename(cwd):
    assert project.project_of(cwd) is None


@pytest.mark.parametrize("cwd, expected", [
    ("/Users/someone/projects/thermoflow", "thermoflow"),
    ("/Users/someone/projects/thermoflow/src/deep", "thermoflow"),
    ("/home/other/projects/kb/agent-ab12cd34ef56", "kb"),
    ("/home/other/src/projects/hearth-loom", "hearth-loom"),
    ("/home/other/projects", None),                 # the container itself says nothing
    ("/home/other/projects/.cache", None),
    ("/home/other/projects/batch-2026-11-14", None),
    ("/home/other/projects/agent-ab12cd34ef56", None),
])
def test_another_machines_projects_dir_names_the_project(cwd, expected):
    assert project.project_of(cwd) == expected


def test_lane_directories_are_never_projects(home):
    assert project.project_of(str(home / "data2/worktrees/agent-ac5d5249d1e2ec589")) is None
    assert project.project_of(
        str(home / "data2/worktrees/agent-ac5d5249d1e2ec589/agent-ace5145d18f82d00b")) is None


def test_wt_basename_resolves_to_its_parent_outside_the_roots(home):
    assert project.project_of(str(home / "elsewhere/foo/wt-L1-split")) == "foo"
    assert project.project_of(str(home / "elsewhere/foo/agent-ab12cd34ef56")) == "foo"


def test_dated_batch_directory_is_not_a_project(home):
    assert project.project_of(str(home / "data/codex-2026-08-16/wt-L1-split-backtest")) is None


def test_trailing_slash_and_dotdot_do_not_split_a_project(home):
    assert project.project_of(str(home / "projects/kb") + "/") == "kb"
    assert project.project_of(str(home / "projects/kb/src/../lib")) == "kb"


# ── configuration ────────────────────────────────────────────────────────────────

def test_custom_roots_replace_the_defaults(home, monkeypatch):
    monkeypatch.setenv("NBUS_PROJECT_ROOTS", os.pathsep.join([str(home / "code"), str(home / "wt")]))
    assert project.project_of(str(home / "code/app/src")) == "app"
    assert project.project_of(str(home / "wt/app2/lane")) == "app2"
    assert project.project_of(str(home / "data2/orca/app-to-market/wardr")) is None
    # */projects/<name> is a layout rule now, so it holds with or without the root
    assert project.project_of(str(home / "projects/kb")) == "kb"


def test_aliases_fold_renamed_projects(home, monkeypatch):
    monkeypatch.setenv("NBUS_PROJECT_ALIASES", "home-automation=hearth, old=new")
    assert project.project_of(str(home / "projects/home-automation.worktrees/x")) == "hearth"
    assert project.project_of(str(home / "projects/hearth")) == "hearth"
    assert project.project_of(str(home / "projects/kb")) == "kb"


# ── git ────────────────────────────────────────────────────────────────────────

@needs_git
def test_worktree_lane_resolves_to_the_repo_not_the_lane_name(home):
    repo = _repo(home / "projects/realrepo")
    lane = home / "data2/worktrees/capitalsim"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "b1", str(lane / "agent-aef2500b540413696"), cwd=repo)
    assert project.project_of(str(lane / "agent-aef2500b540413696")) == "realrepo"
    # a sibling worktree that has since been deleted still resolves through the survivor
    assert project.project_of(str(lane / "agent-deadbeef0123")) == "realrepo"


@needs_git
def test_exhausted_probe_budget_falls_back_to_the_layout_name(home, monkeypatch):
    repo = _repo(home / "projects/realrepo")
    lane = home / "data2/worktrees/slowlane"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "b2", str(lane / "agent-aef2500b540413696"), cwd=repo)
    monkeypatch.setattr(project, "_PROBE_BUDGET_S", -1.0)
    assert project.project_of(str(lane / "agent-deadbeef0123")) == "slowlane"


@needs_git
def test_container_with_no_surviving_worktree_falls_back_to_its_name(home):
    (home / "data2/worktrees/gone-lane").mkdir()
    assert project.project_of(str(home / "data2/worktrees/gone-lane/agent-deadbeef0123")) == "gone-lane"


@needs_git
def test_nested_standalone_clone_does_not_rename_the_container(home):
    base = home / "data2/orca/hearth"
    _repo(base / "hearth-start-publish")
    (base / "_evidence").mkdir()
    assert project.project_of(str(base / "hearth-start-publish/proj")) == "hearth"
    assert project.project_of(str(base / "_evidence/2026-09-02/e2e")) == "hearth"


@needs_git
def test_conflicting_survivors_do_not_vote(home):
    a, b = _repo(home / "projects/repo-a"), _repo(home / "projects/repo-b")
    lane = home / "data2/worktrees/mixed"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "x", str(lane / "wa"), cwd=a)
    _git("worktree", "add", "-q", "-b", "y", str(lane / "wb"), cwd=b)
    assert project.project_of(str(lane / "agent-deadbeef0123")) == "mixed"


def _lane_with_two_repos(home):
    a, b = _repo(home / "projects/repo-a"), _repo(home / "projects/repo-b")
    lane = home / "data2/worktrees/mixed"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "x", str(lane / "wa"), cwd=a)
    _git("worktree", "add", "-q", "-b", "y", str(lane / "wb"), cwd=b)
    return lane


def _fail_probe_for(monkeypatch, target, failure):
    real_run = subprocess.run
    state = {"hits": 0}

    def run(cmd, *a, **kw):
        if str(target) == cmd[2]:
            state["hits"] += 1
            raise failure
        return real_run(cmd, *a, **kw)

    project.cache_clear()
    monkeypatch.setattr(project.subprocess, "run", run)
    return state


FAILURES = [subprocess.TimeoutExpired(cmd="git", timeout=1), OSError("probe failed")]


@needs_git
@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("voter", ["wa", "wb"])
def test_a_voter_that_could_not_be_probed_never_lets_one_name_win(home, monkeypatch, failure, voter):
    lane = _lane_with_two_repos(home)
    state = _fail_probe_for(monkeypatch, lane / voter, failure)
    assert project.project_of(str(lane / "agent-deadbeef0123")) == "mixed"
    assert state["hits"] == 1


@needs_git
def test_a_transient_failure_is_not_remembered_across_calls(home, monkeypatch):
    a = _repo(home / "projects/repo-a")
    lane = home / "data2/worktrees/solo"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "x", str(lane / "wa"), cwd=a)
    cwd = str(lane / "agent-deadbeef0123")
    real_run = subprocess.run
    calls = {"n": 0}

    def flaky(cmd, *args, **kw):
        if cmd[2] == str(lane / "wa") and calls["n"] == 0:
            calls["n"] += 1
            raise subprocess.TimeoutExpired(cmd="git", timeout=1)
        return real_run(cmd, *args, **kw)

    project.cache_clear()
    monkeypatch.setattr(project.subprocess, "run", flaky)
    assert project.project_of(cwd) == "solo"
    assert project.project_of(cwd) == "repo-a"
    assert project.repo_of(cwd) == "repo-a"


@needs_git
def test_a_failed_probe_of_the_container_itself_does_not_scan_its_children(home, monkeypatch):
    a = _repo(home / "projects/repo-a")
    lane = home / "data2/worktrees/solo"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "x", str(lane / "wa"), cwd=a)
    state = _fail_probe_for(monkeypatch, lane, subprocess.TimeoutExpired(cmd="git", timeout=1))
    assert project.project_of(str(lane / "agent-deadbeef0123")) == "solo"
    assert state["hits"] == 1


@needs_git
def test_an_exhausted_probe_budget_is_not_remembered(home, monkeypatch):
    a = _repo(home / "projects/repo-a")
    lane = home / "data2/worktrees/solo"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "x", str(lane / "wa"), cwd=a)
    cwd = str(lane / "agent-deadbeef0123")
    project.cache_clear()
    monkeypatch.setattr(project, "_PROBE_BUDGET_S", -1.0)
    assert project.project_of(cwd) == "solo"
    monkeypatch.setattr(project, "_PROBE_BUDGET_S", 600.0)
    assert project.project_of(cwd) == "repo-a"


@needs_git
def test_a_failing_path_is_probed_once_per_call_even_with_a_transcript(home, monkeypatch):
    a = _repo(home / "projects/repo-a")
    lane = home / "data2/worktrees/solo"
    lane.mkdir()
    _git("worktree", "add", "-q", "-b", "x", str(lane / "wa"), cwd=a)
    monkeypatch.setattr(project, "project_of_transcript", lambda t: "other")
    state = _fail_probe_for(monkeypatch, lane / "wa", subprocess.TimeoutExpired(cmd="git", timeout=1))
    assert project.project_of(str(lane / "agent-deadbeef0123"), transcript="t") == "solo"
    assert state["hits"] == 1
    state["hits"] = 0
    project.cache_clear()
    project.repo_of(str(lane / "agent-deadbeef0123"))
    assert state["hits"] == 1


@needs_git
def test_a_repo_outside_every_root_recovers_after_one_failed_probe(home, monkeypatch):
    repo = _repo(home / "elsewhere" / "myrepo")
    (repo / "sub").mkdir()
    real_run = subprocess.run
    state = _fail_probe_for(monkeypatch, repo / "sub", subprocess.TimeoutExpired(cmd="git", timeout=1))
    first = project.project_of(str(repo / "sub"))
    assert state["hits"] == 1 and first != "myrepo"
    monkeypatch.setattr(project.subprocess, "run", real_run)
    assert project.project_of(str(repo / "sub")) == "myrepo"


def _completed(rc, stderr="", stdout=""):
    return subprocess.CompletedProcess(["git"], rc, stdout=stdout, stderr=stderr)


@pytest.mark.parametrize("rc, stderr", [
    (-9, ""),
    (128, "fatal: detected dubious ownership in repository at '/x'"),
    (1, "error: something else"),
])
def test_git_failing_for_any_reason_but_not_a_repo_is_a_failed_probe(tmp_path, monkeypatch, rc, stderr):
    project.cache_clear()
    monkeypatch.setattr(project.subprocess, "run", lambda *a, **kw: _completed(rc, stderr))
    with pytest.raises(project.ProbeFailed):
        project._git_repo(str(tmp_path), "/nowhere")


def test_git_saying_not_a_repository_is_a_clean_none(tmp_path, monkeypatch):
    project.cache_clear()
    monkeypatch.setattr(project.subprocess, "run", lambda *a, **kw: _completed(
        128, "fatal: not a git repository (or any of the parent directories): .git"))
    assert project._git_repo(str(tmp_path), "/nowhere") is None


def test_a_not_a_repository_answer_is_none_whatever_its_case_or_stdout(tmp_path, monkeypatch):
    project.cache_clear()
    monkeypatch.setattr(project.subprocess, "run", lambda *a, **kw: _completed(
        128, "fatal: Not a git repository", stdout=".git\n"))
    assert project._git_repo(str(tmp_path), "/nowhere") is None


def test_unknown_checkout_state_keeps_the_cwd_answer(home, monkeypatch):
    cwd = str(home / "projects/repo-a")
    monkeypatch.setattr(project, "project_of_transcript", lambda t: "other")
    monkeypatch.setattr(project, "_is_checkout", lambda *a: False)
    assert project.project_of(cwd, transcript="t") == "other"

    def unknown(*a):
        raise project.ProbeFailed("x")

    monkeypatch.setattr(project, "_is_checkout", unknown)
    assert project.project_of(cwd, transcript="t") == "repo-a"


@needs_git
def test_a_failed_probe_is_not_cached(home, monkeypatch):
    lane = _lane_with_two_repos(home)
    real_run = subprocess.run
    calls = {"n": 0}

    def flaky(cmd, *a, **kw):
        if str(lane / "wa") in cmd and calls["n"] == 0:
            calls["n"] += 1
            raise subprocess.TimeoutExpired(cmd="git", timeout=1)
        return real_run(cmd, *a, **kw)

    project._git_repo.cache_clear()
    monkeypatch.setattr(project.subprocess, "run", flaky)
    with pytest.raises(project.ProbeFailed):
        project._git_repo(str(lane / "wa"), str(home))
    assert project._git_repo(str(lane / "wa"), str(home))[0] == "repo-a"


@needs_git
def test_repo_outside_every_root_is_named_by_git(home):
    repo = _repo(home / "elsewhere" / "myrepo")
    (repo / "sub").mkdir()
    assert project.project_of(str(repo / "sub")) == "myrepo"


@needs_git
def test_dotfiles_repo_at_home_does_not_name_every_directory(home):
    _repo(home)
    (home / "Documents/notes").mkdir(parents=True)
    assert project.project_of(str(home / "Documents/notes")) is None


@needs_git
def test_inherited_git_dir_from_a_hook_does_not_hijack(home, tmp_path, monkeypatch):
    other = _repo(tmp_path / "other-repo")
    repo = _repo(home / "projects/realrepo")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    project.cache_clear()
    assert project.project_of(str(repo)) == "realrepo"


# ── Claude project-dir names ──────────────────────────────────────────────────────

def _munged(path):
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def test_dirname_decodes_against_the_real_children(home):
    (home / "projects/hearth").mkdir()
    (home / "projects/hearth-loom").mkdir()
    (home / "data2/orca/app-to-market").mkdir()
    pre = _munged(home)
    assert project.project_of_dirname(f"{pre}-projects-hearth-loom") == "hearth-loom"
    assert project.project_of_dirname(f"{pre}-projects-hearth") == "hearth"
    assert project.project_of_dirname(f"{pre}-projects-hearth-loom--claude-worktrees-x") == "hearth-loom"
    assert project.project_of_dirname(f"{pre}-data2-orca-app-to-market-wardr") == "app-to-market"


def test_dirname_of_a_deleted_project_uses_the_dot_directory_boundary(home):
    pre = _munged(home)
    assert project.project_of_dirname(f"{pre}-projects-home-automation--claude-worktrees-x") == "home-automation"
    assert project.project_of_dirname(f"{pre}-projects-home-automation") is None


def test_dirname_scratch_cron_and_garbage(home):
    pre = _munged(home)
    assert project.project_of_dirname(pre) == project.MISC
    assert project.project_of_dirname(f"{pre}--codex-memories") == project.MISC
    assert project.project_of_dirname(f"{pre}-data2-claude-tmp-ttl-probe") == project.MISC
    assert project.project_of_dirname(
        f"{pre}-data2-orca-sweepers-adventures-auto-sweepers-nightly-gate-run-57-20261025T0730"
    ) == "auto-sweepers-nightly-gate"
    for bad in ("mmx", "", None, "projects/kb"):
        assert project.project_of_dirname(bad) is None


def test_dirname_and_cwd_agree_for_the_same_directory(home):
    (home / "projects/kb").mkdir()
    (home / "data2/orca/biz-worthy").mkdir()
    for rel in ("projects/kb", "data2/orca/biz-worthy"):
        d = home / rel
        assert project.project_of_dirname(_munged(d)) == project.project_of(str(d))


# ── the launching session names the repo for a lane-named worktree ──────────────────

def _transcript(home, launch_dir):
    return str(home / ".claude/projects" / _munged(launch_dir) / "sess-1/subagents/agent-ab12cd34ef56.jsonl")


def test_project_of_transcript_reads_the_launch_directory(home):
    (home / "data2/orca/biz-worthy").mkdir()
    t = _transcript(home, home / "data2/orca/biz-worthy/edge-and-analysis")
    assert project.project_of_transcript(t) == "biz-worthy"
    assert project.project_of_transcript(str(home / "elsewhere/plain.jsonl")) is None
    assert project.project_of_transcript(_transcript(home, home / "data2/claude-tmp/x")) is None


def test_lane_named_worktree_takes_the_repo_of_the_session_that_launched_it(home):
    (home / "data2/orca/biz-worthy").mkdir()
    cwd = str(home / "data2/worktrees/edge-and-analysis/agent-a0c9920357f5a3a62")
    t = _transcript(home, home / "data2/orca/biz-worthy/edge-and-analysis")
    assert project.project_of(cwd) == "edge-and-analysis"
    assert project.project_of(cwd, t) == "biz-worthy"


def test_transcript_does_not_override_a_cwd_that_is_a_real_checkout(home):
    (home / "data2/orca/biz-worthy").mkdir()
    _repo(home / "projects/other-repo")
    t = _transcript(home, home / "data2/orca/biz-worthy")
    assert project.project_of(str(home / "projects/other-repo/src"), t) == "other-repo"


def test_transcript_does_not_override_a_cron_family(home):
    (home / "data2/orca/tachyonac-engine").mkdir()
    cwd = str(home / "data2/worktrees/tachyonac-engine/auto-oxsynth-mmx-sweep-run-5-20260919T1000")
    t = _transcript(home, home / "data2/orca/tachyonac-engine")
    assert project.project_of(cwd, t) == "auto-oxsynth-mmx-sweep"


@pytest.mark.parametrize("cwd", ["", None, "/work", "{home}", "relative/dir"])
def test_unplaceable_cwd_falls_to_the_launch_directory(home, cwd):
    (home / "data2/orca/biz-worthy").mkdir()
    t = _transcript(home, home / "data2/orca/biz-worthy")
    assert project.project_of(cwd.format(home=home) if cwd else cwd, t) == "biz-worthy"
    assert project.project_of(cwd.format(home=home) if cwd else cwd) in (None, project.MISC)


def test_a_transcript_with_no_launch_directory_changes_nothing(home):
    cwd = str(home / "projects/kb/src")
    assert project.project_of(cwd, str(home / "somewhere/plain.jsonl")) == "kb"


# ── repo_of: the checkout to look in, never a cron family ──────────────────────────

def test_repo_of_names_the_repo_where_project_of_names_the_cron_family(home):
    cwd = str(home / "data2/worktrees/tachyonac-engine/auto-oxsynth-mmx-sweep-run-5-20260919T1000")
    assert project.project_of(cwd) == "auto-oxsynth-mmx-sweep"
    assert project.repo_of(cwd) == "tachyonac-engine"


def test_repo_of_agrees_with_project_of_off_the_cron_path(home):
    for rel in ("projects/kb/src", "data2/worktrees/kb/agent-ab12cd34ef56", "data2/orca/app-to-market/wardr"):
        assert project.repo_of(str(home / rel)) == project.project_of(str(home / rel))
    assert project.repo_of("") is None and project.repo_of(None) is None
