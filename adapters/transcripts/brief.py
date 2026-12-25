"""brief — what one agent session did, and where it left off.

  transcripts brief [TARGET] [--since 30m|19:00] [--show LIST[,LIST]] [--json] [--list]

TARGET is a session file, a session id (or its start), a folder, the name of a workspace, or an
Orca dispatch (ctx_...). Without one it is the current folder. The newest session there is
read, and the others are named. Claude Code, Codex and Antigravity are recognised by content.

--show prints one list in full instead of the overview:
  prompts says thoughts commands failures checks files mails plan story

Everything is counted from the record or from git. The program calls no model.
"""
from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime as dt
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from model import env_path, home, unique  # noqa: E402
from timeline import Event, Timeline, detect, read, redact, strip_dispatch  # noqa: E402

LIVE_S = 180                 # an open turn that wrote this recently is running
SHOWS = ("prompts", "says", "thoughts", "commands", "failures", "checks", "files", "mails", "plan", "story")


# ---------------------------------------------------------------- find the session

def _ro(path: str):
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def codex_home() -> str:
    return env_path("CODEX_HOME", home(), ".codex")


def agy_home() -> str:
    return env_path("ANTIGRAVITY_CLI_HOME", home(), ".gemini", "antigravity-cli")


def claude_projects() -> str:
    return os.path.join(env_path("CLAUDE_CONFIG_DIR", home(), ".claude"), "projects")


def _found(agent: str, path: str, cwd: str) -> dict:
    mt = max((os.path.getmtime(p) for p in (path, path + "-wal") if os.path.exists(p)), default=0.0)
    return {"agent": agent, "path": os.path.realpath(path), "cwd": cwd, "mtime": mt}


def in_folder(match) -> list[dict]:
    """Sessions whose working folder satisfies match(cwd), newest first."""
    out, seen = [], set()
    # Orca keeps one CODEX_HOME per account, each with its own index over the same session files.
    # CODEX_HOME may name one of them, so the default home is always read too.
    homes = [codex_home(), os.path.join(home(), ".codex")] + glob.glob(os.path.join(home(), ".config", "orca", "codex-accounts", "*", "home"))
    for db in unique([p for h in homes for p in glob.glob(os.path.join(h, "state_*.sqlite"))]):
        con = _ro(db)
        try:
            rows = con.execute("select rollout_path, cwd from threads").fetchall()
        except sqlite3.Error:                        # an index of another version
            rows = []
        con.close()
        for path, cwd in rows:
            if match(cwd) and os.path.isfile(path) and os.path.realpath(path) not in seen:
                seen.add(os.path.realpath(path))
                out.append(_found("codex", path, cwd))
    db = os.path.join(agy_home(), "conversation_summaries.db")
    if os.path.isfile(db):
        con = _ro(db)
        for cid, uris in con.execute("select conversation_id, workspace_uris from conversation_summaries"):
            try:
                cwds = [u.removeprefix("file://") for u in json.loads(uris or "[]")]
            except ValueError:
                continue
            path = os.path.join(agy_home(), "conversations", cid + ".db")
            hit = next((c for c in cwds if match(c)), None)
            if hit and os.path.isfile(path):
                out.append(_found("agy", path, hit))
        con.close()
    for d in glob.glob(os.path.join(claude_projects(), "*")):
        files = glob.glob(os.path.join(d, "*.jsonl"))
        if files and match(cwd := _claude_cwd(max(files, key=os.path.getmtime), os.path.basename(d), match)):
            out += [_found("claude", f, cwd) for f in files]
    return sorted(out, key=lambda r: -r["mtime"])


def _claude_cwd(path: str, slug: str, match) -> str:
    # The folder name replaces every sign with "-", so a cheap test on it comes first.
    want = getattr(match, "slug", "")
    if want and want not in slug:
        return ""
    with open(path, errors="replace") as f:
        for _, line in zip(range(80), f):
            m = re.search(r'"cwd":\s*"([^"]+)"', line)
            if m:
                return m.group(1)
    return ""


def _folder_match(folder: str):
    folder = os.path.realpath(folder)

    def match(cwd: str) -> bool:
        return bool(cwd) and (cwd == folder or os.path.realpath(cwd) == folder)
    match.slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.basename(folder))
    return match


def _name_match(name: str):
    def match(cwd: str) -> bool:
        return os.path.basename((cwd or "").rstrip("/")) == name
    match.slug = re.sub(r"[^A-Za-z0-9]", "-", name)
    return match


def by_id(sid: str) -> list[dict]:
    pats = {"codex": os.path.join(codex_home(), "*sessions", "**", f"rollout-*{sid}*.jsonl"),
            "agy": os.path.join(agy_home(), "conversations", f"{sid}*.db"),
            "claude": os.path.join(claude_projects(), "**", f"{sid}*.jsonl")}
    out = [_found(a, p, "") for a, pat in pats.items() for p in glob.glob(pat, recursive=True)]
    return sorted(out, key=lambda r: -r["mtime"])


