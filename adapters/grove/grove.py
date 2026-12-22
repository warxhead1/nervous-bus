#!/usr/bin/env python3
"""grove: what the branches of one repository should know about each other, and what the trunk should take from them.

  grove near   [--text] [--hook]     For a branch: who works beside it, on which of the same files, and which faults are known.
  grove up     --kind K --area A --say "one sentence" --evidence E [--fix F] [--cost-min N] [--same les_x]
                                     A branch hands something to the trunk. K: fault, helped, hurt, tool.
  grove trunk  [--hours 12] [--text] For the trunk: open notes, faults that several branches hit, the longest waits,
                                     tools written more than once, and branches to prune.
  grove settle les_x --by "commit or rule"
                                     The trunk took it in. `near` then tells the branches that do not have it yet.

Every command prints one JSON object, or short lines with --text. A branch is a git worktree, whoever works in it, so
nothing has to register. Waits, repeated faults and repeated tools come from the Claude Code transcripts of the repository
and its worktrees. Codex and Neon branches show their files and notes, not their waits.

The trunk is `git config grove.trunk`, else origin's default branch. Notes are agent.lesson.v2 lines in the store of the
`lessons` tool. Exit codes: 0 ok, 2 bad input.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "lessons"), str(HERE.parent / "reflex-recorder")]
import lessons  # noqa: E402

KINDS = ("fault", "helped", "hurt", "tool")
ACTIVE_S = 3 * 3600            # a worktree with no change for longer is not a neighbour
PRUNE_IDLE_S = 2 * 3600        # merged and clean for this long: remove it
STALE_S = 24 * 3600            # unmerged and untouched for this long: finish it or drop it
MIN_WAIT_S = 60                # a shorter wait is not worth a line
MIN_REPEATS = 2                # branches that must hit a fault before it counts as shared
MIN_TOOL_REPEATS = 3
ROWS = 12                      # lines per list in the text form of `trunk`
NAMES = 4                      # names per line in the text form
FRESH_S = 300                  # a hook reads the last look at the branches, and an older one starts a new look behind it
SAYS_LITTLE = re.compile(r"^(?:\w*(?:Error|Exception)\W*|error\W*|No such file or directory)$")


def git(cwd, *args) -> str:
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip("\n") if r.returncode == 0 else ""


# ---- the branches, read from git

def trunk_ref(repo) -> str:
    return git(repo, "config", "grove.trunk") or git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "main"


def project_of(repo) -> str:
    """The repository's name. All of its worktrees give the same one."""
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir") or repo)
    return git(repo, "config", "grove.project") or (common.parent.name if common.name == ".git" else common.name.removesuffix(".git"))


def worktrees(repo) -> dict[Path, bool]:
    """The folder of each worktree, and whether it is locked: `git worktree lock` keeps one out of the prune list."""
    out, path = {}, None
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line[9:])
            if path.is_dir():
                out[path] = False
        elif line.startswith("locked") and path in out:
            out[path] = True
    return out


def branch(path: Path, trunk: str, now: float, locked=False) -> dict:
    head = git(path, "log", "-1", "--format=%h%x00%ct%x00%s").split("\0")
    if len(head) < 3:
        return {}
    # A file that is gone here and gone on the trunk too is no unsaved work. Such files made 53 branches of one repository
    # look unsaved, so nobody dared to prune them.
    dirty = [l[3:].split(" -> ")[-1].strip('"') for l in git(path, "status", "--porcelain", "--untracked-files=normal").splitlines()
             if l[:2] != " D" or git(path, "cat-file", "-t", f"{trunk}:{l[3:]}")]
    base = git(path, "merge-base", "HEAD", trunk)
    ahead = int(git(path, "rev-list", "--count", f"{trunk}..HEAD") or 0)
    changed = set(git(path, "diff", "--name-only", base, "HEAD").splitlines()) if base and ahead else set()
    touched = float(head[1])
    for f in dirty:
        try:
            touched = max(touched, (path / f).stat().st_mtime)
        except OSError:
            pass
    return {"name": path.name, "path": str(path), "branch": git(path, "symbolic-ref", "--short", "-q", "HEAD") or "detached",
            "head": head[0], "subject": head[2][:100], "ahead": ahead, "behind": int(git(path, "rev-list", "--count", f"HEAD..{trunk}") or 0),
            "locked": locked, "dirty": len(dirty), "touched": touched, "idle_h": round(max(now - touched, 0) / 3600, 1), "files": sorted(changed | set(dirty))}


