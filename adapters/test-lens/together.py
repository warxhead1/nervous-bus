"""test-lens together: join finished lanes in one tree and judge them there once. See `test-lens --help`."""
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import defaultdict

TREES = os.path.expanduser(os.environ.get("TEST_LENS_TREES", "~/data2/worktrees"))
LOGS = os.path.expanduser(os.environ.get("TEST_LENS_LOGS", "~/.cache/test-lens/together"))
# A line of a runner's output that names something red: pytest, cargo, go, node's reporters, a gate's own FAIL lines.
RED = re.compile(r"\bFAIL(?:ED)?\b|^\s*(?:✖|not ok\b)|^ERROR\b|\btest at ")
SUMS = re.compile(r"^\W*(?:test result: )?FAILED\W*(?:\(|\d|$|\.)|^FAIL\s*$|^=+ .*failed|\b0 failed|failing tests:")    # a count, not a test
FULL = (("scripts/gate.sh", "bash scripts/gate.sh"), ("gate.sh", "bash gate.sh"), ("Makefile", "make test"))
NOTHING_RAN = (4, 5)                                             # pytest's exit codes for "no such file" and "no such test"


def sh(tree, *a, ok=True):
    return subprocess.run(["git", "-C", tree, *a], capture_output=True, text=True, check=ok)


def out(tree, *a):
    return sh(tree, *a).stdout.strip()


def home(root):
    """The project's name, the same from each of its worktrees."""
    common = os.path.realpath(os.path.join(root, out(root, "rev-parse", "--git-common-dir")))
    return os.path.basename(os.path.dirname(common) if os.path.basename(common) == ".git" else common).removesuffix(".git")


def unsaved(root):
    """branch -> how many files its checkout has not committed. The joined tree does not hold those."""
    n, at = {}, ""
    for line in out(root, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            at = line[9:]
        elif line.startswith("branch refs/heads/") and os.path.isdir(at):
            n[line[18:]] = len(sh(at, "status", "--porcelain", ok=False).stdout.splitlines())
    return n


def join(tree, base, lanes, dirty):
    """Merge each lane in turn. One that does not fit is left out and the others go on."""
    sh(tree, "checkout", "-q", "--detach", base)
    owner, joined, left = defaultdict(list), [], []
    for lane in lanes:
        files = out(tree, "diff", "--name-only", f"{base}...{lane}").splitlines()
        m = sh(tree, "merge", "--no-ff", "-m", f"Merge {lane}", lane, ok=False)
        if m.returncode:
            clash = out(tree, "diff", "--name-only", "--diff-filter=U").splitlines()
            sh(tree, "merge", "--abort", ok=False)
            left.append({"lane": lane, "clash": {f: owner[f] or ["the trunk"] for f in clash},
                         **({} if clash else {"why": (m.stderr or m.stdout).strip()[-300:]})})
            continue
        for f in files:
            owner[f].append(lane)
        joined.append({"lane": lane, "sha": out(tree, "rev-parse", "--short", lane), "files": len(files),
                       **({"not_committed": dirty[lane]} if dirty.get(lane) else {})})
    return owner, joined, left


def outside():
    """The caller's environment without this tool's own Python, so that `python3` in a command means the project's."""
    own = os.environ.get("VIRTUAL_ENV", "")
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV" and not k.startswith("GIT_")}
    if own:
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if not p.startswith(own))
    return env


def run(tree, cmd, log):
    t = time.monotonic()
    with open(log, "ab") as fh:
        fh.write(f"\n$ {cmd}\n".encode())
        fh.flush()
        start = fh.tell()
        code = subprocess.run(["bash", "-c", cmd], cwd=tree, env=outside(), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT).returncode
    with open(log, "rb") as fh:
        fh.seek(start)
        return code, round(time.monotonic() - t, 1), fh.read().decode("utf-8", "replace")


def reds(text, tests):
    """({(file, name or ''): line} of the known tests that the red lines of a run name, the red lines that name none)."""
    by_name, by_file, found, other = defaultdict(list), defaultdict(list), {}, []
    for d in tests:
        by_name[d["name"]].append(d)
        by_file[os.path.basename(d["file"])].append(d)
    for line in text.splitlines():
        if not RED.search(line):
            continue
        words = set(re.findall(r"\w[\w.-]*\w", line))
        files = [w for w in words if w in by_file]
        named = [d for w in words if w not in by_file for d in by_name.get(w, []) if not files or os.path.basename(d["file"]) in files]
        for d in named:
            found.setdefault((d["file"], d["name"]), line.strip()[:200])
        if not named and not files and not SUMS.search(line):
            other.append(line.strip()[:200])
        if not named:
            for f in files:
                found.setdefault((by_file[f][0]["file"], ""), line.strip()[:200])
    # A file that is red by one of its tests is not listed a second time as a whole.
    return {k: v for k, v in found.items() if k[1] or not any(o[0] == k[0] and o[1] for o in found)}, other


