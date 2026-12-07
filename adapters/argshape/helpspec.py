"""Learn a binary's option surface from its own --help.

Runs only off the hot path (after a usage failure, or `argshape learn`), at
most once per binary build: the result is keyed by the binary's identity
(device, inode, mtime, size), so an upgrade re-learns and a rebuild of the
same version does too.

Safety before parsing: running `X --help` executes X. A program that treats
`--help` as data (a naive script) would run its real action. So help is only
requested from programs that already proved they parse arguments (they just
printed a usage error) or that are ELF binaries / scripts that visibly use an
arg parser, never from a deny-list of destructive commands, always with
stdin closed, pagers disabled, no TTY, and a hard timeout.
"""
from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field

NEVER_RUN = {
    "rm", "rmdir", "dd", "mkfs", "shred", "shutdown", "reboot", "poweroff",
    "halt", "kill", "pkill", "killall", "truncate", "wipefs", "fdisk",
    "parted", "sudo", "su", "doas", "passwd", "crontab", "at", "init",
    "telinit", "mount", "umount", "swapoff",
}
SCRIPT_PARSER_HINT = re.compile(
    rb"argparse|click|typer|docopt|getopts|getopt|optparse|commander|yargs|"
    rb"clap|cobra|flag\.Parse|--help|usage\(\)|Usage:", re.I)

# Short options whose letter is a symbol that this parser used to skip: ugrep -% -%% -@ -+ -^,
# rsync -@, zstd -#. core._dash_word shares this set: a `-` word led by one of these that the spec
# lacks is never called an operand, so a spec learned before they were parsed cannot misfire.
# (`-?` was always parsed, so a spec without it really does not have it.)
SYMBOL_OPTS = "%@+#^~"
_SYM = re.escape(SYMBOL_OPTS)

# One option-spec line: leading indent, then options separated by ", " or
# " | ", then (two+ spaces or end) the description.
OPT_LINE = re.compile(r"^\s{0,12}(-{1,2}[\[A-Za-z0-9?" + _SYM + r"].*?)(?:\s{2,}|\t|$)")
# A symbol option is its letter(s) alone, never followed by a word character or `]` (that is
# `[-+]NUM`, a number's sign, not an option).
OPT_TOKEN = re.compile(
    r"(?<![\w-])(-{1,2}(?:\[no-\])?(?:[A-Za-z0-9?][\w.\-]*|[" + _SYM + r"]+(?![\w\]])))"
    r"(\[?[= ]?(?:<[^>]+>|\[[^\]]+\]|[A-Z][A-Z0-9_\-]*\b|\{[^}]+\}|"
    r"(?:int|uint|string|strings|duration|float|bool|value|list|path|file|num|n)\b))?")
SECTION_CMDS = re.compile(r"^\s*(?:[A-Za-z][\w -]{0,40}\s)?(?:sub-?)?(?:commands|actions)\s*:?\s*$", re.I)
SECTION_ANY = re.compile(r"^\S.*:\s*$|^[A-Z][A-Z ]+$")
CMD_LINE = re.compile(r"^\s{1,8}([a-z][a-z0-9_\-]{0,30}):?(?:,\s*[a-z][\w\-]*)*(?:\s{2,}|\t|\s*$)")


@dataclass
class Spec:
    opts: dict[str, bool] = field(default_factory=dict)   # name -> takes_arg
    subcmds: list[str] = field(default_factory=list)
    source: str = ""
    version: str = ""

    def has(self, opt: str) -> bool:
        return opt in self.opts

    def to_json(self) -> dict:
        return {"opts": self.opts, "subcmds": self.subcmds,
                "source": self.source, "version": self.version}

    @classmethod
    def from_json(cls, d: dict) -> "Spec":
        return cls(dict(d.get("opts", {})), list(d.get("subcmds", [])),
                   d.get("source", ""), d.get("version", ""))


