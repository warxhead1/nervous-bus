#!/usr/bin/env python3
"""test-overlap: find tests that catch nothing other tests do not already catch.

Signals, cheapest first:
  cover    per-test coverage (Go, Rust, Python, or any runner that writes lcov) -> cov.json
  overlap  tests with no unique coverage, tests whose coverage is a subset of one other test,
           and a greedy removal set ranked by seconds saved
  dry      copy-pasted test code, from `ub-gate dry`, grouped into clusters
  cost     per-test seconds from logs: go test -json, JUnit XML, pytest --durations, libtest
  mutate   kill matrix over named source files through `ub-gate mutate`: mutants only one test
           kills, and tests with no unique kill (the decisive signal, on request only)
  check    gate step: warn when a test added since a base ref adds no unique coverage

  test-overlap cover   --lang go|rust|python|lcov [--root R] [--out cov.json] [selectors...]
  test-overlap overlap cov.json [--top N]
  test-overlap dry     [--root R] [paths...]
  test-overlap cost    FILE...
  test-overlap mutate  --cov cov.json [--root R] FILE...
  test-overlap scan    [--root R] [--lang L] [--out-dir D] [selectors...]
  test-overlap check   [--root R] --base REF [--cov cov.json] [--strict]

JSON on stdout. Exit codes: 0 ok, 1 check found a test with no unique coverage under --strict,
2 usage or a tool failed.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("TEST_OVERLAP_CACHE", Path.home() / ".cache" / "test-overlap"))


def emit(obj, rc: int = 0) -> int:
    print(json.dumps(obj, indent=1, sort_keys=True))
    return rc


def run(cmd, cwd=None, env=None, timeout=None, check=False) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd))} exited {p.returncode}: {p.stderr[-2000:]}")
    return p


def log(msg: str) -> None:
    print(f"test-overlap: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- test-code detection

def is_test_path(rel: str) -> bool:
    name = os.path.basename(rel)
    parts = rel.replace("\\", "/").split("/")
    if name.endswith("_test.go") or name.startswith("test_") or name.endswith("_test.py"):
        return True
    if name == "conftest.py" or re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name):
        return True
    return any(p in ("tests", "test", "__tests__", "testdata", "benches") for p in parts[:-1])


def rust_test_ranges(path: Path) -> list[tuple[int, int]]:
    """Line ranges of `#[cfg(test)] mod x { ... }` blocks and `#[test]` fns in a Rust file."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    ranges = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("#[cfg(test)]") or s.startswith("#[test]") or s.startswith("#[tokio::test"):
            j = i
            while j < len(lines) and "{" not in lines[j]:
                if lines[j].rstrip().endswith(";"):
                    break
                j += 1
            if j < len(lines) and "{" in lines[j]:
                depth, k = 0, j
                while k < len(lines):
                    depth += lines[k].count("{") - lines[k].count("}")
                    if depth <= 0:
                        break
                    k += 1
                ranges.append((i + 1, k + 1))
                i = k
        i += 1
    return ranges


class TestCodeFilter:
    """Decides whether a covered line is test code (excluded from coverage units)."""

    def __init__(self, root: Path):
        self.root = root
        self._rust: dict[str, list[tuple[int, int]]] = {}
        self._rust_test_files: set[str] | None = None

    def rust_test_files(self) -> set[str]:
        """Files that a `#[cfg(test)] mod name;` line pulls in: name.rs or name/mod.rs beside it."""
        if self._rust_test_files is None:
            out = set()
            ls = run(["git", "ls-files", "*.rs"], cwd=self.root).stdout.splitlines()
            for f in ls:
                try:
                    text = (self.root / f).read_text(errors="replace")
                except OSError:
                    continue
                for m in re.finditer(r"#\[cfg\(test\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)\s*;", text):
                    d = os.path.dirname(f)
                    stem = os.path.splitext(os.path.basename(f))[0]
                    if stem not in ("mod", "lib", "main"):
                        d = os.path.join(d, stem)
                    out.add(os.path.normpath(os.path.join(d, m.group(1) + ".rs")))
                    out.add(os.path.normpath(os.path.join(d, m.group(1), "mod.rs")))
            self._rust_test_files = out
        return self._rust_test_files

    def __call__(self, rel: str, line: int) -> bool:
        if is_test_path(rel):
            return True
        if rel.endswith(".rs"):
            if rel in self.rust_test_files():
                return True
            if rel not in self._rust:
                self._rust[rel] = rust_test_ranges(self.root / rel)
            return any(a <= line <= b for a, b in self._rust[rel])
        return False


# ---------------------------------------------------------------- coverage: Go

def go_module(root: Path) -> str:
    for line in (root / "go.mod").read_text().splitlines():
        if line.startswith("module "):
            return line.split()[1]
    raise RuntimeError("go.mod has no module line")


def parse_go_profile(text: str, module: str, keep) -> set[str]:
    units = set()
    for line in text.splitlines()[1:]:
        m = re.match(r"^(.+):(\d+)\.(\d+),(\d+)\.(\d+) (\d+) (\d+)$", line)
        if not m or m.group(7) == "0":
            continue
        f = m.group(1)
        rel = f[len(module) + 1:] if f.startswith(module + "/") else f
        if keep(rel, int(m.group(2))):
            units.add(f"{rel}:{m.group(2)}-{m.group(4)}")
    return units


def locate_def(files: list[Path], pattern: str, root: Path) -> tuple[str, int] | None:
    rx = re.compile(pattern)
    for f in files:
        try:
            for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                if rx.search(line):
                    return str(f.relative_to(root)), n
        except OSError:
            continue
    return None


STRAY_LOCK = threading.Lock()


def run_each(items: list, fn, work: Path, jobs: int) -> list:
    """Run fn(item, slot_dir) for each item, `jobs` at a time. Each worker owns one slot dir, so
    profiles from concurrent tests never mix. Per-test seconds grow with load when jobs > 1."""
    jobs = max(1, jobs)
    slots = [work / f"slot{i}" for i in range(jobs)]
    free = list(slots)
    lock = threading.Lock()

    def one(item):
        with lock:
            slot = free.pop()
        try:
            shutil.rmtree(slot, ignore_errors=True)
            slot.mkdir(parents=True)
            return fn(item, slot)
        finally:
            with lock:
                free.append(slot)

    if jobs == 1:
        return [one(i) for i in items]
    with ThreadPoolExecutor(jobs) as ex:
        return list(ex.map(one, items))


