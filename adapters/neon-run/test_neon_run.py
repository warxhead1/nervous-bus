"""Tests for adapters/neon-run CLI against a fake `orca` executable on PATH."""

from __future__ import annotations

import json
import shlex
import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

ADAPTER_DIR = Path(__file__).resolve().parent
CLI_BIN = ADAPTER_DIR / "neon-run"


FAKE_ORCA_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_ORCA_STATE"])
log_path = Path(os.environ["FAKE_ORCA_LOG"])

argv = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\n")

state = json.loads(state_path.read_text(encoding="utf-8"))

if state.get("unreachable"):
    sys.stderr.write("error: connection refused: orca daemon not running\n")
    sys.exit(1)

if state.get("non_json"):
    sys.stdout.write("not json at all\n")
    sys.exit(1)

# Match command route
key = " ".join(argv[:2]) if len(argv) >= 2 else (argv[0] if argv else "")
responses = state.get("responses", {})

if key in responses:
    entry = responses[key]
    if isinstance(entry, list):
        # Pop next response in queue
        resp = entry.pop(0) if entry else {"ok": True, "result": {}}
        state_path.write_text(json.dumps(state), encoding="utf-8")
    else:
        resp = entry
    if isinstance(resp, dict) and "_stderr" in resp:
        sys.stderr.write(resp["_stderr"])
    rc = resp.get("_exit", 0) if isinstance(resp, dict) else 0
    if isinstance(resp, dict) and "_raw" in resp:
        sys.stdout.write(resp["_raw"])
    else:
        out = {k: v for k, v in resp.items() if not k.startswith("_")} if isinstance(resp, dict) else resp
        sys.stdout.write(json.dumps(out) + "\n")
    sys.exit(rc)

