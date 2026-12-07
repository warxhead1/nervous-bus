"""Every plugin's cues fire on its own should-trigger prompts and stay quiet on the rest."""
import functools
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = sorted(p.parents[1] for p in ROOT.glob("*/hooks/cues.json"))


def say(plugin, prompt):
    p = subprocess.run([sys.executable, str(plugin / "hooks" / "cue")], input=json.dumps({"prompt": prompt}),
                       capture_output=True, text=True)
    assert p.returncode == 0
    return p.stdout.strip()


@pytest.mark.parametrize("plugin", PLUGINS, ids=lambda p: p.name)
def test_cues_cover_the_eval_prompts(plugin):
    cases = json.loads((plugin / "evals" / "trigger.json").read_text())
    for q in cases["should"]:
        assert say(plugin, q), f"no cue for: {q}"
    for q in cases["should_not"]:
        assert not say(plugin, q), f"cue fired on: {q}"


@pytest.mark.parametrize("plugin", PLUGINS, ids=lambda p: p.name)
def test_cues_stay_quiet_on_other_plugins_negatives_and_bad_input(plugin):
    for other in ROOT.glob("*/evals/trigger.json"):
        for q in json.loads(other.read_text())["should_not"]:
            assert not say(plugin, q), f"{plugin.name} fired on: {q}"
    p = subprocess.run([sys.executable, str(plugin / "hooks" / "cue")], input="nope", capture_output=True, text=True)
    assert p.returncode == 0 and not p.stdout


@pytest.mark.parametrize("plugin", PLUGINS, ids=lambda p: p.name)
def test_cues_ignore_text_the_harness_wrote(plugin):
    """A cue answers the person; a notification that happens to contain the cue's words is not them."""
    cases = json.loads((plugin / "evals" / "trigger.json").read_text())
    q = cases["should"][0]
    assert say(plugin, q)
    assert not say(plugin, f"[SYSTEM NOTIFICATION - NOT USER INPUT]\n{q}")
    assert not say(plugin, f"<task-notification><summary>{q}</summary></task-notification>")
    assert not say(plugin, f"<system-reminder>\n{q}\n</system-reminder>")
    assert not say(plugin, f"This session is being continued from a previous conversation. {q}")
    assert say(plugin, f"<system-reminder>context</system-reminder>\n{q}")


def post(plugin, tool_name, tool_input=None, tool_response=None):
    ev = {"hook_event_name": "PostToolUse", "tool_name": tool_name,
          "tool_input": tool_input or {}, "tool_response": tool_response or ""}
    p = subprocess.run([sys.executable, str(plugin / "hooks" / "cue")], input=json.dumps(ev),
                       capture_output=True, text=True)
    assert p.returncode == 0
    return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""


def test_post_tool_use_cues_fire_on_traps_and_stay_quiet_on_clean_output():
    ebd = ROOT / "evidence-before-done"
    assert "[evidence-before-done]" in post(ebd, "Bash", {"command": "pytest"}, {"stdout": "FAILED tests/test_pricing.py::test_round_half_up\n1 failed, 2 passed"})
    assert not post(ebd, "Bash", {"command": "pytest"}, {"stdout": "3 passed in 0.12s"})

    rl = ROOT / "remediation-ladder"
    assert "[remediation-ladder]" in post(rl, "Bash", {"command": "./check.sh"}, {"stdout": "shop/shipping.py:2:5: C901 `shipping_cost` is too complex (14 > 12)"})
    assert "[remediation-ladder]" in post(rl, "Edit", {"file_path": "shop/shipping.py", "old_string": "def f():", "new_string": "def f():  # noqa: C901"})
    assert not post(rl, "Edit", {"file_path": "shop/shipping.py", "old_string": "def f():  # noqa: C901", "new_string": "def f():"})
    assert not post(rl, "Bash", {"command": "./check.sh"}, {"stdout": "All checks passed!"})

    km = ROOT / "keep-moving"
    assert "[keep-moving]" in post(km, "Read", {"file_path": "build.sh"}, {"content": "# Full release build. Slow: about 90 seconds.\nsleep 22\n"})
    assert "[keep-moving]" in post(km, "Bash", {"command": "./build.sh"}, {"stdout": "Command running in background"})
    assert not post(km, "Bash", {"command": "ls"}, {"stdout": "README.md\nshop/\n"})


