#!/usr/bin/env python3
"""Fail on a GitHub-hosted runner, or on a self-hosted job a fork's pull request can start.

This repository runs only on self-hosted runners, so every `runs-on` must name
`self-hosted` as a label of its own, with no hosted label and no expression.

A pull request from a fork runs the fork's code. On a self-hosted runner that
code runs on our own machine. Every job with `self-hosted` in `runs-on`, and
every job that calls a reusable workflow with `uses`, must either require the same
repository in its `if:`, or sit in a workflow that no fork can reach. The condition must be the whole `if:` or one of its top-level
`&&` parts. `pull_request_target` with such a job always fails.

usage: check_self_hosted_guard.py [workflow dir]
"""
import re
import sys
from pathlib import Path

import yaml  # a missing PyYAML stops the guard, it never passes

GUARD = "github.event.pull_request.head.repo.full_name == github.repository"
# Passes every other event, so it is only enough where pull_request is the one fork trigger.
UNLESS_PULL_REQUEST = f"github.event_name != 'pull_request' || {GUARD}"
HOSTED = re.compile(r"(ubuntu|windows|macos)-[\w.-]+", re.I)


def workflow(text):
    """(trigger names, {job name: job}) with every scalar left as the string it was written as."""
    doc = yaml.load(text, Loader=yaml.BaseLoader) or {}
    on = doc.get("on") or []
    names = [on] if isinstance(on, str) else on
    return {n.lower() for n in names}, doc.get("jobs") or {}


def labels(runs_on):
    """The exact labels a `runs-on` asks for. A runner group name is not a label."""
    if isinstance(runs_on, dict):
        runs_on = runs_on.get("labels") or []
    return [runs_on] if isinstance(runs_on, str) else list(runs_on or [])


def not_self_hosted(text):
    """Every job that could land on a runner that is not ours."""
    out = []
    for name, job in workflow(text)[1].items():
        if "runs-on" not in job:      # calls a reusable workflow
            continue
        got = labels(job["runs-on"])
        if "self-hosted" not in got or any(HOSTED.fullmatch(l) or "${{" in l for l in got):
            out.append(f"{name}: runs-on is not self-hosted only: {job['runs-on']}")
    return out


def split_top(expr, operator):
    """The parts of expr around `operator`, outside parentheses and quoted strings."""
    parts, depth, quoted, start, i = [], 0, False, 0, 0
    while i < len(expr):
        c = expr[i]
        if c == "'":
            quoted = not quoted
        elif not quoted:
            depth += (c == "(") - (c == ")")
            if depth == 0 and expr.startswith(operator, i):
                parts.append(expr[start:i])
                start = i = i + len(operator)
                continue
        i += 1
    return [p.strip() for p in parts + [expr[start:]]]


def wrapped(expr):
    """True when expr opens with the parenthesis that closes it."""
    depth, quoted = 0, False
    for i, c in enumerate(expr):
        if c == "'":
            quoted = not quoted
        elif not quoted:
            depth += (c == "(") - (c == ")")
            if depth == 0:
                return c == ")" and i == len(expr) - 1
    return False


def bare(expr):
    """expr without `${{ }}` or parentheses that wrap all of it, on one line."""
    expr = " ".join(expr.split())
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    while wrapped(expr):
        expr = expr[1:-1].strip()
    return expr


def requires(condition, accepted):
    """True when the job cannot start unless one of `accepted` holds."""
    expr = bare(condition)
    if expr in accepted:
        return True
    if len(split_top(expr, "||")) > 1:
        return False
    parts = split_top(expr, "&&")
    return len(parts) > 1 and any(requires(p, accepted) for p in parts)


def problems(text):
    triggers, jobs = workflow(text)
    on_target = "pull_request_target" in triggers
    reachable = {t for t in triggers if t.startswith("pull_request") or t in ("issue_comment", "workflow_run")}
    accepted = {GUARD, UNLESS_PULL_REQUEST} if reachable == {"pull_request"} else {GUARD}
    out = []
    for name, job in jobs.items():
        if "uses" not in job and "self-hosted" not in labels(job.get("runs-on")):
            continue
        if on_target:
            out.append(f"{name}: self-hosted job in a pull_request_target workflow")
        elif reachable and not requires(job.get("if", ""), accepted):
            out.append(f"{name}: self-hosted job has no same-repo condition")
    return out


def main(argv):
    root = Path(argv[1] if len(argv) > 1 else ".github/workflows")
    files = sorted(root.glob("*.y*ml"))
    if not files:
        print(f"no workflow files in {root}")
        return 1
    bad = [f"{p.name}: {m}" for p in files for check in (not_self_hosted, problems)
           for m in check(p.read_text(encoding="utf-8"))]
    for b in bad:
        print(b)
    if bad:
        print("Use runs-on: [self-hosted, linux, nervous-bus] and add to the job: "
              f"if: github.event_name != 'pull_request' || {GUARD}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