def cover_go(root: Path, selectors: list[str], work: Path, test_filter: str | None, jobs: int = 1) -> dict:
    module = go_module(root)
    pkgs = run(["go", "list", "-f", "{{.ImportPath}} {{.Dir}} {{len .TestGoFiles}} {{len .XTestGoFiles}}",
                *(selectors or ["./..."])], cwd=root, check=True).stdout.split("\n")
    keep = lambda rel, line: not is_test_path(rel)
    tests = {}
    for row in filter(None, pkgs):
        imp, d, nt, nx = row.split()
        if nt == "0" and nx == "0":
            continue
        rel_pkg = os.path.relpath(d, root)
        binp = work / "bin" / (rel_pkg.replace("/", "_") + ".test")
        binp.parent.mkdir(parents=True, exist_ok=True)
        b = run(["go", "test", "-c", "-cover", "-covermode=set", f"-coverpkg={module}/...", "-o", str(binp), imp], cwd=root)
        if b.returncode != 0 or not binp.exists():
            log(f"build failed for {imp}: {b.stderr.strip()[-300:]}")
            continue
        names = [n for n in run([str(binp), "-test.list", ".*"], cwd=d).stdout.split()
                 if re.match(r"^(Test|Example|Fuzz)", n)]
        test_files = sorted(Path(d).glob("*_test.go"))
        todo = [n for n in names if not (test_filter and not fnmatch.fnmatch(f"{rel_pkg}::{n}", test_filter))]

        def one(name, slot, binp=binp, d=d, test_files=test_files, rel_pkg=rel_pkg):
            prof = slot / "prof.out"
            # A test that builds and execs a binary: GOFLAGS=-cover instruments that build and
            # GOCOVERDIR collects its counters, so the child's coverage counts for this test.
            cdir = slot / "child"
            cdir.mkdir()
            env = dict(os.environ, GOCOVERDIR=str(cdir),
                       GOFLAGS=(os.environ.get("GOFLAGS", "") + " -cover -covermode=set").strip())
            t0 = time.monotonic()
            r = run([str(binp), "-test.run", f"^{re.escape(name)}$", "-test.count", "1",
                     f"-test.coverprofile={prof}"], cwd=d, env=env, timeout=900)
            secs = time.monotonic() - t0
            units = parse_go_profile(prof.read_text(), module, keep) if prof.exists() else set()
            if any(cdir.iterdir()):
                cp = slot / "child.out"
                c = run(["go", "tool", "covdata", "textfmt", f"-i={cdir}", f"-o={cp}"], cwd=root)
                if c.returncode == 0 and cp.exists():
                    units |= parse_go_profile(cp.read_text(), module, keep)
            loc = locate_def(test_files, rf"^func {re.escape(name)}\(", root)
            return f"{rel_pkg}::{name}", {"seconds": round(secs, 4), "status": "pass" if r.returncode == 0 else "fail",
                                          "units": sorted(units), "def": f"{loc[0]}:{loc[1]}" if loc else None}

        tests.update(run_each(todo, one, work, jobs))
        log(f"go {rel_pkg}: {len(names)} tests")
    return {"lang": "go", "unit": "block", "tests": tests}


# ---------------------------------------------------------------- coverage: lcov (Rust and generic)

def remap_prefix(paths: list[str], root: Path) -> str | None:
    """Find the prefix a `--remap-path-prefix` put in place of the root (hearth's rustc wrapper
    writes /hearth-src). The prefix that maps the most paths onto files under the root wins, so a
    registry crate whose src/lib.rs happens to match a root file loses the vote."""
    rs = str(root)
    absp = [p for p in paths if os.path.isabs(p)]
    if not absp or any(p == rs or p.startswith(rs + os.sep) for p in absp):
        return None
    votes = defaultdict(int)
    for p in absp:
        parts = p.split("/")
        for i in range(2, len(parts)):
            if (root / "/".join(parts[i:])).is_file():
                votes["/".join(parts[:i])] += 1
                break
    if not votes:
        return None
    best = max(votes, key=votes.get)
    return best if votes[best] >= 2 else None


def parse_lcov(text: str, root: Path, keep) -> set[str]:
    units, cur = set(), None
    pre = remap_prefix([l[3:].strip() for l in text.splitlines() if l.startswith("SF:")], root)
    for line in text.splitlines():
        if line.startswith("SF:"):
            p = line[3:].strip()
            if pre and p.startswith(pre + "/"):
                p = str(root / p[len(pre) + 1:])
            try:
                cur = os.path.relpath(p, root) if os.path.isabs(p) else p
            except ValueError:
                cur = p
            if cur.startswith(".."):
                cur = None
        elif line.startswith("DA:") and cur:
            ln, cnt = line[3:].split(",")[:2]
            if cnt.strip() not in ("0", "") and keep(cur, int(ln)):
                units.add(f"{cur}:{ln}")
        elif line.startswith("end_of_record"):
            cur = None
    return units


def llvm_tool(name: str) -> str:
    sysroot = run(["rustc", "--print", "sysroot"], check=True).stdout.strip()
    p = Path(sysroot) / "lib" / "rustlib" / run(["rustc", "-vV"], check=True).stdout.split("host: ")[1].split()[0] / "bin" / name
    if not p.exists():
        raise RuntimeError(f"{p} missing: rustup component add llvm-tools-preview")
    return str(p)


def cargo_run_env(msg: dict) -> dict:
    """The variables `cargo test` sets when it runs a test binary, which tests may read at run time."""
    pid = msg.get("package_id", "")
    m = re.search(r"#(?:([^@]+)@)?([^#@]+)$", pid)
    name = (m.group(1) if m and m.group(1) else msg["target"]["name"])
    version = m.group(2) if m else "0.0.0"
    mp = msg["manifest_path"]
    env = {"CARGO_MANIFEST_DIR": str(Path(mp).parent), "CARGO_MANIFEST_PATH": mp, "CARGO_PKG_NAME": name,
           "CARGO_PKG_VERSION": version, "CARGO_CRATE_NAME": msg["target"]["name"].replace("-", "_")}
    if shutil.which("cargo"):
        env["CARGO"] = shutil.which("cargo")
    return env


