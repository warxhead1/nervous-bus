"""Tests for adapters/neon-review against a fake `agy` and a fake `ub-gate` on PATH."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ADAPTER_DIR = Path(__file__).resolve().parent
CLI = ADAPTER_DIR / "neon-review"

FAKE_AGY = r"""#!/usr/bin/env python3
import json, os, sys, time
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "agy", "argv": argv, "cwd": os.getcwd()}) + "\n")
mode = os.environ.get("FAKE_AGY_MODE", "pass")
log = open(argv[argv.index("--log-file") + 1], "a")
def logged(line):
    log.write(line + "\n"); log.flush()
if mode == "stall_once":
    with open(os.environ["FAKE_LOG"]) as fh:
        mode = "stall" if sum('"tool": "agy"' in line for line in fh) == 1 else "pass"
if mode in ("stall", "quiet_log"):
    sys.stdout.write("partial review\n"); sys.stdout.flush()
    sys.stderr.write("still here\n"); sys.stderr.flush()
    logged("URL: x:streamGenerateContent" if mode == "stall" else "heartbeat")
    for _ in range(300):
        logged("heartbeat"); time.sleep(0.1)
if mode == "leaves_kid":
    import subprocess
    kid = subprocess.Popen(["sleep", "300"])
    with open(os.environ["FAKE_LOG"] + ".kid", "w") as fh:
        fh.write(str(kid.pid))
    mode = "pass"
if mode == "timeout":
    sys.stdout.write("partial review\n"); sys.stdout.flush()
    time.sleep(30)
if mode in ("timeout_grandchild", "stubborn_grandchild"):
    import signal, subprocess
    if mode == "stubborn_grandchild":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # SIG_IGN is inherited across exec, so the stubborn kid ignores SIGTERM too.
    kid = subprocess.Popen(["sleep", "300"])
    with open(os.environ["FAKE_LOG"] + ".kid", "w") as fh:
        fh.write(str(kid.pid))
    sys.stdout.write("partial review\n"); sys.stdout.flush()
    time.sleep(30)
if mode == "crashpass":
    sys.stdout.write("Reviewed 0 bytes.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n"); sys.stderr.write("boom\n"); sys.exit(9)
if mode == "crash":
    sys.stdout.write("half a review\\n"); sys.stderr.write("boom\\n"); sys.exit(9)
with open(os.environ["FAKE_LOG"]) as fh:
    first = sum('"tool": "agy"' in line for line in fh) == 1
if mode == "silent_once":
    mode = "silent" if first else "pass"
if mode == "quota_once":
    mode = "quota_soon" if first else "pass"
if mode in ("quota_soon", "quota_far"):
    resets = "1s" if mode == "quota_soon" else "3h2m"
    sys.stderr.write("error: Individual quota reached. Resets in %s.\n" % resets)
    sys.stderr.write('AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in %s.","retryable":true}\n' % resets)
    sys.exit(3)
if mode == "silent":
    sys.stderr.write("jetski: no output produced, a tool was auto-denied\n"); sys.exit(0)
if mode == "dead":
    sys.stderr.write("backend down\n"); sys.exit(7)
prompt = argv[argv.index("-p") + 1]
# the diff must be reachable through a file the prompt names
import re
diff_path = re.search(r"full diff: (\S+)", prompt).group(1)
size = os.path.getsize(diff_path)
body = {
 "pass": "Reviewed %d bytes of diff.\n## Spec rows\n- row one: landed (a.py)\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
 "fail": ("Reviewed %d bytes of diff.\n"
          "BLOCKER spans.py:248 drops the done set at offset zero. Fix: use `same`; test offset zero.\n"
          "- HIGH `lib/x.go:10-12` leaks a path\n  into a label. Fix: slug it.\n"
          "MEDIUM none.py:3 bad exit code.\n"
          "## Spec rows\n- row one: not landed\n- row two: landed differently (b.py)\nVERDICT: FAIL\n"),
 "unparsed": "Reviewed %d bytes of diff.\nLooks fine to me.\n",
 "passwithhigh": "Reviewed %d bytes.\nHIGH a.py:1 real bug. Fix: do it.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
 "crashpass": "Reviewed %d bytes.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
 "crash": "half a review\\n",
 "headings": "Reviewed %d bytes.\n### BLOCKER\n- a.py:5 first. Fix: one.\n- b.py:6 second. Fix: two.\n### NIT\n- c.py:7 style.\nVERDICT: FAIL\n",
}[mode]
sys.stdout.write(body % size if "%d" in body else body)
"""

FAKE_UB = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"tool": "ub-gate", "argv": argv, "cwd": os.getcwd()}) + "\n")
if argv[0] == "crap":
    Path(".metrics").mkdir(exist_ok=True)
    print("CRAP Report")
elif argv[0] == "dry":
    Path(".metrics").mkdir(exist_ok=True)
    print("No duplicate candidates found.")
elif argv[0] == "mutate":
    if os.environ.get("FAKE_MUTATE_SURVIVED"):
        print("SURVIVED  " + argv[1] + ":2 < -> <=")
        print("Total 1 1 0 2 50.0%")
        sys.exit(3)
    if os.environ.get("FAKE_MUTATE_EXIT"):
        sys.stderr.write("tools are not installed for this pin\\n"); sys.exit(int(os.environ["FAKE_MUTATE_EXIT"]))
    print("UNCOVERED " + argv[1] + ":1 delete not")
elif argv[0] == "summary":
    print(json.dumps({"crap": {"functions": 3, "over_10": 1}, "dry": {"pairs": 2}, "mutate": {"killed": 4, "survived": 1}}))
"""