class Joint:
    def __init__(self, tree, base, head, owner, joined, log, repo, commands):
        self.tree, self.base, self.head, self.owner, self.joined, self.log = tree, base, head, owner, joined, log
        self.repo, self.commands = repo, commands
        self.start, _ = repo.changed(base)
        self.tests = [d for d in repo.defs if d["test"]]
        self.unsorted = []                                       # red lines that name no test the map knows

    def judge(self, cmd):
        """(seconds, what is red): whose change reaches it, and whether it is red again alone, here and on the trunk."""
        code, s, text = run(self.tree, cmd, self.log)
        if not code:
            return s, []
        last = next((x.strip()[:200] for x in reversed(text.splitlines()) if x.strip()), f"exit {code}")
        rows, (known, other) = [], reds(text, self.tests)
        self.unsorted += other
        for (f, name), line in (known or {("", ""): last}).items():
            mine = [d for d in self.tests if d["file"] == f and name in ("", d["name"])]
            rows.append({"test": name or os.path.basename(f), "file": f, "says": line, "whose": self.whose(mine),
                         "again": self.commands(self.repo, mine)[0] if mine else cmd})
        alone = {x["again"]: run(self.tree, x["again"], self.log)[0] != 0 for x in rows if x["again"] != cmd}
        new = set(out(self.tree, "diff", "--name-only", "--diff-filter=A", self.base, self.head).splitlines())
        sh(self.tree, "checkout", "-q", "--detach", self.base)
        try:
            trunk = {}
            for c, f in {(x["again"], x["file"]) for x in rows}:
                # A test that a lane brings along cannot be red on the trunk: there it does not exist.
                trunk[c] = f not in new and not any(n in c for n in new) and run(self.tree, c, self.log)[0] not in (0, *NOTHING_RAN)
        finally:
            sh(self.tree, "checkout", "-q", "--detach", self.head)
        return s, [{**x, "red_alone": alone.get(x["again"], True), "red_on_trunk": trunk[x["again"]]} for x in rows]

    def whose(self, mine):
        goal, found = {id(d) for d in mine}, []
        for lane in self.joined:
            touched = {n for n in self.start if lane["lane"] in self.owner[self.repo.defs[n]["file"]]}
            if any(id(self.repo.defs[n]) in goal for n in self.repo.reach(touched, 6)):
                found.append(lane["lane"])
        return found or [x["lane"] for x in self.joined]


def together(root, lanes, base, full, Repo, commands):
    tree = os.path.join(TREES, home(root), "together")
    os.makedirs(LOGS, exist_ok=True)
    os.makedirs(os.path.dirname(tree), exist_ok=True)
    log = os.path.join(LOGS, f"{home(root)}-{time.strftime('%m%d-%H%M%S')}.log")
    with open(tree + ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "error": f"another joint run is using {tree}"}
        base = out(root, "rev-parse", base + "^{commit}")
        if not os.path.isdir(tree):
            sh(root, "worktree", "add", "-q", "--detach", tree, base)
        elif out(tree, "status", "--porcelain", "-uno"):
            return {"ok": False, "error": f"{tree} has changes that are not committed. Look whose they are first."}
        before = out(tree, "rev-parse", "--short", "HEAD")
        owner, joined, left = join(tree, base, lanes, unsaved(root))
        head = out(tree, "rev-parse", "HEAD")
        r = {"ok": False, "tree": tree, "head": head, "base": base[:10], "tree_was_at": before, "joined": joined, "left_out": left,
             "same_file": {f: ls for f, ls in owner.items() if len(ls) > 1}, "log": log}
        if not joined:
            return {**r, "error": "no lane fits on the trunk"}
        print(f"joined {len(joined)} of {len(lanes)}, now testing. Follow: tail -f {log}", file=sys.stderr, flush=True)
        j = Joint(tree, base, head, owner, joined, log, Repo(tree), commands)
        picked = commands(j.repo, [j.repo.defs[n] for n in j.repo.reach(j.start, 2)])
        red, took = [], 0.0
        for cmd in picked:
            s, bad = j.judge(cmd)
            took, red = took + s, red + bad
        r["picked"] = {"run": picked, "s": round(took, 1)}
        full = full or next((c for f, c in FULL if os.path.exists(os.path.join(tree, f))), "")
        if full in ("", "none") or any(not x["red_on_trunk"] and x["red_alone"] for x in red):
            r["full"] = {"run": full, "skipped": "no command for the whole suite: give --full" if full in ("", "none") else "something is red already"}
        else:
            s, bad = j.judge(full)
            red += [x for x in bad if x["again"] not in {o["again"] for o in red}]
            r["full"] = {"run": full, "s": s, "green": not bad}
        r["red"] = [x for x in red if not x["red_on_trunk"] and x["red_alone"]]
        # Red in the crowd, green by itself on the same tree: nobody's change, but a test to repair.
        r["flaky"] = [{k: v for k, v in x.items() if k in ("test", "file", "says", "again")} for x in red if not x["red_on_trunk"] and not x["red_alone"]]
        r["red_lines_of_no_known_test"] = list(dict.fromkeys(j.unsorted))[:20]
        r["red_on_the_trunk_too"] = [x for x in red if x["red_on_trunk"]]
        r["ok"] = bool(r["full"].get("green"))
        return r


def main(root, lanes, base, full, Repo, commands):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))      # so that a stopped run still puts its tree back
    r = together(root, lanes, base, full, Repo, commands)
    print(json.dumps(r, indent=1, ensure_ascii=False))
    return 0 if r["ok"] else 1