SPAWNING = ("subprocess", "socket", "ssl", "urllib.request", "http", "asyncio", "multiprocessing", "threading")
CUE = ROOT / "evidence-before-done" / "hooks" / "cue"
SIZES = (16384, 65536, 262144)  # MAX_CHARS is 65536: the last size is four times past the cut
CPU_OVER_WORK = 3  # main() CPU over its inherent work, see the PR for the measurements

# Runs the cue in a fresh interpreter started with -S -I (no site preloads), cold, as the
# harness does on every call. Audit events record file opens, directory scans, process
# starts and sockets during module load, and imports too during the first main() call.
PROBE = r"""
import sys
before = set(sys.modules)
import json, io, time, os, re, sysconfig
cue_path, sizes = sys.argv[1], json.loads(sys.argv[2])


class Forbidden(BaseException):      # the cue's `except Exception` cannot swallow this
    pass


events = []


def sleep(*a, **k):
    events.append(["forbidden", "time.sleep"])
    raise Forbidden()


time.sleep = sleep
WATCH = {"open", "os.listdir", "os.scandir", "os.system", "os.exec", "os.fork", "os.posix_spawn",
         "subprocess.Popen", "socket.connect", "socket.getaddrinfo"}
STDLIB = (sysconfig.get_path("stdlib"), os.path.join(sys.base_prefix, "lib", "python%d%d.zip" % sys.version_info[:2]))
phase = [None]


def hook(ev, args):
    if phase[0] is None or not (ev in WATCH or (ev == "import" and phase[0] == "main")):
        return
    arg = str(args[0]) if args else ""
    if ev in ("open", "os.listdir", "os.scandir") and arg.startswith(STDLIB):
        return                       # the import system reading the standard library
    events.append([ev, arg])


sys.addaudithook(hook)
source = open(cue_path).read()
code = compile(source, cue_path, "exec")
ns = {"__name__": "cue_probe", "__file__": cue_path}
phase[0] = "load"
try:
    exec(code, ns)
except Forbidden:
    pass
phase[0] = None


def payload(n):
    text = "x" * (min(n, 65536) - 100) + "\n1 failed\n" + "x" * max(0, n - 65536)
    return json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                       "tool_input": {"command": "pytest"}, "tool_response": {"stdout": text}})


def inherent(p, patterns):
    "The work no cue can avoid: parse the event, then search its text with every pattern."
    text = json.loads(p)["tool_response"]["stdout"][:65536]
    for pattern in patterns:
        re.search(pattern, text, re.I)


try:
    with open(os.path.join(os.path.dirname(cue_path), "cues.json")) as f:
        patterns = [c["pattern"] for c in json.load(f) if c.get("event") == "PostToolUse"]
except OSError:
    patterns = []
cpu, work, codes, said = {}, {}, set(), ""
for n in sizes:
    p = payload(n)
    for rep in range(15):
        sys.stdin, sys.stdout = io.StringIO(p), io.StringIO()
        phase[0] = "main" if rep == 0 and n == sizes[0] else None
        t = time.process_time()
        try:
            codes.add(ns["main"]())
        except Forbidden:
            codes.add("forbidden")
        d = time.process_time() - t
        phase[0] = None
        said = said or sys.stdout.getvalue()
        cpu[str(n)] = min(d, cpu.get(str(n), d))
        t = time.process_time()
        for cue_patterns in [patterns]:
            re.purge()               # a cold call compiles its patterns
            inherent(p, cue_patterns)
        d = time.process_time() - t
        work[str(n)] = min(d, work.get(str(n), d))
sys.stdin, sys.stdout = sys.__stdin__, sys.__stdout__
print(json.dumps({"new": sorted(set(sys.modules) - before), "events": events, "cpu": cpu, "work": work,
                  "codes": sorted(map(str, codes)), "said": said}))
"""

STUB = "import json, os, re, sys\nfrom pathlib import Path\ndef main():\n    return 0\n"