def sh(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


def only_git(tmp: Path, with_agy: bool = False) -> str:
    d = tmp / "only_git"
    d.mkdir(exist_ok=True)
    link = d / "git"
    if not link.exists():
        link.symlink_to(shutil.which("git"))
    agy = d / "agy"
    if with_agy and not agy.exists():
        agy.symlink_to(tmp / "bin" / "agy")
    return str(d)


@pytest.fixture()
def env(tmp_path: Path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("agy", FAKE_AGY), ("ub-gate", FAKE_UB)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(repo, "git", "init", "-q", "-b", "main")
    (repo / "a.py").write_text("x = 1\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "base")
    sh(repo, "git", "checkout", "-qb", "feat")
    (repo / "a.py").write_text("x = 2\n")
    (repo / "b.py").write_text("def f():\n    return 1\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "change a and add b\n\nbody claim")
    log = tmp_path / "log.jsonl"
    log.write_text("")
    e = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "NEON_REVIEW_SCRATCH": str(tmp_path / "scratch"),
    }
    return {"repo": repo, "env": e, "log": log, "tmp": tmp_path}


def review(env, *extra: str, mode: str = "pass", base: str = "main"):
    e = {**env["env"], "FAKE_AGY_MODE": mode}
    p = subprocess.run(
        [str(CLI), "--repo", str(env["repo"]), "--base", base, *extra],
        capture_output=True, text=True, env=e, timeout=60,
    )
    out = json.loads(p.stdout) if p.stdout.strip() else None
    return p.returncode, out, p


def calls(env, tool: str) -> list[dict]:
    rows = [json.loads(line) for line in env["log"].read_text().splitlines() if line]
    return [r for r in rows if r["tool"] == tool]


def test_pass(env):
    rc, out, _ = review(env)
    assert rc == 0
    assert out["verdict"] == "PASS"
    assert out["findings"] == []
    assert out["spec_rows"] == [{"row": "row one", "status": "landed", "detail": "a.py"}]
    raw = Path(out["raw_path"]).read_text()
    assert raw.rstrip().endswith("VERDICT: PASS")
    assert not Path(out["raw_path"]).resolve().is_relative_to(env["repo"])
    (call,) = calls(env, "agy")
    assert call["argv"][call["argv"].index("--model") + 1] == "gemini-4-neon-medium"
    assert Path(call["cwd"]).resolve() == env["repo"].resolve()
    assert calls(env, "ub-gate") == []


def test_fail_parses_findings_and_spec_rows(env):
    rc, out, _ = review(env, mode="fail")
    assert rc == 1
    assert out["verdict"] == "FAIL"
    sev = [f["severity"] for f in out["findings"]]
    assert sev == ["BLOCKER", "HIGH", "MEDIUM"]
    first = out["findings"][0]
    assert first["where"] == "spans.py:248"
    assert first["claim"].startswith("spans.py:248 drops the done set")
    assert first["fix"].startswith("use `same`")
    assert out["findings"][1]["where"] == "lib/x.go:10-12"
    assert out["findings"][1]["fix"] == "slug it"
    assert out["counts"] == {"BLOCKER": 1, "HIGH": 1, "MEDIUM": 1, "NIT": 0}
    assert [r["status"] for r in out["spec_rows"]] == ["not landed", "landed differently"]


def test_heading_sections_make_one_finding_per_item(env):
    rc, out, _ = review(env, mode="headings")
    assert rc == 1
    assert [(f["severity"], f["where"]) for f in out["findings"]] == [
        ("BLOCKER", "a.py:5"), ("BLOCKER", "b.py:6"), ("NIT", "c.py:7"),
    ]


def test_unparsed_is_never_a_pass(env):
    rc, out, _ = review(env, mode="unparsed")
    assert rc == 1
    assert out["verdict"] == "unparsed"
    assert Path(out["raw_path"]).read_text().startswith("Reviewed")


def test_empty_output_with_exit_zero_is_unreachable_and_keeps_stderr(env):
    rc, out, _ = review(env, mode="silent")
    assert rc == 3
    assert "no output" in out["error"] and "auto-denied" in out["error"]


def test_review_lost_to_a_denied_tool_runs_once_more_and_returns_its_verdict(env):
    rc, out, p = review(env, mode="silent_once")
    assert rc == 0
    assert out["verdict"] == "PASS"
    first, second = (c["argv"][c["argv"].index("-p") + 1] for c in calls(env, "agy"))
    assert second.startswith(first)
    assert "headless mode denied the read" in second
    assert "headless mode denied the read" not in first
    assert Path(out["work_dir"], "prompt.txt").read_text() == second
    assert "running the review once more" in p.stderr


def test_review_denied_twice_is_unreachable_after_two_runs(env):
    rc, out, _ = review(env, mode="silent")
    assert rc == 3
    assert "auto-denied" in out["error"]
    assert len(calls(env, "agy")) == 2


def test_review_refused_for_quota_waits_for_the_reset_and_returns_its_verdict(env):
    start = time.monotonic()
    rc, out, p = review(env, mode="quota_once")
    assert rc == 0
    assert out["verdict"] == "PASS"
    assert len(calls(env, "agy")) == 2
    assert time.monotonic() - start >= 1
    assert "the model quota resets in 1s" in p.stderr


def test_quota_wait_at_the_configured_maximum_still_runs_once_more(env):
    env["env"]["NEON_REVIEW_QUOTA_WAIT_MAX"] = "1"
    rc, out, _ = review(env, mode="quota_once")
    assert rc == 0
    assert len(calls(env, "agy")) == 2


def test_quota_wait_set_to_zero_reports_a_spent_quota_at_once(env):
    env["env"]["NEON_REVIEW_QUOTA_WAIT_MAX"] = "0"
    rc, out, _ = review(env, mode="quota_soon")
    assert rc == 3
    assert "Resets in 1s" in out["error"]
    assert len(calls(env, "agy")) == 1


@pytest.mark.parametrize("err,want", [
    ("error: Individual quota reached. Resets in 5m58s.\nAGY_ERROR: {\"status\":\"RESOURCE_EXHAUSTED\"}", 358),
    ("AGY_ERROR: RESOURCE_EXHAUSTED (code 429). Resets in 5m 58s.", 358),
    ("RESOURCE_EXHAUSTED: Resets in 1h2m3s", 3723),
    ("RESOURCE_EXHAUSTED: Resets in 40s", 40),
    ("RESOURCE_EXHAUSTED with no reset time", None),
    ("backend down. Resets in 5m", None),
])
def test_quota_reset_is_read_in_any_order_and_spacing(err, want):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review as nr
    assert nr.quota_reset_s(err) == want


def test_quota_that_resets_hours_away_is_reported_at_once(env):
    rc, out, _ = review(env, mode="quota_far")
    assert rc == 3
    assert "Resets in 3h2m" in out["error"]
    assert len(calls(env, "agy")) == 1


def test_dead_backend_is_not_run_again(env):
    rc, _, _ = review(env, mode="dead")
    assert rc == 3
    assert len(calls(env, "agy")) == 1


def test_prompt_names_the_scratch_directory_as_the_only_other_readable_root(env):
    review(env)
    (call,) = calls(env, "agy")
    prompt = call["argv"][call["argv"].index("-p") + 1]
    scratch = call["argv"][call["argv"].index("--add-dir") + 1]
    assert f"Read only files under the current directory and under {scratch}." in prompt


def test_pass_with_high_finding_is_overridden_to_fail(env):
    rc, out, _ = review(env, mode="passwithhigh")
    assert rc == 1
    assert out["verdict"] == "FAIL"
    assert "BLOCKER or HIGH" in out["note"]


def test_timeout_keeps_partial_output_and_exits_1(env):
    # A busy host can need more than a second to start the fake, so the timeout doubles until it has written.
    for timeout in (1, 2, 4, 8, 16):
        rc, out, _ = review(env, "--timeout", str(timeout), mode="timeout")
        assert rc == 1
        assert out["verdict"] == "timeout"
        if Path(out["raw_path"]).read_text():
            break
    assert "partial review" in Path(out["raw_path"]).read_text()


def _stalling(env, mode: str):
    env["env"]["NEON_REVIEW_STALL"] = "2"
    return review(env, mode=mode)


def test_a_stalled_run_is_retried_once_then_reported_as_stalled(env):
    rc, out, p = _stalling(env, "stall")
    assert (rc, out["verdict"]) == (1, "stalled")
    assert len(calls(env, "agy")) == 2
    assert Path(out["agy_log"]).name == "agy-2.log"
    assert out["agy_log"] in p.stderr and out["agy_stderr"] in p.stderr
    work = Path(out["work_dir"])
    assert (work / "agy-1.stdout").read_text() == "partial review\n"
    assert (work / "agy-1.stderr").read_text() == "still here\n"


def test_a_stalled_run_that_passes_on_retry_is_a_pass(env):
    rc, out, p = _stalling(env, "stall_once")
    assert (rc, out["verdict"]) == (0, "PASS")
    assert "no progress for 2s" in p.stderr


def watched(monkeypatch, tmp_path, writes: str | None, *, stall: int = 600, ends: int = 3000, timeout: int = 2400):
    """Run _watch on a stopped clock. Every 300 s the pretend agy appends to one file."""
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review as nr
    files = nr.agy_files(tmp_path, 1)
    clock = [0.0]

    class Agy:
        def wait(self, timeout):
            before, clock[0] = clock[0], clock[0] + timeout
            if clock[0] >= ends:
                return 0
            if writes and clock[0] // 300 > before // 300:
                name, text = writes.split(":", 1)
                with open(files[name], "a") as fh:
                    fh.write(text + "\n")
            raise subprocess.TimeoutExpired("agy", timeout)

    files["agy_log"].write_text("URL: x:streamGenerateContent\n")
    monkeypatch.setattr(nr, "STALL_S", stall)
    monkeypatch.setattr(nr, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    return nr._watch(Agy(), files, timeout), clock[0], files


@pytest.mark.parametrize("writes", [
    "agy_log:URL: x:streamGenerateContent", "agy_log:[trusted-cli-escape] x", "agy_stdout:more", "agy_stderr:more",
])
def test_a_run_that_keeps_moving_is_not_stalled(monkeypatch, tmp_path, writes):
    cut, at, _ = watched(monkeypatch, tmp_path, writes, ends=2000)
    assert cut == "" and at >= 2000


def test_heartbeat_lines_are_not_progress(monkeypatch, tmp_path):
    cut, at, _ = watched(monkeypatch, tmp_path, "agy_log:URL: x:loadCodeAssist")
    assert cut == "stalled" and 600 <= at <= 620


def test_stall_detection_can_be_turned_off(monkeypatch, tmp_path):
    assert watched(monkeypatch, tmp_path, None, stall=0)[:2] == ("timeout", 2400)


def test_a_log_without_a_model_call_is_left_to_the_timeout(monkeypatch, tmp_path):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review as nr
    monkeypatch.setattr(nr, "MODEL_CALL_MARK", "a-line-this-agy-never-writes")
    assert watched(monkeypatch, tmp_path, None)[0] == "timeout"


def test_output_is_on_disk_while_agy_is_still_running(env):
    e = {**env["env"], "FAKE_AGY_MODE": "timeout"}
    p = subprocess.Popen([str(CLI), "--repo", str(env["repo"]), "--base", "main", "--timeout", "60"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=e)
    try:
        scratch = Path(env["env"]["NEON_REVIEW_SCRATCH"])
        end = time.monotonic() + 300
        while time.monotonic() < end:
            if any("partial review" in f.read_text() for f in scratch.glob("*/agy-1.stdout")):
                break
            time.sleep(0.05)
        else:
            pytest.fail("agy output was not on disk during the run")
        assert p.poll() is None
    finally:
        p.send_signal(15)
        p.wait(timeout=300)


def _gone(pid: int, wait_s: float = 60.0) -> bool:
    """True once pid has exited. A zombie counts as gone: it has stopped running,
    and a sandbox whose PID 1 never reaps would otherwise look alive forever."""
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        try:
            state = Path(f"/proc/{pid}/status").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return True
        if "\nState:\tZ" in state:
            return True
        time.sleep(0.05)
    return False


def _kid(env) -> int:
    path = Path(str(env["log"]) + ".kid")
    for _ in range(100):
        if path.exists() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError("fake agy never wrote its grandchild pid")


def _reap(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        pass


def timed_out_review_with_grandchild(env, mode: str) -> int:
    """Time a review out after the fake agy has started its grandchild, and return the grandchild's pid.

    A fixed short timeout races the fake's own startup on a busy host, so the
    timeout doubles until the grandchild's pid file exists.
    """
    kid_file = Path(str(env["log"]) + ".kid")
    for timeout in (1, 2, 4, 8, 16):
        kid_file.unlink(missing_ok=True)
        rc, out, _ = review(env, "--timeout", str(timeout), mode=mode)
        assert rc == 1
        assert out["verdict"] == "timeout"
        if kid_file.exists() and kid_file.read_text().strip():
            return int(kid_file.read_text())
    raise AssertionError("fake agy never started its grandchild inside a 16 s timeout")


def test_timeout_kills_the_whole_process_group(env):
    # A timed-out child used to leave its own children running: a mutator
    # outlived its review by 26 minutes and held a worktree.
    kid = timed_out_review_with_grandchild(env, "timeout_grandchild")
    if not _gone(kid):
        _reap(kid)
        pytest.fail(f"grandchild {kid} survived the timeout")


def test_timeout_escalates_to_sigkill_when_sigterm_is_ignored(env):
    kid = timed_out_review_with_grandchild(env, "stubborn_grandchild")
    if not _gone(kid):
        _reap(kid)
        pytest.fail(f"grandchild {kid} that ignores SIGTERM survived")


def test_a_process_agy_leaves_behind_after_it_exits_is_ended(env):
    rc, out, _ = review(env, mode="leaves_kid")
    assert (rc, out["verdict"]) == (0, "PASS")
    kid = _kid(env)
    if not _gone(kid):
        _reap(kid)
        pytest.fail(f"grandchild {kid} outlived a review that passed")


def test_each_progress_check_reads_only_what_the_log_gained(monkeypatch, tmp_path):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review as nr
    monkeypatch.setattr(nr, "LOG_CHUNK", 64)
    files = nr.agy_files(tmp_path, 1)
    progress = nr._Progress(files)
    assert progress() == (0, 0, 0, 0)
    log = files["agy_log"]
    log.write_bytes(b"URL: x:streamGenerateContent\n" * 9 + b"[trusted-cli-escape] x\nURL: x:streamGene")
    assert progress()[:2] == (9, 1)
    with open(log, "ab") as fh:
        fh.write(b"rateContent\n")
    assert progress()[:2] == (10, 1)
    # Marks written over bytes already read stay uncounted.
    with open(log, "r+b") as fh:
        fh.write(b"[trusted-cli-escape]\n")
    assert progress()[:2] == (10, 1)


def test_a_log_line_longer_than_a_chunk_does_not_stall_the_reader(monkeypatch, tmp_path):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review as nr
    monkeypatch.setattr(nr, "LOG_CHUNK", 64)
    files = nr.agy_files(tmp_path, 1)
    files["agy_log"].write_bytes(b"x" * 500 + b"\nURL: x:streamGenerateContent\n")
    assert nr._Progress(files)()[0] == 1


def test_sigterm_to_neon_review_ends_its_child_group(env):
    e = {**env["env"], "FAKE_AGY_MODE": "timeout_grandchild"}
    p = subprocess.Popen([str(CLI), "--repo", str(env["repo"]), "--base", "main", "--timeout", "60"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=e)
    try:
        kid = _kid(env)
        p.send_signal(15)
        p.communicate(timeout=20)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode != 0
    if not _gone(kid):
        _reap(kid)
        pytest.fail(f"grandchild {kid} survived SIGTERM to neon-review")


def test_run_returns_when_a_detached_grandchild_holds_the_pipes(monkeypatch, tmp_path):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review as nr
    monkeypatch.setattr(nr, "GROUP_GRACE_S", 0.2)
    monkeypatch.setattr(nr, "GROUP_DRAIN_S", 0.5)
    pidfile = tmp_path / "detached.pid"
    script = ("import subprocess,sys,time; k = subprocess.Popen(['sleep','600'], start_new_session=True); "
              "open(sys.argv[1], 'w').write(str(k.pid)); time.sleep(600)")
    t0 = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            nr.run([sys.executable, "-c", script, str(pidfile)], Path.cwd(), timeout=0.5)
        assert time.monotonic() - t0 < 300   # the child sleeps 600 s: returning proves the kill
    finally:
        if pidfile.exists() and pidfile.read_text().strip():
            _reap(int(pidfile.read_text()))


def test_agy_dead_without_output_is_exit_3(env):
    rc, out, p = review(env, mode="dead")
    assert rc == 3
    assert "backend down" in out["error"]


def test_agy_missing_is_exit_3(env):
    e = {**env["env"], "PATH": only_git(env["tmp"])}
    p = subprocess.run([sys.executable, "-I", str(ADAPTER_DIR / "neon_review.py"), "--repo", str(env["repo"]), "--base", "main"],
                       capture_output=True, text=True, env=e)
    assert p.returncode == 3


def test_ub_depth_runs_gates_and_hands_json_over(env):
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 0
    argvs = [c["argv"] for c in calls(env, "ub-gate")]
    assert ["crap", "--no-coverage", "a.py", "b.py"] in argvs
    assert ["dry", "--since", "main", "--against-repo"] in argvs
    assert out["gates"]["crap"]["summary"] == {"functions": 3, "over_10": 1}
    assert out["gates"]["dry"]["summary"] == {"pairs": 2}
    (call,) = calls(env, "agy")
    prompt = call["argv"][call["argv"].index("-p") + 1]
    assert "`mutate` entries" in prompt and "cannot reach the ub-gate install" in prompt
    mut = out["gates"]["mutate"]
    assert [m["file"] for m in mut] == ["b.py", "a.py"]
    assert mut[0]["summary"] == {"killed": 4, "survived": 1}
    assert mut[0]["output_tail"] == ["UNCOVERED b.py:1 delete not"]
    assert ["mutate", "b.py"] in [c["argv"] for c in calls(env, "ub-gate")]
    gates_file = Path(out["work_dir"]) / "ub-gates.json"
    assert json.loads(gates_file.read_text())["dry"]["summary"] == {"pairs": 2}
    assert str(gates_file) in prompt
    assert not (env["repo"] / ".metrics").exists()
    assert sh(env["repo"], "git", "status", "--porcelain") == ""


def test_medium_depth_skips_gates_and_mutate_instruction(env):
    review(env)
    (call,) = calls(env, "agy")
    prompt = call["argv"][call["argv"].index("-p") + 1]
    assert "Their JSON is in" not in prompt
    assert "`mutate` entries" not in prompt and "ub-gates.json" not in prompt
    assert "gates" not in review(env)[1]


def test_ub_depth_without_ub_gate_is_exit_3(env):
    e = {**env["env"], "PATH": only_git(env["tmp"], with_agy=True)}
    p = subprocess.run([sys.executable, "-I", str(ADAPTER_DIR / "neon_review.py"), "--repo", str(env["repo"]), "--base", "main", "--depth", "ub"],
                       capture_output=True, text=True, env=e)
    assert p.returncode == 3


def test_large_diff_goes_through_a_file_not_argv(env):
    repo = env["repo"]
    (repo / "big.txt").write_text("".join(f"line {i} " + "x" * 80 + "\n" for i in range(20000)))
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "big")
    rc, out, _ = review(env)
    assert rc == 0
    (call,) = calls(env, "agy")
    argv_bytes = sum(len(a) for a in call["argv"])
    assert argv_bytes < 30_000
    diff = Path(out["work_dir"]) / "branch.diff"
    assert diff.stat().st_size > 1_500_000
    assert "line 19999 " in diff.read_text()
    assert str(diff) in call["argv"][call["argv"].index("-p") + 1]
    assert f"Reviewed {diff.stat().st_size} bytes" in Path(out["raw_path"]).read_text()


def test_spec_and_log_reach_agy_by_file_and_out_is_honoured(env, tmp_path):
    spec = tmp_path / "spec.md"
    spec.write_text("- item alpha\n- item beta\n")
    out_file = tmp_path / "o" / "raw.txt"
    rc, out, _ = review(env, "--spec", str(spec), "--out", str(out_file))
    assert rc == 0
    assert out["raw_path"] == str(out_file)
    work = Path(out["work_dir"])
    assert "item beta" in (work / "spec.md").read_text()
    assert "body claim" in (work / "commits.txt").read_text()
    assert "b.py" in (work / "diffstat.txt").read_text()
    prompt = (work / "prompt.txt").read_text()
    assert str(work / "spec.md") in prompt and "item beta" not in prompt
    assert "Adversarial review rubric" in prompt


@pytest.mark.parametrize("args", [["--base", "nope"], ["--base", "main", "--spec", "/no/such"], ["--base", "main", "--timeout", "0"]])
def test_usage_errors_exit_2(env, args):
    p = subprocess.run([str(CLI), "--repo", str(env["repo"]), *args], capture_output=True, text=True, env=env["env"])
    assert p.returncode == 2


def test_missing_required_flag_exits_2(env):
    p = subprocess.run([str(CLI), "--repo", str(env["repo"])], capture_output=True, text=True, env=env["env"])
    assert p.returncode == 2


def test_scratch_inside_repo_is_refused(env):
    e = {**env["env"], "NEON_REVIEW_SCRATCH": str(env["repo"] / "scratch")}
    p = subprocess.run([str(CLI), "--repo", str(env["repo"]), "--base", "main"], capture_output=True, text=True, env=e)
    assert p.returncode == 2


def test_out_inside_repo_is_refused_and_leaves_no_file(env):
    leak = env["repo"] / "leaked.txt"
    rc, out, _ = review(env, "--out", str(leak))
    assert rc == 2
    assert not leak.exists()
    assert sh(env["repo"], "git", "status", "--porcelain") == ""


def test_bad_ub_summary_is_backend_failure_not_a_pass(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('print(json.dumps({"crap"', 'print("not json"); sys.exit(1); print(json.dumps({"crap"'))
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 3
    assert "summary" in out["error"]
    assert calls(env, "agy") == []


def test_gate_that_exits_3_is_backend_failure_not_a_pass(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('if argv[0] == "crap":', 'if argv[0] in ("crap", "dry", "summary"):\n    sys.stderr.write("tools not installed\\n"); sys.exit(3)\nif argv[0] == "crap":'))
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 3
    assert "tools not installed" in out["error"]


def test_agy_nonzero_with_partial_output_and_no_verdict_is_exit_3(env):
    rc, out, _ = review(env, mode="crash")
    assert rc == 3
    assert "boom" in out["error"]


def test_renamed_and_edited_file_is_a_changed_source(env):
    repo = env["repo"]
    sh(repo, "git", "mv", "b.py", "c.py")
    (repo / "c.py").write_text("def f():\n    return 2\n")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "rename and edit")
    review(env, "--depth", "ub")
    crap = [c["argv"] for c in calls(env, "ub-gate") if c["argv"][0] == "crap"]
    assert crap == [["crap", "--no-coverage", "a.py", "c.py"]]


def test_prose_starting_with_spec_does_not_end_findings():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "Spec was not provided.\nBLOCKER foo.py:10 sql injection. Fix: parameterize.\nVERDICT: PASS\n"
    got = neon_review.parse_findings(text)
    assert [(f["severity"], f["where"], f["fix"]) for f in got] == [("BLOCKER", "foo.py:10", "parameterize")]


def test_heading_with_inline_finding_is_kept_and_later_headings_close_spec():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "### BLOCKER foo.py:10 drops cursor. Fix: keep it.\n## Spec rows\n- a: landed (x.py)\n## Notes\n- not landed in prose\nVERDICT: FAIL\n"
    got = neon_review.parse_findings(text)
    assert [(f["severity"], f["where"]) for f in got] == [("BLOCKER", "foo.py:10")]
    assert [r["row"] for r in neon_review.parse_spec_rows(text)] == ["a"]


def test_findings_after_spec_rows_still_count_and_placeholders_do_not():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = (
        "### BLOCKER\n- None.\n### HIGH\nHIGH: none\n"
        "## Spec rows\n- a: landed (x.py)\n"
        "HIGH foo.py:3 late finding. Fix: do bug-fix-2 now.\n"
        "COUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n"
    )
    got = neon_review.parse_findings(text)
    assert [(f["severity"], f["where"], f["fix"]) for f in got] == [("HIGH", "foo.py:3", "do bug-fix-2 now")]
    assert neon_review.classify(text)["verdict"] == "FAIL"


def test_spec_status_is_the_last_marker_and_extensionless_files_have_where():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    rows = neon_review.parse_spec_rows("## Spec rows\n- item landed in name: not landed\nVERDICT: FAIL\n")
    assert rows[0]["status"] == "not landed"
    got = neon_review.parse_findings("MEDIUM adapters/x/neon-review:2 exit code wrong. Fix: return 2.\nVERDICT: FAIL\n")
    assert got[0]["where"] == "adapters/x/neon-review:2"


def test_missing_git_is_a_json_usage_error(env):
    only = env["tmp"] / "nogit"
    only.mkdir()
    e = {**env["env"], "PATH": str(only)}
    p = subprocess.run([sys.executable, "-I", str(ADAPTER_DIR / "neon_review.py"), "--repo", str(env["repo"]), "--base", "main"],
                       capture_output=True, text=True, env=e)
    assert p.returncode == 2
    assert json.loads(p.stdout)["verdict"] == "error"


def test_mutate_picks_source_files_with_most_added_lines_and_skips_tests(env):
    repo = env["repo"]
    (repo / "test_big.py").write_text("x = 1\n" * 500)
    (repo / "docs.md").write_text("w\n" * 500)
    (repo / "mid.py").write_text("y = 1\n" * 50)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "more")
    rc, out, _ = review(env, "--depth", "ub")
    assert [m["file"] for m in out["gates"]["mutate"]] == ["mid.py", "b.py"]


def test_spec_rows_are_not_findings_and_status_follows_the_separator():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = (
        "## Spec rows\n"
        "- BLOCKER override flips PASS to FAIL: landed (neon_review.py:372)\n"
        "- Add CLI wiring: not landed (helper landed in bar.py)\n"
        "COUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\n"
        "VERDICT: PASS\n"
    )
    assert neon_review.parse_findings(text) == []
    assert [r["status"] for r in neon_review.parse_spec_rows(text)] == ["landed", "not landed"]
    assert neon_review.classify(text)["verdict"] == "PASS"


def test_indented_sub_bullets_extend_one_finding_and_where_prefers_file_line():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "### BLOCKER\n- foo.py:10 drops cursor\n  - evidence: pytest failed\n  - Fix: keep cursor\nVERDICT: FAIL\n"
    got = neon_review.parse_findings(text)
    assert len(got) == 1 and got[0]["fix"] == "keep cursor" and got[0]["where"] == "foo.py:10"
    got = neon_review.parse_findings("HIGH exit code:1 returned in adapters/foo.py:42. Fix: return 2.\nVERDICT: FAIL\n")
    assert got[0]["where"] == "adapters/foo.py:42"


def test_agy_that_cannot_execute_is_exit_3(env):
    d = Path(only_git(env["tmp"]))
    (d / "agy").write_text("#!/nonexistent/interpreter\n")
    (d / "agy").chmod(0o755)
    e = {**env["env"], "PATH": str(d)}
    p = subprocess.run([sys.executable, "-I", str(ADAPTER_DIR / "neon_review.py"), "--repo", str(env["repo"]), "--base", "main"],
                       capture_output=True, text=True, env=e)
    assert p.returncode == 3
    assert "agy" in json.loads(p.stdout)["error"]


def test_mutate_exit_3_is_backend_failure_not_a_pass(env):
    env["env"]["FAKE_MUTATE_EXIT"] = "3"
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 3
    assert "mutate" in out["error"] and "not installed" in out["error"]
    assert calls(env, "agy") == []


def test_mutate_exit_3_with_survivors_is_a_result_for_the_reviewer(env):
    # ub-gate mutate exits 3 when a mutant survived: that is the finding, not a dead backend.
    env["env"]["FAKE_MUTATE_SURVIVED"] = "1"
    rc, out, _ = review(env, "--depth", "ub")
    assert "error" not in out, out
    sites = [s for m in out["gates"]["mutate"] for s in m["sites"]]
    assert sites and all("SURVIVED" in s for s in sites)
    assert len(calls(env, "agy")) == 1


def test_renamed_source_file_is_still_chosen_for_mutation(env):
    repo = env["repo"]
    sh(repo, "git", "mv", "b.py", "renamed.py")
    (repo / "renamed.py").write_text("v = 1\n" * 40)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-qm", "rename b")
    rc, out, _ = review(env, "--depth", "ub")
    assert "renamed.py" in [m["file"] for m in out["gates"]["mutate"]]


def test_bad_mutate_timeout_env_falls_back_instead_of_crashing(env):
    env["env"]["NEON_REVIEW_MUTATE_TIMEOUT"] = "abc"
    rc, out, p = review(env)
    assert rc == 0, p.stderr


def test_findings_after_a_spec_section_heading_survive_status_words():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "## Spec rows\n- a: landed (x.py)\n### BLOCKER\n- y.py:2 broke it, not landed. Fix: redo.\nCOUNTS: BLOCKER=1 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n"
    assert [f["severity"] for f in neon_review.parse_findings(text)] == ["BLOCKER"]
    assert neon_review.classify(text)["verdict"] == "FAIL"
    rows = neon_review.parse_spec_rows("## Spec rows\n- Add wiring: **not landed** (helper landed in bar.py)\nVERDICT: FAIL\n")
    assert rows[0]["status"] == "not landed"


def test_relative_scratch_is_resolved_so_agy_can_read_the_inputs(env):
    work = env["tmp"] / "cwd"
    work.mkdir()
    e = {**env["env"], "NEON_REVIEW_SCRATCH": "rel_scratch", "FAKE_AGY_MODE": "pass"}
    p = subprocess.run([str(CLI), "--repo", str(env["repo"]), "--base", "main"], capture_output=True, text=True, env=e, cwd=work)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert Path(out["work_dir"]).is_absolute() and (Path(out["work_dir"]) / "branch.diff").exists()


def test_out_pointing_at_a_directory_is_exit_2(env):
    rc, out, _ = review(env, "--out", str(env["tmp"]))
    assert rc == 2
    assert calls(env, "agy") == []


def test_missing_agy_does_not_waste_the_gates(env):
    d = Path(only_git(env["tmp"]))
    (d / "ub-gate").symlink_to(env["tmp"] / "bin" / "ub-gate")
    e = {**env["env"], "PATH": str(d)}
    p = subprocess.run([sys.executable, "-I", str(ADAPTER_DIR / "neon_review.py"), "--repo", str(env["repo"]), "--base", "main", "--depth", "ub"],
                       capture_output=True, text=True, env=e)
    assert p.returncode == 3
    assert calls(env, "ub-gate") == []


def test_dotfile_where_and_head_only_closes_spec_rows():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    got = neon_review.parse_findings("LOW .gitignore:10 x\nNIT .gitignore:10 stray rule. Fix: drop it.\nVERDICT: FAIL\n")
    assert got[0]["where"] == ".gitignore:10" and got[0]["claim"].startswith(".gitignore:10")
    text = "## Spec rows\n- a: landed\n**BLOCKER**\n- y.py:2 broke it, not landed. Fix: redo.\nVERDICT: FAIL\n"
    assert [r["row"] for r in neon_review.parse_spec_rows(text)] == ["a"]


@pytest.mark.parametrize("text", [
    "BLOCKER:\n- foo.py:10 drops cursor. Fix: keep it.\nCOUNTS: BLOCKER=1 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "### BLOCKER\n  - foo.py:10 drops cursor. Fix: keep it.\nCOUNTS: BLOCKER=1 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "HIGH\nsomething odd happened in foo.py\nCOUNTS: BLOCKER=1 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_reviewer_blocking_counts_fail_a_pass_in_any_layout(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    result = neon_review.classify(text)
    assert result["verdict"] == "FAIL"


@pytest.mark.parametrize("text", [
    "No findings.\n### BLOCKER\n- None.\n### HIGH\nnone\n## Spec rows\n- BLOCKER flip: landed (a.py:3)\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_clean_pass_stays_a_pass(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.classify(text)["verdict"] == "PASS"


def test_indented_top_level_bullets_are_findings():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    got = neon_review.parse_findings("### BLOCKER\n  - foo.py:10 drops cursor. Fix: keep it.\nVERDICT: FAIL\n")
    assert [(f["where"], f["fix"]) for f in got] == [("foo.py:10", "keep it")]


def test_verdict_quote_before_spec_rows_does_not_hide_rows():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "The author wrote:\nVERDICT: PASS\n## Spec rows\n- a: landed\nVERDICT: FAIL\n"
    assert [r["row"] for r in neon_review.parse_spec_rows(text)] == ["a"]


def test_test_files_of_every_language_are_not_mutation_targets():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    for name in ("a.test.ts", "b.spec.ts", "src/__tests__/x.ts", "FooTest.java", "x_test.go", "tests/y.py", "test_z.py"):
        assert neon_review._TEST_PATH_RE.search(name), name
    for name in ("src/app.ts", "lib/contest.py", "pkg/handler.go"):
        assert not neon_review._TEST_PATH_RE.search(name), name


def test_failed_summary_after_mutate_is_exit_3(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('elif argv[0] == "summary":', 'elif argv[0] == "summary" and os.path.exists("MUTATED"):\n    sys.exit(1)\nelif argv[0] == "summary":').replace('print("UNCOVERED "', 'open("MUTATED", "w").close(); print("UNCOVERED "'))
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 3 and "summary" in out["error"]


def test_gate_failing_early_skips_the_mutation_runs(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('if argv[0] == "crap":', 'if argv[0] == "crap":\n    sys.exit(3)\nif False:'))
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 3
    assert [c for c in calls(env, "ub-gate") if c["argv"][0] == "mutate"] == []


def test_mutate_timeout_is_recorded_and_not_a_failure(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('print("UNCOVERED "', 'import time; time.sleep(30); print("UNCOVERED "'))
    env["env"]["NEON_REVIEW_MUTATE_TIMEOUT"] = "1"
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 0
    assert [m["timeout_s"] for m in out["gates"]["mutate"]] == [1, 1]


def test_preexisting_gate_output_is_left_alone_and_new_output_removed(env):
    (env["repo"] / ".metrics").mkdir()
    (env["repo"] / ".metrics" / "keep").write_text("x")
    review(env, "--depth", "ub")
    assert (env["repo"] / ".metrics" / "keep").exists()


@pytest.mark.parametrize("text", [
    "### BLOCKER (0)\n- None.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "### HIGH findings\n- None.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "**BLOCKER**\n**HIGH**\n- None.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "BLOCKER:\nSpec rows\n- item: landed\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "BLOCKER\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_empty_severity_headings_do_not_flip_a_pass(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.classify(text)["verdict"] == "PASS"


def test_sibling_indented_bullets_are_separate_findings():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = ("### BLOCKER\n  - foo.py:10 leaks. Fix: redact it.\n    - evidence: run 1\n"
            "  - bar.py:20 drops. Fix: keep it.\nVERDICT: FAIL\n")
    got = neon_review.parse_findings(text)
    assert [f["where"] for f in got] == ["foo.py:10", "bar.py:20"]
    assert got[0]["fix"].startswith("redact it") and got[1]["fix"] == "keep it"


def test_mixed_case_numbered_and_indented_layouts():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert [f["severity"] for f in neon_review.parse_findings("### High\nfoo.py:3 is wrong\nVERDICT: FAIL\n")] == ["HIGH"]
    assert neon_review.classify("### BLOCKER\n1. None.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n")["verdict"] == "PASS"
    text = "### BLOCKER\n  BLOCKER foo.py:1 a. Fix: x.\n  - bar.py:2 b. Fix: y.\nVERDICT: FAIL\n"
    assert [f["where"] for f in neon_review.parse_findings(text)] == ["foo.py:1", "bar.py:2"]


@pytest.mark.parametrize("text", [
    "High-level summary: all checks pass.\n- High test coverage.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "### BLOCKER\n- None.\n**Questions**\n- is foo.py:10 intended?\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_prose_and_question_labels_do_not_flip_a_pass(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.classify(text)["verdict"] == "PASS"


def test_plain_paragraph_findings_under_a_heading_are_parsed():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    got = neon_review.parse_findings("### BLOCKER\nfoo.py:10 drops the cursor. Fix: keep it.\nVERDICT: FAIL\n")
    assert [(f["severity"], f["where"], f["fix"]) for f in got] == [("BLOCKER", "foo.py:10", "keep it")]


@pytest.mark.parametrize("text", [
    "### MEDIUM\n- foo.py:10 minor thing. Fix: do x.\n### NIT\n- bar.py:2 style.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "### BLOCKER\n**Questions**\n- is foo.py:10 intended?\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_non_blocking_sections_and_labels_keep_a_pass(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.classify(text)["verdict"] == "PASS"


def test_labels_end_the_spec_rows_section():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "## Spec rows\n- item 1: landed\n**Questions**\n- was item 2 landed?\nVERDICT: PASS\n"
    assert [r["row"] for r in neon_review.parse_spec_rows(text)] == ["item 1"]


def test_mutate_keeps_every_site_line_not_only_the_tail(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('print("UNCOVERED " + argv[1] + ":1 delete not")', 'print("SURVIVED " + argv[1] + ":7 flip")\n    [print("table row %d" % i) for i in range(100)]'))
    rc, out, _ = review(env, "--depth", "ub")
    first = out["gates"]["mutate"][0]
    assert first["sites"] == ["SURVIVED b.py:7 flip"] and len(first["output_tail"]) == 40
    assert first["uncovered_count"] == 0


@pytest.mark.parametrize("text", [
    "### BLOCKER findings (0)\n- None.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "### BLOCKER\n- None.\n---\nSummary: all checks passed.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_count_headings_and_rules_keep_a_pass(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.classify(text)["verdict"] == "PASS"


def test_findings_label_after_spec_rows_ends_the_spec_section():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "## Spec rows\n- a: landed\n**Findings**\n- BLOCKER foo.py:10 auth check not landed. Fix: add check.\nVERDICT: FAIL\n"
    assert [f["severity"] for f in neon_review.parse_findings(text)] == ["BLOCKER"]
    assert [r["row"] for r in neon_review.parse_spec_rows(text)] == ["a"]


def test_pass_without_counts_is_unparsed():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.classify("All good.\nVERDICT: PASS\n")["verdict"] == "unparsed"


@pytest.mark.parametrize("text", [
    "### BLOCKER\n**foo.py:10 drops the cursor.**\nCOUNTS: BLOCKER=1 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "- **BLOCKER**:\n  - foo.py:10 drops cursor. Fix: keep it.\nCOUNTS: BLOCKER=1 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
    "anything at all\nCOUNTS: BLOCKER=0 HIGH=2 MEDIUM=0 NIT=0\nVERDICT: PASS\n",
])
def test_reviewer_counts_fail_a_pass_whatever_the_layout(text):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    result = neon_review.classify(text)
    assert result["verdict"] == "FAIL"
    assert "reviewer_counts" in result


def test_counts_line_needs_all_four_severities_and_url_ports_are_not_locations():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    assert neon_review.parse_counts("COUNTS: BLOCKER=0 HIGH=0\n") is None
    got = neon_review.parse_findings("HIGH https://example.com:8080/api leaks token in auth.py:42. Fix: redact.\nVERDICT: FAIL\n")
    assert got[0]["where"] == "auth.py:42"


def test_pass_from_a_crashed_agy_is_not_trusted(env):
    rc, out, _ = review(env, mode="crashpass")
    assert rc == 3
    assert "not trusted" in out["error"]


def test_bold_finding_text_is_not_a_section_label():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    got = neon_review.parse_findings("### BLOCKER\n**foo.py:10 drops the cursor.**\nVERDICT: FAIL\n")
    assert [(f["severity"], f["where"]) for f in got] == [("BLOCKER", "foo.py:10")]


def test_gate_exit_2_is_a_result_not_a_failure(env):
    bad = env["tmp"] / "bin" / "ub-gate"
    bad.write_text(bad.read_text().replace('if argv[0] == "crap":', 'if argv[0] in ("crap", "dry", "mutate"):\n    print("threshold"); sys.exit(2)\nif False:'))
    rc, out, _ = review(env, "--depth", "ub")
    assert rc == 0
    assert out["gates"]["crap"]["exit"] == 2 and out["gates"]["mutate"][0]["exit"] == 2


def test_zero_mutate_timeout_falls_back_to_the_default():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    os.environ["NEON_REVIEW_MUTATE_TIMEOUT"] = "0"
    try:
        assert neon_review._env_seconds("NEON_REVIEW_MUTATE_TIMEOUT", 900) == 900
        os.environ["NEON_REVIEW_MUTATE_TIMEOUT"] = "5"
        assert neon_review._env_seconds("NEON_REVIEW_MUTATE_TIMEOUT", 900) == 5
    finally:
        del os.environ["NEON_REVIEW_MUTATE_TIMEOUT"]


@pytest.mark.parametrize("body", ["- None found.", "- None identified", "- None to report.", "- 0", "- Zero", "- N/A", "- No findings."])
def test_empty_section_placeholders_keep_a_clean_pass(body):
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = f"### BLOCKER\n{body}\n### HIGH\n{body}\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n"
    assert neon_review.parse_findings(text) == []
    assert neon_review.classify(text)["verdict"] == "PASS"


def test_inline_zero_placeholder_is_not_a_finding():
    sys.path.insert(0, str(ADAPTER_DIR))
    import neon_review

    text = "BLOCKER: 0\nHIGH: None found.\nCOUNTS: BLOCKER=0 HIGH=0 MEDIUM=0 NIT=0\nVERDICT: PASS\n"
    assert neon_review.parse_findings(text) == []
    assert neon_review.classify(text)["verdict"] == "PASS"
