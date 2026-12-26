"""Which KIND of work loads the host, for which lane and command, and what each test or build job costs.

`who-is-loading --watch` ticks every 2 s, reads one line of /proc/<pid>/stat per process, and adds each
CPU-second to a bucket (project, lane, op, what). A process's command line, cwd and cgroup are read once, when
it first appears or changes its name, so a tick costs about 40 ms. Disk traffic comes from /proc/<pid>/io every
10 s, graphics time from the DRM driver's /proc/<pid>/fdinfo every 10 s (amdgpu, i915, xe; NVIDIA reports none), memory from /proc/<pid>/status (large processes every tick, the others every 10 s). Once a minute it
writes the buckets, the exact pressure-stall seconds, each disk's traffic and latency, and one row per finished
job to work.sqlite3. hl_stalls.py charges the stall seconds to the buckets.

op    what the process does right now: build, test, blender, video, browser, app, agent, hooks, ...
what  the command the agent, runner or timer started, short enough to be the same in every lane: `node shot.mjs`,
      `cargo test -p core`, `blender fit.py`. A browser that a script opened belongs to that script.
job   the outermost build, test, gate or render command. A `cargo test` job splits into its build part (rustc,
      linker) and its test part (the test binary).
lane  the worktree, checkout or evidence folder the work runs in, else the agent's own.

Read-only: it never signals or reweights anything.
"""
import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import hl_interval
import hl_procs

DEFAULT_DB = Path(os.environ.get("NERVOUS_HOST_WORK_DB",
                                 str(Path.home() / ".cache/nervous-bus/host-load/work.sqlite3")))
HOME = hl_procs.HOME
CLK = hl_procs.CLK_TCK
AGENTS = frozenset({"claude", "codex", "agy", "gemini", "cursor-agent"})

_WORKTREE = re.compile(r"^" + HOME + r"/data2/worktrees/([^/\s]+)/([^/\s]+)")
_EVIDENCE = re.compile(r"^" + HOME + r"/data\d?/orca(?:-evidence)?/([^/\s]+)/_evidence/(?:\d{4}-\d\d-\d\d/)?([^/\s]+)")
_ORCA = re.compile(r"^" + HOME + r"/data\d?/orca(?:-evidence)?/([^/\s]+)(?:/([^/\s]+))?")
_CHECKOUT = re.compile(r"^" + HOME + r"/projects/([^/\s]+)")
_CACHE = re.compile(r"^" + HOME + r"/(?:data\d?/cache|\.cache)/([^/\s]+)")

BUILD = frozenset("""rustc cc1 cc1plus cc c++ gcc g++ clang clang++ ld ld.lld lld mold rust-lld as collect2 sccache
 compile link asm cgo esbuild tsc dxc slangc glslc javac ninja cmake wasm-opt wasm-bindgen build-script-bu""".split())
DESKTOP = frozenset("""kwin_wayland plasmashell Xwayland firefox konsole dolphin pipewire wireplumber krunner kded6
 orca-ide orca-terminal-h orca-agents orca-sidecar gitstatusd ananicy-cpp""".split())
DATABASE = frozenset("postgres valkey-server redis-server dolt mysqld mongod etcd".split())
SHELLS = frozenset(("zsh", "bash", "sh", "dash"))
WRAPPERS = frozenset("""timeout nice ionice env setsid nohup xargs time chrt taskset stdbuf flock tee sudo uv uvx
 systemd-run buildtrace script""".split())
SCRIPTED = re.compile(r"^(python|node|bun|deno|ruby|perl|bash|sh|zsh)[\d.]*$")
VERBS = frozenset("cargo go npm npx pnpm yarn make git docker gh bun deno just".split())
SEARCH = frozenset("rg grep ugrep find fd ag".split())
# cargo's test binaries sit in deps/ (old layout) or build/<crate>/<hash>/out/ (cargo 1.100). Go's end in .test.
TEST_BIN = re.compile(r"/(?:deps|out)/[\w-]+-[0-9a-f]{16}$|\.test$")
OWN_BIN = re.compile(r"/target/(?:[\w-]+/)?(?:debug|release|[\w-]+)/[\w-]+$|/cargo-build/")
TOOL_DIR = re.compile(r"/(?:node_modules|\.?venv|site-packages|actions-runners|\.cargo|\.rustup|toolchains?)/")
TEST_WORDS = re.compile(r"\b(?:pytest|vitest|jest|unittest|nextest|playwright test)\b|(?:^|\s)node\s.*--test\b"
                        r"|(?:^|[/\s])(?:test_[\w-]+|[\w-]+[._-]test)\.(?:py|m?[jt]s)\b")