def branches(repo, trunk, now) -> list[dict]:
    with cf.ThreadPoolExecutor(8) as pool:
        return [b for b in pool.map(lambda i: branch(i[0], trunk, now, i[1]), worktrees(repo).items()) if b]


def snapshot(repo) -> Path:
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache / "nervous-bus" / "grove" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', project_of(repo))}.json"


def look(repo, trunk, now, quick=False) -> list[dict]:
    """The branches now. `quick` takes the last look from disk, and starts a new one behind it when that is old."""
    path = snapshot(repo)
    if quick:
        try:
            age = now - path.stat().st_mtime
            seen = json.loads(path.read_text())
        except (OSError, ValueError):
            age, seen = FRESH_S + 1, []
        if age > FRESH_S:
            subprocess.Popen([sys.executable, __file__, "--repo", str(repo), "near"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return [dict(b, idle_h=round(max(now - b["touched"], 0) / 3600, 1)) for b in seen]
    seen = branches(repo, trunk, now)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_suffix(f".{os.getpid()}")
    new.write_text(json.dumps(seen))
    new.replace(path)
    return seen


# ---- the notes

def notes(project) -> tuple[list[dict], list[dict]]:
    """(open notes, settled ones), newest first. A note that says `same` counts for the one it names."""
    rows = [d for d in lessons.load(lessons.store_path()) if d.get("project") == project and d.get("kind")]
    by = {d["lesson_id"]: dict(d, branches=[d.get("branch") or "?"]) for d in rows if not d.get("same") and not d.get("settles")}
    for d in rows:
        first = by.get(d.get("same") or d.get("settles") or "")
        if first and d.get("same"):
            first["branches"] = sorted({*first["branches"], d.get("branch") or "?"})
            first["cost_min"] = first.get("cost_min", 0) + d.get("cost_min", 0)
        elif first:
            first["settled_by"], first["settled_at"] = d["rule"], d["ts"]
    rank = sorted(by.values(), key=lambda d: d["ts"], reverse=True)
    return [d for d in rank if "settled_by" not in d], [d for d in rank if "settled_by" in d]


def brief(d: dict) -> dict:
    keep = ("lesson_id", "kind", "area", "lesson", "evidence", "rule", "branches", "cost_min", "settled_by", "settled_at")
    return {k: d[k] for k in keep if d.get(k)}


def write(repo, a, **extra) -> dict:
    a.project, a.supersedes = project_of(repo), ""
    a.lesson, a.rule = getattr(a, "say", "") or a.lesson, getattr(a, "fix", None) or getattr(a, "rule", "") or ""
    problem = lessons.validate(a)
    if problem:
        raise ValueError(problem.replace("--lesson", "--say").replace("--rule", "--fix"))
    rec = {**lessons.make_record(a), "v": 2, **{k: v for k, v in extra.items() if v}}
    path = lessons.store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    ok, err = lessons.publish(lessons.find_nervous(None), rec, "agent.lesson.v2")
    if not ok:
        print(f"grove: stored, publish failed: {err}", file=sys.stderr)
    return rec


# ---- what the transcripts show

ERROR = re.compile(r"^(?:.*?\b)?((?:error(?:\[E\d+\])?|fatal|[A-Z]\w*Error|panicked at|BLOCKED|refused|Permission denied|No such file)\b.*)$", re.M)
SCRIPT = re.compile(r"(?:>|\btee)\s*[\"']?(?:\$\{?\w+\}?/|/|\.{0,2}/)?[\w./${}-]*?([\w-]+\.(?:py|sh|js|cjs|mjs))[\"']?\s*<<")
WAITS_FOR = (("card", re.compile(r"gpu|board|bench|lookdev|room on the card|vulkan|\.png|frames?\b", re.I)),
             ("build", re.compile(r"cargo|rustc|build|compil|finished|waiting for a turn|npm|gradle|\bgo\b", re.I)),
             ("tests", re.compile(r"pytest|test result|passed|\btests?\b", re.I)))


def signature(line: str) -> str:
    """An error line without what differs between two branches: paths, numbers, hashes and quoted names."""
    line = re.sub(r"^error: \[command hook \d+\]: ", "", line.strip())
    line = re.sub(r"/[\w./@+-]+", "<path>", line)
    line = re.sub(r"\b[0-9a-f]{7,40}\b|\d+", "#", line)
    return re.sub(r"\s+", " ", line)[:140]


def cause(step) -> str:
    text = step.command + "\n" + step.output[-1500:]
    return next((name for name, pattern in WAITS_FOR if pattern.search(text)), "other")


def read_transcript(job) -> dict | None:
    path, since = job
    from run_time import _union
    from transcript_steps import is_poll_wait, parse_transcript
    steps = [s for s in parse_transcript(path, since=since) if s.t0 >= since]
    if len(steps) < 3:
        return None
    end = lambda s: s.t1 if s.t1 is not None else s.t0
    lo, hi = min(s.t0 for s in steps), max(map(end, steps))
    waits = [s for s in steps if s.duration >= MIN_WAIT_S and (s.tool in ("Monitor", "TaskOutput") or is_poll_wait(s.command))]
    by_cause = collections.Counter()
    for s in waits:
        by_cause[cause(s)] += s.duration
    faults, tools = {}, set()
    for s in steps:
        if s.is_error:
            m = ERROR.search(s.output)
            if m and not SAYS_LITTLE.match(signature(m[1])):
                faults.setdefault(signature(m[1]), m[1].strip()[:200])
        tools |= set(SCRIPT.findall(s.command))
        if s.tool == "Write" and re.search(r"\.(py|sh|js|cjs|mjs)$", s.file_path):
            tools.add(Path(s.file_path).name)
    cwd = title = ""
    with open(path, errors="replace") as f:
        for line in f:
            m = re.search(r'"cwd":\s*"([^"]+)"', line)
            if m:
                cwd = m[1]
                break
    meta = Path(path).with_suffix(".meta.json")
    try:
        title = json.loads(meta.read_text()).get("description") or ""
    except (OSError, ValueError, AttributeError):
        pass
    return {"lane": title or Path(cwd).name or Path(path).stem, "id": Path(path).stem[:20], "minutes": round((hi - lo) / 60),
            "wait_min": round(_union([(s.t0, end(s)) for s in waits]) / 60), "waited_for": {k: round(v / 60) for k, v in by_cause.most_common()},
            "longest": [{"min": round(s.duration / 60, 1), "for": cause(s), "cmd": " ".join(s.command.split())[:160]}
                        for s in sorted(waits, key=lambda s: -s.duration)[:3]],
            "faults": faults, "tools": sorted({re.sub(r"\d+(?=\.)", "#", t) for t in tools})}


def transcripts(repo, since) -> list[tuple[str, float]]:
    root = Path(os.environ.get("GROVE_TRANSCRIPTS") or Path.home() / ".claude" / "projects")
    out = []
    for name in {re.sub(r"[^A-Za-z0-9]", "-", str(p)) for p in worktrees(repo)}:
        for path in (root / name).glob("**/*.jsonl"):
            try:
                if path.stat().st_mtime >= since:
                    out.append((str(path), since))
            except OSError:
                pass
    return out


def lanes(repo, since) -> list[dict]:
    jobs = transcripts(repo, since)
    if not jobs:
        return []
    with cf.ProcessPoolExecutor(min(6, len(jobs))) as pool:
        return [r for r in pool.map(read_transcript, jobs, chunksize=4) if r]


# ---- the commands

def cmd_near(a, quick=False) -> dict:
    now, trunk = time.time(), trunk_ref(a.repo)
    top = git(a.repo, "rev-parse", "--show-toplevel")
    all_ = look(a.repo, trunk, now, quick)
    me = (branch(Path(top), trunk, now) if quick else next((b for b in all_ if b["path"] == top), None)) or {"name": Path(top).name, "files": [], "behind": 0}
    mine = set(me["files"])
    beside = [dict({k: b[k] for k in ("name", "branch", "subject", "idle_h", "ahead", "dirty")}, same_files=sorted(mine & set(b["files"])))
              for b in all_ if b["path"] != top and b["idle_h"] * 3600 < ACTIVE_S and (b["ahead"] or b["dirty"])]
    beside.sort(key=lambda b: (-len(b["same_files"]), b["idle_h"]))
    open_, settled = notes(project_of(a.repo))
    ago = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days * 86400))
    def lacks(d):
        """A fix in this repository matters to a branch until the branch holds its commit. A rule, or a fix in another
        repository, is live for everyone at once, so it is told for one day."""
        sha = re.search(r"\b[0-9a-f]{7,40}\b", d["settled_by"])
        if not sha or not git(a.repo, "cat-file", "-t", sha[0]):
            return d["settled_at"] >= ago(1)
        return subprocess.run(["git", "-C", str(a.repo), "merge-base", "--is-ancestor", sha[0], "HEAD"], capture_output=True).returncode != 0
    return {"project": project_of(a.repo), "trunk": trunk, "me": me["name"], "behind": me["behind"], "beside": beside,
            "known": [brief(d) for d in open_ if d["kind"] in ("fault", "hurt")], "use": [brief(d) for d in open_ if d["kind"] in ("helped", "tool")],
            "settled": [brief(d) for d in settled if d["settled_at"] >= ago(7) and lacks(d)][:8]}