def cover_rust(root: Path, selectors: list[str], work: Path, test_filter: str | None, jobs: int = 1) -> dict:
    """Instrumented build in its own target and build dir, so the cargo pool shim passes through."""
    tgt = work / "target"
    env = dict(os.environ, CARGO_TARGET_DIR=str(tgt), CARGO_BUILD_BUILD_DIR=str(tgt / "build"),
               RUSTFLAGS=(os.environ.get("RUSTFLAGS", "") + " -C instrument-coverage --cfg coverage").strip(),
               LLVM_PROFILE_FILE=str(work / "build-%p-%m.profraw"), CARGO_INCREMENTAL="0")
    pk = []
    for s in selectors:
        pk += ["-p", s]
    b = run(["cargo", "test", "--no-run", "--message-format=json", *(pk or ["--workspace"])], cwd=root, env=env)
    if b.returncode != 0:
        raise RuntimeError(f"cargo test --no-run failed: {b.stderr[-2000:]}")
    bins, objects = [], []
    for line in b.stdout.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("reason") == "compiler-artifact" and m.get("executable"):
            objects.append(m["executable"])
            if m.get("profile", {}).get("test"):
                bins.append((m["target"]["name"], m["target"]["kind"][0], m["executable"], Path(m["manifest_path"]).parent,
                             cargo_run_env(m)))
    profdata, llvmcov = llvm_tool("llvm-profdata"), llvm_tool("llvm-cov")
    keep = TestCodeFilter(root)
    tests = {}
    for tname, kind, exe, pkgdir, renv in bins:
        env_t = dict(env, **renv)
        listing = run([exe, "--list", "--format", "terse"], cwd=pkgdir, env=env_t).stdout
        names = [l[:-len(": test")] for l in listing.splitlines() if l.endswith(": test")]
        crate = renv["CARGO_PKG_NAME"]
        todo = [n for n in names if not (test_filter and not fnmatch.fnmatch(f"{crate}/{kind}:{tname}::{n}", test_filter))]

        rs_files = sorted(pkgdir.rglob("*.rs"))

        def one(name, pdir, exe=exe, pkgdir=pkgdir, env_t=env_t, renv=renv, rs_files=rs_files,
                tid0=f"{crate}/{kind}:{tname}::"):
            tenv = dict(env_t, LLVM_PROFILE_FILE=str(pdir / "t-%p-%m.profraw"))
            t0 = time.monotonic()
            r = run([exe, "--exact", name, "--test-threads", "1", "-q"], cwd=pkgdir, env=tenv, timeout=900)
            secs = time.monotonic() - t0
            # A child run with a cleared env writes default_*.profraw into its cwd. Take it out of
            # the checkout. Serially it is this test's; in parallel no test can claim it.
            with STRAY_LOCK:
                for sp in {p for d in (pkgdir, root) for p in d.glob("default_*.profraw")}:
                    if jobs == 1:
                        shutil.move(str(sp), pdir / sp.name)
                    else:
                        (work / "stray").mkdir(exist_ok=True)
                        shutil.move(str(sp), work / "stray" / f"{time.monotonic_ns()}-{sp.name}")
            raws = list(pdir.glob("*.profraw"))
            units = set()
            if raws:
                pd = pdir / "t.profdata"
                run([profdata, "merge", "-sparse", *map(str, raws), "-o", str(pd)], check=True)
                # Every built executable is an object, so a test that runs a crate binary counts its lines.
                objs = sum((["-object", o] for o in objects if o != exe), [])
                lc = run([llvmcov, "export", "-format=lcov", f"-instr-profile={pd}", exe, *objs,
                          "-ignore-filename-regex", r"(\.cargo/registry|/rustc/|\.rustup/)"])
                units = parse_lcov(lc.stdout, root, lambda rel, ln: not keep(rel, ln))
            leaf = name.split("::")[-1]
            loc = locate_def(rs_files, rf"\bfn {re.escape(leaf)}\s*[<(]", root)
            return tid0 + name, {"seconds": round(secs, 4), "status": "pass" if r.returncode == 0 else "fail",
                                 "units": sorted(units), "def": f"{loc[0]}:{loc[1]}" if loc else None,
                                 "pkg": renv["CARGO_PKG_NAME"], "name": name}

        tests.update(run_each(todo, one, work, jobs))
        log(f"rust {crate}/{tname}: {len(names)} tests")
    return {"lang": "rust", "unit": "line", "tests": tests}


def cover_lcov(root: Path, list_cmd: str, run_cmd: str, work: Path, test_filter: str | None) -> dict:
    """Any runner: `list_cmd` prints one test id per line, `run_cmd` runs {test} and writes lcov to {lcov}."""
    keep = TestCodeFilter(root)
    ids = [l.strip() for l in run(["bash", "-c", list_cmd], cwd=root, check=True).stdout.splitlines() if l.strip()]
    tests = {}
    for tid in ids:
        if test_filter and not fnmatch.fnmatch(tid, test_filter):
            continue
        lcov = work / "t.lcov"
        if lcov.exists():
            lcov.unlink()
        cmd = run_cmd.replace("{test}", shlex.quote(tid)).replace("{lcov}", shlex.quote(str(lcov)))
        t0 = time.monotonic()
        r = run(["bash", "-c", cmd], cwd=root, timeout=900)
        secs = time.monotonic() - t0
        units = parse_lcov(lcov.read_text(), root, lambda rel, ln: not keep(rel, ln)) if lcov.exists() else set()
        tests[tid] = {"seconds": round(secs, 4), "status": "pass" if r.returncode == 0 else "fail",
                      "units": sorted(units), "def": None}
    return {"lang": "lcov", "unit": "line", "tests": tests}


# ---------------------------------------------------------------- coverage: Python

def py_coverage_path(python: str) -> str:
    """A coverage.py install for this interpreter, cached under ~/.cache/test-overlap (first use fetches it)."""
    probe = run([python, "-c", "import coverage,sys;print(coverage.__file__)"])
    if probe.returncode == 0:
        return ""
    exe, tag = run([python, "-c", "import sys,sysconfig;print(sys.executable);print(sysconfig.get_config_var('EXT_SUFFIX'))"],
                   check=True).stdout.split()
    tgt = CACHE / ("py" + re.sub(r"[^A-Za-z0-9]+", "-", tag).strip("-"))
    if not list((tgt / "coverage").glob(f"tracer{tag}")):
        tgt.mkdir(parents=True, exist_ok=True)
        if shutil.which("uv"):
            # The interpreter's own path: a bare `python3` lets uv pick another version's wheel.
            run(["uv", "pip", "install", "--python", exe, "--target", str(tgt), "coverage>=7.10"], check=True)
        else:
            run([python, "-m", "pip", "install", "--target", str(tgt), "coverage>=7.10"], check=True)
    return str(tgt)