sys.stderr.write(f"unexpected fake orca argv: {argv}\n")
sys.exit(1)
"""


def _write_fake_orca(
    tmp_path: Path,
    responses: dict[str, Any] | None = None,
    *,
    unreachable: bool = False,
    non_json: bool = False,
    name: str = "orca",
) -> tuple[Path, Path, dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    orca_path = bin_dir / name
    orca_path.write_text(FAKE_ORCA_SCRIPT, encoding="utf-8")
    orca_path.chmod(orca_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    state_path = tmp_path / "orca_state.json"
    log_path = tmp_path / "orca_calls.jsonl"
    state_path.write_text(
        json.dumps(
            {
                "responses": responses or {},
                "unreachable": unreachable,
                "non_json": non_json,
            }
        ),
        encoding="utf-8",
    )
    log_path.write_text("", encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["FAKE_ORCA_STATE"] = str(state_path)
    env["FAKE_ORCA_LOG"] = str(log_path)
    env.pop("ORCA_CLI_COMMAND", None)
    env["NEON_KB_CMD"] = str(tmp_path / "no-such-kb")
    env["NEON_GH_CMD"] = str(tmp_path / "no-such-gh")
    return orca_path, log_path, env


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo_with_origin(path: Path) -> Path:
    """A git repo whose origin is a bare repo holding `main`; origin/main is fetched."""
    path.mkdir(parents=True, exist_ok=True)
    remote = path.parent / f"{path.name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "file.txt").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "file.txt")
    _git(path, "commit", "-q", "-m", "init")
    _git(path, "remote", "add", "origin", str(remote))
    _git(path, "push", "-q", "-u", "origin", "main")
    return path


def _read_calls(log_path: Path) -> list[list[str]]:
    lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _run_cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CLI_BIN), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_worktree(path: Path, branch: str = "neon-sample") -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "file.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    return sha


def test_start_creates_run_and_launches_worker(tmp_path: Path) -> None:
    repo_dir = _repo_with_origin(tmp_path / "repo")
    spec_file = tmp_path / "feature-x.md"
    spec_file.write_text("# Spec\nBuild feature X.\n", encoding="utf-8")
    wt_dir = tmp_path / "wt-feature-x"
    _init_git_worktree(wt_dir, branch="neon-feature-x")

    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "repo list": {
                "ok": True,
                "result": {
                    "repos": [
                        {"id": "repo-uuid-1", "path": str(repo_dir)},
                    ]
                },
            },
            "orchestration run-create": {
                "ok": True,
                "result": {"runId": "run_abc123"},
            },
            "orchestration worker-start": {
                "ok": True,
                "result": {
                    "dispatchId": "ctx_def456",
                    "terminal": "term_789",
                    "workspace": f"repo-uuid-1::{wt_dir}",
                },
            },
        },
    )

    proc = _run_cli(
        [
            "start",
            "--repo",
            str(repo_dir),
            "--spec",
            str(spec_file),
            "--objective",
            "Implement feature X",
        ],
        env,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data == {
        "run": "run_abc123",
        "dispatch": "ctx_def456",
        "terminal": "term_789",
        "worktree": str(wt_dir),
        "branch": "neon-feature-x",
        "base_sha": _git(repo_dir, "rev-parse", "origin/main"),
    }

    calls = _read_calls(log_path)
    assert calls[0] == ["repo", "list", "--json"]
    assert calls[1] == [
        "orchestration",
        "run-create",
        "--objective",
        "Implement feature X",
        "--json",
    ]
    ws_call = calls[2]
    assert ws_call[:2] == ["orchestration", "worker-start"]
    assert "--run" in ws_call and ws_call[ws_call.index("--run") + 1] == "run_abc123"
    assert "--worktree" in ws_call and ws_call[ws_call.index("--worktree") + 1] == "new-top-level"
    assert "--repo" in ws_call and ws_call[ws_call.index("--repo") + 1] == "id:repo-uuid-1"
    assert "--base-branch" in ws_call and ws_call[ws_call.index("--base-branch") + 1] == "origin/main"
    assert "--model" in ws_call and ws_call[ws_call.index("--model") + 1] == "gemini-4-neon-medium"
    assert "--agent" in ws_call and ws_call[ws_call.index("--agent") + 1] == "antigravity"
    assert "--name" in ws_call and ws_call[ws_call.index("--name") + 1] == "neon-feature-x"


def test_start_respects_orca_cli_command_env(tmp_path: Path) -> None:
    repo_dir = _repo_with_origin(tmp_path / "repo")
    spec_file = tmp_path / "task.md"
    spec_file.write_text("# Task\n", encoding="utf-8")

    custom_orca, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "repo list": {"ok": True, "result": {"repos": [{"id": "r1", "path": str(repo_dir)}]}},
            "orchestration run-create": {"ok": True, "result": {"runId": "run_env_1"}},
            "orchestration worker-start": {
                "ok": True,
                "result": {
                    "dispatchId": "ctx_1",
                    "terminal": "term_1",
                    "worktree": "/nonexistent/wt",
                    "branch": "custom-branch",
                },
            },
        },
        name="custom-orca-bin",
    )
    env["ORCA_CLI_COMMAND"] = str(custom_orca)
    # Remove bin_dir from PATH so only ORCA_CLI_COMMAND can resolve it
    env["PATH"] = "/usr/bin:/bin"

    proc = _run_cli(["start", "--repo", str(repo_dir), "--spec", str(spec_file), "--name", "lane-1"], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["run"] == "run_env_1"
    assert len(_read_calls(log_path)) == 3
    assert json.loads(proc.stdout)["base_sha"] == _git(repo_dir, "rev-parse", "origin/main")


def test_start_fetches_origin_before_worker_start(tmp_path: Path) -> None:
    repo_dir = _repo_with_origin(tmp_path / "repo")
    stale = _git(repo_dir, "rev-parse", "origin/main")
    # Another clone lands a commit on origin/main that repo_dir has not fetched.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "repo-origin.git"), str(other)], check=True)
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "T")
    (other / "new.txt").write_text("x\n", encoding="utf-8")
    _git(other, "add", "new.txt")
    _git(other, "commit", "-q", "-m", "landed")
    _git(other, "push", "-q", "origin", "main")
    fresh = _git(other, "rev-parse", "HEAD")
    spec_file = tmp_path / "s.md"
    spec_file.write_text("spec\n", encoding="utf-8")
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "repo list": {"ok": True, "result": {"repos": [{"id": "r1", "path": str(repo_dir)}]}},
            "orchestration run-create": {"ok": True, "result": {"runId": "run_f"}},
            "orchestration worker-start": {"ok": True, "result": {"dispatchId": "d", "terminal": "t", "worktree": "/x"}},
        },
    )

    proc = _run_cli(["start", "--repo", str(repo_dir), "--spec", str(spec_file), "--no-ground"], env)

    assert proc.returncode == 0, proc.stderr
    assert fresh != stale
    assert json.loads(proc.stdout)["base_sha"] == fresh


def test_start_fails_without_starting_a_lane_when_the_fetch_fails(tmp_path: Path) -> None:
    repo_dir = _repo_with_origin(tmp_path / "repo")
    _git(repo_dir, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    spec_file = tmp_path / "s.md"
    spec_file.write_text("spec\n", encoding="utf-8")
    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "repo list": {"ok": True, "result": {"repos": [{"id": "r1", "path": str(repo_dir)}]}},
            "orchestration run-create": {"ok": True, "result": {"runId": "run_f"}},
            "orchestration worker-start": {"ok": True, "result": {"dispatchId": "d"}},
        },
    )

    proc = _run_cli(["start", "--repo", str(repo_dir), "--spec", str(spec_file), "--no-ground"], env)

    assert proc.returncode == 1
    assert str(repo_dir) in proc.stderr and "fetch" in proc.stderr
    assert not any(c[:2] == ["orchestration", "worker-start"] for c in _read_calls(log_path))


def test_start_unregistered_repo_exits_2(tmp_path: Path) -> None:
    repo_dir = tmp_path / "unregistered"
    repo_dir.mkdir()
    spec_file = tmp_path / "s.md"
    spec_file.write_text("spec\n", encoding="utf-8")

    _, _, env = _write_fake_orca(tmp_path, {"repo list": {"ok": True, "result": {"repos": []}}})
    proc = _run_cli(["start", "--repo", str(repo_dir), "--spec", str(spec_file)], env)
    assert proc.returncode == 2
    assert "not registered" in proc.stderr


def test_wait_pending_passes_run_and_types(tmp_path: Path) -> None:
    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {"messages": [], "timedOut": True},
                "_stderr": '{"_keepalive": true}\n',
            }
        },
    )
    proc = _run_cli(["wait", "run_only_mine", "--timeout", "2m"], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"state": "pending"}

    calls = _read_calls(log_path)
    assert len(calls) == 1
    check_argv = calls[0]
    assert check_argv[:2] == ["orchestration", "check"]
    assert check_argv[check_argv.index("--run") + 1] == "run_only_mine"
    assert "--wait" in check_argv
    assert check_argv[check_argv.index("--types") + 1] == "worker_done,question,escalation"
    assert check_argv[check_argv.index("--timeout-ms") + 1] == "120000"


def test_wait_caps_timeout_at_9m50s(tmp_path: Path) -> None:
    _, log_path, env = _write_fake_orca(
        tmp_path,
        {"orchestration check": {"ok": True, "result": {"messages": []}}},
    )
    proc = _run_cli(["wait", "run_cap", "--timeout", "15m"], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"state": "pending"}

    calls = _read_calls(log_path)
    assert calls[0][calls[0].index("--timeout-ms") + 1] == "590000"


def test_wait_done_succeeded_and_reads_git_metadata(tmp_path: Path) -> None:
    wt_dir = tmp_path / "wt-done"
    sha = _init_git_worktree(wt_dir, branch="neon-done-branch")

    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_done_1",
                            "run_id": "run_done_1",
                            "type": "worker_done",
                            "body": "Shipped the feature and opened PR.",
                            "payload": json.dumps(
                                {
                                    "taskId": "task_1",
                                    "dispatchId": "ctx_1",
                                    "outcome": "succeeded",
                                    "filesModified": ["adapters/neon-run/neon_run.py"],
                                }
                            ),
                        }
                    ]
                },
            },
            "orchestration worker-list": {
                "ok": True,
                "result": {
                    "workers": [
                        {
                            "dispatchId": "ctx_1",
                            "state": "succeeded",
                            "workspace": f"repo-id::{wt_dir}",
                        }
                    ]
                },
            },
        },
    )

    proc = _run_cli(["wait", "run_done_1"], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "state": "done",
        "outcome": "succeeded",
        "branch": "neon-done-branch",
        "sha": sha,
        "files": ["adapters/neon-run/neon_run.py"],
        "body": "Shipped the feature and opened PR.",
        "released": False,
    }
    calls = _read_calls(log_path)
    assert calls[0][calls[0].index("--run") + 1] == "run_done_1"
    assert calls[1] == ["orchestration", "worker-list", "--run", "run_done_1", "--json"]


def test_wait_done_failed_exits_1(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_fail_1",
                            "run_id": "run_fail_1",
                            "type": "worker_done",
                            "body": "Tests failed on lint gate.",
                            "payload": {
                                "outcome": "failed",
                                "branch": "neon-fail",
                                "sha": "deadbeef",
                                "filesModified": ["foo.py"],
                            },
                        }
                    ]
                },
            }
        },
    )
    proc = _run_cli(["wait", "run_fail_1"], env)
    assert proc.returncode == 1
    assert json.loads(proc.stdout) == {
        "state": "done",
        "outcome": "failed",
        "branch": "neon-fail",
        "sha": "deadbeef",
        "files": ["foo.py"],
        "body": "Tests failed on lint gate.",
        "released": False,
    }


def test_wait_question_returns_id_and_body(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_q_42",
                            "run_id": "run_q_1",
                            "type": "question",
                            "body": "Should I target main or release?",
                        }
                    ]
                },
            }
        },
    )
    proc = _run_cli(["wait", "run_q_1"], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "state": "question",
        "id": "msg_q_42",
        "body": "Should I target main or release?",
    }


def test_wait_escalation_exits_1(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_esc_1",
                            "run_id": "run_esc_1",
                            "type": "escalation",
                            "body": "Blocked: external service offline",
                        }
                    ]
                },
            }
        },
    )
    proc = _run_cli(["wait", "run_esc_1"], env)
    assert proc.returncode == 1
    assert json.loads(proc.stdout) == {
        "state": "escalation",
        "body": "Blocked: external service offline",
    }


def test_wait_ignores_messages_from_other_runs(tmp_path: Path) -> None:
    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_foreign",
                            "run_id": "run_other",
                            "type": "worker_done",
                            "body": "Foreign run completed",
                            "payload": {"outcome": "succeeded"},
                        }
                    ]
                },
            }
        },
    )
    proc = _run_cli(["wait", "run_mine"], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"state": "pending"}
    calls = _read_calls(log_path)
    assert calls[0][calls[0].index("--run") + 1] == "run_mine"


def test_reply_sends_to_worker_dispatch(tmp_path: Path) -> None:
    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration worker-list": {
                "ok": True,
                "result": {
                    "workers": [
                        {"dispatchId": "ctx_old", "state": "succeeded"},
                        {"dispatchId": "ctx_live", "state": "ready"},
                    ]
                },
            },
            "orchestration send": {
                "ok": True,
                "result": {"id": "msg_reply_9"},
            },
        },
    )
    proc = _run_cli(["reply", "run_r_1", "--text", "Target origin/main."], env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "ok": True,
        "run": "run_r_1",
        "dispatch": "ctx_live",
        "messageId": "msg_reply_9",
    }

    calls = _read_calls(log_path)
    assert calls[0] == ["orchestration", "worker-list", "--run", "run_r_1", "--json"]
    send_argv = calls[1]
    assert send_argv[:2] == ["orchestration", "send"]
    assert send_argv[send_argv.index("--run") + 1] == "run_r_1"
    assert send_argv[send_argv.index("--to") + 1] == "dispatch:ctx_live"
    assert send_argv[send_argv.index("--body") + 1] == "Target origin/main."


def test_status_uses_peek_without_consuming(tmp_path: Path) -> None:
    _, log_path, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration worker-list": {
                "ok": True,
                "result": {
                    "workers": [
                        {
                            "dispatchId": "ctx_s_1",
                            "state": "ready",
                            "liveness": "live",
                            "terminal": "term_s_1",
                            "workspace": "repo-id::/tmp/wt-s-1",
                        }
                    ]
                },
            },
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_q_1",
                            "run_id": "run_s_1",
                            "type": "question",
                            "body": "Need confirmation?",
                        }
                    ]
                },
            },
        },
    )
    proc = _run_cli(["status", "run_s_1"], env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["run"] == "run_s_1"
    assert data["state"] == "question"
    assert data["dispatch"] == "ctx_s_1"
    assert data["terminal"] == "term_s_1"
    assert data["liveness"] == "live"
    assert data["unread"] == [{"id": "msg_q_1", "type": "question", "body": "Need confirmation?"}]

    calls = _read_calls(log_path)
    assert calls[0] == ["orchestration", "worker-list", "--run", "run_s_1", "--json"]
    assert "--peek" in calls[1]
    assert "--wait" not in calls[1]
    assert calls[1][calls[1].index("--run") + 1] == "run_s_1"


def _done_responses(run_id: str, terminal: str) -> dict[str, Any]:
    return {
        "orchestration check": {
            "ok": True,
            "result": {
                "messages": [
                    {
                        "id": "msg_done",
                        "run_id": run_id,
                        "type": "worker_done",
                        "body": "Done.",
                        "payload": {"outcome": "succeeded", "branch": "neon-b", "sha": "abc123"},
                    }
                ]
            },
        },
        "orchestration worker-list": {
            "ok": True,
            "result": {"workers": [{"dispatchId": "ctx_r", "state": "succeeded", "terminal": terminal}]},
        },
    }


def _close_calls(log_path: Path) -> list[list[str]]:
    return [c for c in _read_calls(log_path) if c[:2] == ["terminal", "close"]]


def test_wait_done_closes_the_worker_terminal(tmp_path: Path) -> None:
    responses = _done_responses("run_rel_1", "term_rel_1")
    responses["terminal close"] = {"ok": True, "result": {"closed": True}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["wait", "run_rel_1"], env)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["released"] is True
    assert _close_calls(log_path) == [["terminal", "close", "--terminal", "term_rel_1", "--json"]]


def test_wait_done_keep_worker_leaves_the_terminal_open(tmp_path: Path) -> None:
    responses = _done_responses("run_rel_2", "term_rel_2")
    responses["terminal close"] = {"ok": True, "result": {"closed": True}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["wait", "run_rel_2", "--keep-worker"], env)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["released"] is False
    assert _close_calls(log_path) == []


def test_wait_done_still_reports_done_when_the_close_fails(tmp_path: Path) -> None:
    responses = _done_responses("run_rel_3", "term_rel_3")
    responses["terminal close"] = {"ok": False, "error": {"code": "not_found", "message": "terminal is gone"}}
    _, _, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["wait", "run_rel_3"], env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["state"] == "done"
    assert data["sha"] == "abc123"
    assert data["released"] is False


def test_wait_escalation_names_the_quota_reset(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration check": {
                "ok": True,
                "result": {
                    "messages": [
                        {
                            "id": "msg_esc_q",
                            "run_id": "run_esc_q",
                            "type": "escalation",
                            "body": "Worker ended its turn on an error.\nIndividual quota reached. Resets in 125h34m43s.",
                        }
                    ]
                },
            }
        },
    )

    proc = _run_cli(["wait", "run_esc_q"], env)

    assert proc.returncode == 1
    assert json.loads(proc.stdout)["quotaResetsIn"] == "125h34m43s"


def _pushed_worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt-release"
    _init_git_worktree(wt, branch="neon-release")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=wt, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "neon-release"], cwd=wt, check=True)
    return wt


def _release_responses(wt: Path, terminal: str = "term_gone") -> dict[str, Any]:
    return {
        "orchestration worker-list": {
            "ok": True,
            "result": {
                "workers": [
                    {"dispatchId": "ctx_x", "state": "running", "terminal": terminal, "workspace": f"repo-id::{wt}"}
                ]
            },
        },
        "terminal close": {"ok": True, "result": {"closed": True}},
    }


def test_release_closes_a_worker_whose_work_is_pushed(tmp_path: Path) -> None:
    wt = _pushed_worktree(tmp_path)
    _, log_path, env = _write_fake_orca(tmp_path, _release_responses(wt))

    proc = _run_cli(["release", "run_x"], env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert (data["clean"], data["pushed"], data["closed"]) == (True, True, True)
    assert _close_calls(log_path) == [["terminal", "close", "--terminal", "term_gone", "--json"]]


def test_release_refuses_a_dirty_worktree(tmp_path: Path) -> None:
    wt = _pushed_worktree(tmp_path)
    (wt / "file.txt").write_text("edited and not committed\n", encoding="utf-8")
    _, log_path, env = _write_fake_orca(tmp_path, _release_responses(wt))

    proc = _run_cli(["release", "run_x"], env)

    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert (data["clean"], data["closed"]) == (False, False)
    assert data["reason"]
    assert _close_calls(log_path) == []


def test_release_refuses_a_commit_that_is_on_no_remote(tmp_path: Path) -> None:
    wt = _pushed_worktree(tmp_path)
    (wt / "file.txt").write_text("a second commit\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-q", "-am", "local only"], cwd=wt, check=True)
    _, log_path, env = _write_fake_orca(tmp_path, _release_responses(wt))

    proc = _run_cli(["release", "run_x"], env)

    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert (data["clean"], data["pushed"], data["closed"]) == (True, False, False)
    assert _close_calls(log_path) == []


def test_release_unsaved_closes_a_dirty_worktree(tmp_path: Path) -> None:
    wt = _pushed_worktree(tmp_path)
    (wt / "file.txt").write_text("edited and not committed\n", encoding="utf-8")
    _, log_path, env = _write_fake_orca(tmp_path, _release_responses(wt))

    proc = _run_cli(["release", "run_x", "--unsaved"], env)

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["closed"] is True
    assert len(_close_calls(log_path)) == 1
    assert (wt / "file.txt").read_text(encoding="utf-8") == "edited and not committed\n"


def _rm_calls(log_path: Path) -> list[list[str]]:
    return [c for c in _read_calls(log_path) if c[:2] == ["worktree", "rm"]]


def _lane(tmp_path: Path, name: str, state: str) -> Path:
    """A worktree-like repo `name` whose origin holds main; `state` picks what origin knows.

    merged: branch pushed and fast-forwarded into main. unmerged: branch pushed ahead of main.
    unpushed: branch never pushed. landed: pushed straight onto main, never as a branch.
    """
    wt = _repo_with_origin(tmp_path / name)
    _git(wt, "checkout", "-q", "-b", f"lane-{name}")
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(wt, "add", "work.txt")
    _git(wt, "commit", "-q", "-m", "work")
    if state in ("merged", "unmerged"):
        _git(wt, "push", "-q", "-u", "origin", f"lane-{name}")
    if state in ("merged", "landed"):
        _git(wt, "push", "-q", "origin", f"lane-{name}:main")
    return wt


@pytest.mark.parametrize("state", ["merged", "landed"])
def test_release_removes_a_merged_clean_worktree(tmp_path: Path, state: str) -> None:
    wt = _lane(tmp_path, "m", state)
    responses = _release_responses(wt)
    responses["worktree rm"] = {"ok": True, "result": {"removed": True}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["release", "run_x"], env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["removed"] is True and "remove_reason" not in data
    assert _rm_calls(log_path) == [["worktree", "rm", "--worktree", f"path:{wt}", "--json"]]


@pytest.mark.parametrize("state", ["unmerged", "dirty", "unpushed"])
def test_release_keeps_worktrees_that_are_not_safe_to_remove(tmp_path: Path, state: str) -> None:
    wt = _lane(tmp_path, "k", "merged" if state == "dirty" else state)
    if state == "dirty":
        (wt / "stray.txt").write_text("untracked\n", encoding="utf-8")
    responses = _release_responses(wt)
    responses["worktree rm"] = {"ok": True, "result": {}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["release", "run_x", "--unsaved"], env)

    data = json.loads(proc.stdout)
    assert data["closed"] is True
    assert data["removed"] is False and data["remove_reason"]
    assert _rm_calls(log_path) == []


def test_release_keep_worktree_skips_removal(tmp_path: Path) -> None:
    wt = _lane(tmp_path, "m", "merged")
    responses = _release_responses(wt)
    responses["worktree rm"] = {"ok": True, "result": {}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["release", "run_x", "--keep-worktree"], env)

    data = json.loads(proc.stdout)
    assert data["closed"] is True and data["removed"] is False
    assert _rm_calls(log_path) == []


def test_release_reports_an_orca_refusal_to_remove(tmp_path: Path) -> None:
    wt = _lane(tmp_path, "m", "merged")
    responses = _release_responses(wt)
    responses["worktree rm"] = {"ok": False, "error": {"code": "busy", "message": "a session is still live"}, "_exit": 1}
    _, _, env = _write_fake_orca(tmp_path, responses)

    proc = _run_cli(["release", "run_x"], env)

    data = json.loads(proc.stdout)
    assert proc.returncode == 0
    assert data["removed"] is False and "still live" in data["remove_reason"]


def _hold_cwd(path: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(["sleep", "60"], cwd=path)


def test_release_keeps_a_worktree_that_is_a_process_cwd(tmp_path: Path) -> None:
    wt = _lane(tmp_path, "m", "merged")
    responses = _release_responses(wt)
    responses["worktree rm"] = {"ok": True, "result": {}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)
    (wt / "sub").mkdir()
    holder = _hold_cwd(wt / "sub")
    try:
        proc = _run_cli(["release", "run_x"], env)
    finally:
        holder.kill()
        holder.wait()

    data = json.loads(proc.stdout)
    assert data["closed"] is True and data["removed"] is False
    assert data["remove_reason"] == "in use"
    assert _rm_calls(log_path) == []


def test_reap_apply_skips_a_worktree_that_is_a_process_cwd(tmp_path: Path) -> None:
    repo, wts = _reap_fixture(tmp_path)
    _, log_path, env = _write_fake_orca(tmp_path, _reap_responses(repo, wts))
    holder = _hold_cwd(wts["merged"])
    try:
        proc = _run_cli(["reap", "--apply"], env)
    finally:
        holder.kill()
        holder.wait()

    data = json.loads(proc.stdout)
    assert _skip_rules(data)["wt-merged"] == "in use"
    assert [c[3] for c in _rm_calls(log_path)] == [f"path:{wts['merged2']}"]


def test_a_sibling_sharing_a_path_prefix_is_not_in_use(tmp_path: Path) -> None:
    repo, wts = _reap_fixture(tmp_path)
    sibling = tmp_path / "wt-merged-sibling"  # shares the "wt-merged" prefix
    sibling.mkdir()
    _, _, env = _write_fake_orca(tmp_path, _reap_responses(repo, wts))
    holder = _hold_cwd(sibling)
    try:
        proc = _run_cli(["reap"], env)
    finally:
        holder.kill()
        holder.wait()

    names = sorted(Path(c["path"]).name for c in json.loads(proc.stdout)["candidates"])
    assert names == ["wt-merged", "wt-merged2"]


def _reap_fixture(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    """A primary checkout plus linked worktrees: merged, merged2, unmerged, dirty, unpushed, onmain."""
    repo = _repo_with_origin(tmp_path / "repo")
    _git(repo, "checkout", "-q", "--detach")  # frees `main` for a linked worktree
    wts: dict[str, Path] = {}
    for name in ("merged", "merged2", "unmerged", "dirty", "unpushed"):
        wt = tmp_path / f"wt-{name}"
        _git(repo, "worktree", "add", "-q", "-b", f"lane-{name}", str(wt))
        (wt / f"{name}.txt").write_text("work\n", encoding="utf-8")
        _git(wt, "add", ".")
        _git(wt, "commit", "-q", "-m", name)
        wts[name] = wt
    for name in ("merged", "merged2", "dirty"):
        _git(wts[name], "fetch", "-q", "origin")
        _git(wts[name], "merge", "-q", "--no-edit", "origin/main")
        _git(wts[name], "push", "-q", "-u", "origin", f"lane-{name}")
        _git(wts[name], "push", "-q", "origin", f"lane-{name}:main")
    _git(wts["unmerged"], "push", "-q", "-u", "origin", "lane-unmerged")
    (wts["dirty"] / "stray.txt").write_text("untracked\n", encoding="utf-8")
    onmain = tmp_path / "wt-onmain"
    _git(repo, "worktree", "add", "-q", str(onmain), "main")
    wts["onmain"] = onmain
    return repo, wts


def _reap_responses(repo: Path, wts: dict[str, Path], rm: Any = None) -> dict[str, Any]:
    entries = [{"id": "r1::" + str(repo), "repoId": "r1", "path": str(repo), "isMainWorktree": True,
                "branch": "refs/heads/main"}]
    for name, wt in wts.items():
        entries.append({"id": f"r1::{wt}", "repoId": "r1", "path": str(wt), "isMainWorktree": False,
                        "branch": f"refs/heads/lane-{name}"})
    entries.append({"id": "r1::/gone", "repoId": "r1", "path": str(repo.parent / "gone"), "isMainWorktree": False,
                    "branch": "refs/heads/gone"})
    return {
        "repo list": {"ok": True, "result": {"repos": [{"id": "r1", "path": str(repo), "kind": "git"},
                                                       {"id": "f1", "path": "/folder", "kind": "folder"}]}},
        "worktree list": {"ok": True, "result": {"worktrees": entries + [
            {"id": "f1::/folder", "repoId": "f1", "path": "/folder", "isMainWorktree": True}],
            "truncated": False}},
        "worktree rm": rm if rm is not None else {"ok": True, "result": {}},
    }


def _skip_rules(data: dict[str, Any]) -> dict[str, str]:
    return {Path(s["path"]).name: s["rule"] for s in data["skipped"]}


def test_reap_dry_run_lists_candidates_and_skips_without_removing(tmp_path: Path) -> None:
    repo, wts = _reap_fixture(tmp_path)
    _, log_path, env = _write_fake_orca(tmp_path, _reap_responses(repo, wts))

    proc = _run_cli(["reap"], env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["apply"] is False
    assert sorted(Path(c["path"]).name for c in data["candidates"]) == ["wt-merged", "wt-merged2"]
    assert all(c["reason"] for c in data["candidates"])
    rules = _skip_rules(data)
    assert "primary checkout" in rules["repo"]
    assert "default branch" in rules["wt-onmain"]
    assert "not merged" in rules["wt-unmerged"]
    assert "dirty" in rules["wt-dirty"]
    assert "not on origin" in rules["wt-unpushed"]
    assert "not a git worktree" in rules["gone"]
    assert "folder workspace" in rules["folder"]
    assert _rm_calls(log_path) == []


def test_reap_apply_removes_only_candidates_and_treats_a_refusal_as_a_skip(tmp_path: Path) -> None:
    repo, wts = _reap_fixture(tmp_path)
    refusal = {"ok": False, "error": {"code": "busy", "message": "a session is still live"}, "_exit": 1}
    _, log_path, env = _write_fake_orca(
        tmp_path, _reap_responses(repo, wts, rm=[{"ok": True, "result": {}}, refusal])
    )

    proc = _run_cli(["reap", "--apply"], env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    rm = _rm_calls(log_path)
    assert len(rm) == 2
    assert {c[3] for c in rm} == {f"path:{wts['merged']}", f"path:{wts['merged2']}"}
    assert all("--force" not in c and "--delete-branch" not in c for c in rm)
    assert len(data["removed"]) == 1
    refused = [s for s in data["skipped"] if "still live" in s["rule"]]
    assert len(refused) == 1 and refused[0]["path"] != data["removed"][0]["path"]
    assert str(repo) not in {c[3][5:] for c in rm}


def test_reap_repo_filter_matches_on_path(tmp_path: Path) -> None:
    repo, wts = _reap_fixture(tmp_path)
    _, log_path, env = _write_fake_orca(tmp_path, _reap_responses(repo, wts))

    proc = _run_cli(["reap", "--repo", str(tmp_path / "elsewhere")], env)

    data = json.loads(proc.stdout)
    assert data["candidates"] == [] and data["scanned"] == 0


def test_reap_skips_a_repo_whose_fetch_fails(tmp_path: Path) -> None:
    repo, wts = _reap_fixture(tmp_path)
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    _, _, env = _write_fake_orca(tmp_path, _reap_responses(repo, wts))

    proc = _run_cli(["reap", "--apply"], env)

    data = json.loads(proc.stdout)
    assert data["candidates"] == []
    assert any("fetch" in s["rule"] for s in data["skipped"])


def test_status_reports_a_worker_stalled_on_quota(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration worker-list": {
                "ok": True,
                "result": {"workers": [{"dispatchId": "ctx_q", "state": "running", "terminal": "term_q"}]},
            },
            "orchestration check": {"ok": True, "result": {"messages": []}},
            "terminal read": {
                "ok": True,
                "result": {
                    "terminal": {
                        "handle": "term_q",
                        "tail": ["  Ran (git push)", "Individual quota reached. Please upgrade.", "Resets in 3h 5m 2s.", ""],
                    }
                },
            },
        },
    )

    proc = _run_cli(["status", "run_q"], env)

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["state"] == "stalled_quota"
    assert data["quotaResetsIn"] == "3h5m2s"


def test_status_keeps_the_worker_state_when_the_screen_shows_no_quota_message(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(
        tmp_path,
        {
            "orchestration worker-list": {
                "ok": True,
                "result": {"workers": [{"dispatchId": "ctx_q", "state": "running", "terminal": "term_q"}]},
            },
            "orchestration check": {"ok": True, "result": {"messages": []}},
            "terminal read": {"ok": True, "result": {"terminal": {"tail": ["Running the tests."]}}},
        },
    )

    proc = _run_cli(["status", "run_q"], env)

    data = json.loads(proc.stdout)
    assert data["state"] == "running"
    assert "quotaResetsIn" not in data


def test_orca_unreachable_exits_3(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(tmp_path, unreachable=True)
    proc = _run_cli(["status", "run_down"], env)
    assert proc.returncode == 3
    assert "unreachable" in proc.stderr.lower()


def test_missing_orca_binary_exits_3(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["ORCA_CLI_COMMAND"] = str(tmp_path / "does-not-exist-orca")
    proc = _run_cli(["wait", "run_missing"], env)
    assert proc.returncode == 3
    assert "unreachable" in proc.stderr.lower()


def test_bad_timeout_exits_2(tmp_path: Path) -> None:
    _, _, env = _write_fake_orca(tmp_path, {})
    proc = _run_cli(["wait", "run_bad", "--timeout", "not-a-duration"], env)
    assert proc.returncode == 2
    assert "usage" in proc.stderr.lower()


def _fake_kb(tmp_path: Path, body: str, code: int = 0) -> Path:
    kb = tmp_path / "fake-kb"
    kb.write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path}/kb-args\nprintf '%s' {shlex.quote(body)}\nexit {code}\n", encoding="utf-8")
    kb.chmod(0o755)
    return kb


def test_ground_spec_appends_kb_brief(tmp_path: Path, monkeypatch) -> None:
    import neon_run
    spec = tmp_path / "lane.md"
    spec.write_text("# Fix the relay\nDo it.\n", encoding="utf-8")
    monkeypatch.setenv("NEON_KB_CMD", str(_fake_kb(tmp_path, "## Code Grounding (codegraph)\n- relay_defer.rs:38 parse_prompt")))
    out = neon_run.ground_spec(str(spec), "hearth")
    assert out.endswith("lane.grounded.md")
    text = Path(out).read_text(encoding="utf-8")
    assert text.startswith("# Fix the relay\nDo it.")
    assert "relay_defer.rs:38 parse_prompt" in text
    assert (tmp_path / "kb-args").read_text().split()[:4] == ["brief", "--project", "hearth", "Fix"]
    assert spec.read_text(encoding="utf-8") == "# Fix the relay\nDo it.\n"


def test_ground_spec_failure_keeps_original(tmp_path: Path, monkeypatch) -> None:
    import neon_run
    spec = tmp_path / "lane.md"
    spec.write_text("# T\n", encoding="utf-8")
    monkeypatch.setenv("NEON_KB_CMD", str(_fake_kb(tmp_path, "", code=3)))
    assert neon_run.ground_spec(str(spec), "hearth") == str(spec)
    monkeypatch.setenv("NEON_KB_CMD", str(tmp_path / "missing"))
    assert neon_run.ground_spec(str(spec), "hearth") == str(spec)
    assert not (tmp_path / "lane.grounded.md").exists()


def _fake_gh(tmp_path: Path, prs: list[dict[str, str]]) -> str:
    gh = tmp_path / "fake-gh"
    gh.write_text("#!/bin/sh\nprintf '%s' '" + json.dumps(prs) + "'\n", encoding="utf-8")
    gh.chmod(0o755)
    return str(gh)


@pytest.mark.parametrize("matches", [True, False])
def test_release_treats_a_squash_merged_pr_head_as_merged(tmp_path: Path, matches: bool) -> None:
    wt = _lane(tmp_path, "s", "unmerged")
    head = _git(wt, "rev-parse", "HEAD") if matches else "0" * 40
    responses = _release_responses(wt)
    responses["worktree rm"] = {"ok": True, "result": {"removed": True}}
    _, log_path, env = _write_fake_orca(tmp_path, responses)
    env["NEON_GH_CMD"] = _fake_gh(tmp_path, [{"headRefOid": head}])

    proc = _run_cli(["release", "run_x"], env)

    data = json.loads(proc.stdout)
    assert data["removed"] is matches
    assert (_rm_calls(log_path) != []) is matches
    if not matches:
        assert "no merged PR has this HEAD" in data["remove_reason"]