def orca(*args: str) -> dict:
    exe = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca-ide")
    if not exe:
        raise SystemExit("an Orca dispatch needs the orca-ide command")
    r = subprocess.run([exe, *args, "--json"], capture_output=True, text=True, timeout=30)
    try:
        return json.loads(r.stdout).get("result") or {}
    except ValueError:
        raise SystemExit(f"Orca did not answer for {args[-1]}: {(r.stderr or r.stdout)[:200]}")


def _names(path: str, needles: list[str]) -> bool:
    """Is one of the texts in the first part of the session (its dispatch)?"""
    with open(path, "rb") as f:
        head = f.read(3_000_000)
    return any(n.encode() in head for n in needles)


def resolve(target: str | None) -> list[dict]:
    t = target or os.getcwd()
    if os.path.isfile(t):
        return [_found(detect(t), os.path.abspath(t), "")]
    if t.startswith("ctx_"):
        w = orca("orchestration", "worker-show", "--dispatch", t)
        folder = (w.get("workspace") or "").rpartition("::")[2]
        if not folder:
            raise SystemExit(f"Orca names no folder for {t}")
        rows = in_folder(_folder_match(folder))
        own = [r for r in rows if _names(r["path"], [t, w.get("taskId") or t])]
        return own + [r for r in rows if r not in own]
    if os.path.isdir(t):
        return in_folder(_folder_match(t))
    if re.fullmatch(r"(?:agent-)?[0-9a-f][0-9a-f-]{5,}", t) and (rows := by_id(t)):
        return rows
    return in_folder(_name_match(t))


# ---------------------------------------------------------------- read commands

_FILE_NAME = re.compile(r"(?=.*[A-Za-z])[\w.+@%,~/-]*(?:/[\w.+@%,~-]+|\.[A-Za-z]\w{0,9})")
_ASSIGN = re.compile(r"\s*(?:export\s+)?([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|]*)")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?^\s*\2\s*$", re.S | re.M)
_SKIP = {"break", "continue", "exit", "return", "wait", "cd", "set", "export", "source", ".", "echo", "printf", "true", "sleep", "mkdir", "for", "do", "done", "if", "then",
         "fi", "else", "while", "{", "}", "(", ")", "trap", "local", "read", "wait", "test", "[", "[[", "exit", "umask", "ulimit", "case", "esac"}
_WRAP = {"timeout", "nice", "env", "time", "nohup", "setsid", "command", "exec", "sudo", "stdbuf", "ionice", "xargs", "uv", "npx"}
_SUBCMD = {"git", "cargo", "npm", "pnpm", "yarn", "go", "docker", "systemctl", "gh", "make", "grove", "bd", "kb"}
_CHECK = re.compile(r"\bcargo\s+(?:\+\S+\s+)?(?:nextest|test|check|clippy|build)\b|\bpytest\b|\bunittest\b|\bnode\s+--test\b|"
                    r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:test|check|lint|build|typecheck)\b|\bvitest\b|\bplaywright\s+test\b|"
                    r"\bgo\s+(?:test|vet|build)\b|\btsc\b|\bmypy\b|\bruff\b|\bpyflakes\b|\bmake\s+(?:test|check|lint)\S*|"
                    r"^\s*(?:\w+=\S+\s+)*(?:(?:bash|sh|python3?)\s+)?(?:\S*/)?scripts/(?:wave-test|land\.sh|gate|check)\S*|\bctest\b|\bgradlew?\s+\S*(?:[Tt]est|[Bb]uild|assemble)\S*")
_BAD_OUT = re.compile(r"^test result: FAILED|^error(?:\[E\d+\])?:|\bpanicked at\b|^FAILED\b|^=+ .*\b\d+ (?:failed|error)|"
                      r"^\s*[✖✗] |^# fail [1-9]|^FAIL\b|^npm ERR!|could not compile", re.M)
_SUM_OUT = re.compile(r"^(?:test result:.*|=+ .*(?:passed|failed|error).*|error(?:\[E\d+\])?:.*|# (?:pass|fail) \d+|\s*Tests?:? .*|"
                      r"ok\s+\S+.*|FAIL.*|.*\b\d+ passed\b.*|.*could not compile.*)$", re.M)
_NO_MATCH = {"rg", "grep", "diff", "cmp", "pgrep", "git diff", "git grep", "git merge-base"}


def bare(cmd: str) -> str:
    """The command without the text of its here-documents."""
    return _HEREDOC.sub("\n", cmd)