def cover_python(root: Path, selectors: list[str], work: Path, test_filter: str | None, python: str) -> dict:
    extra = py_coverage_path(python)
    data = work / ".coverage"
    rc = work / "coveragerc"
    # patch = subprocess measures child Pythons too. The plugin sets TEST_OVERLAP_CTX to the node id
    # before each test, and a child takes it as its static context.
    rc.write_text(f"[run]\ndata_file = {data}\nsource = {root}\nrelative_files = false\n"
                  "parallel = true\npatch = subprocess\ncontext = ${TEST_OVERLAP_CTX-}\n"
                  f"omit =\n    {work.resolve()}/*\n    */test_*.py\n    */*_test.py\n    */conftest.py\n    */tests/*\n")
    outcomes = work / "outcomes.jsonl"
    if outcomes.exists():
        outcomes.unlink()
    # A child Python gets the parent's config with its context already expanded, so sitecustomize
    # starts coverage there (a --target install on PYTHONPATH skips coverage's .pth hook) and
    # switches the child to the test id the plugin put in TEST_OVERLAP_CTX.
    hook = work / "pyhook"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(
        "import os\n"
        "if os.getenv('COVERAGE_PROCESS_START') or os.getenv('COVERAGE_PROCESS_CONFIG'):\n"
        "    try:\n        import coverage\n    except ImportError:\n        coverage = None\n"
        "    if coverage:\n        coverage.process_startup()\n        cur = coverage.Coverage.current()\n"
        "        ctx = os.getenv('TEST_OVERLAP_CTX')\n        if cur and ctx:\n            cur.switch_context(ctx)\n")
    pp = os.pathsep.join(p for p in (str(HERE), extra, str(hook), os.environ.get("PYTHONPATH", "")) if p)
    env = dict(os.environ, PYTHONPATH=pp, TEST_OVERLAP_OUTCOMES=str(outcomes), TEST_OVERLAP_CONTEXTS="1")
    args = [python, "-m", "coverage", "run", f"--rcfile={rc}", "-m", "pytest", "-p", "testoverlap_pytest",
            "-p", "no:cacheprovider", "-q", *(["-k", test_filter] if test_filter else []), *(selectors or ["."])]
    log("python: " + " ".join(args))
    r = subprocess.run(args, cwd=root, env=env)
    run([python, "-m", "coverage", "combine", f"--rcfile={rc}", "--keep", str(work)], cwd=root, env=env)
    if not data.exists():
        raise RuntimeError(f"coverage wrote no data (pytest exit {r.returncode})")
    js = work / "cov.json"
    run([python, "-m", "coverage", "json", f"--rcfile={rc}", "--show-contexts", "-o", str(js)], cwd=root, env=env, check=True)
    cov = json.loads(js.read_text())
    keep = TestCodeFilter(root)
    per = defaultdict(set)
    for f, fd in cov.get("files", {}).items():
        rel = os.path.relpath(os.path.realpath(f), root) if os.path.isabs(f) else f
        if rel.startswith("..") or keep(rel, 0):
            continue
        for ln, ctxs in fd.get("contexts", {}).items():
            for c in ctxs:
                if c:
                    per[c].add(f"{rel}:{ln}")
    tests = {}
    for line in outcomes.read_text().splitlines() if outcomes.exists() else []:
        o = json.loads(line)
        tid = o["nodeid"]
        d = o.get("def")
        if d and os.path.isabs(d):
            d = os.path.relpath(os.path.realpath(d.rsplit(":", 1)[0]), root) + ":" + d.rsplit(":", 1)[1]
        t = tests.setdefault(tid, {"seconds": 0.0, "status": "pass", "units": [], "def": d})
        t["seconds"] = round(t["seconds"] + o["seconds"], 4)
        if o["outcome"] not in ("passed", "skipped"):
            t["status"] = "fail"
        elif o["outcome"] == "skipped" and o["when"] == "setup":
            t["status"] = "skip"
    for tid, t in tests.items():
        t["units"] = sorted(per.get(tid, ()))
    return {"lang": "python", "unit": "line", "tests": tests}


# ---------------------------------------------------------------- overlap analysis

def analyze(cov: dict, top: int = 25) -> dict:
    tests = {k: v for k, v in cov["tests"].items() if v.get("status") == "pass"}
    units = {k: frozenset(v["units"]) for k, v in tests.items()}
    secs = {k: float(v.get("seconds") or 0) for k, v in tests.items()}
    idx = defaultdict(set)
    for t, us in units.items():
        for u in us:
            idx[u].add(t)
    empty = sorted(t for t, us in units.items() if not us)
    unique = {t: sum(1 for u in us if len(idx[u]) == 1) for t, us in units.items()}
    zero_unique = sorted((t for t, us in units.items() if us and unique[t] == 0), key=lambda t: -secs[t])

    # A test is dominated when one other test covers every unit it covers.
    dominated = {}
    for t in zero_unique:
        us = units[t]
        rare = min(us, key=lambda u: len(idx[u]))
        best = None
        for c in idx[rare]:
            if c != t and us <= units[c] and (best is None or len(units[c]) < len(units[best])):
                best = c
        if best:
            dominated[t] = {"by": best, "equal": units[best] == us}

    # Greedy removal: drop the slowest test whose every unit stays covered by a kept test.
    count = {u: len(ts) for u, ts in idx.items()}
    removable = []
    for t in sorted((t for t in units if units[t]), key=lambda t: (-secs[t], len(units[t]), t)):
        if all(count[u] >= 2 for u in units[t]):
            removable.append(t)
            for u in units[t]:
                count[u] -= 1
    total = sum(secs.values())
    saved = sum(secs[t] for t in removable)

    def row(t):
        d = {"test": t, "seconds": round(secs[t], 3), "units": len(units[t]), "def": tests[t].get("def")}
        if t in dominated:
            d["dominated_by"] = dominated[t]["by"]
            d["identical"] = dominated[t]["equal"]
            d["dominator_def"] = tests[dominated[t]["by"]].get("def")
        return d

    return {
        "lang": cov.get("lang"),
        "tests": len(cov["tests"]),
        "tests_passing": len(tests),
        "seconds_total": round(total, 2),
        "units_covered": len(idx),
        "no_source_coverage": {"count": len(empty), "seconds": round(sum(secs[t] for t in empty), 2), "examples": [row(t) for t in empty[:top]]},
        "zero_unique": {"count": len(zero_unique), "seconds": round(sum(secs[t] for t in zero_unique), 2)},
        "dominated": {"count": len(dominated), "identical": sum(1 for d in dominated.values() if d["equal"]),
                      "seconds": round(sum(secs[t] for t in dominated), 2)},
        "removable_set_ids": removable,
        "removable_set": {"count": len(removable), "seconds": round(saved, 2),
                          "share_of_tests": round(len(removable) / max(1, len(tests)), 3),
                          "share_of_seconds": round(saved / total, 3) if total else 0.0,
                          "top": [row(t) for t in removable[:top]]},
    }


def merge_covs(covs: list[dict]) -> dict:
    out = {"lang": covs[0].get("lang"), "tests": {}}
    for c in covs:
        out["tests"].update(c["tests"])
    return out