GATE = re.compile(r"(?:^|/)(?:gate|check|ci|verify|preflight|land|train)[\w-]*\.sh$|vf-gate|deploy-test")
HOOK = re.compile(r"/\.claude/hooks/|claude-hook|codex-hook|agy-hook|/hooks/")
BIG, SMALL = 500e6, 30e6                    # how often a process's memory is read depends on its size
_HEX = re.compile(r"\b[0-9a-f]{8,}\b")

# A job is the outermost of these. Everything under it is charged to it.
JOB_OPS = frozenset({"build", "test", "gate", "blender", "video", "app"})


@lru_cache(maxsize=4096)
def repo_of(folder):
    """The repo a worktree belongs to, from its `.git` file, or None. An Orca folder is not always named for it."""
    for sub in ("", "/.."):
        m = re.match(r"gitdir: " + HOME + r"/projects/([^/\s]+)", hl_procs._read(folder + sub + "/.git") or "")
        if m:
            return m.group(1).removesuffix(".git")
    return None


@lru_cache(maxsize=16384)
def lane_of(path):
    """(project, lane) a path belongs to, else None. The project's own checkout is the lane `main`."""
    path = path or ""
    m = _EVIDENCE.match(path)
    if m:
        return m.group(1), m.group(2)
    m = _WORKTREE.match(path)
    if m:
        return repo_of(m.group(0)) or m.group(1), m.group(2)
    m = _ORCA.match(path)
    if m and not (m.group(1).startswith("_") or "." in m.group(1)):
        return repo_of(m.group(0)) or m.group(1), m.group(2) or "main"
    m = _CHECKOUT.match(path)
    if m:
        return m.group(1), "main"
    m = _CACHE.match(path)
    return (m.group(1), "cache") if m else None


def short_cmd(comm, argv):
    """A command in the few words that stay the same from lane to lane and from run to run."""
    exe = (argv[0].split() or [comm])[0] if argv else comm
    base, rest = os.path.basename(exe).lstrip("-") or comm, argv[1:]
    m = SCRIPTED.match(base)
    if m and base not in ("bun", "deno"):
        base = m.group(1)
        for n, a in enumerate(rest):
            if a == "-m" and n + 1 < len(rest):
                return f"{base} -m {rest[n + 1]}"
            if a in ("-c", "-e", "-", "-p", "--eval", "--test"):
                return f"{base} {a}"
            if not a.startswith("-"):
                return f"{base} {os.path.basename(a.rstrip('/'))}"[:80]
        return base
    if base.startswith("blender"):
        for n, a in enumerate(rest[:-1]):
            if a in ("-P", "--python"):
                return f"blender {os.path.basename(rest[n + 1])}"[:80]
        return "blender"
    if base in VERBS:
        words = [a for a in rest if not a.startswith(("-", "+", "/"))]
        out = [base] + words[:2 if words[:1] == ["run"] else 1]
        for n, a in enumerate(rest[:-1]):
            if base == "cargo" and a in ("-p", "--package"):
                out += ["-p", rest[n + 1]]
                break
        return " ".join(out)[:80]
    return hl_procs.scrub(_HEX.sub("#", base), 80)


def suite_of(comm, argv):
    """A short, stable name for a test or build command: same command in two lanes gives the same name."""
    words = [os.path.basename(argv[0])] if argv else [comm]
    if words[0] in ("bash", "sh", "zsh", "env", "node", "python", "python3") and len(argv) > 1:
        words = [os.path.basename(argv[0])]
    for a in argv[1:]:
        if a.startswith(HOME) or a.startswith("/"):
            a = os.path.basename(a.rstrip("/"))
        words.append(a)
    # A long word made of letters and underscores is a test's name. The scrubber would take it for a token.
    text = hl_procs.SECRET.sub(r"\1<redacted>", " ".join(w for w in words if w))
    text = hl_procs.LONGTOKEN.sub(lambda m: m[0] if "_" in m[0] and all(re.fullmatch(r"[A-Za-z]*|\d{1,3}", w) for w in m[0].split("_"))
                                 else "<redacted>", text)
    return _HEX.sub("#", text[:160])