def program(cmd: str) -> str:
    """The first program in a shell text that does something: 'cargo test', 'python3 build.py'."""
    for seg in re.split(r"&&|\|\||[;\n|]", bare(cmd)):
        words = seg.strip().split()
        while words:
            w = words[0].strip("\"'(){}")
            if re.match(r"^[A-Za-z_]\w*=", w) or w in _WRAP or re.fullmatch(r"-\S*|[\d.]+[smh]?", w):
                words = words[1:]
                continue
            break
        if not words or not w or w in _SKIP or w.startswith(("#", "$(", "<")):
            continue
        name = os.path.basename(w)
        rest = [x for x in words[1:] if not x.startswith("-")]
        if name in _SUBCMD and rest:
            if name == "git" and words[1:2] == ["-C"]:
                rest = rest[1:]
            return f"{name} {rest[0]}" if rest else name
        if re.fullmatch(r"python[\d.]*|node|bash|sh|zsh", name):
            script = next((x for x in rest if re.search(r"\.(?:py|mjs|js|sh|ts)$|/", x)), None)
            return f"{name} {os.path.basename(script.strip(chr(34)))}" if script else name
        return name
    return "shell"


def checks_in(cmd: str) -> list[str]:
    out = []
    for seg in re.split(r"&&|\|\||[;\n|]", bare(cmd)):
        m = _CHECK.search(seg)
        if m and not re.match(r"\s*(?:echo|printf|rg|grep|#|git)\b", seg):
            name = re.sub(r"\d?>{1,2}\s*\S+|\s--exact\b|\s--nocapture\b|\s--\s*$|[)\"']+$", " ", seg[m.start():])
            out.append(re.sub(r"\s+", " ", re.sub(r"\s--\s*$", "", name.rstrip())).strip()[:140])
    return out


def shell_writes(cmd: str, cwd: str) -> list[str]:
    """Files a command text names as its output. Only what can be read off the text: a script may write more."""
    names, text = {}, bare(cmd)
    for k, v in _ASSIGN.findall(text):
        names.setdefault(k, v.strip("\"'"))

    def expand(p: str) -> str:
        for _ in range(3):
            p = re.sub(r"\$\{?(\w+)\}?", lambda m: names.get(m.group(1), m.group(0)), p)
        return p
    hits = re.findall(r"(?<![<>&\d=-])>{1,2}\s*([\"']?[^\s;&|<>()\"']+[\"']?)", text)
    hits += re.findall(r"\btee\s+(?:-a\s+)?([^\s;&|<>()-][^\s;&|<>()]*)", text)
    for seg in re.split(r"&&|\|\||[;\n|]", text):
        w = seg.split()
        if w[:1] == ["sed"] and any(x.startswith("-i") for x in w):
            hits.append(w[-1])
    out = []
    for h in hits:
        p = expand(h.strip("\"'"))
        if p.startswith("/dev/") or not _FILE_NAME.fullmatch(p):    # `a > 9` in inline code is no file
            continue
        p = os.path.normpath(os.path.join(cwd or "/", os.path.expanduser(p)))
        if p not in out:
            out.append(p)
    return out


def failed(e: Event) -> bool:
    """A command that went wrong. grep and its like answer 1 for "nothing found"."""
    if e.ok is not False:
        return False
    return not (e.code == 1 and program(e.text.split("|")[-1]) in _NO_MATCH)


# ---------------------------------------------------------------- git, the second witness

def git(cwd: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=15)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def git_facts(cwd: str, start: float, end: float) -> dict:
    """What the folder says now, and the commits made in it while the session ran."""
    if not cwd or not os.path.isdir(cwd):
        return {"gone": True}
    if not git(cwd, "rev-parse", "--git-dir"):
        return {}
    head = git(cwd, "log", "-1", "--format=%h %s").strip()
    dirty = [ln for ln in git(cwd, "status", "--porcelain").splitlines() if ln]
    ahead = git(cwd, "rev-list", "--count", "HEAD", "--not", "--remotes").strip()
    made = []
    for ln in git(cwd, "log", "-g", "-n", "400", "--date=unix", "--format=%h%x09%gd%x09%gs", "HEAD").splitlines():
        h, at, what = (ln.split("\t") + ["", ""])[:3]
        m = re.search(r"\{(\d+)\}", at)
        if m and start - 60 <= int(m.group(1)) <= end + 60 and what.startswith(("commit", "merge", "cherry-pick", "revert")) \
                and not what.endswith("Fast-forward"):
            made.append({"hash": h, "ts": int(m.group(1)), "subject": redact(re.sub(r"^commit(?: \([\w ]+\))?: ", "", what))})
    return {"branch": git(cwd, "branch", "--show-current").strip(), "head": redact(head), "dirty": dirty,
            "merging": bool(git(cwd, "rev-parse", "-q", "--verify", "MERGE_HEAD").strip()),
            "unpushed": int(ahead or 0), "commits": made[::-1]}


# ---------------------------------------------------------------- put it together

_CREATED_OUT = re.compile(r"^ create mode \d+ (.+)$", re.M)
_COMMIT_OUT = re.compile(r"^\[([^\]\n]+?) ([0-9a-f]{7,40})\] (.+)$", re.M)