def fold_mutation(cov: dict, rep: dict, reports: list[dict], top: int) -> dict:
    """Confirm coverage candidates with kill matrices: a test is confirmed when, in every mutated
    region it covers, it kills no mutant that no other test kills."""
    unique, removable = set(), set()
    # A run where no test killed any mutant proves nothing (often a broken redirect or harness).
    # Folding it would confirm every candidate, so it is skipped and named.
    skipped = [r.get("files", []) for r in reports if not r.get("tests_killing")]
    reports = [r for r in reports if r.get("tests_killing")]
    for r in reports:
        unique |= set(r.get("unique_killers", {}))
        removable |= set(r.get("removable_set", {}).get("ids", []))
    greedy = set(rep["removable_set_ids"])
    secs = {t: float(v.get("seconds") or 0) for t, v in cov["tests"].items()}
    # A test's target is the source file holding most of its units, skipping files that most tests
    # touch (startup code). Only a test whose target was mutated is judged by the matrix.
    nt = max(1, len(cov["tests"]))
    file_tests = defaultdict(set)
    for t, v in cov["tests"].items():
        for u in v["units"]:
            file_tests[u.rsplit(":", 1)[0]].add(t)
    common = {f for f, ts in file_tests.items() if len(ts) > nt / 2}

    def target(t):
        c = defaultdict(int)
        for u in cov["tests"][t]["units"]:
            f = u.rsplit(":", 1)[0]
            if f not in common:
                c[f] += 1
        return max(c, key=c.get) if c else None

    # A test is judged only by a report that mutated its own target file and saw it kill there.
    # Kills it made in some other file's run say nothing about what its target's tests assert.
    judged, covering, strength = {}, set(), {}
    for r in reports:
        files = set(r.get("files", []))
        st = r.get("status", {})
        for f in files:
            strength[f] = {"mutants": r.get("mutants"), "killed": st.get("killed")}
        cov_r = set(r.get("zero_unique_kill_tests", [])) | set(r.get("unique_killers", {}))
        covering |= cov_r
        for t in cov_r:
            if t in cov["tests"] and target(t) in files:
                judged[t] = target(t)
    in_region = greedy & set(judged)
    incidental = (greedy & covering) - in_region
    confirmed = sorted(in_region - unique, key=lambda t: -secs[t])
    refuted = sorted(in_region & unique, key=lambda t: -secs[t])
    by_target = {}
    for t in confirmed:
        b = by_target.setdefault(judged[t], dict(strength.get(judged[t], {}), confirmed=0, seconds=0.0))
        b["confirmed"] += 1
        b["seconds"] = round(b["seconds"] + secs[t], 2)
    return {
        "coverage_candidates_in_mutated_region": len(in_region),
        "incidental_coverage_candidates": len(incidental),
        "confirmed": {"count": len(confirmed), "seconds": round(sum(secs[t] for t in confirmed), 2),
                      "by_target": dict(sorted(by_target.items(), key=lambda kv: -kv[1]["seconds"])),
                      "tests": [{"test": t, "seconds": secs[t], "def": cov["tests"][t].get("def"), "target": judged[t]}
                                for t in confirmed[:top]]},
        "refuted": {"count": len(refuted), "tests": [{"test": t, "def": cov["tests"][t].get("def")} for t in refuted[:top]]},
        "precision": round(len(confirmed) / len(in_region), 3) if in_region else None,
        "mutation_only_removable": len(removable - greedy),
        "skipped_reports_with_no_kills": skipped,
    }


# ---------------------------------------------------------------- structural duplication

def parse_dry_edn(text: str) -> list[dict]:
    pairs = []
    for m in re.finditer(r":score ([\d.]+).*?:left \{:file \"([^\"]+)\", :start-line (\d+), :end-line (\d+)\}"
                         r"\s*:right \{:file \"([^\"]+)\", :start-line (\d+), :end-line (\d+)\}", text, re.S):
        s, lf, ls, le, rf, rs, re_ = m.groups()
        pairs.append({"score": float(s), "left": (lf, int(ls), int(le)), "right": (rf, int(rs), int(re_))})
    return pairs


def cluster_pairs(pairs: list[dict]) -> list[dict]:
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for p in pairs:
        parent[find(p["left"])] = find(p["right"])
    groups = defaultdict(list)
    for x in list(parent):
        groups[find(x)].append(x)
    out = []
    for members in groups.values():
        members.sort()
        files = sorted({m[0] for m in members})
        lines = sum(e - s + 1 for _, s, e in members)
        out.append({"forms": len(members), "files": len(files), "lines": lines,
                    "dup_lines": lines - max(e - s + 1 for _, s, e in members),
                    "sites": [f"{f}:{s}-{e}" for f, s, e in members[:8]]})
    out.sort(key=lambda g: (-g["dup_lines"], -g["forms"]))
    return out


def test_files(root: Path) -> list[str]:
    ls = run(["git", "ls-files"], cwd=root).stdout.splitlines()
    exts = (".go", ".py", ".rs", ".ts", ".tsx", ".mts", ".cts")
    out = []
    for f in ls:
        if not f.endswith(exts) or "/vendor/" in f or "node_modules/" in f:
            continue
        if is_test_path(f) or (f.endswith(".rs") and "#[cfg(test)]" in (root / f).read_text(errors="replace")):
            out.append(f)
    return out


def dry(root: Path, paths: list[str], threshold: float) -> dict:
    files = paths or test_files(root)
    if not files:
        return {"files": 0, "pairs": 0, "clusters": []}
    if not shutil.which("ub-gate"):
        raise RuntimeError("ub-gate is not on PATH (the ub-mode plugin provides it)")
    out = CACHE / "dry" / re.sub(r"[^A-Za-z0-9]+", "_", str(root))
    out.mkdir(parents=True, exist_ok=True)
    # dryer writes .metrics/ under --root; point it at a cache dir so the checkout stays clean.
    r = run(["ub-gate", "dry", "--root", str(out), "--threshold", str(threshold), "--edn",
             *[str(root / f) for f in files]], cwd=root, timeout=1800)
    edn = out / ".metrics" / "dry.edn"
    text = edn.read_text() if edn.exists() else r.stdout
    pairs = parse_dry_edn(text)
    keep = TestCodeFilter(root)

    def rel(p):
        return os.path.relpath(p, root) if os.path.isabs(p) else p

    tp = []
    for p in pairs:
        p["left"] = (rel(p["left"][0]),) + p["left"][1:]
        p["right"] = (rel(p["right"][0]),) + p["right"][1:]
        if keep(p["left"][0], p["left"][1]) or keep(p["right"][0], p["right"][1]):
            tp.append(p)
    clusters = cluster_pairs(tp)
    return {"files": len(files), "pairs": len(tp), "clusters_count": len(clusters),
            "dup_lines": sum(c["dup_lines"] for c in clusters),
            "cross_file_clusters": sum(1 for c in clusters if c["files"] > 1),
            "clusters": clusters[:30]}


# ---------------------------------------------------------------- cost from logs

def parse_cost(path: Path) -> dict[str, float]:
    text = path.read_text(errors="replace")
    out: dict[str, float] = {}
    head = text.lstrip()[:200]
    if head.startswith("<"):
        root = ET.fromstring(text)
        for tc in root.iter("testcase"):
            out[f"{tc.get('classname', '')}::{tc.get('name')}"] = float(tc.get("time") or 0)
        return out
    if head.startswith("{") and '"Action"' in text[:2000]:
        for line in text.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("Test") and "/" not in e["Test"] and e.get("Action") in ("pass", "fail"):
                out[f"{e['Package']}::{e['Test']}"] = float(e.get("Elapsed") or 0)
        return out
    for line in text.splitlines():
        m = re.match(r"^\s*([\d.]+)s (call|setup|teardown)\s+(\S+)", line)  # pytest --durations
        if m:
            out[m.group(3)] = out.get(m.group(3), 0.0) + float(m.group(1))
            continue
        m = re.search(r"(?:PASS|FAIL|SLOW)\s*\[\s*([\d.]+)s\]\s+(\S+)\s+(\S+)", line)  # nextest
        if m:
            out[f"{m.group(2)}::{m.group(3)}"] = float(m.group(1))
            continue
        m = re.search(r"^test (\S+) \.\.\. (?:ok|FAILED) <([\d.]+)s>", line)  # libtest --report-time
        if m:
            out[m.group(1)] = float(m.group(2))
    return out


# ---------------------------------------------------------------- mutation kill matrix