def parse_help(text: str) -> Spec:
    spec = Spec()
    in_cmds = False
    for line in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m|.\x08", "", line)   # ANSI and man overstrike
        brace = re.match(r"^(?:usage:.*?\s|\s+)\{([\w,\-]+)\}", line, re.I)
        if brace:   # argparse subparsers: {list,show}
            for c in brace.group(1).split(","):
                if c and c not in spec.subcmds:
                    spec.subcmds.append(c)
            continue
        if SECTION_CMDS.match(line):
            in_cmds = True
            continue
        if in_cmds and line.strip() and SECTION_ANY.match(line):
            in_cmds = False
        if in_cmds:
            m = CMD_LINE.match(line)
            if m and m.group(1) not in spec.subcmds:
                spec.subcmds.append(m.group(1))
            continue
        m = OPT_LINE.match(line)
        if not m:
            continue
        head = m.group(1)
        line_names: list[str] = []
        line_takes = False
        for tm in OPT_TOKEN.finditer(head):
            name, arg = tm.group(1), tm.group(2)
            takes = bool(arg and arg.strip("[ =")) and not (arg or "").startswith("[")
            if name.startswith("--[no-]"):
                base = name[7:]
                spec.opts.setdefault("--" + base, takes)
                spec.opts.setdefault("--no-" + base, takes)
                continue
            name = name.rstrip(".,;")
            if "=" in name:
                name, takes = name.split("=", 1)[0], True
            if len(name) < 2 or name in ("--", "-"):
                continue
            spec.opts[name] = spec.opts.get(name, False) or takes
            line_names.append(name)
            line_takes = line_takes or takes
        # GNU writes the value once: `-e, --regexp=PATTERNS`. Aliases share the arity.
        if line_takes and ("," in head or "|" in head):
            for name in line_names:
                spec.opts[name] = True
    if not spec.subcmds:
        # Help without a "Commands:" heading (git groups commands under prose
        # headings): take indented `name   description` lines, if there are many.
        loose = []
        for line in text.splitlines():
            m = re.match(r"^\s{2,8}([a-z][a-z0-9_\-]{1,30})\s{2,}\S", line)
            if m and m.group(1) not in loose:
                loose.append(m.group(1))
        if len(loose) >= 5:
            spec.subcmds = loose
    return spec


def _resolve(prog: str, path_env: str | None) -> str | None:
    if "/" in prog:
        return prog if os.access(prog, os.X_OK) else None
    for d in (path_env or os.environ.get("PATH", "")).split(":"):
        p = os.path.join(d or ".", prog)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def safe_to_run(path: str, name: str, proven_parser: bool) -> bool:
    base = os.path.basename(name)
    if base in NEVER_RUN or base.startswith("mkfs"):
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(4)
            if head == b"\x7fELF":
                return True
            if head[:2] != b"#!":
                return False
            body = head + f.read(256 * 1024)
    except OSError:
        return False
    return proven_parser or bool(SCRIPT_PARSER_HINT.search(body))


PROBE_CAP_S = 25.0   # budget for all probes of one hook, inside the 30 s the post hook is given
_deadline: float | None = None


@contextlib.contextmanager
def budget(cap: float | None = None):
    """Share one deadline among every probe made inside the block (nested blocks keep
    the outer one), so fallback flags and several binaries cannot add up past it."""
    global _deadline
    outer = _deadline
    if outer is None:
        _deadline = time.monotonic() + (PROBE_CAP_S if cap is None else cap)
    try:
        yield
    finally:
        _deadline = outer


def _budget_spent() -> bool:
    return _deadline is not None and time.monotonic() >= _deadline


def _group_progress(pgrp: int):
    """(any member running or on disk, total cpu ticks) of a process group, from /proc;
    None when /proc is unreadable. A shell wrapper sleeps while its child works."""
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return None
    running, ticks, found = False, 0, False
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                rest = f.read().rsplit(")", 1)[1].split()
            if int(rest[2]) != pgrp:
                continue
            found = True
            running = running or rest[0] in "RD"
            ticks += sum(int(x) for x in rest[11:15])   # own and reaped children
        except (OSError, ValueError, IndexError):
            continue
    return (running, ticks) if found else None