def _mail(e: Event) -> dict:
    t = e.text
    if e.tool in ("SendMessage", "send_message"):
        return {"ts": e.ts, "type": "message", "subject": t.split(":", 1)[0], "body": t.split(":", 1)[-1].strip()}
    seg = t[t.find("orchestration"):]

    def opt(name: str) -> str:
        m = re.search(rf"--{name}[= ]+(\"(?:\\.|[^\"\\])*\"|'[^']*'|\S+)", seg, re.S)
        v = m.group(1).strip("\"'") if m else ""
        return "" if v.startswith(("-", "|")) else v
    verb = seg.split()[1] if len(seg.split()) > 1 else ""
    body = opt("body") or opt("message") or opt("question") or opt("note")
    path = opt("body-file") or opt("spec-file")
    if path and not body:
        body = f"(in {path})"
        docs = re.findall(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)^\1\s*$", t, re.S | re.M)
        if docs:
            body = docs[-1][1].strip()
    return {"ts": e.ts, "type": opt("type") or verb, "subject": opt("subject") or opt("task-title"), "body": body}


def story(events: list, n: int = 14) -> list[dict]:
    """Chapters: what the agent said, and the work up to its next message. Quiet neighbours are joined."""
    ch, cur = [], None

    def new(ts, text, kind):
        c = {"ts": ts, "end": ts, "text": text, "kind": kind, "n": collections.Counter(), "files": [], "bad": 0}
        ch.append(c)
        return c
    for e in events:
        if e.kind == "say" or (e.kind == "prompt" and e.src in ("person", "coordinator", "peer")):
            cur = new(e.ts, e.text if e.kind == "say" else f"({e.src} asked) {strip_dispatch(e.text)}", e.kind)
        elif e.kind == "thought" and (cur is None or (cur["kind"] == "thought" and sum(cur["n"].values()) >= 6)
                                      or sum(cur["n"].values()) >= 25):
            cur = new(e.ts, e.text, "thought")
        elif e.kind == "act":
            cur = cur or new(e.ts, "", "act")
            cur["n"][e.act] += 1
            cur["bad"] += failed(e)
            cur["files"] += [f["path"] for f in e.files if f["path"] not in cur["files"]]
        if cur:
            cur["end"] = e.ts
    while len(ch) > n:
        weight = [sum(a["n"].values()) + sum(b["n"].values()) + 40 * (b["kind"] == "prompt") + 6 * (b["kind"] == "say")
                  for a, b in zip(ch, ch[1:])]
        i = weight.index(min(weight))
        a, b = ch[i], ch.pop(i + 1)
        if a["kind"] != "prompt" and (b["kind"] == "say" or a["kind"] == "thought"):
            a["text"], a["kind"] = b["text"], b["kind"]
        a["n"] += b["n"]
        a["bad"] += b["bad"]
        a["files"] += [f for f in b["files"] if f not in a["files"]]
        a["end"] = b["end"]
    return ch


def state_of(tl: Timeline, age: float) -> tuple[str, str]:
    live = [e for e in tl.events if e.kind in ("stop", "act", "say", "turn_end") or e.src in ("person", "coordinator")]
    last = live[-1] if live else None
    if last and last.kind == "stop":
        what = {"limit": "stopped by a usage limit", "error": "stopped by an error", "interrupted": "interrupted"}
        return last.src, f"{what[last.src]}: {last.text}"
    if tl.turn_open:
        return ("running", "running") if age < LIVE_S else ("cut off", "ended in the middle of a turn")
    return "waiting", "finished its turn and waits for the next prompt"


