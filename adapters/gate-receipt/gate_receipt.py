#!/usr/bin/env python3
"""gate-receipt: record that a git tree passed a local gate, so CI can skip rerunning it.

Receipts are keyed by `git rev-parse HEAD^{tree}`, not the commit SHA. A squash merge makes a
new commit with the same tree, so the push to the trunk finds the receipt the lane wrote.

  gate-receipt run   --suite S [--repo R] [--dir D] -- <gate command...>
  gate-receipt write --suite S [--repo R] [--dir D] [--expect-tree T]
  gate-receipt check --suite S [--repo R] [--tree T | --dir D]
  gate-receipt ci    --suite S [--suite S2 ...]        (inside a GitHub Actions step)

JSON on stdout. Exit codes: 0 ok / covered, 1 not covered or gate failed, 2 usage or refused
(dirty tree, tree moved during the gate).

The store is $GATE_RECEIPT_STORE or ~/.cache/gate-receipts/<repo>/<suite>/<tree>.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
TREE_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
SKIP_EVENTS = {"push", "pull_request"}


def store_root() -> Path:
    env = os.environ.get("GATE_RECEIPT_STORE")
    return Path(env) if env else Path.home() / ".cache" / "gate-receipts"


def emit(obj: dict, rc: int) -> int:
    print(json.dumps(obj, sort_keys=True))
    return rc


def git(d: str, *args: str) -> str:
    p = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def repo_name(d: str) -> str:
    """Basename of origin's URL, else of the top-level dir. Matches GITHUB_REPOSITORY's name part."""
    try:
        url = git(d, "remote", "get-url", "origin")
    except RuntimeError:
        url = git(d, "rev-parse", "--show-toplevel")
    name = re.split(r"[/:]", url.rstrip("/"))[-1]
    return name[:-4] if name.endswith(".git") else name


def head_tree(d: str) -> str:
    return git(d, "rev-parse", "HEAD^{tree}")


def dirty(d: str) -> list[str]:
    out = git(d, "status", "--porcelain", "--untracked-files=normal")
    return [l for l in out.splitlines() if l.strip()]


def receipt_path(repo: str, suite: str, tree: str) -> Path:
    for label, v in (("repo", repo), ("suite", suite)):
        if not NAME_RE.match(v):
            raise ValueError(f"bad {label} name: {v!r}")
    if not TREE_RE.match(tree):
        raise ValueError(f"bad tree hash: {tree!r}")
    return store_root() / repo / suite / f"{tree}.json"


def find(repo: str, suite: str, tree: str) -> dict | None:
    p = receipt_path(repo, suite, tree)
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if rec.get("tree") != tree or rec.get("suite") != suite or rec.get("repo") != repo or rec.get("passed") is not True:
        return None
    rec["path"] = str(p)
    return rec


def do_write(d: str, repo: str, suite: str, expect_tree: str | None, cmd: list[str] | None, seconds: float | None) -> tuple[dict, int]:
    left = dirty(d)
    if left:
        return {"ok": False, "error": "dirty tree: commit first, a receipt covers committed trees only",
                "dirty": left[:20]}, 2
    tree = head_tree(d)
    if expect_tree and tree != expect_tree:
        return {"ok": False, "error": "HEAD's tree changed while the gate ran", "tree": tree,
                "expect_tree": expect_tree}, 2
    rec = {
        "repo": repo, "suite": suite, "tree": tree, "passed": True,
        "commit": git(d, "rev-parse", "HEAD"),
        "branch": git(d, "rev-parse", "--abbrev-ref", "HEAD"),
        "written_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "host": socket.gethostname(), "dir": os.path.realpath(d),
    }
    if cmd:
        rec["cmd"] = cmd
    if seconds is not None:
        rec["gate_seconds"] = round(seconds, 1)
    p = receipt_path(repo, suite, tree)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(rec, sort_keys=True) + "\n")
    os.replace(tmp, p)
    rec["path"] = str(p)
    return {"ok": True, **rec}, 0


def cmd_write(a) -> int:
    repo = a.repo or repo_name(a.dir)
    obj, rc = do_write(a.dir, repo, a.suite, a.expect_tree, None, None)
    return emit(obj, rc)


def cmd_run(a) -> int:
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        return emit({"ok": False, "error": "no gate command after --"}, 2)
    repo = a.repo or repo_name(a.dir)
    if dirty(a.dir):
        return emit({"ok": False, "error": "dirty tree before the gate: commit first", "dirty": dirty(a.dir)[:20]}, 2)
    tree = head_tree(a.dir)
    t0 = time.monotonic()
    # The gate's own output goes to stderr so stdout stays one JSON object.
    rc = subprocess.run(cmd, cwd=a.dir, stdout=sys.stderr).returncode
    if rc != 0:
        return emit({"ok": False, "error": "gate failed, no receipt written", "gate_rc": rc,
                     "repo": repo, "suite": a.suite, "tree": tree}, 1)
    obj, wrc = do_write(a.dir, repo, a.suite, tree, cmd, time.monotonic() - t0)
    return emit(obj, wrc)


def cmd_check(a) -> int:
    repo = a.repo or repo_name(a.dir)
    tree = a.tree or head_tree(a.dir)
    rec = find(repo, a.suite, tree)
    if rec:
        return emit({"covered": True, **rec}, 0)
    return emit({"covered": False, "repo": repo, "suite": a.suite, "tree": tree}, 1)


# ---------------------------------------------------------------- CI

def ci_tree(env: dict) -> tuple[str | None, str]:
    """Tree of the commit this workflow run tests, without a checkout."""
    sha = env.get("GITHUB_SHA", "")
    ev_path = env.get("GITHUB_EVENT_PATH")
    if ev_path:
        try:
            ev = json.loads(Path(ev_path).read_text())
            hc = ev.get("head_commit") or {}
            if hc.get("id") == sha and TREE_RE.match(hc.get("tree_id") or ""):
                return hc["tree_id"], "event"
        except (OSError, ValueError):
            pass
    ws = env.get("GITHUB_WORKSPACE")
    if ws and sha:
        try:
            if git(ws, "rev-parse", "HEAD") == sha:
                return head_tree(ws), "workspace"
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            pass
    token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
    repo = env.get("GITHUB_REPOSITORY")
    if not (token and repo and sha):
        return None, "no token, repository or sha to resolve the tree"
    url = f"{env.get('GITHUB_API_URL', 'https://api.github.com')}/repos/{repo}/git/commits/{sha}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tree = json.load(r)["tree"]["sha"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return None, f"api: {type(e).__name__}"
    return (tree, "api") if TREE_RE.match(tree or "") else (None, "api: no tree")


def ci_decide(env: dict, suites: list[str]) -> dict:
    """Decide per suite. Anything uncertain means run: a receipt never hides a change."""
    event = env.get("GITHUB_EVENT_NAME", "")
    repo = (env.get("GITHUB_REPOSITORY") or "").split("/")[-1]
    out = {"event": event, "repo": repo, "suites": {}, "skip": False, "tree": None}
    if event not in SKIP_EVENTS:
        out["reason"] = f"event {event or '?'} always runs"
        for s in suites:
            out["suites"][s] = {"skip": False}
        return out
    tree, how = ci_tree(env)
    out["tree"], out["tree_source"] = tree, how
    for s in suites:
        rec = find(repo, s, tree) if tree and repo else None
        out["suites"][s] = {"skip": bool(rec), **({"receipt": rec["path"], "commit": rec.get("commit")} if rec else {})}
    out["skip"] = bool(suites) and all(v["skip"] for v in out["suites"].values())
    return out


def cmd_ci(a) -> int:
    env = dict(os.environ)
    try:
        res = ci_decide(env, a.suite)
    except Exception as e:
        # Any failure means the heavy jobs run. The step itself never fails the workflow.
        res = {"skip": False, "suites": {s: {"skip": False} for s in a.suite}, "error": f"{type(e).__name__}: {e}"}
    lines = [f"skip={'true' if res['skip'] else 'false'}", f"tree={res.get('tree') or ''}"]
    for s, v in res["suites"].items():
        lines.append(f"skip_{re.sub(r'[^A-Za-z0-9_]', '_', s)}={'true' if v['skip'] else 'false'}")
    gh_out = env.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write("\n".join(lines) + "\n")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            for s, v in res["suites"].items():
                state = f"skipped, local receipt from {v.get('commit', '?')[:10]}" if v["skip"] else "runs"
                f.write(f"- gate receipt `{s}` on tree `{(res.get('tree') or '?')[:10]}`: {state}\n")
    return emit(res, 0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gate-receipt", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd_name", required=True)

    def common(p, tree=False):
        p.add_argument("--suite", required=True)
        p.add_argument("--repo", help="repo name (default: basename of origin's URL)")
        p.add_argument("--dir", default=".", help="checkout to read (default: cwd)")
        if tree:
            p.add_argument("--tree", help="tree hash to check (default: the checkout's HEAD^{tree})")

    p = sub.add_parser("write", help="record that HEAD's tree passed (clean tree required)")
    common(p)
    p.add_argument("--expect-tree", help="refuse if HEAD's tree is no longer this one (capture it before the gate)")
    p.set_defaults(fn=cmd_write)
    p = sub.add_parser("run", help="run the gate command and write a receipt only if it exits 0 on an unchanged tree")
    common(p)
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("check", help="exit 0 when a passing receipt covers the tree")
    common(p, tree=True)
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("ci", help="GitHub Actions step: set skip outputs from receipts")
    p.add_argument("--suite", action="append", required=True)
    p.set_defaults(fn=cmd_ci)

    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        return emit({"ok": False, "error": str(e)}, 2)


if __name__ == "__main__":
    sys.exit(main())