def own_op(comm, argv, cgroup, kernel=False):
    """What this process does, judged on itself. None: the parent decides."""
    if kernel:
        return "swap" if comm.startswith(("kswapd", "kcompactd", "zram")) else "kernel"
    if comm in WRAPPERS:
        return None
    if comm in SHELLS and any(a.startswith("-") and a.endswith("c") for a in argv[1:3]):
        return None                        # `zsh -c "<text>"`: the text is not what runs, its children are
    exe = argv[0] if argv else comm
    base, line = os.path.basename(exe), " ".join(argv[:12])
    if comm in AGENTS or base in AGENTS:
        return "agent"
    if HOOK.search(line):
        return "hooks"
    if TEST_BIN.search(exe):
        return "test"
    if comm in BUILD or base in BUILD:
        return "build"
    if base in ("cargo", "go") or comm in ("cargo", "go"):
        return "build"                     # its own time, and children it reaped unseen, are compiles
    if comm.startswith("blender") or base.startswith("blender"):
        return "blender"
    if base in ("ffmpeg", "ffprobe") or comm == "ffmpeg":
        return "video"
    if comm in ("chrome", "chromium", "headless_shell") or "ms-playwright" in exe or "--headless" in argv:
        return "browser"
    if comm in DATABASE:
        return "database"
    if hl_procs.MODEL_UNIT.search((hl_procs.unit_bucket(cgroup) or "")[5:]) or comm in hl_procs.MODEL_COMMS:
        return "model"
    if comm in DESKTOP or comm.startswith("orca-") or comm in ("WebExtensions", "Web Content", "Isolated Web Co"):
        return "desktop"
    if "app-steam" in cgroup or "geforce" in cgroup.lower():
        return "game"
    if base in ("java",) and "gradle" in line.lower():
        return "build"
    if any(GATE.search(a) for a in argv[:3]):
        return "gate"
    if TEST_WORDS.search(line):
        return "test"
    if base in ("make", "npm", "npx", "pnpm") and re.search(r"\btest\b", line):
        return "test"
    if base == "make" or (base in ("npm", "npx", "pnpm", "vite") and "build" in line):
        return "build"
    if comm in SEARCH:
        return "search"
    if comm in ("git", "gh", "git-remote-http"):
        return "git"
    if OWN_BIN.search(exe) or (exe.startswith("/") and not TOOL_DIR.search(exe) and not SCRIPTED.match(base)
                               and (_EVIDENCE.match(exe) or _WORKTREE.match(exe) or _ORCA.match(exe))):
        return "app"
    return None


def job_kind(own, argv):
    """`cargo test` and `go test` compile most of the time, but the job is a test."""
    if own == "build" and any(a in ("test", "nextest", "bench", "vet") for a in argv[1:4]):
        return "test"
    return own


class Ident:
    """What a process is. Read once per pid, and again when its name changes (exec)."""
    __slots__ = ("pid", "ppid", "comm", "argv", "cwd", "cgroup", "own", "op", "project", "lane", "job", "who",
                 "agent", "what")

    def __init__(self, pid, ppid, comm, argv, cwd, cgroup, kernel=False):
        self.pid, self.ppid, self.comm, self.argv, self.cwd, self.cgroup = pid, ppid, comm, argv, cwd, cgroup
        self.own = own_op(comm, argv, cgroup, kernel)
        self.op = self.project = self.lane = self.job = None
        self.who, self.agent, self.what = "", 0, ""


def place(i, idents):
    """Fill op, project, lane, job and agent from the process itself, then from its ancestors."""
    chain, cur = [], i
    while cur is not None and len(chain) < 40:
        chain.append(cur)
        cur = idents.get(cur.ppid) if cur.ppid > 1 else None
    roots = [c for c in chain if c.own == "agent"]
    agent = roots[0] if roots else None
    inner = chain[:chain.index(agent)] if agent else chain
    i.agent = agent.pid if agent else 0
    i.who = f"{agent.comm}#{agent.pid}" if agent else (hl_procs.unit_bucket(i.cgroup) or "")
    jobs = [c for c in inner if c.own in JOB_OPS]
    # A bare browser or renderer is no job of its own when a test, gate or build started it.
    i.job = jobs[-1].pid if jobs else None
    i.op = i.own or next((c.own for c in inner if c.own), None)
    if i.op is None and not agent and (".service" in i.cgroup or "docker-" in i.cgroup):
        i.op = "service"
    if i.op is None:                       # a script or shell nobody recognised: say at least what runs it
        i.op = ("python" if i.comm.startswith(("python", "pyenv", "uv")) else
                "node" if i.comm.startswith(("node", "npm", "bun")) else
                "shell" if i.comm in SHELLS or i.comm in ("timeout", "xargs", "tee") else "other")
    named = [c for c in inner if c.own != "kernel" and c.comm not in SHELLS and c.comm not in WRAPPERS
             and c.comm not in hl_interval.REAPERS]
    root = named[-1] if named else i
    i.what = root.comm if root.own in ("kernel", "swap", "agent") else short_cmd(root.comm, root.argv)
    where = None
    for c in inner + ([agent] if agent else []):
        where = lane_of(c.cwd) or next(filter(None, (lane_of(a.split("=", 1)[-1]) for a in c.argv[:12])), None)
        if where:
            break
    if where:
        i.project, i.lane = where
    else:
        i.project, i.lane = (hl_procs.unit_bucket(i.cgroup) or ("kernel" if i.own in ("kernel", "swap") else "unknown")), i.who
        if i.op == "browser" and not agent and not jobs:
            i.op = "desktop"               # Eric's own Chromium: no lane, no agent, no job
    return i