def text_near(d) -> str:
    out = [f"Branches beside you in {d['project']} ({len(d['beside'])} active, trunk {d['trunk']}, you are {d['behind']} commits behind):"] if d["beside"] else []
    for b in [b for b in d["beside"] if b["same_files"]][:NAMES]:
        out.append(f"- {b['name']} also changes {', '.join(b['same_files'][:NAMES])}")
    rest = [f"{b['name']} ({b['subject'][:50]})" for b in d["beside"] if not b["same_files"]][:NAMES]
    if rest:
        out.append("- elsewhere: " + "; ".join(rest))
    for head, rows in (("Known faults, do not diagnose them again", d["known"]), ("Ready to use", d["use"]), ("Fixed, merge the trunk where a commit of it is named", d["settled"])):
        if rows:
            out.append(head + ":")
            out += [f"- {r['lesson_id']} {r['area']}: {r['lesson']}" + (f" Fix: {r.get('settled_by') or r.get('rule')}" if r.get("settled_by") or r.get("rule") else "") for r in rows[:5]]
    if out:
        out.append("Hit something another branch could hit too? `grove up` once, and go on with your own work.")
    return "\n".join(out)


def cmd_up(a) -> dict:
    top = git(a.repo, "rev-parse", "--show-toplevel")
    if a.same and not any(d.get("lesson_id") == a.same for d in lessons.load(lessons.store_path())):
        raise ValueError(f"--same {a.same} is not in the store")
    return write(a.repo, a, kind=a.kind, branch=Path(top).name[:100], cost_min=a.cost_min, same=a.same)