def build(tl: Timeline, mtime: float, since: float = 0.0, now: float | None = None) -> dict:
    now = now or time.time()
    allev = tl.events
    evs = [e for e in allev if e.ts >= since]
    acts = [e for e in evs if e.kind == "act"]
    start = allev[0].ts if allev else mtime
    end = max((e.ts + (e.secs or 0) for e in allev), default=mtime)
    files: dict[str, dict] = {}
    for e in acts:
        for f in e.files:
            r = files.setdefault(f["path"], {"path": f["path"], "change": f["change"], "edits": 0, "plus": 0, "minus": 0,
                                             "by": "edit tool" if e.act == "edit" else "shell diff"})
            r["edits"] += 1
            r["plus"] += f["plus"]
            r["minus"] += f["minus"]
            if f["change"] == "gone":
                r["change"] = "gone"
    writes: dict[str, int] = {}
    runs = [e for e in acts if e.act in ("run", "mail", "wait") and e.tool not in ("SendMessage", "send_message")]
    for e in runs:
        if e.ok is not False:
            for p in shell_writes(e.text, e.cwd):
                if p not in files:
                    writes[p] = writes.get(p, 0) + 1
    checks: dict[str, dict] = {}
    commits: dict[str, dict] = {}
    made: set[str] = set()                           # files of its commits: a script may have written them
    for e in runs:
        names = checks_in(e.text) if e.act == "run" else []
        bad = failed(e) or bool(names and _BAD_OUT.search(e.out))
        for name in names:
            c = checks.setdefault(name, {"check": name, "runs": 0, "failed": 0})
            c["runs"] += 1
            c["failed"] += bad
            lines = _SUM_OUT.findall(e.out)
            counts = [int(n) for n in re.findall(r"\b(\d+) passed\b", e.out)]
            empty = "test" in name and counts and not any(counts) and not bad
            c.update(last="open" if e.open else "failed" if bad else "no tests" if empty else "passed" if e.ok else "unknown", ts=e.ts,
                     secs=round(e.secs or 0), says=lines[-1].strip()[:160] if lines else "")
        if "git" in e.text and not e.open:
            for br, h, subj in _COMMIT_OUT.findall(e.out):
                commits[h[:7]] = {"hash": h[:7], "ts": e.ts, "subject": subj, "branch": br}
                made |= {os.path.join(tl.cwd, f) for f in _CREATED_OUT.findall(e.out)}
    g = git_facts(tl.cwd, max(start, since), end)
    in_commits = {f: [0, 0] for f in made}
    if commits and not g.get("gone"):
        for ln in git(tl.cwd, "log", "--no-walk", "--no-merges", "--no-renames", "--format=", "--numstat", *commits).splitlines():
            plus, minus, f = (ln.split("\t") + ["", ""])[:3]
            r = in_commits.setdefault(os.path.join(tl.cwd, f), [0, 0])
            r[0] += int(plus) if plus.isdigit() else 0
            r[1] += int(minus) if minus.isdigit() else 0
    for c in g.get("commits", []):
        commits.setdefault(c["hash"][:7], {**c, "seen": "folder"})
    plans = [e for e in allev if e.kind == "plan" and e.steps]
    says = [e for e in evs if e.kind == "say"]
    state, state_text = state_of(tl, now - mtime)
    by_prog = collections.Counter(program(e.text) for e in runs if e.act != "wait" or "orchestration" in e.text)
    recent = [e for e in tl.background if e.ts > end - 6 * 3600]
    return {
        "agent": tl.agent, "model": tl.model, "effort": tl.effort, "version": tl.version, "id": tl.id, "path": tl.path,
        "cwd": tl.cwd, "title": tl.title, "state": state, "state_text": state_text,
        "started": start, "ended": end, "last_write": mtime, "since": since or None,
        "turns": sum(e.kind == "turn_end" for e in evs) + tl.turn_open, "compactions": sum(e.kind == "compact" for e in evs),
        "context_used": tl.context_used, "context_window": tl.context_window, "tokens_out": tl.tokens_out, "limits": tl.limits,
        "hidden_thoughts": tl.hidden_thoughts, "subagents": tl.children,
        "prompts": [{"ts": e.ts, "from": e.src, "text": strip_dispatch(e.text)} for e in evs
                    if e.kind == "prompt" and e.src not in ("notice", "summary")],
        "notices": sum(e.kind == "prompt" and e.src == "notice" for e in evs),
        "says": [{"ts": e.ts, "text": e.text, "final": e.final} for e in says],
        "thoughts": [{"ts": e.ts, "text": e.text} for e in evs if e.kind == "thought"],
        "acts": dict(collections.Counter(e.act for e in acts)),
        "programs": dict(by_prog.most_common()),
        "commands": [{"ts": e.ts, "cmd": e.text, "note": e.note, "ok": e.ok, "code": e.code, "secs": e.secs, "open": e.open, "out": e.out} for e in runs],
        "failures": [{"ts": e.ts, "what": e.text if e.act != "edit" else f"edit {e.text}", "code": e.code, "out": e.out}
                     for e in acts if failed(e)],
        "checks": sorted(checks.values(), key=lambda c: c["ts"]),
        "files": sorted(files.values(), key=lambda f: -(f["plus"] + f["minus"])),
        "shell_writes": sorted(writes),
        "in_commits": sorted(({"path": f, "plus": r[0], "minus": r[1]} for f, r in in_commits.items() if f not in files),
                             key=lambda r: -(r["plus"] + r["minus"])),
        "commits": sorted(commits.values(), key=lambda c: c["ts"]),
        "mails": [_mail(e) for e in acts if e.act == "mail" and not re.search(r"orchestration \S+ --help", e.text)],
        "agents": [{"ts": e.ts, "what": e.text} for e in acts if e.act == "agent"],
        "plan": [{"state": s, "step": t} for s, t in plans[-1].steps] if plans else [],
        "story": [{**c, "n": dict(c["n"])} for c in story(evs)],
        "latest": [{"ts": e.ts, "act": e.act, "what": e.text, "note": e.note, "ok": None if e.ok is None else not failed(e), "code": e.code, "open": e.open,
                    "out": e.out} for e in acts[-8:]],
        "left_off": {
            "said": says[-1].text if says else "", "said_ts": says[-1].ts if says else None,
            "open": [{"ts": e.ts, "what": e.text} for e in acts if e.open and e not in tl.background][-3:],
            "background": [{"ts": e.ts, "what": e.text} for e in recent],
            "branch": g.get("branch") or tl.branch, "folder_gone": bool(g.get("gone")), "head": g.get("head", ""),
            "dirty": g.get("dirty", []), "merging": g.get("merging", False), "unpushed": g.get("unpushed", 0)},
    }