def unit_lines(u: str) -> tuple[str, int, int]:
    f, span = u.rsplit(":", 1)
    a, _, b = span.partition("-")
    return f, int(a), int(b or a)


def tests_covering(cov: dict, rel: str, lines: set[int]) -> list[str]:
    hit = set()
    for t, v in cov["tests"].items():
        if v.get("status") != "pass":
            continue
        for u in v["units"]:
            f, a, b = unit_lines(u)
            if f == rel and any(a <= ln <= b for ln in lines):
                hit.add(t)
                break
    return sorted(hit)


def run_selected(lang: str, cwd: Path, tests: list[str], state: dict) -> tuple[set[str], str]:
    """Run only `tests` in `cwd`. Returns (failed test ids, "ok" or "build_error")."""
    failed: set[str] = set()
    if lang == "go":
        by_pkg = defaultdict(list)
        for t in tests:
            p, n = t.split("::", 1)
            by_pkg[p].append(n)
        for p, names in by_pkg.items():
            rx = "^(" + "|".join(re.escape(n) for n in names) + ")$"
            r = run(["go", "test", "-count=1", "-json", "-run", rx, "./" + p], cwd=cwd, timeout=state["timeout"])
            seen = False
            for line in r.stdout.splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("Test") and "/" not in e["Test"]:
                    seen = True
                    if e.get("Action") == "fail":
                        failed.add(f"{p}::{e['Test']}")
            if r.returncode != 0 and not seen:
                return set(tests), "build_error"
        return failed, "ok"
    if lang == "python":
        # Outside the checkout, and one file per run so a crashed run's lines are never read.
        out = Path(state.get("_dir") or cwd) / f"outcomes-{os.getpid()}-{time.monotonic_ns()}.jsonl"
        root = Path(state["root"])
        redirect = {}
        for rel in state["files"]:
            if (cwd / rel).exists() and not (cwd / rel).is_symlink():
                for orig in {str(root / rel), os.path.realpath(root / rel)}:
                    redirect[orig] = str(cwd / rel)
        env = dict(os.environ, TEST_OVERLAP_OUTCOMES=str(out), TEST_OVERLAP_REDIRECT=json.dumps(redirect),
                   PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join(p for p in (str(HERE), str(HERE / "pyredirect"),
                                                          os.environ.get("PYTHONPATH", "")) if p))
        r = run([state.get("python", "python3"), "-m", "pytest", "-p", "testoverlap_pytest", "-p", "no:cacheprovider",
                 "-q", *tests], cwd=cwd, env=env, timeout=state["timeout"])
        if not out.exists():
            return set(tests), "build_error"
        for line in out.read_text().splitlines():
            o = json.loads(line)
            if o["outcome"] == "failed":
                failed.add(o["nodeid"])
        out.unlink()
        return failed, "ok"
    if lang == "rust":
        meta = state.get("tests_meta", {})
        names = sorted({meta.get(t, {}).get("name") or t.split("::", 1)[1] for t in tests})
        args, env = rust_test_cmd(state, tests)
        r = run([*args, "--", "--exact", *names], cwd=cwd, env=env, timeout=state["timeout"])
        if "error[E" in r.stderr or ("could not compile" in r.stderr):
            return set(tests), "build_error"
        bad = set(re.findall(r"^test (\S+) \.\.\. FAILED", r.stdout, re.M))
        failed = {t for t in tests if (meta.get(t, {}).get("name") or t.split("::", 1)[1]) in bad}
        return failed, "ok"
    raise RuntimeError(f"mutate does not support {lang}")


def rust_test_cmd(state: dict, tests) -> tuple[list[str], dict]:
    meta = state.get("tests_meta", {})
    crates = sorted({meta.get(t, {}).get("pkg") or t.split("/", 1)[0] for t in tests})
    env = dict(os.environ, CARGO_TARGET_DIR=state["target"], CARGO_BUILD_BUILD_DIR=state["target"] + "/build")
    # ub-gate exports CARGO_NET_OFFLINE. Build scripts read it (ort-sys then skips its cached ONNX
    # Runtime and hearth-api fails to link), and it differs from the prebuild, so every mutant would
    # rebuild. ub-gate's network namespace already blocks the network.
    env.pop("CARGO_NET_OFFLINE", None)
    return ["cargo", "test", "--no-fail-fast", *sum((["-p", c] for c in crates), []), *rust_targets(tests)], env


def rust_targets(tests) -> list[str]:
    """Cargo target flags for the test binaries that hold these ids (`pkg/kind:target::name`), so a
    mutant builds and runs only those. Unknown id shapes fall back to every target."""
    flags = set()
    for t in tests:
        m = re.match(r"^[^/]+/(\w+):([^:]+)::", t)
        if not m:
            return []
        kind, name = m.groups()
        flags.add(("--lib",) if kind == "lib" else (f"--{kind}", name) if kind in ("bin", "test", "bench", "example") else ())
    if () in flags:
        return []
    return [a for f in sorted(flags) for a in f]