def read_stat(pid, root="/proc"):
    try:
        with open(f"{root}/{pid}/stat", "rb") as fh:
            return hl_procs.parse_stat(fh.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None


def read_ident(pid, st, root="/proc"):
    base = Path(root) / str(pid)
    kernel = pid == 2 or st["ppid"] == 2
    argv = [] if kernel else [a for a in (hl_procs._read(base / "cmdline") or "").split("\0") if a]
    try:
        cwd = "" if kernel else os.readlink(base / "cwd").replace(" (deleted)", "")
    except OSError:
        cwd = ""
    cg = "" if kernel else hl_procs.cgroup_path(hl_procs._read(base / "cgroup"))
    return Ident(pid, st["ppid"], st["comm"], argv, cwd, cg.rsplit("/", 1)[-1] if cg else "", kernel)


def read_io(pid, root="/proc"):
    """(read, written) bytes that reached a disk, reaped children included. None: another user's process."""
    raw = hl_procs._read(Path(root) / str(pid) / "io")
    try:
        d = dict(line.split(": ", 1) for line in raw.splitlines())
        return int(d["read_bytes"]), int(d["write_bytes"])
    except (AttributeError, KeyError, ValueError):
        return None


def open_for_writing(pid, root="/proc"):
    """The folders of the regular files a process has open for writing, with run numbers and hashes taken out."""
    out, base = set(), f"{root}/{pid}"
    try:
        fds = os.listdir(base + "/fd")[:200]
    except OSError:
        return out
    for fd in fds:
        try:
            path = os.readlink(f"{base}/fd/{fd}")
        except OSError:
            continue
        if not path.startswith("/") or path.startswith(("/dev/", "/proc/", "/memfd:", "/sys/")):
            continue
        m = re.search(r"^flags:\s+(\d+)", hl_procs._read(Path(base) / "fdinfo" / fd) or "", re.M)
        if m and int(m.group(1), 8) & 3:
            out.add(re.sub(r"[0-9a-f]{8,}|\d{4,}(?!-)", "#", os.path.dirname(path.replace(" (deleted)", ""))))
    return out


def read_memory(pid, root="/proc", forked=False):
    """(own, swapped, shared) bytes. File pages are left out: the kernel can drop them at no cost. Workers that were
    forked share their parent's pages, so each of the family gets its share of them. That takes the kernel longer to add up."""
    if forked:
        got = dict(re.findall(r"^(Pss_Anon|SwapPss|Pss_Shmem):\s+(\d+)", hl_procs._read(Path(root) / str(pid) / "smaps_rollup") or "", re.M))
        if len(got) == 3:
            return (int(got["Pss_Anon"]) + int(got["Pss_Shmem"])) * 1024, int(got["SwapPss"]) * 1024, 0
    got = {"RssAnon": 0, "VmSwap": 0, "RssShmem": 0}
    for line in (hl_procs._read(Path(root) / str(pid) / "status") or "").splitlines():
        k, _, v = line.partition(":")
        if k in got:
            got[k] = int(v.split()[0]) * 1024
    return got["RssAnon"], got["VmSwap"], got["RssShmem"]


def read_disks(root="/proc", block="/sys/block"):
    """whole disk -> (reads, read sectors, read ms, writes, written sectors, write ms, busy ms)."""
    out = {}
    for line in (hl_procs._read(Path(root) / "diskstats") or "").splitlines():
        f = line.split()
        if len(f) > 13 and f[2].startswith(("nvme", "sd", "vd", "mmcblk")) and os.path.isdir(f"{block}/{f[2]}"):
            out[f[2]] = tuple(int(f[n]) for n in (3, 5, 6, 7, 9, 10, 12))
    return out


def spilled(root="/proc"):
    """Bytes of memory that no longer fitted in compressed RAM and went to a swap file on a disk, since boot."""
    rows = [line.split() for line in (hl_procs._read(Path(root) / "diskstats") or "").splitlines()]
    in_ram = sum(int(f[9]) * 512 for f in rows if len(f) > 13 and f[2].startswith("zram"))
    return hl_procs.read_mem(root).get("pswpout", 0) * hl_procs.PAGE - in_ram


def gpu_shared_mb(root="/proc"):
    """System memory an integrated GPU holds. No process's RSS shows it."""
    m = re.search(r"^GPUActive:\s+(\d+)", hl_procs._read(Path(root) / "meminfo") or "", re.M)
    return int(m.group(1)) // 1024 if m else 0


ENGINE = re.compile(r"^drm-engine-(?:gfx|render|rcs|compute|ccs):\s+(\d+) ns", re.M)
DRAWS = frozenset({"browser", "app", "blender", "test", "gate", "video", "desktop", "game"})


def read_gpu(pid, root="/proc"):
    """drm client -> ns of graphics work so far. One client can be open several times, also in a second process."""
    out = {}
    try:
        for fd in os.listdir(f"{root}/{pid}/fd"):
            if os.readlink(f"{root}/{pid}/fd/{fd}").startswith("/dev/dri/"):
                text = hl_procs._read(Path(root) / str(pid) / "fdinfo" / fd) or ""
                c, t = re.search(r"^drm-client-id:\s+(\d+)", text, re.M), ENGINE.findall(text)
                if c and t:
                    out[c.group(1)] = sum(map(int, t))
    except OSError:
        pass
    return out


def gpu_busy(drm="/sys/class/drm"):
    """How busy the busiest graphics chip with a counter is right now, 0 to 1."""
    got = [hl_procs._read(p) for p in Path(drm).glob("card*/device/gpu_busy_percent")]
    return max((int(g) / 100 for g in got if g and g.strip().isdigit()), default=0.0)


PORTS = {5432: "postgres", 6379: "redis", 3306: "mysql", 39502: "dolt"}


def tcp_ports(root="/proc"):
    """socket inode -> remote port, for loopback and LAN connections alike."""
    out = {}
    for name in ("tcp", "tcp6"):
        for line in (hl_procs._read(Path(root) / "net" / name) or "").splitlines()[1:]:
            f = line.split()
            if len(f) > 9 and f[3] == "01":
                out[f[9]] = int(f[2].rsplit(":", 1)[1], 16)
    return out


def against(pid, ports, root="/proc"):
    """Shared things a test process holds open: gpu, a database, a docker socket."""
    out = set()
    try:
        fds = os.listdir(f"{root}/{pid}/fd")[:400]
    except OSError:
        return out
    for fd in fds:
        try:
            t = os.readlink(f"{root}/{pid}/fd/{fd}")
        except OSError:
            continue
        if t.startswith(("/dev/nvidia", "/dev/dri/render")):
            out.add("gpu")
        elif t.startswith("socket:["):
            port = ports.get(t[8:-1])
            if port:
                out.add(PORTS.get(port) or ("postgres" if 5400 <= port < 5500 else "network"))
    return out


class Watch:
    def __init__(self, root="/proc", now=time.time):
        self.root, self.now = root, now
        self.ident, self.last, self.pending = {}, {}, defaultdict(int)
        self.reset()
        self.jobs, self.cmds = {}, {}
        self.io, self.io_pending, self.io_ghosts = {}, defaultdict(lambda: [0, 0]), defaultdict(list)
        self.gpu = {}                              # drm client -> ns at the last look
        self.mem = {}                              # pid -> (own, swapped, shared) bytes at the last look
        self.forks = set()                         # processes that share memory with a parent or a child of the same command
        self.disk0 = read_disks(root)
        self.busy0 = hl_interval.busy_ticks(root)
        self.psi0 = hl_procs.read_psi(f"{root}/pressure")
        self.mem0 = hl_procs.read_mem(root)
        self.spilled0 = spilled(root)
        self.seen, self.n = 0, 0

    def reset(self):
        """A new minute. The buckets are keyed by (project, lane, op, what)."""
        self.cells = defaultdict(float)            # CPU ticks
        self.peak = defaultdict(lambda: [0, 0])    # most memory, and most of it in swap, at any one look
        self.moved = defaultdict(lambda: [0, 0])   # bytes read and written on disk
        self.drew = defaultdict(float)             # ns of graphics work
        self.chip = []                             # how busy the chip was at each tick
        self.agents = defaultdict(float)           # agent pid -> ticks of everything below it
        self.wrote = defaultdict(float)            # (project, lane, op, what, folder) -> bytes, a sample
        self.done = []

    @staticmethod
    def cell(i):
        return i.project or "", i.lane or "", i.op, i.what

    def charge(self, i, ticks):
        self.cells[self.cell(i)] += ticks
        self.seen += ticks
        if i.agent:
            self.agents[i.agent] += ticks
        job = self.jobs.get(i.job)
        if job:
            job["ops"][i.op] += ticks

    def charge_io(self, live):
        """Disk bytes since the last look. A parent's counter takes in each child it reaps, so what that child
        was already charged for comes off again, and the rest goes to the child that worked most."""
        writers = []
        for pid in live:
            got = read_io(pid, self.root)
            if got is None:
                continue
            was, less = self.io.get(pid), self.io_pending.get(pid, (0, 0))
            if was is None and self.n == 1:
                was = got
            r, w = (max(0, got[k] - (was[k] if was else 0) - less[k]) for k in (0, 1))
            if r or w:
                kin = max(self.io_ghosts[pid], key=lambda g: g[0])[1] if self.io_ghosts.get(pid) else None
                m = self.moved[self.cell(kin or self.ident[pid])]
                m[0] += r
                m[1] += w
                if w > 4e6:
                    writers.append((w, pid))
            self.io[pid] = got
        for w, pid in sorted(writers, reverse=True)[:6]:         # where the big writers write, while they are at it
            folders = open_for_writing(pid, self.root)
            for f in folders:
                self.wrote[(*self.cell(self.ident[pid]), f)] += w / len(folders)
        self.io_pending.clear()
        self.io_ghosts.clear()

    def charge_gpu(self):
        """Graphics time since the last look. A process that ends takes its last seconds with it."""
        now = {}
        for pid, i in self.ident.items():
            if i.op in DRAWS:
                for c, ns in read_gpu(pid, self.root).items():
                    if c not in now and self.n > 1:
                        self.drew[self.cell(i)] += max(0, ns - self.gpu.get(c, 0))
                    now[c] = ns
        self.gpu = now

    def tick(self):
        self.n += 1
        self.chip.append(gpu_busy())
        ts, live = self.now(), {}
        for name in os.listdir(self.root):
            if name.isdigit():
                st = read_stat(int(name), self.root)
                if st:
                    live[int(name)] = st
        fresh = []
        for pid, st in live.items():
            old = self.ident.get(pid)
            was = self.last.get(pid)
            if old is None or was is None or was["start"] != st["start"] or old.comm != st["comm"] or old.ppid != st["ppid"]:
                self.ident[pid] = read_ident(pid, st, self.root)
                fresh.append(pid)
        for pid in fresh:
            place(self.ident[pid], self.ident)
            self.open_job(self.ident[pid], live[pid], ts)
        # Gone processes: their parent's cutime now holds ticks already charged to them.
        ghosts = defaultdict(list)
        for pid in [p for p in self.last if p not in live or live[p]["start"] != self.last[p]["start"]]:
            st, i = self.last[pid], self.gone_ident(pid, live)
            pp, hops = st["ppid"], 0
            while pp and pp not in live and hops < 20:          # the parent died too: walk up
                pp, hops = self.last.get(pp, {}).get("ppid", 0), hops + 1
            self.pending[pp] += st["own"] + st["child"]
            if i:
                ghosts[pp].append((st["own"] + st["child"], i))
                self.io_ghosts[pp].append((st["own"] + st["child"], i))
            seen, more = self.io.pop(pid, (0, 0)), self.io_pending.pop(pid, (0, 0))
            self.io_pending[pp] = [self.io_pending[pp][k] + seen[k] + more[k] for k in (0, 1)]
            self.mem.pop(pid, None)
            if pid in self.jobs:
                self.close_job(pid, ts)
        rss, jrss = defaultdict(lambda: [0, 0, 0]), defaultdict(int)
        forks = {p for p in live if (i := self.ident[p]).argv and (up := self.ident.get(i.ppid)) and up.argv == i.argv}
        forks |= {self.ident[p].ppid for p in forks}
        resized, self.forks = forks != self.forks, forks         # a pool began or ended: everyone's share is another one
        for pid, st in live.items():
            i, was = self.ident[pid], self.last.get(pid)
            own = st["utime"] + st["stime"]
            same = was is not None and was["start"] == st["start"]
            if same or self.n > 1:                               # first tick is only the baseline
                d = own - (was["own"] if same else 0)
                if d > 0:
                    self.charge(i, d)
                if st["comm"] not in hl_interval.REAPERS and pid != 1:
                    extra = st["child"] - (was["child"] if same else 0) - self.pending.get(pid, 0)
                    if extra > 0:                                # children that came and went between ticks
                        kin = max(ghosts[pid], key=lambda g: g[0])[1] if ghosts.get(pid) else None
                        self.charge(kin or i, extra)
            self.last[pid] = {"own": own, "child": st["child"], "start": st["start"], "ppid": st["ppid"]}
            size = st["rss_pages"] * hl_procs.PAGE
            if (size > SMALL and pid in forks and resized) or (size > BIG and pid not in forks) or (self.n % 5 == 1 and (size > SMALL or pid in self.mem)):
                self.mem[pid] = read_memory(pid, self.root, pid in forks)
            own_b, swapped, shared = self.mem.get(pid) or (size, 0, 0)
            r = rss[self.cell(i)]
            r[0] += own_b + swapped
            r[1] += swapped
            r[2] = max(r[2], shared)                              # one segment, mapped by several processes
            if i.job in self.jobs:
                jrss[i.job] += own_b + swapped
        self.pending.clear()
        for pid in [p for p in self.last if p not in live]:
            del self.last[pid]
            self.ident.pop(pid, None)
        for k, (total, swapped, shared) in rss.items():
            self.peak[k] = [max(self.peak[k][0], total + shared), max(self.peak[k][1], swapped)]
        if self.n % 5 == 1:
            self.charge_io(live)
            self.charge_gpu()
        for j, v in jrss.items():
            self.jobs[j]["rss"] = max(self.jobs[j]["rss"], v)
        if self.n % 5 == 0 and self.jobs:
            ports = tcp_ports(self.root)
            for pid, i in self.ident.items():
                if i.job in self.jobs and i.op in ("test", "browser", "app", "blender", "gate"):
                    self.jobs[i.job]["against"] |= against(pid, ports, self.root)
                    if i.op == "browser":
                        self.jobs[i.job]["against"].add("browser")

    def gone_ident(self, pid, live):
        return self.ident.get(pid) if pid not in live else None

    def open_job(self, i, st, ts):
        if i.job is None:
            return
        root = self.ident.get(i.job)
        if root is None:
            i.job = None
            return
        kind = job_kind(root.own, root.argv)
        if i.job not in self.jobs:
            self.jobs[i.job] = {"pid": i.job, "start": ts, "project": root.project or i.project,
                                "lane": root.lane or i.lane, "who": root.who or i.who, "kind": kind,
                                "suite": suite_of(root.comm, root.argv), "what": root.what, "ops": defaultdict(int),
                                "rss": 0, "against": set()}
        elif i.pid == i.job:                                      # exec: bash became cargo
            self.jobs[i.job].update(kind=kind, suite=suite_of(root.comm, root.argv), what=root.what)

    def close_job(self, pid, ts):
        j = self.jobs.pop(pid)
        j["end"] = ts
        self.done.append(j)

    def flush(self):
        """The minute's result as plain rows, and a reset."""
        ts, psi = self.now(), hl_procs.read_psi(f"{self.root}/pressure")
        busy, mem = hl_interval.busy_ticks(self.root), hl_procs.read_mem(self.root)
        stall = {k: (psi.get(f"{k}_total", 0) - self.psi0.get(f"{k}_total", 0)) / 1e6
                 for k in ("cpu_some", "memory_some", "memory_full", "io_some", "io_full")}
        page, disks, spill = hl_procs.PAGE, read_disks(self.root), spilled(self.root)
        use, rest = [], defaultdict(lambda: [0.0, 0, 0, 0.0, 0.0, 0.0])
        for k in set(self.cells) | set(self.peak) | set(self.moved) | set(self.drew):
            (mem_b, swap_b), (rd, wr) = self.peak.get(k, (0, 0)), self.moved.get(k, (0, 0))
            row = [self.cells.get(k, 0) / CLK, mem_b / 1e6, swap_b / 1e6, rd / 1e6, wr / 1e6, self.drew.get(k, 0) / 1e9]
            if row[0] >= 1 or row[1] >= 150 or row[3] + row[4] >= 10 or row[5] >= 0.5:
                use.append((*k, *(round(v, 2) for v in row)))
            else:                                                # too small to name: keep the sum
                t = rest[k[:3]]
                t[:] = [x + y for x, y in zip(t, row)]
        use += [(*k, "", *(round(v, 2) for v in row)) for k, row in rest.items() if row[0] >= 0.05 or row[1] >= 50]
        out = {"ts": ts, "busy_s": ((busy or 0) - (self.busy0 or 0)) / CLK, "seen_s": self.seen / CLK, **stall,
               "swapin_mb": (mem.get("pswpin", 0) - self.mem0.get("pswpin", 0)) * page / 1e6,
               "spill_mb": round(max(0, spill - self.spilled0) / 1e6, 1), "avail_mb": mem["mem_available"] / 1e6, "gpu_mb": gpu_shared_mb(self.root),
               "gpu_busy_s": round(60 * sum(self.chip) / len(self.chip), 1) if self.chip else 0,
               "agents": sum(v / CLK >= 0.6 for v in self.agents.values()),
               "use": use, "wrote": [(p, l, w, f, round(b / 1e6, 1)) for (p, l, _, w, f), b in self.wrote.items()], "jobs": self.done, "cmds": self.commands(use), "disks": []}
        for d, now in disks.items():
            r, rs, rms, w, ws, wms, busy_ms = (x - y for x, y in zip(now, self.disk0.get(d, now)))
            out["disks"].append((d, round(rs * 512 / 1e6, 1), round(ws * 512 / 1e6, 1), round(busy_ms / 1000, 2),
                                 round(rms / r, 2) if r else 0, round(wms / w, 2) if w else 0))
        self.busy0, self.psi0, self.mem0, self.disk0, self.spilled0, self.seen = busy, psi, mem, disks, spill, 0
        self.reset()
        return out

    def commands(self, use):
        """Where each named command of this minute lives: its full line and folder, for the one who has to fix it."""
        want, out = {(u[0], u[3]) for u in use if u[3]}, {}
        for i in self.ident.values():
            k = (i.project or "", i.what)
            if k in want and k not in out and i.argv and i.own != "browser" and short_cmd(i.comm, i.argv) == i.what:
                out[k] = (hl_procs.scrub(" ".join(i.argv), 500), i.cwd)
        return [(*k, *v) for k, v in out.items()]


SCHEMA = """
CREATE TABLE IF NOT EXISTS host(ts REAL PRIMARY KEY, busy_s REAL, seen_s REAL, cpu_some REAL, mem_some REAL,
  mem_full REAL, io_some REAL, io_full REAL, swapin_mb REAL, avail_mb REAL, gpu_mb REAL, agents INTEGER, gpu_busy_s REAL,
  spill_mb REAL);
CREATE TABLE IF NOT EXISTS use(ts REAL, project TEXT, lane TEXT, op TEXT, what TEXT, core_s REAL, mem_mb REAL,
  swap_mb REAL, read_mb REAL, write_mb REAL, gpu_s REAL, PRIMARY KEY(ts, project, lane, op, what)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS wrote(ts REAL, project TEXT, lane TEXT, what TEXT, folder TEXT, mb REAL);
CREATE TABLE IF NOT EXISTS disk(ts REAL, disk TEXT, read_mb REAL, write_mb REAL, busy_s REAL, read_ms REAL,
  write_ms REAL, PRIMARY KEY(ts, disk)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS cmd(project TEXT, what TEXT, line TEXT, cwd TEXT, seen REAL,
  PRIMARY KEY(project, what)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS job(start REAL, end REAL, pid INTEGER, project TEXT, lane TEXT, who TEXT, kind TEXT,
  what TEXT, suite TEXT, core_s REAL, ops TEXT, rss_mb INTEGER, against TEXT, PRIMARY KEY(start, pid)) WITHOUT ROWID;
"""


def connect(path=DEFAULT_DB, readonly=False):
    if readonly:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    for table, col in (("host", "gpu_busy_s"), ("host", "spill_mb"), ("use", "gpu_s")):    # a file from before these were measured
        if col not in [r[1] for r in db.execute(f"PRAGMA table_info({table})")]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} REAL")
    return db