# ---------------------------------------------------------------- print it

_STRETCH = re.compile(r"\{\{([^{}|]*)\|[^{}]*\}\}")


def clip(text: str, n: int) -> str:
    for _ in range(4):                               # {{short|long}} reads as its short form
        text = _STRETCH.sub(r"\1", text or "")
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


_SETUP = re.compile(r"\s*(?:#[^\n]*\n|(?:set|cd|export|source|unset|umask|trap|mkdir|declare|local)\b[^;\n&]*(?:;|\n|&&|$))")


def cmdline(text: str, n: int) -> str:
    """The part of a command that says what it does: no setup lines, assignments or here-documents."""
    t = bare(text)
    for _ in range(40):
        t = t.lstrip(" ;\n&")
        m = _SETUP.match(t) or _ASSIGN.match(t)
        if not m or not t[m.end():].strip(" ;\n&"):
            break
        t = t[m.end():]
    return clip(t or text, n)


class Paper:
    def __init__(self, b: dict):
        self.b, self.day = b, time.strftime("%j%Y", time.localtime(b["ended"]))
        self.rows: list[str] = []

    def at(self, ts) -> str:
        t = time.localtime(ts or 0)
        return time.strftime("%H:%M" if time.strftime("%j%Y", t) == self.day else "%d %b %H:%M", t)

    def file(self, p: str) -> str:
        cwd = self.b["cwd"].rstrip("/") + "/"
        return p[len(cwd):] if p.startswith(cwd) else p.replace(home(), "~")

    def head(self, title: str) -> None:
        self.rows += ["", title]

    def add(self, s: str) -> None:
        self.rows.append("  " + s)


