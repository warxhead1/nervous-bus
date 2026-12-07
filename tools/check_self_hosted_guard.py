#!/usr/bin/env python3
"""Fail on a GitHub-hosted runner, or on a self-hosted job a fork's pull request can start.

This repository runs only on self-hosted runners, so every `runs-on` must name
`self-hosted` literally, with no hosted label and no expression.

A pull request from a fork runs the fork's code. On a self-hosted runner that
code runs on our own machine. Every job with `self-hosted` in `runs-on` must
either carry the same-repo condition in its `if:`, or sit in a workflow with no
pull_request trigger. `pull_request_target` with a self-hosted job always fails.

usage: check_self_hosted_guard.py [workflow dir]
"""
import re
import sys
from pathlib import Path

GUARD = "github.event.pull_request.head.repo.full_name == github.repository"
JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
RUNS_ON = re.compile(r"^(\s*)runs-on:(.*)$")
HOSTED = re.compile(r"\b(ubuntu|windows|macos)-[\w.]+", re.I)


def runs_on(text):
    """(line number, value) of every `runs-on`, whether written inline or on the lines below."""
    lines = [re.sub(r"(^|\s)#.*", "", l).rstrip() for l in text.splitlines()]
    for i, line in enumerate(lines):
        if not (m := RUNS_ON.match(line)):
            continue
        indent, value = len(m.group(1)), [m.group(2).strip()]
        for more in lines[i + 1:]:
            depth = len(more) - len(more.lstrip())
            if more and not (depth > indent or (depth == indent and more.lstrip().startswith("- "))):
                break
            value.append(more.strip())
        yield i + 1, " ".join(v for v in value if v)


def not_self_hosted(text):
    """Every `runs-on` that could put a job on a runner that is not ours."""
    return [f"line {n}: runs-on is not self-hosted only: {value}" for n, value in runs_on(text)
            if "self-hosted" not in value or HOSTED.search(value) or "${{" in value]


def problems(text):
    lines = text.splitlines()
    head = "\n".join(l for l in lines if not l.startswith(" "))
    in_jobs, job, body, jobs = False, None, [], {}
    for l in lines:
        if re.match(r"^jobs:\s*$", l):
            in_jobs = True
            continue
        if in_jobs and (m := JOB.match(l)):
            job, body = m.group(1), []
            jobs[job] = body
        elif in_jobs and job:
            body.append(l)
    triggers = text.split("\njobs:")[0]
    on_pr = bool(re.search(r"^\s*pull_request:|^on:.*pull_request|^\s*-\s*pull_request\b", triggers, re.M))
    on_target = "pull_request_target" in triggers
    out = []
    for name, body in jobs.items():
        b = "\n".join(body)
        if not any("self-hosted" in value for _, value in runs_on(b)):
            continue
        if on_target:
            out.append(f"{name}: self-hosted job in a pull_request_target workflow")
        elif on_pr and GUARD not in b:
            out.append(f"{name}: self-hosted job has no same-repo condition")
    return out


def main(argv):
    root = Path(argv[1] if len(argv) > 1 else ".github/workflows")
    bad = [f"{p.name}: {m}" for p in sorted(root.glob("*.y*ml")) for check in (not_self_hosted, problems)
           for m in check(p.read_text(encoding="utf-8"))]
    for b in bad:
        print(b)
    if bad:
        print("Use runs-on: [self-hosted, linux, nervous-bus] and add to the job: "
              f"if: github.event_name != 'pull_request' || {GUARD}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