def cmd_settle(a) -> dict:
    first = next((d for d in lessons.load(lessons.store_path()) if d.get("lesson_id") == a.id), None)
    if not first:
        raise ValueError(f"{a.id} is not in the store")
    a.area, a.lesson, a.evidence, a.rule = first["area"], first["lesson"], first["evidence"], a.by
    return write(a.repo, a, kind=first.get("kind") or "fault", settles=a.id)


def cmd_trunk(a) -> dict:
    now, trunk = time.time(), trunk_ref(a.repo)
    all_ = look(a.repo, trunk, now)
    ran = lanes(a.repo, now - a.hours * 3600)
    open_, _ = notes(project_of(a.repo))
    faults, tools = collections.defaultdict(dict), collections.defaultdict(set)
    for lane in ran:
        for sig, line in lane.pop("faults").items():
            faults[sig][lane["lane"]] = line
        for t in lane.pop("tools"):
            tools[t].add(lane["lane"])
    waited = collections.Counter()
    for lane in ran:
        waited.update(lane["waited_for"])
    main = str(next(iter(worktrees(a.repo))))
    files = collections.defaultdict(list)
    for b in all_:
        if b["ahead"] and b["idle_h"] * 3600 < STALE_S:
            for f in b["files"]:
                files[f].append(b["name"])
    slim = lambda b: {k: b[k] for k in ("name", "branch", "ahead", "dirty", "idle_h", "subject")}
    return {"project": project_of(a.repo), "trunk": trunk, "hours": a.hours,
            "notes": [brief(d) for d in sorted(open_, key=lambda d: (-len(d["branches"]), -d.get("cost_min", 0)))],
            "shared_faults": sorted(({"line": next(iter(w.values())), "branches": sorted(w)} for w in faults.values() if len(w) >= MIN_REPEATS),
                                    key=lambda f: -len(f["branches"]))[:15],
            "waits": {"lanes": len(ran), "lane_min": sum(l["minutes"] for l in ran), "wait_min": sum(l["wait_min"] for l in ran), "for": dict(waited.most_common()),
                      "worst": sorted(ran, key=lambda l: -l["wait_min"])[:8]},
            "same_tool": sorted(({"file": t, "branches": sorted(w)} for t, w in tools.items() if len(w) >= MIN_TOOL_REPEATS), key=lambda t: -len(t["branches"]))[:12],
            "same_files": {f: n for f, n in sorted(files.items(), key=lambda i: -len(i[1])) if len(n) > 1},
            "prune": [slim(b) for b in all_ if b["path"] != main and not b["locked"] and not b["ahead"] and not b["dirty"] and b["idle_h"] * 3600 > PRUNE_IDLE_S],
            "decide": [slim(b) for b in all_ if b["path"] != main and not b["locked"] and (b["ahead"] or b["dirty"]) and b["idle_h"] * 3600 > STALE_S]}