def span(sec: float) -> str:
    m = int(sec // 60)
    return f"{int(sec)} s" if sec < 90 else f"{m} min" if m < 90 else f"{m // 60} h {m % 60:02d} min" if m < 2880 else f"{m // 1440} days"


def render(b: dict, others: list[dict], now: float) -> str:
    p, L = Paper(b), b["left_off"]
    where = b["cwd"].replace(home(), "~")
    p.rows.append(f"{b['agent']} · {b['model'] or 'model unknown'} {b['effort']}".rstrip() + f" · {where}" + (f" · {b['title']}" if b["title"] else ""))
    ctx = ""
    if b["context_used"]:
        w = b["context_window"]
        ctx = f" · context {b['context_used'] * 100 // w} % full" if w else f" · context {b['context_used'] // 1000}k tokens"
    p.rows.append(f"{b['state_text']} · last write {span(max(0, now - b['last_write']))} ago")
    p.rows.append(f"{p.at(b['started'])} to {p.at(b['ended'])}, {span(b['ended'] - b['started'])} · {b['turns']} turn(s)"
                  f"{ctx} · {b['compactions']} compaction(s)" + (f" · {b['limits']}" if b["limits"] else ""))
    p.rows.append(b["path"].replace(home(), "~"))
    if len(b["commands"]) > 3 and b["ended"] == b["started"]:
        p.rows.append("this old format holds no times: every line shows the time the session began")
    if b["since"]:
        p.rows.append(f"only what happened since {p.at(b['since'])}")

    asked = [x for x in b["prompts"] if x["from"] != "mail"]
    p.head(f"ASKED ({len(asked)} prompts, {sum(x['from'] == 'mail' for x in b['prompts'])} mail calls, {b['notices']} notices)")
    show = asked if len(asked) <= 6 else asked[:1] + asked[-5:]
    for i, x in enumerate(show):
        if i == 1 and len(show) < len(asked):
            p.add(f"… {len(asked) - len(show)} more: --show prompts")
        p.add(f"{p.at(x['ts'])} {x['from']}: {clip(x['text'], 700 if len(show) == 1 else 320)}")

    p.head("STORY")
    for c in b["story"]:
        n = ", ".join(f"{v} {k}" for k, v in sorted(c["n"].items(), key=lambda kv: -kv[1]) if k != "other")
        f = ", ".join(os.path.basename(x) for x in c["files"][:4]) + (f" +{len(c['files']) - 4}" if len(c["files"]) > 4 else "")
        mark = {"thought": "thinks: ", "prompt": "", "say": "", "act": ""}[c["kind"]]
        p.add(f"{p.at(c['ts'])} {mark}{clip(c['text'], 100 if c['kind'] == 'prompt' else 230)}")
        if n:
            p.add(f"      {n}" + (f", {c['bad']} failed" if c["bad"] else "") + (f" · {f}" if f else ""))

    plus, minus = sum(f["plus"] for f in b["files"]), sum(f["minus"] for f in b["files"])
    new = sum(f["change"] == "new" for f in b["files"])
    p.head(f"FILES ({len(b['files'])} changed with its edit tool, {new} of them new, +{plus} -{minus}; "
           f"{len(b['in_commits'])} others in its commits)")
    for f in b["files"][:12]:
        p.add(f"{'+' if f['change'] == 'new' else '-' if f['change'] == 'gone' else ' '} {p.file(f['path'])}  +{f['plus']} -{f['minus']}"
              + (f"  ({f['edits']} edits)" if f["edits"] > 1 else ""))
    room = max(4, 12 - len(b["files"]))
    for f in b["in_commits"][:room]:
        p.add(f"· {p.file(f['path'])}  +{f['plus']} -{f['minus']}")
    more = max(0, len(b["files"]) - 12) + max(0, len(b["in_commits"]) - room)
    if more:
        p.add(f"  … {more} more: --show files")
    if b["shell_writes"]:
        dirs = collections.Counter(os.path.dirname(x) for x in b["shell_writes"])
        p.add("  written by shell redirects: " + ", ".join(f"{p.file(d + '/') or './'} ({n})" for d, n in dirs.most_common(4)))

    p.head(f"COMMANDS ({len(b['commands'])}, {len(b['failures'])} failed calls)")
    if b["programs"]:
        p.add(", ".join(f"{k} ×{v}" if v > 1 else k for k, v in list(b["programs"].items())[:12]))
    for c in b["checks"][-8:]:
        p.add(f"{ {'passed': '✓', 'failed': '✗', 'open': '…', 'no tests': '∅ ran no test:'}.get(c['last'], '?') } {p.at(c['ts'])} {clip(c['check'], 110)}"
              + (f" (×{c['runs']}, {c['failed']} failed)" if c["runs"] > 1 else "") + (f": {clip(c['says'], 90)}" if c["says"] else ""))
    if len(b["checks"]) > 8:
        p.add(f"… {len(b['checks']) - 8} earlier checks: --show checks")

    if b["commits"] or b["mails"] or b["agents"]:
        p.head(f"HANDED OVER ({len(b['commits'])} commits, {len(b['mails'])} messages, {len(b['agents'])} sub-agents started)")
        for c in b["commits"][-8:]:
            p.add(f"{p.at(c['ts'])} {c['hash']} {clip(c['subject'], 120)}" + (" (seen in the folder only)" if c.get("seen") else ""))
        for m in b["mails"][-4:]:
            p.add(f"{p.at(m['ts'])} {m['type']}: {clip(' | '.join(filter(None, [m['subject'], m['body']])), 260)}")
        for a in b["agents"][-3:]:
            p.add(f"{p.at(a['ts'])} sub-agent: {clip(a['what'], 160)}")

    if b["thoughts"]:
        p.head(f"LAST THOUGHTS (of {len(b['thoughts'])})")
        short = max(len(t["text"]) for t in b["thoughts"][-8:]) < 90
        if short:                                    # Codex gives headings only
            p.add(" · ".join(clip(t["text"].replace("**", ""), 90) for t in b["thoughts"][-8:]))
        for t in [] if short else b["thoughts"][-3:]:
            p.add(f"{p.at(t['ts'])} {clip(t['text'].replace('**', ' '), 330)}")
    elif b["hidden_thoughts"]:
        p.head(f"THOUGHTS: {b['hidden_thoughts']} blocks, all stored encrypted or empty by the client")

    p.head("LATEST")
    for a in b["latest"]:
        mark = "…" if a["open"] else {True: "✓", False: "✗", None: "·"}[a["ok"]]
        what = a["note"] or (cmdline(a["what"], 150) if a["act"] in ("run", "mail", "wait") else p.file(a["what"]))
        p.add(f"{p.at(a['ts'])} {mark} {a['act']} {clip(what, 150)}" + (f" → {clip(a['out'][-300:], 160)}" if a["ok"] is False else ""))

    p.head("LEFT OFF")
    if L["said"]:
        p.add(f"last said {p.at(L['said_ts'])}: {clip(L['said'], 900)}")
    if b["plan"]:
        p.add("plan: " + " · ".join({"done": "✓ ", "now": "▶ ", "todo": "☐ "}[s["state"]] + clip(s["step"], 70) for s in b["plan"]))
    for o in L["open"]:
        p.add(f"{'running now, since' if b['state'] == 'running' else 'never got a result:'} {p.at(o['ts'])} {cmdline(o['what'], 160)}")
    for o in L["background"]:
        p.add(f"{'in the background' if b['state'] == 'running' else 'background job with no end in the record,'} since "
              f"{p.at(o['ts'])}: {cmdline(o['what'], 160)}")
    if L["folder_gone"]:
        p.add("the folder no longer exists")
    elif L["head"]:
        p.add(f"git now: {L['branch'] or 'no branch'} at {clip(L['head'], 90)} · {len(L['dirty'])} uncommitted file(s) · {L['unpushed']} commit(s) on no remote"
              + (" · a merge is open" if L["merging"] else ""))
        if L["dirty"]:
            p.add("  " + ", ".join(clip(d, 80) for d in L["dirty"][:8]) + (" …" if len(L["dirty"]) > 8 else ""))
    if others:
        p.head(f"OTHER SESSIONS HERE ({len(others)})")
        for o in others[:6]:
            p.add(f"{p.at(o['mtime'])} {o['agent']} {session_id(o)}")
    return "\n".join(p.rows)


def session_id(row: dict) -> str:
    stem = os.path.splitext(os.path.basename(row["path"]))[0]
    return stem[-36:] if row["agent"] == "codex" else stem


def render_list(b: dict, name: str) -> str:
    p, out = Paper(b), []
    if name == "files":
        out = [f"{f['change']:4} +{f['plus']} -{f['minus']} ×{f['edits']}  {p.file(f['path'])}" for f in b["files"]]
        out += [f"by shell   {p.file(x)}" for x in b["shell_writes"]] + [f"in commit +{x['plus']} -{x['minus']}  {p.file(x['path'])}" for x in b["in_commits"]]
    elif name == "checks":
        out = [f"{p.at(c['ts'])} {c['last']:7} ×{c['runs']} ({c['failed']} failed, last {c['secs']} s) {c['check']}\n        {c['says']}".rstrip()
               for c in b["checks"]]
    elif name in ("commands", "failures"):
        for c in b[name]:
            r = "open" if c.get("open") else "?" if c.get("code") is None else f"exit {c['code']}"
            t = f"{p.at(c['ts'])} [{r}] {c.get('cmd') or c.get('what')}"
            out.append(t + ("\n    " + c["out"][-600:].replace("\n", "\n    ") if name == "failures" and c["out"] else ""))
    elif name == "plan":
        out = [f"{s['state']:4} {s['step']}" for s in b["plan"]]
    elif name == "mails":
        out = [f"{p.at(m['ts'])} {m['type']} {m['subject']}\n    " + m["body"].replace("\n", "\n    ") for m in b["mails"]]
    elif name == "story":
        out = [f"{p.at(c['ts'])} {c['text']}\n    {c['n']} {', '.join(p.file(f) for f in c['files'])}" for c in b["story"]]
    else:
        out = [f"--- {p.at(x['ts'])}" + (f" {x['from']}" if "from" in x else "") + f"\n{x['text']}" for x in b[name]]
    return "\n".join(out) or f"no {name} in this session"


def parse_since(v: str, now: float) -> float:
    m = re.fullmatch(r"(\d+)\s*([smhd])", v)
    if m:
        return now - int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", v)
    if m:
        t = dt.datetime.fromtimestamp(now).replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0).timestamp()
        return t if t <= now else t - 86400
    try:
        return dt.datetime.fromisoformat(v).timestamp()
    except ValueError:
        raise SystemExit(f"--since {v}: write 30m, 2h, 19:00 or a date")


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("target", nargs="?")
    ap.add_argument("--since", help="only what happened since: 30m, 2h, 19:00 or a date")
    ap.add_argument("--show", help="print lists in full: " + " ".join(SHOWS))
    ap.add_argument("--json", action="store_true", help="the whole brief as JSON")
    ap.add_argument("--list", action="store_true", help="only name the sessions that match")
    ap.add_argument("--nth", type=int, default=1, help="read the 2nd, 3rd ... newest match")


def run(a: argparse.Namespace) -> int:
    now = time.time()
    lists = [s for s in (a.show or "").split(",") if s]
    if bad := [s for s in lists if s not in SHOWS]:
        raise SystemExit(f"--show {bad[0]}: choose from {' '.join(SHOWS)}")
    rows = resolve(a.target)
    if not rows:
        raise SystemExit(f"no Claude Code, Codex or Antigravity session found for {a.target or os.getcwd()}")
    if a.list:
        for r in rows:
            print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['mtime']))} {r['agent']:6} {session_id(r)} {r['cwd']}")
        return 0
    if not 1 <= a.nth <= len(rows):
        raise SystemExit(f"--nth {a.nth}: {len(rows)} session(s) match")
    row = rows[a.nth - 1]
    b = build(read(row["path"]), row["mtime"], parse_since(a.since, now) if a.since else 0.0, now)
    b["others"] = [r for r in rows if r is not row]
    if a.json:
        json.dump({k: b[k] for k in ("agent", "id", *lists)} if lists else b, sys.stdout, ensure_ascii=False, default=dataclasses.asdict)
        print()
    elif lists:
        print("\n\n".join(render_list(b, s) for s in lists))
    else:
        print(render(b, b["others"], now))
    return 0