def killrun(state_path: Path) -> int:
    """The --test-command ub-gate's mutator runs in each worker. Records which tests kill the mutant."""
    state = json.loads(state_path.read_text())
    state["_dir"] = str(state_path.parent)
    cwd = Path.cwd()
    root = Path(state["root"])
    cov = json.loads(Path(state["cov"]).read_text())
    state["tests_meta"] = {t: {"pkg": v.get("pkg"), "name": v.get("name")} for t, v in cov["tests"].items()}
    for rel in state["files"]:
        mut, orig = cwd / rel, root / rel
        if not mut.exists() or mut.is_symlink():
            continue
        a, b = orig.read_text().splitlines(), mut.read_text().splitlines()
        changed = {i + 1 for i in range(max(len(a), len(b))) if (a[i] if i < len(a) else None) != (b[i] if i < len(b) else None)}
        if not changed:
            continue
        cands = tests_covering(cov, rel, changed)
        rec = {"file": rel, "lines": sorted(changed), "mutant": [b[i - 1].strip() for i in sorted(changed) if i <= len(b)],
               "original": [a[i - 1].strip() for i in sorted(changed) if i <= len(a)], "covering": cands}
        rec["run"] = f"{os.getpid()}-{time.monotonic_ns()}"
        if not cands:
            rec.update(status="uncovered", killers=[])
        else:
            # The row is there before the run, because a run that is killed at a time limit writes nothing.
            with open(state["matrix"], "a") as fh:
                fh.write(json.dumps({**rec, "status": "unfinished", "killers": []}) + "\n")
            failed, how = run_selected(state["lang"], cwd, cands, state)
            rec.update(status="build_error" if how == "build_error" else ("killed" if failed else "survived"),
                       killers=sorted(failed) if how == "ok" else [])
        with open(state["matrix"], "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        return 1 if rec["status"] in ("killed", "build_error") else 0
    # Baseline: no file differs. Run every covering test once so the mutator's timeout has a real base.
    allc = sorted({t for rel in state["files"] for t in tests_covering(cov, rel, set(range(1, 100000)))})
    failed, how = run_selected(state["lang"], cwd, allc, state) if allc else (set(), "ok")
    return 1 if failed or how != "ok" else 0


def read_matrix(path: Path) -> list[dict]:
    """One row for each mutant, the last one written. The file is left with just those."""
    if not path.exists():
        return []
    recs = list({r["run"]: r for r in map(json.loads, path.read_text().splitlines())}.values())
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return recs


def matrix_report(cov: dict, recs: list[dict]) -> dict:
    secs = {t: float(v.get("seconds") or 0) for t, v in cov["tests"].items()}
    killed = [r for r in recs if r["status"] == "killed"]
    unfinished = [r for r in recs if r["status"] == "unfinished"]
    unjudged = {t for r in unfinished for t in r["covering"]}      # one of these may be what stops that mutant
    by_test = defaultdict(set)
    for i, r in enumerate(killed):
        for t in r["killers"]:
            by_test[t].add(i)
    unique = defaultdict(list)
    for i, r in enumerate(killed):
        if len(r["killers"]) == 1:
            unique[r["killers"][0]].append(f"{r['file']}:{r['lines'][0]} {r['original'][0][:60]!r} -> {r['mutant'][0][:60]!r}")
    killing = set(by_test)
    zero_unique = sorted((t for t in killing if not unique.get(t)), key=lambda t: -secs.get(t, 0))
    covering_all = {t for r in recs if isinstance(r.get("covering"), list) for t in r["covering"]} | killing
    no_kill = sorted(covering_all - killing, key=lambda t: -secs.get(t, 0))
    # Greedy removal over the kill matrix: every killed mutant keeps at least one killer.
    cnt = {i: len(r["killers"]) for i, r in enumerate(killed)}
    removable = []
    covering = sorted(covering_all, key=lambda t: (-secs.get(t, 0), t))
    for t in covering:
        if t not in unjudged and all(cnt[i] >= 2 for i in by_test[t]):
            removable.append(t)
            for i in by_test[t]:
                cnt[i] -= 1
    return {
        "mutants": len(recs),
        "status": {s: sum(1 for r in recs if r["status"] == s) for s in ("killed", "survived", "uncovered", "build_error", "unfinished")},
        "single_killer_mutants": sum(1 for r in killed if len(r["killers"]) == 1),
        "tests_covering": len(covering_all),
        "tests_covering_no_kill": len(no_kill),
        "tests_killing": len(killing),
        "tests_with_unique_kills": len(unique),
        "tests_zero_unique_kills": len(zero_unique),
        "zero_unique_kill_tests": zero_unique + no_kill,
        "removable_set": {"count": len(removable), "seconds": round(sum(secs.get(t, 0) for t in removable), 3),
                          "ids": removable,
                          "tests": [{"test": t, "seconds": secs.get(t), "kills": len(by_test[t]),
                                     "def": cov["tests"].get(t, {}).get("def")} for t in removable[:40]]},
        "unique_killers": {t: {"unique": len(v), "examples": v[:3]} for t, v in sorted(unique.items(), key=lambda x: -len(x[1]))[:25]},
        "survivors": [f"{r['file']}:{r['lines'][0]} {r['mutant'][0][:70]}" for r in recs if r["status"] == "survived"][:25],
        "unfinished": [f"{r['file']}:{r['lines'][0]} {r['mutant'][0][:70]}" for r in unfinished][:25],
    }


def mutate(root: Path, cov_path: Path, files: list[str], workers: int, timeout: int, python: str,
           lines: str | None = None) -> dict:
    cov = json.loads(cov_path.read_text())
    lang = cov["lang"]
    if not shutil.which("ub-gate"):
        raise RuntimeError("ub-gate is not on PATH (the ub-mode plugin provides it)")
    CACHE.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="mutate-", dir=CACHE))
    state = {"root": str(root), "cov": str(cov_path.resolve()), "files": files, "lang": lang,
             "matrix": str(work / "matrix.jsonl"), "timeout": timeout, "python": python,
             "target": str(work / "target")}
    sp = work / "state.json"
    sp.write_text(json.dumps(state))
    if lang == "rust":
        # Build once before the mutator starts. A cold build inside ub-gate's baseline run outlasts
        # the baseline's own limit (hearth-api: 7.5 min), and the baseline then fails.
        allc = sorted({t for rel in files for t in tests_covering(cov, rel, set(range(1, 100000)))})
        state["tests_meta"] = {t: {"pkg": v.get("pkg"), "name": v.get("name")} for t, v in cov["tests"].items()}
        args, env = rust_test_cmd(state, allc)
        b = run([*args, "--no-run"], cwd=root, env=env)
        del state["tests_meta"]
        if b.returncode != 0:
            return {"files": files, "mutants": 0, "error": "cargo test --no-run failed: " + b.stderr[-1500:]}
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} _killrun {shlex.quote(str(sp))}"
    args = ["ub-gate", "mutate", "--root", str(root), "--mutate-all", "--no-coverage", "--test-command", cmd,
            # A Rust worker's first mutant rebuilds the workspace crates under the worker's own path,
            # which takes minutes against a baseline of a tenth of a second. The run's own --timeout
            # ends a mutant that hangs, so this one stays out of its way.
            "--timeout-factor", "5000" if lang == "rust" else "30", "--max-workers", str(workers), "--mutation-warning", "100000",
            *(["--lines", lines] if lines else []), *files]
    log(" ".join(args))
    t0 = time.monotonic()
    r = run(args, cwd=root)
    recs = read_matrix(Path(state["matrix"]))
    rep = matrix_report(cov, recs)
    rep.update(files=files, seconds=round(time.monotonic() - t0, 1), mutator_exit=r.returncode, matrix=state["matrix"])
    if r.returncode in (1, 2):
        rep["mutator_stderr"] = (r.stderr or r.stdout)[-1500:]
    return rep


# ---------------------------------------------------------------- language detection, scan, check

def detect_lang(root: Path) -> str:
    if (root / "go.mod").exists():
        return "go"
    if (root / "Cargo.toml").exists():
        return "rust"
    if any((root / f).exists() for f in ("pyproject.toml", "pytest.ini", "setup.cfg", "conftest.py")):
        return "python"
    raise RuntimeError("cannot detect the language: pass --lang")


def do_cover(a) -> dict:
    root = Path(a.root).resolve()
    lang = a.lang or detect_lang(root)
    if a.work:
        work = Path(a.work)
    else:
        # Never the system temp dir: a Rust instrumented target is gigabytes, and /tmp may be RAM.
        CACHE.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f"cover-{lang}-", dir=CACHE))
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    if lang == "go":
        cov = cover_go(root, a.selectors, work, a.filter, a.jobs)
    elif lang == "rust":
        cov = cover_rust(root, a.selectors, work, a.filter, a.jobs)
    elif lang == "python":
        cov = cover_python(root, a.selectors, work, a.filter, a.python)
    elif lang == "lcov":
        if not (a.list_cmd and a.run_cmd):
            raise RuntimeError("--lang lcov needs --list-cmd and --run-cmd")
        cov = cover_lcov(root, a.list_cmd, a.run_cmd, work, a.filter)
    else:
        raise RuntimeError(f"unknown language {lang}")
    cov.update(root=str(root), seconds=round(time.monotonic() - t0, 1),
               head=run(["git", "rev-parse", "HEAD"], cwd=root).stdout.strip())
    return cov