def text_trunk(d) -> str:
    w, out = d["waits"], []
    if w["lanes"]:
        share = round(100 * w["wait_min"] / max(w["lane_min"], 1))
        out.append(f"{w['lanes']} lanes ran {w['lane_min']} min in {d['hours']} h and waited {w['wait_min']} min ({share}%): "
                   + ", ".join(f"{k} {v}" for k, v in w["for"].items()))
        out += [f"- {l['lane']}: waited {l['wait_min']} of {l['minutes']} min" + (f", longest {l['longest'][0]['min']} min for {l['longest'][0]['for']}" if l["longest"] else "") for l in w["worst"] if l["wait_min"]]
    for head, rows in (
            ("Notes from the branches", [f"{n['lesson_id']} {n['kind']} {n['area']} ({len(n['branches'])} branches, {n.get('cost_min', 0)} min): {n['lesson']}" for n in d["notes"]]),
            ("Hit by several branches", [f"{len(f['branches'])}x {f['line'][:150]}" for f in d["shared_faults"]]),
            ("Written more than once", [f"{t['file']} in {len(t['branches'])} lanes" for t in d["same_tool"]]),
            ("Changed in two open branches", [f"{f}: {', '.join(n[:NAMES])}" for f, n in list(d["same_files"].items())[:10]]),
            ("Prune: merged, clean, idle", [f"{b['name']} ({b['idle_h']} h)" for b in d["prune"]]),
            ("Finish or drop: unmerged, idle over a day", [f"{b['name']} ({b['ahead']} commits, {b['dirty']} dirty): {b['subject']}" for b in d["decide"]])):
        if rows:
            out += [head + ":", *("- " + r for r in rows[:ROWS]), *([f"- and {len(rows) - ROWS} more"] if len(rows) > ROWS else [])]
    return "\n".join(out)


def hook(a) -> int:
    """SessionStart and SubagentStart: the text of `near` as context. A failure or an empty list prints nothing."""
    if os.environ.get("GROVE_HOOK_DISABLE") == "1":
        return 0
    try:
        event = json.load(sys.stdin)
        a.repo = event.get("cwd") or "."
        # Only a repository that named its trunk takes part.
        if not git(a.repo, "config", "grove.trunk"):
            return 0
        said = text_near(cmd_near(a, quick=True))
        if said:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event.get("hook_event_name", "SessionStart"), "additionalContext": "[grove] " + said}}))
    except Exception:  # a hook never stops a session
        pass
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="grove", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".")
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("near")
    n.add_argument("--text", action="store_true")
    n.add_argument("--hook", action="store_true")
    u = sub.add_parser("up")
    u.add_argument("--kind", choices=KINDS, required=True)
    for name in ("--area", "--say", "--evidence"):
        u.add_argument(name, required=True)
    u.add_argument("--fix", default="")
    u.add_argument("--cost-min", type=int, default=0)
    u.add_argument("--same", default="")
    t = sub.add_parser("trunk")
    t.add_argument("--hours", type=float, default=12)
    t.add_argument("--text", action="store_true")
    s = sub.add_parser("settle")
    s.add_argument("id")
    s.add_argument("--by", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "near" and a.hook:
        return hook(a)
    if not git(a.repo, "rev-parse", "--show-toplevel"):
        print("grove: not in a git checkout", file=sys.stderr)
        return 2
    try:
        out = {"near": cmd_near, "up": cmd_up, "trunk": cmd_trunk, "settle": cmd_settle}[a.cmd](a)
    except ValueError as e:
        print(f"grove: {e}", file=sys.stderr)
        return 2
    text = {"near": text_near, "trunk": text_trunk}.get(a.cmd) if getattr(a, "text", False) else None
    print(text(out) if text else json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
