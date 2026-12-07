"""Every plugin's cues fire on its own should-trigger prompts and stay quiet on the rest."""
import json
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


SPAWNING = {"subprocess", "socket", "ssl", "urllib", "http", "asyncio", "multiprocessing", "threading"}
CUE = ROOT / "evidence-before-done" / "hooks" / "cue"
SIZES = (16384, 65536, 262144)  # MAX_CHARS is 65536: the last size is four times past the cut

# Runs the cue once in a fresh interpreter started with -S (no site preloads), cold, as the
# harness does on every call. Audit events record every file open, directory scan, process
# start, socket use and import that main() performs; time.sleep is replaced by a raiser.
PROBE = r"""
import sys
before = set(sys.modules)
import json, io, time, os
cue_path, sizes = sys.argv[1], json.loads(sys.argv[2])
def boom(*a, **k): raise AssertionError("time.sleep called")
time.sleep = boom
events = []
WATCH = {"open", "os.listdir", "os.scandir", "os.system", "os.exec", "os.fork", "os.posix_spawn",
         "subprocess.Popen", "socket.connect", "socket.getaddrinfo", "import"}
active = [False]
def hook(ev, args):
    if active[0] and ev in WATCH:
        events.append([ev, str(args[0]) if args else ""])
sys.addaudithook(hook)
ns = {"__name__": "cue_probe", "__file__": cue_path}
exec(compile(open(cue_path).read(), cue_path, "exec"), ns)
class mod:
    main = staticmethod(ns["main"])
def payload(n):
    return json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "pytest"}, "tool_response": {"stdout": "x" * n + "\n1 failed"}})
cpu = {}
for n in sizes:
    p = payload(n)
    best = None
    for rep in range(15):
        sys.stdin = io.StringIO(p); sys.stdout = io.StringIO()
        active[0] = rep == 0 and n == sizes[0]
        t = time.process_time()
        try:
            mod.main()
        except AssertionError as e:
            events.append(["forbidden", str(e)])
        d = time.process_time() - t
        active[0] = False
        best = d if best is None else min(best, d)
    cpu[str(n)] = best
sys.stdin, sys.stdout = sys.__stdin__, sys.__stdout__
print(json.dumps({"new": sorted({m.split(".")[0] for m in set(sys.modules) - before}), "events": events, "cpu": cpu}))
"""


def probe(cue=CUE, sizes=SIZES):
    out = subprocess.run([sys.executable, "-S", "-c", PROBE, str(cue), json.dumps(list(sizes))],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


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
    with tempfile.TemporaryDirectory() as d:   # what a cue's own json/os/re/sys/pathlib imports load
        stub = Path(d) / "cue"
        stub.write_text("import json, os, re, sys\nfrom pathlib import Path\ndef main():\n    return 0\n")
        baseline = set(probe(stub)["new"])
    for ev, arg in result["events"]:
        if ev == "open" and Path(arg).name == "cues.json":
            continue
        problems.append(f"{ev} {arg}")
    heavy = (set(result["new"]) - baseline) & SPAWNING
    if heavy:
        problems.append(f"imports {sorted(heavy)}")
    foreign = set(result["new"]) - set(sys.stdlib_module_names)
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
    return problems


def test_post_tool_use_cue_path_stays_cheap_by_construction():
    assert verdict(probe()) == []


@pytest.mark.parametrize("old, new, expect", [
    ("        cues = json.loads(", "        __import__('threading')\n        cues = json.loads(", "threading"),
    ("        cues = json.loads(", "        __import__('http.client')\n        cues = json.loads(", "http"),
    ("        cues = json.loads(", "        __import__('subprocess').run(['true'])\n        cues = json.loads(", "subprocess"),
    ("        cues = json.loads(", "        list(os.scandir('.'))\n        cues = json.loads(", "os.scandir"),
    ("        cues = json.loads(", "        open(__file__).read()\n        cues = json.loads(", "open"),
    ("        cues = json.loads(", "        __import__('time').sleep(0.01)\n        cues = json.loads(", "sleep"),
    ("MAX_CHARS = 65536", "MAX_CHARS = 10**9", "MAX_CHARS"),
], ids=["lazy-threading", "lazy-http", "spawn", "scandir", "extra-open", "sleep", "no-cut"])
def test_a_planted_slow_path_fails_the_cheapness_check(tmp_path, old, new, expect):
    cue = planted(tmp_path, old, new)
    problems = verdict(probe(cue))
    assert problems, f"planted fault not caught: {expect}"
    assert any(expect in p for p in problems) or expect == "sleep", (expect, problems)
