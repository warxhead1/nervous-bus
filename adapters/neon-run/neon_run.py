#!/usr/bin/env python3
"""neon-run: blocking-free CLI to drive one Orca agy lane from any orchestrator.

JSON on stdout, errors on stderr.
Exit codes: 0 ok, 1 negative result, 2 usage, 3 Orca unreachable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_NEGATIVE = 1
EXIT_USAGE = 2
EXIT_UNREACHABLE = 3

DEFAULT_BASE = "origin/main"
DEFAULT_MODEL = "gemini-4-neon-medium"
DEFAULT_AGENT = "antigravity"
DEFAULT_WAIT_TIMEOUT = "9m"
MAX_WAIT_MS = 590_000  # 9m50s hard cap so 10-minute shell tools never kill wait
WAIT_TYPES = "worker_done,question,escalation"

_SETTLED_WORKER_STATES = {"succeeded", "failed", "stopped", "abandoned", "released"}

_UNREACHABLE_CODES = {
    "unreachable",
    "connection_refused",
    "daemon_unavailable",
    "transport_error",
    "econnrefused",
    "socket_error",
    "not_connected",
    "server_unreachable",
}

_UNREACHABLE_HINTS = (
    "connection refused",
    "econnrefused",
    "cannot connect",
    "failed to connect",
    "unreachable",
    "not running",
    "no such file or directory",
    "socket",
    "daemon",
)

_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
_UNIT_MS = {
    "ms": 1.0,
    "s": 1_000.0,
    "m": 60_000.0,
    "h": 3_600_000.0,
}


class UsageError(Exception):
    """Invalid arguments or caller preconditions (exit 2)."""


class OrcaUnreachableError(Exception):
    """Orca CLI binary missing or runtime unreachable (exit 3)."""


class OrcaCommandError(Exception):
    """Orca returned an application-level error (exit 1)."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _NeonArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - tested via CLI
        raise UsageError(message)


def parse_duration_ms(raw: str) -> int:
    """Parse a duration string (e.g. '9m', '5m30s', '90s', '500ms', '120') into ms."""
    text = raw.strip().lower()
    if not text:
        raise UsageError("timeout must not be empty")
    try:
        secs = float(text)
    except ValueError:
        secs = None
    if secs is not None:
        if secs <= 0:
            raise UsageError(f"timeout must be positive: {raw}")
        return max(1, int(round(secs * 1_000)))

    pos = 0
    total_ms = 0.0
    for match in _DURATION_TOKEN_RE.finditer(text):
        if match.start() != pos:
            raise UsageError(f"invalid timeout duration: {raw}")
        pos = match.end()
        total_ms += float(match.group(1)) * _UNIT_MS[match.group(2)]
    if pos != len(text) or total_ms <= 0:
        raise UsageError(f"invalid timeout duration: {raw}")
    return max(1, int(round(total_ms)))


def clamp_wait_ms(ms: int) -> int:
    return min(ms, MAX_WAIT_MS)


def orca_argv_prefix() -> list[str]:
    raw = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if not raw:
        return ["orca"]
    parts = shlex.split(raw)
    return parts if parts else ["orca"]