def added_tests(root: Path, base: str, cov: dict) -> list[str]:
    """Test ids in `cov` whose definition line was added since `base`, committed or not."""
    mb = run(["git", "merge-base", base, "HEAD"], cwd=root, check=True).stdout.strip()
    diff = run(["git", "diff", "-U0", mb], cwd=root).stdout
    added = defaultdict(set)
    for f in run(["git", "ls-files", "--others", "--exclude-standard"], cwd=root).stdout.splitlines():
        added[f].update(range(1, 1_000_000))
    cur = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and cur:
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            s, n = int(m.group(1)), int(m.group(2) or 1)
            added[cur].update(range(s, s + n))
    out = []
    for t, v in cov["tests"].items():
        d = v.get("def")
        if d:
            f, _, ln = d.rpartition(":")
            if ln.isdigit() and int(ln) in added.get(f, ()):
                out.append(t)
    return sorted(out)


def check(a) -> tuple[dict, int]:
    root = Path(a.root).resolve()
    if a.cov:
        cov = json.loads(Path(a.cov).read_text())
    else:
        cov = do_cover(a)
    new = added_tests(root, a.base, cov)
    rep = analyze(cov, top=0)
    units = {t: set(v["units"]) for t, v in cov["tests"].items() if v.get("status") == "pass"}
    idx = defaultdict(set)
    for t, us in units.items():
        for u in us:
            idx[u].add(t)
    warns = []
    for t in new:
        us = units.get(t, set())
        uniq = [u for u in us if len(idx[u]) == 1]
        if not uniq:
            others = set.union(*(idx[u] for u in us)) - {t} if us else set()
            dom = [o for o in others if us <= units[o]]
            warns.append({"test": t, "def": cov["tests"][t].get("def"), "units": len(us),
                          "reason": "covers no source line" if not us else "adds no coverage the other tests lack",
                          "dominated_by": sorted(dom, key=lambda o: len(units[o]))[:3],
                          "seconds": cov["tests"][t].get("seconds")})
    out = {"base": a.base, "new_tests": len(new), "warnings": warns, "suite_tests": rep["tests"],
           "hint": "a warned test may still assert something new: confirm with `test-overlap mutate` on the file it targets"}
    return out, (1 if warns and a.strict else 0)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_killrun"]:
        return killrun(Path(argv[1]))
    ap = argparse.ArgumentParser(prog="test-overlap", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cover_args(p):
        p.add_argument("--root", default=".")
        p.add_argument("--lang", choices=["go", "rust", "python", "lcov"])
        p.add_argument("--work", help="scratch dir for binaries and profiles (default: a new temp dir)")
        p.add_argument("--filter", help="only tests whose id matches this glob (python: a -k expression)")
        p.add_argument("--python", default="python3")
        p.add_argument("--jobs", type=int, default=1,
                       help="Go and Rust: tests run at once, each in its own process (seconds then grow with load)")
        p.add_argument("--list-cmd")
        p.add_argument("--run-cmd")
        p.add_argument("selectors", nargs="*", help="go packages, cargo packages, or pytest paths")

    p = sub.add_parser("cover", help="per-test coverage -> JSON")
    cover_args(p)
    p.add_argument("--out", help="write cov.json here instead of stdout")
    p = sub.add_parser("overlap", help="analyze one or more cov.json files (merged)")
    p.add_argument("cov", nargs="+")
    p.add_argument("--mutation", action="append", default=[], help="a `mutate` report to fold in (repeatable)")
    p.add_argument("--ids", action="store_true", help="list every test id in the removal set")
    p.add_argument("--top", type=int, default=25)
    p = sub.add_parser("dry", help="duplicated test code via ub-gate dry")
    p.add_argument("--root", default=".")
    p.add_argument("--threshold", type=float, default=0.82)
    p.add_argument("paths", nargs="*")
    p = sub.add_parser("cost", help="per-test seconds from logs")
    p.add_argument("files", nargs="+")
    p.add_argument("--top", type=int, default=25)
    p = sub.add_parser("mutate", help="kill matrix via ub-gate mutate")
    p.add_argument("--root", default=".")
    p.add_argument("--cov", required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeout", type=int, default=600, help="seconds per mutant test run")
    p.add_argument("--python", default="python3")
    p.add_argument("--lines", help="only mutate these source lines, comma-separated (a sample of a big file)")
    p.add_argument("files", nargs="+", help="source files relative to --root")
    p = sub.add_parser("scan", help="cover + overlap + dry in one report")
    cover_args(p)
    p.add_argument("--out-dir")
    p = sub.add_parser("check", help="gate step: warn on new tests that add no unique coverage")
    cover_args(p)
    p.add_argument("--base", required=True)
    p.add_argument("--cov", help="reuse this cov.json instead of measuring")
    p.add_argument("--strict", action="store_true", help="exit 1 when a warning fires")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "cover":
            cov = do_cover(a)
            if a.out:
                Path(a.out).write_text(json.dumps(cov))
                return emit({"out": a.out, "tests": len(cov["tests"]), "seconds": cov["seconds"]})
            return emit(cov)
        if a.cmd == "overlap":
            cov = merge_covs([json.loads(Path(c).read_text()) for c in a.cov])
            rep = analyze(cov, a.top)
            if a.mutation:
                rep["mutation"] = fold_mutation(cov, rep, [json.loads(Path(m).read_text()) for m in a.mutation], a.top)
            if not a.ids:
                rep.pop("removable_set_ids")
            return emit(rep)
        if a.cmd == "dry":
            return emit(dry(Path(a.root).resolve(), a.paths, a.threshold))
        if a.cmd == "cost":
            agg = {}
            for f in a.files:
                agg.update(parse_cost(Path(f)))
            tot = sum(agg.values())
            top = sorted(agg.items(), key=lambda x: -x[1])[:a.top]
            return emit({"tests": len(agg), "seconds_total": round(tot, 2), "top": [{"test": k, "seconds": v} for k, v in top]})
        if a.cmd == "mutate":
            return emit(mutate(Path(a.root).resolve(), Path(a.cov), a.files, a.workers, a.timeout, a.python, a.lines))
        if a.cmd == "scan":
            cov = do_cover(a)
            if a.out_dir:
                Path(a.out_dir).mkdir(parents=True, exist_ok=True)
                (Path(a.out_dir) / "cov.json").write_text(json.dumps(cov))
            ov = analyze(cov)
            ov.pop("removable_set_ids")
            return emit({"overlap": ov, "dry": dry(Path(a.root).resolve(), [], 0.82),
                         "cover_seconds": cov["seconds"]})
        if a.cmd == "check":
            out, rc = check(a)
            return emit(out, rc)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        return emit({"error": str(e)}, 2)
    return 2


if __name__ == "__main__":
    sys.exit(main())
