"""One session file -> one timeline, the same shape for Claude Code, Codex and Antigravity.

    from timeline import detect, read
    tl = read(path)            # Timeline; the format is recognised from the file, not its name

Every record keeps the order and the time the agent wrote. Nothing is guessed: a thought the
client stores encrypted is counted in `hidden_thoughts`, a command without an exit code has
ok=None, a call without a result has open=True. Text passes through redact() on the way in,
so no caller can print a key or a mail address by accident.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from model import shell_text

OUT_TAIL = 1200              # characters kept from the end of a result
HUGE_LINE = 4_000_000        # an image inside a record; nothing readable is that long


# ---------------------------------------------------------------- records

@dataclass
class Event:
    ts: float
    kind: str                # prompt | say | thought | act | plan | compact | stop | turn_end
    text: str = ""           # what was asked, said, thought, run or looked at
    src: str = ""            # prompt: person | coordinator | mail | notice | peer | summary
    act: str = ""            # act: run | edit | read | look | search | mail | agent | wait | other
    tool: str = ""
    cwd: str = ""
    ok: Optional[bool] = None
    code: Optional[int] = None
    out: str = ""
    secs: Optional[float] = None
    files: list = field(default_factory=list)      # [{path, change, plus, minus}]
    open: bool = False       # started, and the record holds no result
    steps: list = field(default_factory=list)      # plan: [(state, title)]
    final: bool = False      # say: the closing message of a turn
    note: str = ""           # act: the agent's own few words on what a command is for


@dataclass
class Timeline:
    agent: str
    id: str
    path: str
    cwd: str = ""
    model: str = ""
    effort: str = ""
    version: str = ""
    title: str = ""
    branch: str = ""
    events: list = field(default_factory=list)
    hidden_thoughts: int = 0
    turn_open: bool = False
    background: list = field(default_factory=list)  # Events of commands with no end in the record
    context_used: Optional[int] = None
    context_window: Optional[int] = None
    tokens_out: int = 0
    limits: str = ""
    children: list = field(default_factory=list)    # sub-agent session files


# ---------------------------------------------------------------- redaction

_SECRETS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), "<private key>"),
    (re.compile(r"\b(?:sk|pk|rk)[-_](?:[A-Za-z]+[-_])*[A-Za-z0-9_-]{16,}"), "<key>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}|xox[abprs]-[\w-]{10,}|"
                r"AKIA[0-9A-Z]{16}|AIza[\w-]{30,}|ya29\.[\w-]{20,}|hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{30,})"), "<key>"),
    (re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}(?:\.[\w-]*)?"), "<token>"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9+/_.=-]{16,}"), r"\1 <token>"),
    (re.compile(r"(\w+://[^\s:/@]+:)[^\s:/@]+@"), r"\1<password>@"),
    (re.compile(r"""(?ix)\b([\w-]*(?:api[_-]?key|secret|token|passw(?:or)?d|credential)[\w-]*["']?\s*[=:]\s*["']?)
                    (?=[^\s"']*\d)(?=[^\s"']*[a-z])[A-Za-z0-9+/_.=-]{16,}"""), r"\1<secret>"),
    (re.compile(r"\b[\w.+-]+@(?!noreply\b)[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"), "<mail>"),
]


def redact(text) -> str:
    if not isinstance(text, str):
        return ""
    for pat, repl in _SECRETS:
        text = pat.sub(repl, text)
    return text


def tail(text, n: int = OUT_TAIL) -> str:
    text = text if isinstance(text, str) else ""
    # Cut first, with room to spare: a result can be megabytes.
    return redact(text[-4 * n:].replace("\r", "\n"))[-n:].strip()


def epoch(v) -> float:
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e11 else float(v)
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# ---------------------------------------------------------------- what a text or a command is

_DISPATCH = re.compile(r"\AYou are working inside Orca\b.{0,80}?dispatched worker", re.S)
_WAKE = re.compile(r"\A\s*You have \d+ orchestration message")
_NOTICE = re.compile(r"\A\s*<(?:task-notification|system-reminder|local-command|environment_context|"
                     r"command_sessions|user_instructions|bash-(?:stdout|stderr))")
_SUMMARY = re.compile(r"\A\s*(?:This session is being continued from a previous|<summary>)")
_MAIL_CMD = re.compile(r"\borchestration\s+(send|ask|reply|worker-start|task-update|check|inbox)\b")
_LIMIT = re.compile(r"(?i)quota|usage limit|rate.?limit|hit your .{0,20}limit|RESOURCE_EXHAUSTED|\b429\b")


def prompt_source(text: str) -> str:
    if _DISPATCH.search(text):
        return "coordinator"
    if _WAKE.search(text):
        return "mail"
    if _SUMMARY.search(text):
        return "summary"
    if _NOTICE.search(text):
        return "notice"
    return "person"


def plain_prompt(text: str) -> str:
    """A prompt as the person wrote it, without the tags the client puts round it."""
    m = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if m:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        return f"{m.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    text = re.sub(r"<pasted_content\b[^>]*>", "[pasted] ", text)
    return text.replace("</pasted_content>", "").strip()


def strip_dispatch(text: str) -> str:
    """The task without Orca's house rules in front of it."""
    if not _DISPATCH.search(text):
        return text
    m = re.search(r"^=+ ?(?:TASK|YOUR TASK)[^\n]*\n", text, re.M)
    return text[m.end():] if m else text


def command_act(cmd: str) -> str:
    m = _MAIL_CMD.search(cmd)
    return {"check": "wait", "inbox": "wait", "worker-start": "agent"}.get(m.group(1), "mail") if m else "run"


def stop_text(text: str) -> str:
    return "limit" if _LIMIT.search(text) else "error"


# ---------------------------------------------------------------- recognise the format

def detect(path: str) -> str:
    """'claude' | 'codex' | 'agy' from the content of the file. ValueError when it is none of them."""
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"SQLite format 3"):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        finally:
            con.close()
        if {"steps", "trajectory_meta"} <= tables:
            return "agy"
        raise ValueError(f"{path}: a database, but not an Antigravity conversation")
    with open(path, errors="replace") as f:
        for _, line in zip(range(60), f):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            if e.get("type") == "session_meta" or (isinstance(e.get("payload"), dict) and "timestamp" in e):
                return "codex"
            if "step_index" in e and "source" in e:
                return "agy"
            if "record_type" in e or ("instructions" in e and "id" in e):      # Codex before October 2025
                return "codex"
            if "sessionId" in e or (e.get("type") in ("user", "assistant") and "message" in e):
                return "claude"
    raise ValueError(f"{path}: not a Claude Code, Codex or Antigravity session")


def read(path: str) -> Timeline:
    kind = detect(path)
    tl = {"claude": read_claude, "codex": read_codex, "agy": read_agy}[kind](path)
    tl.events.sort(key=lambda e: e.ts)               # stable: equal times keep file order
    return tl


def _lines(path: str, only: tuple = ()):
    """Records of a JSONL file. `only`: texts of which a line must hold one, to skip the rest unparsed."""
    with open(path, errors="replace") as f:
        for line in f:
            if only and not any(o in line for o in only):
                continue
            if len(line) > HUGE_LINE:                # keep the fact that the call was answered
                ends = line[:600] + line[-600:]
                m, c = re.search(r'"type":\s*"(\w+_output)"', ends), re.search(r'"call_id":\s*"([^"]+)"', ends)
                if m and c:
                    yield {"payload": {"type": m.group(1), "call_id": c.group(1), "output": "[image]"}}
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                yield e


# ---------------------------------------------------------------- Claude Code

_CL_LINES = ('"type":"user"', '"type":"assistant"', '"type": "user"', '"type": "assistant"', '"queued_command"',
             '"compact_boundary"', '-title"')
_CL_READ = {"Read": "file_path", "Glob": "pattern", "Grep": "pattern", "LS": "path", "NotebookRead": "notebook_path"}
_CL_EDIT = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_CL_AGENT = {"Agent", "Task", "Workflow"}
_CL_WAIT = {"Monitor", "TaskOutput", "BashOutput", "ScheduleWakeup"}
_EXIT = re.compile(r"\AExit code (\d+)")
_INTERRUPT = re.compile(r"\A\[Request interrupted by user")


def _blocks_text(c) -> str:
    if isinstance(c, str):
        return c
    out = []
    for b in c or []:
        if isinstance(b, dict):
            out.append(b.get("text", "") if b.get("type") == "text" else "[image]" if b.get("type") == "image" else "")
    return "\n".join(x for x in out if x)


def _claude_prompt_src(origin, meta: bool, text: str) -> str:
    kind = origin.get("kind") if isinstance(origin, dict) else origin
    if kind == "peer":
        return "peer"
    if kind == "task-notification":
        return "notice"
    src = prompt_source(text)
    return "notice" if meta and src == "person" else src


def _hunks(patches) -> tuple[int, int]:
    plus = minus = 0
    for h in patches or []:
        for ln in h.get("lines") or []:
            plus += ln.startswith("+")
            minus += ln.startswith("-")
    return plus, minus


# git brings in what others wrote; those files are not this session's edits
_GIT_MOVES = re.compile(r"\bgit\b[^;&|\n]*\s(?:merge|pull|checkout|switch|restore|rebase|reset|stash|cherry-pick|revert|am|apply|worktree)\b")


def _claude_files(name: str, inp: dict, res) -> list:
    res = res if isinstance(res, dict) else {}
    if name == "Bash" and _GIT_MOVES.search(inp.get("command", "")):
        return []
    if name in _CL_EDIT:
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        plus, minus = _hunks(res.get("structuredPatch"))
        new = res.get("type") == "create"
        if new and not plus:
            plus = (inp.get("content") or "").count("\n") + 1
        return [{"path": path, "change": "new" if new else "edit", "plus": plus, "minus": minus}]
    out = []
    for f in (res.get("bashEditDiff") or {}).get("files") or []:
        plus, minus = _hunks(f.get("hunks"))
        first = (f.get("hunks") or [{}])[0]
        new = first.get("oldStart") in (0, 1) and first.get("oldLines") == 0 and not minus
        out.append({"path": f.get("filePath", ""), "change": "new" if new else "edit", "plus": plus, "minus": minus})
    return out


def _claude_act(name: str, inp: dict) -> tuple[str, str]:
    if name == "Bash":
        return command_act(inp.get("command", "")), inp.get("command", "")
    if name in _CL_EDIT:
        return "edit", inp.get("file_path") or inp.get("notebook_path") or ""
    if name in _CL_READ:
        return "read", str(inp.get(_CL_READ[name], ""))
    if name in _CL_AGENT:
        return "agent", " ".join(filter(None, [inp.get("subagent_type") or inp.get("name"), inp.get("model"),
                                              inp.get("description")]))
    if name == "SendMessage":
        return "mail", f"to {inp.get('to', '?')}: {inp.get('message', '')}"
    if name in ("WebSearch", "WebFetch"):
        return "search", inp.get("query") or inp.get("url") or ""
    if name in _CL_WAIT:
        return "wait", inp.get("description") or inp.get("reason") or name
    first = next((v for v in inp.values() if isinstance(v, str)), "")
    return "other", f"{name} {first}".strip()


def read_claude(path: str) -> Timeline:
    tl = Timeline("claude", os.path.splitext(os.path.basename(path))[0], path)
    child_file = "/subagents/" in path
    calls: dict[str, Event] = {}
    jobs: dict[str, Event] = {}                      # background task id -> its call
    seen, usage_seen = set(), set()
    ev = tl.events.append
    for e in _lines(path, _CL_LINES):
        t = e.get("type")
        if t == "custom-title" or (t == "ai-title" and not tl.title):
            tl.title = redact(e.get("customTitle") or e.get("aiTitle") or "")
        if t not in ("user", "assistant", "attachment", "system"):
            continue
        if e.get("uuid") in seen:                    # a resumed session repeats its history
            continue
        seen.add(e.get("uuid"))
        if e.get("isSidechain") and not child_file:
            continue
        ts = epoch(e.get("timestamp", ""))
        tl.cwd = tl.cwd or e.get("cwd", "")
        tl.version = e.get("version") or tl.version
        tl.branch = e.get("gitBranch") or tl.branch
        if t == "system":
            if e.get("subtype") == "compact_boundary":
                ev(Event(ts, "compact"))
            continue
        if t == "attachment":
            a = e.get("attachment") or {}
            if a.get("type") == "queued_command":    # typed or delivered while a turn was running
                text = _blocks_text(a.get("prompt"))
                _close_job(jobs, text, ts)
                ev(Event(ts, "prompt", redact(plain_prompt(text)), _claude_prompt_src(a.get("origin"), bool(a.get("isMeta")), text)))
                tl.turn_open = True
            continue
        m = e.get("message") or {}
        content = m.get("content")
        if t == "assistant":
            if m.get("model") and m["model"] != "<synthetic>":
                tl.model, tl.effort = m["model"], e.get("effort") or tl.effort
            u = m.get("usage") or {}
            if u and m.get("id") not in usage_seen:
                usage_seen.add(m.get("id"))
                tl.tokens_out += u.get("output_tokens") or 0
                used = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                tl.context_used = used or tl.context_used
            end = m.get("stop_reason") == "end_turn"
            for b in content if isinstance(content, list) else []:
                bt = b.get("type")
                if bt == "text" and b.get("text", "").strip():
                    if e.get("isApiErrorMessage"):
                        ev(Event(ts, "stop", redact(b["text"]), stop_text(b["text"])))
                    else:
                        ev(Event(ts, "say", redact(b["text"]).strip(), final=end))
                elif bt == "thinking":
                    if b.get("thinking", "").strip():
                        ev(Event(ts, "thought", redact(b["thinking"]).strip()))
                    else:
                        tl.hidden_thoughts += 1
                elif bt == "tool_use":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    act, text = _claude_act(b.get("name", ""), inp)
                    c = Event(ts, "act", redact(text), act=act, tool=b.get("name", ""), cwd=e.get("cwd", ""), open=True)
                    c.files = _claude_files(c.tool, inp, None) if act == "edit" else []
                    c.note = redact(inp.get("description")) if act != "agent" else ""
                    calls[b.get("id", "")] = c
                    calls[b.get("id", "") + ":in"] = inp
                    ev(c)
                    if c.tool == "TodoWrite":
                        ev(Event(ts, "plan", steps=[(_state(s.get("status")), redact(s.get("content", "")))
                                                    for s in inp.get("todos") or []]))
            tl.turn_open = not end
            if end:
                ev(Event(ts, "turn_end"))
            continue
        # user record: results of calls, or a prompt
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
        for b in results:
            c = calls.get(b.get("tool_use_id", ""))
            if not c:
                continue
            out, res = _blocks_text(b.get("content")), e.get("toolUseResult")
            c.open, c.secs, c.out = False, max(0.0, ts - c.ts), tail(out)
            c.ok = not b.get("is_error")
            x = _EXIT.match(out)
            c.code = int(x.group(1)) if x else (0 if c.ok and c.tool == "Bash" else None)
            if c.ok:
                c.files = _claude_files(c.tool, calls[b["tool_use_id"] + ":in"], res)
            else:
                c.files = []
            job = (res or {}).get("backgroundTaskId") if isinstance(res, dict) else None
            if job:
                c.open, c.ok, c.code = True, None, None
                jobs[job] = c
            if c.tool == "AskUserQuestion" and c.ok:
                ev(Event(ts, "prompt", redact(out), "person"))
        if results:
            tl.turn_open = True
            continue
        text = _blocks_text(content)
        if _INTERRUPT.match(text):
            ev(Event(ts, "stop", "interrupted by the user", "interrupted"))
            tl.turn_open = False
        elif text.strip():
            _close_job(jobs, text, ts)
            src = "summary" if e.get("isCompactSummary") else _claude_prompt_src(e.get("origin"), bool(e.get("isMeta")), text)
            if child_file and src == "person":       # a sub-agent is asked by the session above it
                src = "coordinator"
            ev(Event(ts, "prompt", redact(plain_prompt(text)), src))
            tl.turn_open = tl.turn_open or src != "summary"
    tl.background = [c for c in jobs.values() if c.open]
    sub = os.path.join(os.path.splitext(path)[0], "subagents")
    if os.path.isdir(sub):
        tl.children = sorted(os.path.join(d, n) for d, _, ns in os.walk(sub) for n in ns if n.endswith(".jsonl"))
    return tl


_JOB_ID = re.compile(r"<task-id>([^<]+)</task-id>")
_JOB_STATE = re.compile(r"<status>(\w+)</status>")


def _close_job(jobs: dict, text: str, ts: float) -> None:
    for part in text.split("<task-notification>")[1:]:
        i, s = _JOB_ID.search(part), _JOB_STATE.search(part)
        c = jobs.get(i.group(1)) if i else None
        if c and s:
            c.open, c.secs = False, max(0.0, ts - c.ts)
            x = re.search(r"exit code (\d+)", part)
            c.code = int(x.group(1)) if x else None
            c.ok = s.group(1) == "completed" and not c.code


def _state(s) -> str:
    s = str(s or "").lower().replace("-", "_")
    return {"completed": "done", "complete": "done", "done": "done", "in_progress": "now", "active": "now"}.get(s, "todo")


# ---------------------------------------------------------------- Codex

_JS_CMD = re.compile(r"""\bcmd\s*:\s*(`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""", re.S)
_PATCH_FILE = re.compile(r"^\*\*\* (Update|Add|Delete) File: (.+)$", re.M)


def _js_cmds(src: str) -> list[str]:
    return [m[1:-1].replace("\\`", "`").replace('\\"', '"').replace("\\n", "\n") for m in _JS_CMD.findall(src)]


def _local(uri: str) -> str:
    return uri[7:] if isinstance(uri, str) and uri.startswith("file://") else (uri or "")


def _patch_files(patch: str, cwd: str) -> list:
    out = []
    parts = _PATCH_FILE.split(patch)
    for kind, name, body in zip(parts[1::3], parts[2::3], parts[3::3]):
        rows = body.splitlines()
        out.append({"path": os.path.join(cwd, name.strip()),
                    "change": {"Add": "new", "Delete": "gone"}.get(kind, "edit"),
                    "plus": sum(r.startswith("+") for r in rows), "minus": sum(r.startswith("-") for r in rows)})
    return out


def _codex_files(changes: dict, cwd: str) -> list:
    out = []
    for path, c in (changes or {}).items():
        c = c if isinstance(c, dict) else {}
        kind = c.get("type", "update")
        rows = (c.get("unified_diff") or "").splitlines()
        plus, minus = sum(r.startswith("+") for r in rows), sum(r.startswith("-") for r in rows)
        if kind != "update" and not rows:
            n = len((c.get("content") or "").splitlines())
            plus, minus = (n, 0) if kind == "add" else (0, n)
        out.append({"path": os.path.join(cwd, _local(c.get("move_path") or path)),
                    "change": {"add": "new", "delete": "gone"}.get(kind, "edit"), "plus": plus, "minus": minus})
    return out


def _codex_plan(src: str) -> list:
    """Steps of an update_plan call: JSON arguments, or an object literal inside a script."""
    i = src.find("update_plan")
    body = src[i:] if i >= 0 else src
    rows = re.findall(r"""["']?step["']?\s*:\s*(["'`])(.*?)(?<!\\)\1\s*,\s*["']?status["']?\s*:\s*["'`](\w+)""", body, re.S)
    if rows:
        return [(_state(s), redact(t)) for _, t, s in rows]
    rows = re.findall(r"""["']?status["']?\s*:\s*["'`](\w+)["'`]\s*,\s*["']?step["']?\s*:\s*(["'`])(.*?)(?<!\\)\2""", body, re.S)
    return [(_state(s), redact(t)) for s, _, t in rows]


def read_codex(path: str) -> Timeline:
    tl = Timeline("codex", os.path.basename(path)[-41:-6], path)
    ev = tl.events.append
    modern = False                                   # items carry everything; older files need the raw calls
    raw: dict[str, tuple] = {}                       # call id -> (ts, name, source)
    legacy: list[Event] = []
    by_call: dict[str, Event] = {}
    sessions: dict[str, Event] = {}                  # id of a running command -> the call that started it
    running: list[str] = []
    for e in _codex_records(path):
        t, p = e.get("type"), e.get("payload")
        if not isinstance(p, dict):
            continue
        pt, ts = p.get("type"), epoch(e.get("timestamp", ""))
        if t == "session_meta":
            if not tl.cwd:
                tl.id = p.get("id") or tl.id
                tl.cwd, tl.version = p.get("cwd", ""), p.get("cli_version", "")
                tl.branch = (p.get("git") or {}).get("branch") or ""
        elif t == "turn_context":
            tl.model, tl.effort = p.get("model") or tl.model, p.get("effort") or tl.effort
            tl.cwd = tl.cwd or p.get("cwd", "")
        elif t == "compacted":
            ev(Event(ts, "compact"))
        elif pt == "token_count":
            i = p.get("info") or {}
            tl.tokens_out = (i.get("total_token_usage") or {}).get("output_tokens") or tl.tokens_out
            tl.context_used = (i.get("last_token_usage") or {}).get("total_tokens") or tl.context_used
            tl.context_window = i.get("model_context_window") or tl.context_window
            r = p.get("rate_limits") or {}
            tl.limits = ", ".join(f"{(r.get(k) or {}).get('used_percent', 0):.0f} % of the "
                                  f"{((r.get(k) or {}).get('window_minutes') or 0) // 60} h limit"
                                  for k in ("primary", "secondary") if r.get(k)) or tl.limits
        elif pt == "task_started":
            tl.turn_open = True
        elif pt == "task_complete":
            tl.turn_open = False
            ev(Event(ts, "turn_end"))
        elif pt == "turn_aborted":
            tl.turn_open = False
            ev(Event(ts, "stop", f"turn ended: {p.get('reason', 'aborted')}", "interrupted"))
        elif pt in ("error", "stream_error") and p.get("message"):
            ev(Event(ts, "stop", redact(p["message"]), stop_text(p["message"])))
        elif pt == "item_completed":
            modern = True
            _codex_item(tl, p, ts)
        elif t == "event_msg" and pt == "user_message":
            legacy.append(Event(ts, "prompt", redact(p.get("message", "")).strip(), prompt_source(p.get("message", ""))))
        elif t == "event_msg" and pt == "agent_message":
            legacy.append(Event(ts, "say", redact(p.get("message", "")).strip()))
        elif t == "event_msg" and pt == "agent_reasoning":
            legacy.append(Event(ts, "thought", redact(p.get("text", "")).strip()))
        elif pt in ("function_call", "custom_tool_call"):
            src = p.get("input") if pt == "custom_tool_call" else p.get("arguments")
            src = src if isinstance(src, str) else json.dumps(src)
            raw[p.get("call_id", "")] = (ts, p.get("name", ""), src)
            if "update_plan" in p.get("name", "") + src and (steps := _codex_plan(src)):
                ev(Event(ts, "plan", steps=steps))
            else:
                c = _codex_legacy_call(ts, p.get("name", ""), src, tl.cwd)
                by_call[p.get("call_id", "")] = c
                legacy.append(c)
        elif pt in ("function_call_output", "custom_tool_call_output"):
            began, _, src = raw.pop(p.get("call_id", ""), (ts, "", ""))
            out = p.get("output")
            out = out if isinstance(out, str) else _parts(out)
            for sid in re.findall(r'"session_id"\s*:\s*(\d+)', out[-4000:]):
                if sid not in sessions:
                    sessions[sid] = Event(began, "act", redact("; ".join(_js_cmds(src)) or src), act="run", open=True)
            c = by_call.get(p.get("call_id", ""))
            if c:
                _codex_legacy_result(c, out, ts)
        elif pt == "message" and p.get("role") == "developer":
            m = re.search(r"<command_sessions>(.*?)</command_sessions>", _parts(p.get("content")), re.S)
            if m:
                running = re.findall(r"\b\d+\b", m.group(1)) if "running" in m.group(1) else []
    if not modern:
        tl.events += legacy
    elif tl.turn_open:
        for ts, name, src in list(raw.values())[-2:]:    # called, and no answer in the record
            cmds = _js_cmds(src)
            text = "; ".join(cmds) or f"{name} {src}"
            ev(Event(ts, "act", redact(text), act=command_act(text) if cmds else "other", tool=name, cwd=tl.cwd, open=True))
    tl.background = [sessions[s] for s in running if s in sessions]
    return tl


def _codex_records(path: str):
    """The records of a rollout. Before October 2025 they had no envelope and only the first line had a
    time, so every event of such a file carries the time the session began."""
    began = ""
    for e in _lines(path):
        if "payload" in e:
            yield e
        elif "instructions" in e and "id" in e:
            began = e.get("timestamp", "")
            yield {"type": "session_meta", "timestamp": began, "payload": e}
        elif e.get("type") == "message":
            text = _parts(e.get("content"))
            cwd = re.search(r"<cwd>(.*?)</cwd>", text)
            if cwd:
                yield {"type": "turn_context", "timestamp": began, "payload": {"cwd": cwd.group(1)}}
            elif not text.startswith("<user_instructions>"):
                kind = "agent_message" if e.get("role") == "assistant" else "user_message"
                yield {"type": "event_msg", "timestamp": began, "payload": {"type": kind, "message": text}}
        elif e.get("type") == "reasoning":
            text = _parts(e.get("summary"))
            yield {"type": "event_msg", "timestamp": began, "payload": {"type": "agent_reasoning", "text": text}}
        elif e.get("type"):
            yield {"type": "response_item", "timestamp": began, "payload": e}


def _parts(c) -> str:
    if isinstance(c, str):
        return c
    return "\n".join(x.get("text", "") for x in c or [] if isinstance(x, dict) and isinstance(x.get("text"), str))


def _codex_item(tl: Timeline, p: dict, done: float) -> None:
    i, ev = p.get("item") or {}, tl.events.append
    t = i.get("type")
    ts = epoch(p.get("started_at_ms") or 0) or done
    end = epoch(p.get("completed_at_ms") or 0) or done
    cwd = _local(i.get("cwd") or "") or tl.cwd
    if t == "UserMessage":
        text = _parts(i.get("content"))
        ev(Event(ts, "prompt", redact(text).strip(), prompt_source(text)))
    elif t == "AgentMessage":
        ev(Event(end, "say", redact(_parts(i.get("content"))).strip(), final=i.get("phase") == "final_answer"))
    elif t == "Reasoning":
        text = "\n".join(s if isinstance(s, str) else s.get("text", "") for s in i.get("summary_text") or [])
        if text.strip():
            ev(Event(end, "thought", redact(text).strip()))
        else:
            tl.hidden_thoughts += 1
    elif t == "Plan" or t == "TodoList":
        ev(Event(end, "plan", redact(i.get("text", "")),
                 steps=[(_state(s.get("status")), redact(s.get("text") or s.get("step", ""))) for s in i.get("items") or []]))
    elif t == "CommandExecution":
        cmd, code = shell_text(i.get("command")), i.get("exit_code")
        d = i.get("duration") or {}
        out = i.get("aggregated_output")
        if out is None:
            out = (i.get("stdout") or "") + (i.get("stderr") or "")
        ev(Event(ts, "act", redact(cmd), act=command_act(cmd), tool="exec", cwd=cwd, code=code,
                 ok=None if code is None else code == 0, out=tail(out),
                 secs=d.get("secs", 0) + d.get("nanos", 0) / 1e9 if d else end - ts))
    elif t == "FileChange":
        files = _codex_files(i.get("changes"), cwd)
        ok = i.get("status") == "completed"
        ev(Event(end, "act", ", ".join(f["path"] for f in files), act="edit", tool="apply_patch", cwd=cwd, ok=ok,
                 out="" if ok else tail(i.get("stderr")), files=files if ok else []))
    elif t == "ImageView":
        ev(Event(end, "act", _local(i.get("path", "")), act="look", tool="view_image", ok=True))
    elif t == "Extension":
        text = i.get("query") or i.get("revisedPrompt") or i.get("kind", "")
        ev(Event(end, "act", redact(text), act="search" if "search" in i.get("kind", "") else "other",
                 tool=i.get("kind", ""), ok=not i.get("failure"), out=i.get("savedPath") or ""))
    elif t in ("McpToolCall", "WebSearch"):
        ev(Event(end, "act", redact(f"{i.get('tool', '')} {json.dumps(i.get('arguments') or i.get('query') or '')}"),
                 act="search" if t == "WebSearch" else "other", tool=t, ok=i.get("status") != "failed"))
    elif t not in ("ContextCompaction", None):        # compaction has its own record
        ev(Event(end, "act", f"{t} {i.get('kind') or i.get('tool') or ''}".strip(), act="other", tool=t))


def _codex_legacy_call(ts: float, name: str, src: str, cwd: str) -> Event:
    if name == "apply_patch" or src.lstrip().startswith("*** Begin Patch"):
        files = _patch_files(src, cwd)
        return Event(ts, "act", ", ".join(f["path"] for f in files), act="edit", tool=name, cwd=cwd, files=files, open=True)
    try:
        a = json.loads(src)
    except ValueError:
        a = {}
    cmd = shell_text(a.get("command", a.get("cmd", ""))) if isinstance(a, dict) else ""
    if "*** Begin Patch" in cmd:
        files = _patch_files(cmd, a.get("workdir") or cwd)
        return Event(ts, "act", ", ".join(f["path"] for f in files), act="edit", tool=name, cwd=cwd, files=files, open=True)
    if cmd:
        return Event(ts, "act", redact(cmd), act=command_act(cmd), tool=name, cwd=a.get("workdir") or cwd, open=True)
    return Event(ts, "act", redact(f"{name} {src}"), act="other", tool=name, cwd=cwd, open=True)


def _codex_legacy_result(c: Event, out: str, ts: float) -> None:
    m = re.search(r'(?:Exit code|exited with code):? (\d+)|"exit_code"\s*:\s*(\d+)', out)
    c.open, c.secs, c.out = False, max(0.0, ts - c.ts), tail(out)
    c.code = int(m.group(1) or m.group(2)) if m else None
    c.ok = None if c.code is None else c.code == 0
    if c.files and c.ok is False:
        c.files = []


# ---------------------------------------------------------------- Antigravity

_AGY_READ = {"read_file": "Path", "view_file": "AbsolutePath", "list_dir": "DirectoryPath", "grep_search": "Query"}
_AGY_EDIT = {"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
_AGY_CODE = re.compile(r"exited with code:? (-?\d+)")
_AGY_JOB = re.compile(r'Task id "([^"]+)" finished with result:')


def read_agy(path: str) -> Timeline:
    from sources import agy_store as ag
    first, parse = ag._first, ag._safe_parse
    if not path.endswith(".db"):                     # the readable log beside a conversation
        cid = path.split("/brain/")[1].split("/")[0] if "/brain/" in path else ""
        path = os.path.join(path.split("/brain/")[0], "conversations", cid + ".db")
        if not cid or not os.path.isfile(path):
            raise ValueError("this log has no conversation database beside it")
    cid = os.path.splitext(os.path.basename(path))[0]
    tl = Timeline("agy", cid, path)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

    def s(b) -> str:
        return b.decode("utf8", "replace") if isinstance(b, bytes) else ""

    def when(meta: dict, f: int) -> float:
        d = parse(first(meta, f) or b"")
        sec = first(d, 1)
        return sec + (first(d, 2) or 0) / 1e9 if isinstance(sec, int) else 0.0

    ev = tl.events.append
    jobs: dict[str, Event] = {}
    t0 = 0.0
    try:
        row = con.execute("select data from trajectory_metadata_blob limit 1").fetchone()
        if row and row[0]:
            tl.cwd = ag._uri_to_path(first(parse(first(parse(row[0]), 1) or b""), 1) or b"") or ""
        for idx, typ, status, meta, payload in con.execute(
                "select idx, step_type, status, metadata, step_payload from steps order by idx"):
            md, pd = parse(meta or b""), parse(payload or b"")
            ts = when(md, 1) or t0
            t0 = ts
            if typ == ag.STEP_USER_INPUT:
                text = s(first(parse(first(pd, 19) or b""), 2))
                ev(Event(ts, "prompt", redact(text).strip(), prompt_source(text)))
                tl.turn_open = True
            elif typ == ag.STEP_PLANNER_RESPONSE:
                b = parse(first(pd, 20) or b"")
                u = parse(first(md, ag.META_USAGE) or b"")
                tl.tokens_out += first(u, 3) or 0
                tl.context_used = (first(u, 2) or 0) + (first(u, 5) or 0) or tl.context_used
                if s(first(b, 3)).strip():
                    ev(Event(ts, "thought", redact(s(first(b, 3))).strip()))
                calls = b.get(ag.PLANNER_PAYLOAD_TOOL_CALL, [])
                if s(first(b, 1)).strip():
                    ev(Event(ts, "say", redact(s(first(b, 1))).strip(), final=not calls))
                tl.turn_open = bool(calls) or status not in (3, 6, 7)
                if not tl.turn_open:
                    ev(Event(ts, "turn_end"))
            elif typ == 17:                          # the model call failed
                text = s(first(parse(first(parse(first(pd, 24) or b""), 3) or b""), 1)) or "the model call failed"
                ev(Event(ts, "stop", redact(text), stop_text(text)))
                tl.turn_open = False
            elif typ == 23:
                ev(Event(ts, "compact"))
            elif typ == 101:
                text = s(first(parse(first(pd, 114) or b""), 1))
                m = _AGY_JOB.search(text)
                c = jobs.get(m.group(1)) if m else None
                if c:
                    x = _AGY_CODE.search(text)
                    c.open, c.secs, c.out = False, max(0.0, ts - c.ts), tail(text)
                    c.code = int(x.group(1)) if x else None
                    c.ok = None if c.code is None else c.code == 0
                ev(Event(ts, "prompt", tail(text, 600), "notice"))
            elif first(md, ag.META_TOOL_CALL):
                td = parse(first(md, ag.META_TOOL_CALL))
                name = s(first(td, ag.TOOL_NAME) or first(td, ag.TOOL_NAME_ALT))
                c = _agy_call(ts, name, ag._json_args(first(td, ag.TOOL_ARGS_JSON)), tl.cwd)
                res = parse(first(parse(first(pd, 140) or b""), 2) or b"")
                out = s(first(res, 1)) or s(first(parse(first(pd, 31) or b""), 2))
                ended = when(md, 8)
                c.secs = max(0.0, ended - ts) if ended else None
                c.open, c.out = status not in (3, 6, 7), tail(out)
                x = _AGY_CODE.search(out[:200]) if name == "run_command" else None
                c.code = int(x.group(1)) if x else None
                c.ok = False if status in (6, 7) else None if c.open else (c.code == 0 if x else True)
                if name == "run_command":
                    job = s(first(parse(first(pd, 148) or b""), 1))
                    if job:
                        jobs[job] = c
                        if not x and status == 3:
                            c.open, c.ok = True, None
                if c.act == "edit":
                    d = parse(first(parse(first(res, 6) or b""), 2) or b"")
                    n = parse(first(d, 4) or b"")
                    if c.ok and c.files:
                        c.files[0].update(plus=first(n, 1) or c.files[0]["plus"], minus=first(n, 2) or 0,
                                          change="new" if out.startswith("Created") else "edit")
                    else:
                        c.files = []
                ev(c)
                if name == "update_steps":
                    a = ag._json_args(first(td, ag.TOOL_ARGS_JSON)).get("steps")
                    a = ag._list(a) if hasattr(ag, "_list") else (json.loads(a) if isinstance(a, str) else a)
                    ev(Event(ts, "plan", steps=[(_state(x.get("status")), redact(x.get("title", ""))) for x in a or []]))
                tl.turn_open = True
    finally:
        con.close()
    tl.background = [c for c in jobs.values() if c.open]
    _agy_model(tl)
    _agy_title(tl)
    return tl


def _agy_call(ts: float, name: str, a: dict, cwd: str) -> Event:
    c = Event(ts, "act", tool=name, cwd=a.get("Cwd") or cwd)
    path = a.get("Path") or a.get("TargetFile") or a.get("AbsolutePath") or ""
    if name == "run_command":
        c.text, c.note = redact(a.get("CommandLine", "")), redact(a.get("toolSummary"))
        c.act = command_act(c.text)
    elif name in _AGY_EDIT:
        body = a.get("Content") or a.get("CodeContent") or ""
        c.act, c.text = "edit", path
        c.files = [{"path": path, "change": "edit", "plus": len(str(body).splitlines()), "minus": 0}]
    elif name in _AGY_READ:
        c.act, c.text = "read", str(a.get(_AGY_READ[name]) or path)
        if re.search(r"\.(png|jpe?g|webp|gif)$", c.text, re.I):
            c.act = "look"
    elif name in ("manage_task", "command_status", "schedule"):
        c.act, c.text = "wait", f"{name} {a.get('Action', '')} {a.get('TaskId', '').rsplit('/', 1)[-1]}".strip()
    elif name == "invoke_subagent":
        c.act, c.text = "agent", redact(str(a.get("toolSummary") or a.get("Prompt") or a))[:300]
    elif name == "send_message":
        c.act, c.text = "mail", redact(str(a.get("Message") or a))
    elif name == "search_web":
        c.act, c.text = "search", redact(str(a.get("query") or a.get("Query") or ""))
    else:
        c.act, c.text = "other", redact(f"{name} {a.get('toolSummary') or ''}").strip()
    return c


def _agy_model(tl: Timeline) -> None:
    log = os.path.join(os.path.dirname(os.path.dirname(tl.path)), "brain", tl.id, ".system_generated", "logs", "transcript.jsonl")
    if os.path.isfile(log):
        for e in _lines(log):
            if e.get("model"):
                tl.model, _, tl.effort = e["model"].rpartition("-")
                if tl.effort not in ("low", "medium", "high", "xhigh"):
                    tl.model, tl.effort = e["model"], ""
                return


def _agy_title(tl: Timeline) -> None:
    db = os.path.join(os.path.dirname(os.path.dirname(tl.path)), "conversation_summaries.db")
    if os.path.isfile(db):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = con.execute("select title from conversation_summaries where conversation_id=?", (tl.id,)).fetchone()
            con.close()
            tl.title = redact(row[0]) if row else ""
        except sqlite3.Error:
            pass