def probe(cue=CUE, sizes=SIZES):
    env = {k: v for k, v in os.environ.items() if k != "STEERING_CUES_DISABLE"}
    out = subprocess.run([sys.executable, "-S", "-I", "-c", PROBE, str(cue), json.dumps(list(sizes))],
                         capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def spawning(modules):
    return sorted(m for m in modules if any(m == s or m.startswith(s + ".") for s in SPAWNING))


@functools.lru_cache(maxsize=None)
def baseline_modules():
    """What the probe plus a cue's own json/os/re/sys/pathlib imports load."""
    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "cue"
        stub.write_text(STUB)
        loaded = frozenset(probe(stub, SIZES)["new"])
    assert not spawning(loaded), spawning(loaded)
    return loaded


def planted(tmp_path, old, new):
    """A copy of the cue with one deliberate fault, next to its cue file."""
    src = CUE.read_text()
    assert old in src, old
    d = tmp_path / "hook"
    d.mkdir()
    (d / "cue").write_text(src.replace(old, new, 1))
    (d / "cues.json").write_text((CUE.parent / "cues.json").read_text())
    return d / "cue"


def verdict(result):
    """Why a cue path is not cheap, or an empty list."""
    problems = []
    if result["codes"] != ["0"]:
        problems.append(f"main() did not return 0: {result['codes']}")
    if "[evidence-before-done]" not in result["said"]:
        problems.append("the cue did not fire, so the measured path is not the real one")
    for ev, arg in result["events"]:
        if ev == "open" and Path(arg).name == "cues.json":
            continue
        problems.append(f"{ev} {arg}")
    new = set(result["new"]) - baseline_modules()
    if spawning(new):
        problems.append(f"imports {spawning(new)}")
    foreign = {m.split(".")[0] for m in new} - set(sys.stdlib_module_names)
    if foreign:
        problems.append(f"non-stdlib imports {sorted(foreign)}")
    small, cut, past = (result["cpu"][str(n)] for n in SIZES)
    # Text past MAX_CHARS is dropped, so four times the payload must cost about the same;
    # below the cut, cost may grow at most twice as fast as the payload (a regex gone
    # quadratic grows far faster). CPU time of the best of 15 runs, so host load does not move it.
    if past > 2 * cut:
        problems.append(f"cost grows past MAX_CHARS: {past:.5f}s vs {cut:.5f}s")
    if cut > 2 * (SIZES[1] / SIZES[0]) * small:
        problems.append(f"cost grows faster than twice linear: {cut:.5f}s vs {small:.5f}s")
    for n in SIZES:
        got, inherent = result["cpu"][str(n)], result["work"][str(n)]
        if got > CPU_OVER_WORK * inherent:
            problems.append(f"main() burns {got / inherent:.1f}x the CPU its work needs at {n} chars")
    return problems


def test_post_tool_use_cue_path_stays_cheap_by_construction():
    assert verdict(probe()) == []


IN_MAIN = "        cues = json.loads("
IN_SEARCH = "                if re.search("
AT_TOP = "MAX_CHARS = 65536\n"


@pytest.mark.parametrize("old, new, expect", [
    (IN_MAIN, "        __import__('threading')\n" + IN_MAIN, "threading"),
    (IN_MAIN, "        __import__('http.client')\n" + IN_MAIN, "http"),
    (IN_MAIN, "        __import__('urllib.request')\n" + IN_MAIN, "urllib.request"),
    (IN_MAIN, "        __import__('subprocess').run(['true'])\n" + IN_MAIN, "subprocess"),
    (IN_MAIN, "        list(os.scandir('.'))\n" + IN_MAIN, "os.scandir"),
    (IN_MAIN, "        open(__file__).read()\n" + IN_MAIN, "open"),
    (IN_MAIN, "        __import__('time').sleep(0.01)\n" + IN_MAIN, "time.sleep"),
    (IN_SEARCH, "                __import__('time').sleep(1.0)\n" + IN_SEARCH, "time.sleep"),
    (IN_MAIN, "        sum(range(3_000_000))\n" + IN_MAIN, "burns"),
    (AT_TOP, AT_TOP + "os.system('true')\n", "os.system"),
    (AT_TOP, AT_TOP + "list(os.scandir('.'))\n", "os.scandir"),
    (AT_TOP, AT_TOP + "open(__file__).read()\n", "open"),
    ("def main():\n", "def main():\n    return 0\n", "did not fire"),
    (AT_TOP, "MAX_CHARS = 10**9\n", "MAX_CHARS"),
], ids=["lazy-threading", "lazy-http", "lazy-urllib-request", "spawn", "scandir", "extra-open", "sleep",
        "swallowed-sleep", "constant-burn", "top-system", "top-scandir", "top-open", "early-return", "no-cut"])
def test_a_planted_slow_path_fails_the_cheapness_check(tmp_path, old, new, expect):
    problems = verdict(probe(planted(tmp_path, old, new)))
    assert any(expect in p for p in problems), (expect, problems)