def run_patient(cmd: list[str], patience: float, cap: float | None = None, **kw):
    """Run a probe that may start slowly on a loaded host. `patience` is how long the
    child may make no progress, not how long it may take: a process group that used CPU
    since the last look, or has a member runnable or waiting on the disk (a cold start on
    a loaded host), is slow and keeps running. A group that slept through a whole interval
    with no CPU use is hung and is killed. The deadline of the enclosing budget(), or
    `cap` when there is none, bounds the total. Without /proc the wall-clock `patience`
    applies as before. Raises subprocess.TimeoutExpired like subprocess.run."""
    deadline = _deadline
    if deadline is None or cap is not None:
        own = time.monotonic() + (PROBE_CAP_S if cap is None else cap)
        deadline = own if deadline is None else min(deadline, own)
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(cmd, 0)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True, **kw)
    last = _group_progress(proc.pid)
    while True:
        try:
            wait = max(0.0, min(patience, deadline - time.monotonic()))
            out, err = proc.communicate(timeout=wait)
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            now = _group_progress(proc.pid)
            moving = bool(now) and (now[0] or last is None or now[1] != last[1])
            last = now
            if not moving or time.monotonic() >= deadline:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                # Not communicate(): a grandchild that left the group can hold the pipes open.
                proc.stdout.close()
                proc.stderr.close()
                proc.wait()
                raise


def run_help(path: str, ctx: list[str], timeout: float = 2.0) -> str:
    env = dict(os.environ)
    env.update({"PAGER": "cat", "MANPAGER": "cat", "GIT_PAGER": "cat",
                "LESS": "-FRX", "NO_COLOR": "1", "TERM": "dumb",
                "LC_ALL": "C.UTF-8", "COLUMNS": "200"})
    best = ""
    for flag in ("--help", "-h"):
        if _budget_spent():
            break
        try:
            p = run_patient([path, *ctx, flag], timeout, env=env)
        except (subprocess.TimeoutExpired, OSError):
            continue
        out = (p.stdout + b"\n" + p.stderr).decode("utf-8", "replace")
        if _score(out) > _score(best):
            best = out
        if _score(best) >= 3:
            break
    return best


def _score(text: str) -> int:
    sp = parse_help(text)
    return len(sp.opts) + len(sp.subcmds)


def version_of(path: str, timeout: float = 1.5) -> str:
    # Flags only: a bare `version` word is an arbitrary verb to a script
    # (and a network call for some CLIs).
    for flag in ("--version", "-V"):
        if _budget_spent():
            break
        try:
            p = run_patient([path, flag], timeout,
                            env={**os.environ, "NO_COLOR": "1", "TERM": "dumb"})
        except (subprocess.TimeoutExpired, OSError):
            continue
        out = (p.stdout or p.stderr).decode("utf-8", "replace").strip()
        if p.returncode == 0 and out and re.search(r"\d+\.\d+", out):
            return out.splitlines()[0][:120]
    return ""


def learn(prog: str, ctx: list[str], path_env: str | None = None,
          proven_parser: bool = False) -> Spec | None:
    path = _resolve(prog, path_env)
    if not path or not safe_to_run(path, prog, proven_parser):
        return None
    text = run_help(path, ctx)
    spec = parse_help(text)
    if not spec.opts and not spec.subcmds:
        return None
    spec.source = "help"
    return spec


def nearest(token: str, candidates, limit: int = 4) -> list[str]:
    """Candidates ranked by edit distance to token, then shared prefix."""
    scored = []
    for c in candidates:
        d = distance(token.lstrip("-"), c.lstrip("-"))
        if c.startswith(token) or token.startswith(c):
            d = min(d, 1)
        scored.append((d, -len(os.path.commonprefix([token, c])), c))
    scored.sort()
    return [c for d, _, c in scored[:limit] if d <= max(2, len(token) // 3)]


def distance(a: str, b: str) -> int:
    """Damerau-Levenshtein (optimal string alignment)."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = a[i - 1] != b[j - 1]
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


def unique_fix(bad: str, spec: Spec) -> str | None:
    """A correction only when exactly one option is an obvious match.

    Obvious = unique unambiguous long-option prefix (getopt semantics), or the
    single option at Damerau distance 1 with the same dash count, or a dash
    count slip (`-limit` for `--limit`, `--n` for `-n`).
    """
    if bad in spec.opts:
        return None
    name = bad.lstrip("-")
    # dash-count slip
    for cand in ("--" + name, "-" + name):
        if cand != bad and cand in spec.opts:
            return cand
    same_dash = [o for o in spec.opts if (o.startswith("--")) == bad.startswith("--")]
    if bad.startswith("--") and len(name) >= 3:
        pref = [o for o in same_dash if o.startswith(bad)]
        if len(pref) == 1:
            return pref[0]
    if len(name) >= 4:
        close = [o for o in same_dash if distance(o.lstrip("-"), name) == 1]
        if len(close) == 1:
            return close[0]
    return None