def _parse_json_stdout(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Scan lines from the end in case non-JSON lines preceded the final JSON object.
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if not candidate or not candidate.startswith("{"):
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _looks_unreachable(code: str, text: str) -> bool:
    if code.lower() in _UNREACHABLE_CODES:
        return True
    lower = text.lower()
    return any(hint in lower for hint in _UNREACHABLE_HINTS)


def run_orca(args: list[str], timeout_s: float | None = None) -> dict[str, Any]:
    """Invoke the Orca CLI and return its parsed `result` dict."""
    cmd = orca_argv_prefix() + args
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        raise OrcaUnreachableError(f"failed to execute Orca CLI ({cmd[0]}): {exc}") from exc

    parsed = _parse_json_stdout(proc.stdout)
    if parsed is None:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise OrcaUnreachableError(f"Orca unreachable or returned non-JSON: {detail}")

    if parsed.get("ok") is False:
        err = parsed.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            msg = str(err.get("message") or code or "Orca error")
        else:
            code = ""
            msg = str(err or proc.stderr.strip() or "Orca error")
        if _looks_unreachable(code, f"{msg}\n{proc.stderr}"):
            raise OrcaUnreachableError(msg)
        raise OrcaCommandError(msg, code=code)

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        if _looks_unreachable("", detail):
            raise OrcaUnreachableError(detail)
        raise OrcaCommandError(detail)

    result = parsed.get("result")
    if isinstance(result, dict):
        return result
    return parsed


def _parse_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            return {}
    return {}


def _extract_worktree(record: dict[str, Any]) -> str:
    for key in ("worktree", "worktreePath"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    workspace = record.get("workspace")
    if isinstance(workspace, str) and workspace.strip():
        return workspace.split("::")[-1].strip()
    return ""


def _git_head_info(worktree: str) -> tuple[str, str]:
    if not worktree or not os.path.isdir(worktree):
        return "", ""
    branch = ""
    sha = ""
    try:
        b = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if b.returncode == 0:
            branch = b.stdout.strip()
        s = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if s.returncode == 0:
            sha = s.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return branch, sha
    return branch, sha


def _sanitize_name(stem: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", stem.strip().lower()).strip("-")
    if not cleaned:
        cleaned = "lane"
    if not cleaned.startswith("neon-"):
        cleaned = f"neon-{cleaned}"
    return cleaned


def _pick_primary_worker(workers: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not workers:
        return None
    for w in workers:
        state = str(w.get("state") or "").lower()
        if state and state not in _SETTLED_WORKER_STATES:
            return w
    return workers[0]


def _extract_messages(result: dict[str, Any], run_id: str) -> list[dict[str, Any]]:
    raw = result.get("messages")
    if raw is None and isinstance(result.get("delivery"), dict):
        raw = result["delivery"].get("messages")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        msg_run = item.get("run_id") or item.get("runId")
        if msg_run and str(msg_run) != run_id:
            continue
        out.append(item)
    return out


_QUOTA_RE = re.compile(r"quota reached.*?resets in\s+((?:\d+\s*[dhms]\s*)+)", re.IGNORECASE | re.DOTALL)


def _quota_reset(text: str) -> str:
    """Return the reset delay a quota message names, or "" when the text holds none."""
    match = _QUOTA_RE.search(text)
    return re.sub(r"\s+", "", match.group(1)) if match else ""


def _primary_worker(run_id: str) -> dict[str, Any] | None:
    wl = run_orca(["orchestration", "worker-list", "--run", run_id, "--json"])
    workers = wl.get("workers")
    return _pick_primary_worker(workers) if isinstance(workers, list) else None


def _close_terminal(terminal: str) -> str:
    """Close one worker terminal. Returns "" on success, else the reason it stayed open."""
    if not terminal:
        return "the worker has no terminal handle"
    try:
        run_orca(["terminal", "close", "--terminal", terminal, "--json"])
    except (OrcaUnreachableError, OrcaCommandError) as exc:
        return str(exc)
    return ""


def _release_worker(run_id: str) -> bool:
    """Close the run's worker terminal. The worktree and branch stay."""
    try:
        worker = _primary_worker(run_id)
    except (OrcaUnreachableError, OrcaCommandError):
        return False
    return _close_terminal(str((worker or {}).get("terminal") or "")) == ""


def _worktree_saved(worktree: str) -> tuple[bool, bool]:
    """Return (clean, pushed): no uncommitted change, and HEAD is on a remote branch."""
    if not worktree or not Path(worktree).is_dir():
        return False, False

    def git(*args: str) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "-C", worktree, *args], capture_output=True, text=True, timeout=20, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return proc.stdout if proc.returncode == 0 else None

    status = git("status", "--porcelain")
    remotes = git("branch", "-r", "--contains", "HEAD")
    return status is not None and not status.strip(), bool(remotes and remotes.strip())


FETCH_TIMEOUT_S = 120


def _git(path: str, *args: str, timeout: float = 20) -> tuple[int, str]:
    """Run git in `path`. Returns (returncode, stdout); returncode -1 on spawn error or timeout."""
    try:
        proc = subprocess.run(
            ["git", "-C", path, *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return proc.returncode, proc.stdout


def _fetch_origin(path: str) -> str:
    """Fetch origin in `path`. Returns "" on success, else the failure text."""
    try:
        proc = subprocess.run(
            ["git", "-C", path, "fetch", "origin", "--quiet"],
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {FETCH_TIMEOUT_S}s"
    except OSError as exc:
        return str(exc)
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
    return ""


def _default_ref(path: str) -> str:
    """The remote default branch as `origin/<name>`, or "" when it cannot be resolved."""
    rc, out = _git(path, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    if rc == 0 and out.strip().startswith("origin/"):
        return out.strip()
    for cand in ("origin/main", "origin/master"):
        if _git(path, "rev-parse", "--verify", "-q", f"refs/remotes/{cand}")[0] == 0:
            return cand
    return ""


def _in_use(worktree: str) -> bool:
    """True when any running process has its cwd inside `worktree` (scans /proc/*/cwd)."""
    root = os.path.realpath(worktree).rstrip("/") + "/"
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cwd = os.path.realpath(os.readlink(entry / "cwd")).rstrip("/") + "/"
        except OSError:
            continue  # exited, or not ours to read
        if cwd.startswith(root):
            return True
    return False


def _removal_blocker(worktree: str, default_ref: str) -> tuple[str, str]:
    """Return (branch, reason). An empty reason means the worktree is safe to remove:
    a git worktree, clean (untracked files included), on a non-default branch, with HEAD
    already in the default branch or the head of a merged PR. Call after fetching origin."""
    if not worktree or not Path(worktree).is_dir() or not Path(worktree, ".git").exists():
        return "", "directory is missing or not a git worktree"
    if _in_use(worktree):
        return "", "in use"
    rc, out = _git(worktree, "status", "--porcelain")
    if rc != 0:
        return "", "git status failed"
    if out.strip():
        return "", "worktree is dirty (uncommitted or untracked files)"
    rc, out = _git(worktree, "symbolic-ref", "-q", "--short", "HEAD")
    branch = out.strip()
    if rc != 0 or not branch:
        return "", "HEAD is detached"
    if not default_ref:
        return branch, "cannot resolve the default branch"
    if f"origin/{branch}" == default_ref:
        return branch, "branch is the default branch"
    landed = _git(worktree, "merge-base", "--is-ancestor", "HEAD", default_ref)[0] == 0
    if _git(worktree, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}")[0] != 0:
        # A lane that lands straight on the trunk never pushes its own branch.
        if not landed:
            return branch, "branch is not on origin (never pushed)"
        return branch, "" if _has_moved(worktree, branch) else "branch has no commits of its own yet"
    if not landed and not _squash_merged(worktree, branch):
        return branch, f"not merged: HEAD is not an ancestor of {default_ref} and no merged PR has this HEAD"
    return branch, ""


def _has_moved(worktree: str, branch: str) -> bool:
    """True when `branch` has stood on more than the commit it was made at, by its reflog."""
    rc, out = _git(worktree, "reflog", "show", "--format=%H", f"refs/heads/{branch}")
    return rc == 0 and len(set(out.split())) > 1


def _squash_merged(worktree: str, branch: str) -> bool:
    """True when a merged GitHub PR from `branch` has exactly this worktree's HEAD as its head.
    A squash merge never makes HEAD an ancestor of the default branch, so this is how a
    squash-merged lane counts as merged. Any gh failure counts as not merged."""
    rc, head = _git(worktree, "rev-parse", "HEAD")
    if rc != 0:
        return False
    gh = shlex.split(os.environ.get("NEON_GH_CMD", "gh"))
    try:
        proc = subprocess.run(
            [*gh, "pr", "list", "--head", branch, "--state", "merged", "--json", "headRefOid", "--limit", "20"],
            cwd=worktree, capture_output=True, text=True, timeout=60,
        )
        prs = json.loads(proc.stdout) if proc.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return False
    return isinstance(prs, list) and any(isinstance(p, dict) and p.get("headRefOid") == head.strip() for p in prs)


def _remove_worktree(worktree: str) -> str:
    """Remove a worktree through Orca, never forced, branch kept. Returns "" or the reason it stayed."""
    try:
        run_orca(["worktree", "rm", "--worktree", f"path:{worktree}", "--json"])
    except OrcaCommandError as exc:
        return f"orca refused: {exc}"
    return ""


def _terminal_screen(terminal: str) -> str:
    if not terminal:
        return ""
    try:
        res = run_orca(["terminal", "read", "--terminal", terminal, "--screen", "--limit", "60", "--json"])
    except (OrcaUnreachableError, OrcaCommandError):
        return ""
    term = res.get("terminal") if isinstance(res.get("terminal"), dict) else res
    tail = term.get("tail")
    if isinstance(tail, list):
        return "\n".join(str(line) for line in tail)
    return str(tail or "")


def _emit(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


GROUND_BUDGET = 4000
GROUND_TIMEOUT_S = 45


def _spec_topic(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("#"):
            return line.lstrip("#").strip() or fallback
    return fallback


def ground_spec(spec_path: str, project: str) -> str:
    """Append a `kb brief` section (vault hits plus codegraph symbols) to a copy of the spec.

    Returns the path the worker should read. Any failure returns the original spec:
    grounding is an aid, never a reason a lane fails to start.
    """
    kb = shlex.split(os.environ.get("NEON_KB_CMD", "kb"))
    text = Path(spec_path).read_text(encoding="utf-8")
    topic = _spec_topic(text, project)
    try:
        out = subprocess.run(
            [*kb, "brief", "--project", project, topic, "--budget-bytes", str(GROUND_BUDGET)],
            capture_output=True, text=True, timeout=GROUND_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"neon-run: grounding skipped ({exc.__class__.__name__})\n")
        return spec_path
    brief = out.stdout.strip()
    if out.returncode != 0 or not brief:
        sys.stderr.write(f"neon-run: grounding skipped (kb brief exit {out.returncode})\n")
        return spec_path
    grounded = Path(spec_path).with_suffix(".grounded.md")
    grounded.write_text(
        f"{text.rstrip()}\n\n## Grounding (added by neon-run from `kb brief`)\n\n"
        "Paths in this section refer to the shared checkout, not your worktree.\n\n"
        f"{brief}\n",
        encoding="utf-8",
    )
    return str(grounded)


def cmd_start(ns: argparse.Namespace) -> int:
    repo_path = os.path.realpath(ns.repo)
    if not os.path.isdir(repo_path):
        raise UsageError(f"repo path does not exist or is not a directory: {ns.repo}")

    spec_path = os.path.realpath(ns.spec)
    if not os.path.isfile(spec_path):
        raise UsageError(f"spec file does not exist: {ns.spec}")

    name = ns.name.strip() if ns.name else _sanitize_name(Path(spec_path).stem)
    if not ns.no_ground:
        spec_path = ground_spec(spec_path, Path(repo_path).name)
    if not name:
        raise UsageError("worker name must not be empty")
    objective = ns.objective.strip() if ns.objective else f"neon-run: {name}"

    repos_res = run_orca(["repo", "list", "--json"])
    repos = repos_res.get("repos")
    if not isinstance(repos, list):
        repos = []
    repo_id = ""
    for entry in repos:
        if not isinstance(entry, dict):
            continue
        entry_path = entry.get("path")
        if isinstance(entry_path, str) and (
            entry_path == repo_path or os.path.realpath(entry_path) == repo_path
        ):
            repo_id = str(entry.get("id") or "")
            break
    if not repo_id:
        raise UsageError(
            f"repo is not registered in Orca: {repo_path} "
            f"(register with: orca repo add --path {repo_path} --kind git)"
        )

    fetch_err = _fetch_origin(repo_path)
    if fetch_err:
        raise OrcaCommandError(f"git fetch origin failed in {repo_path}: {fetch_err}")
    rc, base_out = _git(repo_path, "rev-parse", ns.base)
    base_sha = base_out.strip() if rc == 0 else ""
    if not base_sha:
        raise OrcaCommandError(f"base ref {ns.base} does not resolve in {repo_path}")

    run_res = run_orca(["orchestration", "run-create", "--objective", objective, "--json"])
    run_id = str(
        run_res.get("runId")
        or run_res.get("id")
        or (run_res.get("run") or {}).get("id", "")
        or ""
    )
    if not run_id:
        raise OrcaCommandError("run-create returned no run id")

    start_res = run_orca(
        [
            "orchestration",
            "worker-start",
            "--environment",
            "local",
            "--run",
            run_id,
            "--spec-file",
            spec_path,
            "--worktree",
            "new-top-level",
            "--repo",
            f"id:{repo_id}",
            "--base-branch",
            ns.base,
            "--name",
            name,
            "--task-title",
            name,
            "--agent",
            ns.agent,
            "--model",
            ns.model,
            "--json",
        ]
    )

    dispatch = str(start_res.get("dispatchId") or start_res.get("dispatch") or "")
    terminal = str(start_res.get("terminal") or start_res.get("terminalHandle") or "")
    worktree = _extract_worktree(start_res)
    branch = str(start_res.get("branch") or start_res.get("gitBranch") or "")
    if not branch and worktree:
        branch, _ = _git_head_info(worktree)

    _emit(
        {
            "run": run_id,
            "dispatch": dispatch,
            "terminal": terminal,
            "worktree": worktree,
            "branch": branch,
            "base_sha": base_sha,
        }
    )
    return EXIT_OK


def _resolve_git_metadata(run_id: str, payload: dict[str, Any]) -> tuple[str, str]:
    branch = str(payload.get("branch") or "")
    sha = str(payload.get("sha") or "")
    if branch and sha:
        return branch, sha
    try:
        wl = run_orca(["orchestration", "worker-list", "--run", run_id, "--json"])
    except (OrcaUnreachableError, OrcaCommandError):
        return branch, sha
    workers = wl.get("workers")
    worker = _pick_primary_worker(workers) if isinstance(workers, list) else None
    if not worker:
        return branch, sha
    if not branch:
        branch = str(worker.get("branch") or worker.get("gitBranch") or "")
    if not sha:
        sha = str(worker.get("sha") or worker.get("headSha") or "")
    if not branch or not sha:
        wt = _extract_worktree(worker)
        git_branch, git_sha = _git_head_info(wt)
        if not branch:
            branch = git_branch
        if not sha:
            sha = git_sha
    return branch, sha


def cmd_wait(ns: argparse.Namespace) -> int:
    requested_ms = parse_duration_ms(ns.timeout)
    timeout_ms = clamp_wait_ms(requested_ms)

    try:
        res = run_orca(
            [
                "orchestration",
                "check",
                "--run",
                ns.run,
                "--wait",
                "--types",
                WAIT_TYPES,
                "--timeout-ms",
                str(timeout_ms),
                "--full",
                "--json",
            ],
            timeout_s=(timeout_ms / 1_000.0) + 15.0,
        )
    except subprocess.TimeoutExpired:
        _emit({"state": "pending"})
        return EXIT_OK

    messages = _extract_messages(res, ns.run)

    done_msg = next((m for m in messages if m.get("type") == "worker_done"), None)
    if done_msg is not None:
        payload = _parse_payload(done_msg.get("payload"))
        outcome = str(payload.get("outcome") or done_msg.get("outcome") or "succeeded")
        raw_files = (
            payload.get("filesModified")
            if payload.get("filesModified") is not None
            else payload.get("files", done_msg.get("filesModified", []))
        )
        if isinstance(raw_files, str):
            files = [p.strip() for p in raw_files.split(",") if p.strip()]
        elif isinstance(raw_files, list):
            files = [str(p) for p in raw_files]
        else:
            files = []
        branch, sha = _resolve_git_metadata(ns.run, payload)
        body = str(done_msg.get("body") or "")
        released = False if ns.keep_worker else _release_worker(ns.run)
        _emit(
            {
                "state": "done",
                "outcome": outcome,
                "branch": branch,
                "sha": sha,
                "files": files,
                "body": body,
                "released": released,
            }
        )
        return EXIT_OK if outcome == "succeeded" else EXIT_NEGATIVE

    esc_msg = next((m for m in messages if m.get("type") == "escalation"), None)
    if esc_msg is not None:
        body = str(esc_msg.get("body") or esc_msg.get("subject") or "")
        out: dict[str, Any] = {"state": "escalation", "body": body}
        resets_in = _quota_reset(body)
        if resets_in:
            out["quotaResetsIn"] = resets_in
        _emit(out)
        return EXIT_NEGATIVE

    q_msg = next((m for m in messages if m.get("type") == "question"), None)
    if q_msg is not None:
        qid = str(q_msg.get("id") or "")
        body = str(q_msg.get("body") or q_msg.get("subject") or "")
        _emit({"state": "question", "id": qid, "body": body})
        return EXIT_OK

    _emit({"state": "pending"})
    return EXIT_OK


def cmd_reply(ns: argparse.Namespace) -> int:
    if not ns.text or not ns.text.strip():
        raise UsageError("--text must not be empty")

    wl = run_orca(["orchestration", "worker-list", "--run", ns.run, "--json"])
    workers = wl.get("workers")
    worker = _pick_primary_worker(workers) if isinstance(workers, list) else None
    dispatch_id = str((worker or {}).get("dispatchId") or (worker or {}).get("dispatch") or "")
    if not dispatch_id:
        raise OrcaCommandError(f"no worker dispatch found for run {ns.run}")

    send_res = run_orca(
        [
            "orchestration",
            "send",
            "--run",
            ns.run,
            "--to",
            f"dispatch:{dispatch_id}",
            "--type",
            "status",
            "--subject",
            "Coordinator reply",
            "--body",
            ns.text,
            "--json",
        ]
    )
    msg_id = str(send_res.get("id") or send_res.get("messageId") or "")
    _emit(
        {
            "ok": True,
            "run": ns.run,
            "dispatch": dispatch_id,
            "messageId": msg_id,
        }
    )
    return EXIT_OK


def cmd_status(ns: argparse.Namespace) -> int:
    wl = run_orca(["orchestration", "worker-list", "--run", ns.run, "--json"])
    workers = wl.get("workers") if isinstance(wl.get("workers"), list) else []

    peek_error = ""
    unread_raw: list[dict[str, Any]] = []
    try:
        peek_res = run_orca(
            [
                "orchestration",
                "check",
                "--run",
                ns.run,
                "--peek",
                "--full",
                "--json",
            ]
        )
        unread_raw = _extract_messages(peek_res, ns.run)
    except OrcaCommandError as exc:
        peek_error = exc.message

    unread = [
        {
            "id": str(m.get("id") or ""),
            "type": str(m.get("type") or ""),
            "body": str(m.get("body") or m.get("subject") or ""),
        }
        for m in unread_raw
    ]

    worker = _pick_primary_worker(workers)
    dispatch = str((worker or {}).get("dispatchId") or (worker or {}).get("dispatch") or "")
    terminal = str((worker or {}).get("terminal") or "")
    worktree = _extract_worktree(worker) if worker else ""
    branch = str((worker or {}).get("branch") or (worker or {}).get("gitBranch") or "")
    if not branch and worktree:
        branch, _ = _git_head_info(worktree)
    liveness = str((worker or {}).get("liveness") or "")

    unread_types = {m["type"] for m in unread}
    if "worker_done" in unread_types:
        state = "done"
    elif "escalation" in unread_types:
        state = "escalation"
    elif "question" in unread_types:
        state = "question"
    elif worker:
        state = str(worker.get("state") or "unknown")
    else:
        state = "unknown"

    resets_in = ""
    if state not in {"done", "escalation", "question"} and state not in _SETTLED_WORKER_STATES:
        resets_in = _quota_reset(_terminal_screen(terminal))
        if resets_in:
            state = "stalled_quota"

    payload: dict[str, Any] = {
        "run": ns.run,
        "state": state,
        "dispatch": dispatch,
        "terminal": terminal,
        "worktree": worktree,
        "branch": branch,
        "liveness": liveness,
        "workers": workers,
        "unread": unread,
    }
    if resets_in:
        payload["quotaResetsIn"] = resets_in
    if peek_error:
        payload["peekError"] = peek_error

    _emit(payload)
    if not workers and not unread:
        return EXIT_NEGATIVE
    return EXIT_OK


def cmd_release(ns: argparse.Namespace) -> int:
    worker = _primary_worker(ns.run)
    if not worker:
        raise OrcaCommandError(f"no worker found for run {ns.run}")
    terminal = str(worker.get("terminal") or "")
    worktree = _extract_worktree(worker)
    clean, pushed = _worktree_saved(worktree)

    reason = ""
    if not (clean and pushed) and not ns.unsaved:
        reason = "the worktree has uncommitted changes" if not clean else "HEAD is on no remote branch"
    else:
        reason = _close_terminal(terminal)

    removed = False
    if reason:
        remove_reason = "terminal not closed"
    elif ns.keep_worktree:
        remove_reason = "--keep-worktree"
    else:
        remove_reason = _release_remove(worktree)
        removed = remove_reason == ""

    out: dict[str, Any] = {
        "run": ns.run,
        "terminal": terminal,
        "worktree": worktree,
        "clean": clean,
        "pushed": pushed,
        "closed": reason == "",
        "reason": reason,
        "removed": removed,
    }
    if not removed:
        out["remove_reason"] = remove_reason
    _emit(out)
    return EXIT_OK if reason == "" else EXIT_NEGATIVE


def _release_remove(worktree: str) -> str:
    """Remove a released lane's worktree when it is merged and clean. Returns "" or why it stayed."""
    if not worktree or not Path(worktree).is_dir():
        return "directory is missing or not a git worktree"
    err = _fetch_origin(worktree)
    if err:
        return f"git fetch origin failed: {err}"
    _, reason = _removal_blocker(worktree, _default_ref(worktree))
    if reason:
        return reason
    return _remove_worktree(worktree)


def cmd_reap(ns: argparse.Namespace) -> int:
    repos_res = run_orca(["repo", "list", "--json"])
    repos = {
        str(r.get("id")): r for r in (repos_res.get("repos") or []) if isinstance(r, dict) and r.get("id")
    }
    wl = run_orca(["worktree", "list", "--json"])
    worktrees = [w for w in (wl.get("worktrees") or []) if isinstance(w, dict)]

    only = os.path.realpath(ns.repo) if ns.repo else ""
    by_repo: dict[str, list[dict[str, Any]]] = {}
    for wt in worktrees:
        by_repo.setdefault(str(wt.get("repoId") or ""), []).append(wt)

    candidates: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    for repo_id, group in by_repo.items():
        repo = repos.get(repo_id) or {}
        repo_path = str(repo.get("path") or "")
        if not repo_path:
            for wt in group:
                skipped.append({"path": str(wt.get("path") or ""), "branch": "", "rule": "repo is not registered in Orca"})
            continue
        if only and os.path.realpath(repo_path) != only:
            continue
        fetched = False
        fetch_err = ""
        default_ref = ""
        for wt in group:
            scanned += 1
            path = str(wt.get("path") or "")
            entry = {"repo": repo_path, "path": path}
            if str(repo.get("kind") or "git") != "git":
                skipped.append({**entry, "rule": "folder workspace"})
                continue
            if wt.get("isMainWorktree") or os.path.realpath(path) == os.path.realpath(repo_path):
                skipped.append({**entry, "rule": "primary checkout"})
                continue
            if not Path(path).is_dir() or not Path(path, ".git").exists():
                skipped.append({**entry, "rule": "directory is missing or not a git worktree"})
                continue
            if not fetched:
                fetched = True
                fetch_err = _fetch_origin(repo_path)
                default_ref = "" if fetch_err else _default_ref(repo_path)
            if fetch_err:
                skipped.append({**entry, "rule": f"git fetch origin failed: {fetch_err}"})
                continue
            branch, blocker = _removal_blocker(path, default_ref)
            if blocker:
                skipped.append({**entry, "branch": branch, "rule": blocker})
                continue
            candidates.append(
                {**entry, "branch": branch, "reason": f"clean, {branch} is on origin, HEAD is merged into {default_ref}"}
            )

    removed: list[dict[str, str]] = []
    if ns.apply:
        for cand in candidates:
            why = _remove_worktree(cand["path"])
            if why:
                skipped.append({"repo": cand["repo"], "path": cand["path"], "branch": cand["branch"], "rule": why})
            else:
                removed.append(cand)

    out: dict[str, Any] = {
        "apply": bool(ns.apply),
        "scanned": scanned,
        "candidates": candidates,
        "skipped": skipped,
    }
    if ns.apply:
        out["removed"] = removed
    if wl.get("truncated"):
        out["warning"] = "orca truncated the worktree list"
    _emit(out)
    return EXIT_OK


def build_parser() -> _NeonArgParser:
    parser = _NeonArgParser(
        prog="neon-run",
        description="Blocking-free CLI to drive one Orca agy lane from any orchestrator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Create an Orca run and start one worker on a new worktree")
    p_start.add_argument("--repo", required=True, help="Path to a git repo registered in Orca")
    p_start.add_argument("--spec", required=True, help="Path to the worker spec file")
    p_start.add_argument("--base", default=DEFAULT_BASE, help=f"Base branch ref (default: {DEFAULT_BASE})")
    p_start.add_argument("--name", default=None, help="Worker/worktree name (default: derived from spec)")
    p_start.add_argument("--no-ground", action="store_true", help="Do not append the kb brief grounding section")
    p_start.add_argument("--model", default=DEFAULT_MODEL, help=f"Model ID (default: {DEFAULT_MODEL})")
    p_start.add_argument("--agent", default=DEFAULT_AGENT, help=f"Agent name (default: {DEFAULT_AGENT})")
    p_start.add_argument("--objective", default=None, help="Run objective text")
    p_start.set_defaults(func=cmd_start)

    p_wait = sub.add_parser("wait", help="Wait up to timeout (max 9m50s) for worker_done, question, or escalation")
    p_wait.add_argument("run", help="Orca run ID")
    p_wait.add_argument(
        "--timeout",
        default=DEFAULT_WAIT_TIMEOUT,
        help=f"Max wait duration, capped at 9m50s (default: {DEFAULT_WAIT_TIMEOUT})",
    )
    p_wait.add_argument(
        "--keep-worker",
        action="store_true",
        help="Leave the worker's terminal open after worker_done (default: close it, keep the worktree)",
    )
    p_wait.set_defaults(func=cmd_wait)

    p_reply = sub.add_parser("reply", help="Answer the worker's open question via its dispatch")
    p_reply.add_argument("run", help="Orca run ID")
    p_reply.add_argument("--text", required=True, help="Reply text to send to the worker dispatch")
    p_reply.set_defaults(func=cmd_reply)

    p_status = sub.add_parser("status", help="Inspect worker state without consuming messages (--peek)")
    p_status.add_argument("run", help="Orca run ID")
    p_status.set_defaults(func=cmd_status)

    p_release = sub.add_parser(
        "release", help="Close the terminal of a worker that will not report; remove its worktree when merged and clean"
    )
    p_release.add_argument("run", help="Orca run ID")
    p_release.add_argument(
        "--unsaved",
        action="store_true",
        help="Close even when the worktree is dirty or its HEAD is on no remote branch",
    )
    p_release.add_argument(
        "--keep-worktree",
        action="store_true",
        help="Do not remove the worktree even when it is clean and merged",
    )
    p_release.set_defaults(func=cmd_release)

    p_reap = sub.add_parser(
        "reap",
        help="Remove Orca worktrees whose branch is pushed and merged and that are clean (dry run unless --apply)",
    )
    p_reap.add_argument("--repo", default=None, help="Limit to the repo at this path")
    p_reap.add_argument("--apply", action="store_true", help="Remove the candidates (default: only list them)")
    p_reap.set_defaults(func=cmd_reap)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        ns = parser.parse_args(argv)
        return int(ns.func(ns))
    except UsageError as exc:
        sys.stderr.write(f"neon-run: usage: {exc}\n")
        return EXIT_USAGE
    except OrcaUnreachableError as exc:
        sys.stderr.write(f"neon-run: orca unreachable: {exc}\n")
        return EXIT_UNREACHABLE
    except OrcaCommandError as exc:
        sys.stderr.write(f"neon-run: error: {exc}\n")
        return EXIT_NEGATIVE


if __name__ == "__main__":
    raise SystemExit(main())