def save(db, m, keep_days=14):
    ts = m["ts"]
    db.execute("INSERT OR REPLACE INTO host VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (ts, m["busy_s"], m["seen_s"], m["cpu_some"], m["memory_some"], m["memory_full"], m["io_some"],
                m["io_full"], m["swapin_mb"], m["avail_mb"], m["gpu_mb"], m["agents"], m["gpu_busy_s"], m["spill_mb"]))
    db.executemany("INSERT OR REPLACE INTO use VALUES(?,?,?,?,?,?,?,?,?,?,?)", [(ts, *r) for r in m["use"]])
    db.executemany("INSERT INTO wrote VALUES(?,?,?,?,?,?)", [(ts, *r) for r in m["wrote"]])
    db.executemany("INSERT OR REPLACE INTO disk VALUES(?,?,?,?,?,?,?)", [(ts, *r) for r in m["disks"]])
    db.executemany("INSERT OR REPLACE INTO cmd VALUES(?,?,?,?,?)", [(*r, ts) for r in m["cmds"]])
    db.executemany("INSERT OR REPLACE INTO job VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        (j["start"], j["end"], j["pid"], j["project"], j["lane"], j["who"], j["kind"], j["what"], j["suite"],
         round(sum(j["ops"].values()) / CLK, 2), json.dumps({k: round(v / CLK, 2) for k, v in j["ops"].items()}),
         int(j["rss"] / 1e6), ",".join(sorted(j["against"]))) for j in m["jobs"]])
    for t, col in (("host", "ts"), ("use", "ts"), ("disk", "ts"), ("wrote", "ts"), ("cmd", "seen"), ("job", "end")):
        db.execute(f"DELETE FROM {t} WHERE {col} < ?", (ts - keep_days * 86400,))
    db.commit()


def may_look(cwd=lambda pid: os.readlink(f"/proc/{pid}/cwd"), pids=None):
    """Stop at once when most of the user's processes cannot be looked into. Rows without folders and disk traffic
    look complete and are not."""
    mine = pids if pids is not None else [int(p) for p in os.listdir("/proc") if p.isdigit() and own_process(p)]
    seen = 0
    for pid in mine:
        try:
            seen += bool(cwd(pid))
        except OSError:
            pass
    if seen * 2 < len(mine):
        raise SystemExit(f"can read /proc/<pid>/cwd of only {seen} of {len(mine)} processes. In a systemd user unit a Protect* or "
                         "Private* option does that: it starts the process in its own user namespace.")


def own_process(pid):
    try:
        return os.stat(f"/proc/{pid}").st_uid == os.getuid()
    except OSError:
        return False


def run(path=DEFAULT_DB, every=2.0, minute=60.0, stop=lambda: False):
    may_look()
    db, w = connect(path), Watch()
    w.tick()
    edge = time.monotonic() + minute
    while not stop():
        time.sleep(every)
        w.tick()
        if time.monotonic() >= edge:
            save(db, w.flush())
            edge += minute
