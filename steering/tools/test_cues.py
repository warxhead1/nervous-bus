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
CPU_OVER_WORK = 3   # main() CPU over its inherent work, see the PR for the measurements
LOAD_OVER_WORK = 3  # module body CPU over the inherent work of the smallest payload

# Runs the cue in a fresh interpreter started with -S -I (no site preloads), cold, as the
# harness does on every call. Audit events record imports, file opens, directory scans,
# process starts and sockets during module load and during every main() call.
PROBE = r"""
import sys
before = set(sys.modules)
import json, io, time, os, re
cue_path, sizes = sys.argv[1], json.loads(sys.argv[2])
CUES = os.path.join(os.path.dirname(cue_path), "cues.json")
STDLIB = (os.path.dirname(os.__file__), os.path.join(sys.base_prefix, "lib", "python%d%d.zip" % sys.version_info[:2]))
KINDS = {"open": "open", "os.listdir": "scan", "os.scandir": "scan", "os.system": "spawn", "os.exec": "spawn",
         "os.fork": "spawn", "os.forkpty": "spawn", "os.spawn": "spawn", "os.posix_spawn": "spawn",
         "subprocess.Popen": "spawn", "socket.connect": "spawn", "socket.getaddrinfo": "spawn"}
watching, events, imports = [False], set(), set()
cues_opens = [0]


def sleep(*a, **k):                  # records and returns: nothing the cue catches can hide it
    if watching[0]:
        events.add(("sleep", "time.sleep"))


time.sleep = sleep


def hook(ev, args):
    if not watching[0]:
        return
    arg = str(args[0]) if args else ""
    if ev == "import":
        imports.add(arg)
    elif ev in KINDS and not (KINDS[ev] in ("open", "scan") and arg.startswith(STDLIB)):
        if ev == "open" and arg == CUES:
            cues_opens[0] += 1
        else:
            events.add((KINDS[ev], ev + " " + arg))


def timed(fn):
    re.purge()                       # a cold call compiles its patterns; both sides pay it
    t = time.process_time()
    out = fn()
    return time.process_time() - t, out


def payload(n):
    text = "x" * (min(n, 65536) - 100) + "\n1 failed\n" + "x" * max(0, n - 65536)
    return json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                       "tool_input": {"command": "pytest"}, "tool_response": {"stdout": text}})


with open(cue_path) as f:
    code = compile(f.read(), cue_path, "exec")
with open(CUES) as f:
    patterns = [c["pattern"] for c in json.load(f) if c.get("event") == "PostToolUse"]


def inherent(p):
    "The work no cue can avoid: parse the event, then search its text with every pattern."
    text = json.loads(p)["tool_response"]["stdout"][:65536]
    for pattern in patterns:
        re.search(pattern, text, re.I)


sys.addaudithook(hook)


def load_module():
    ns = {"__name__": "cue_probe", "__file__": cue_path}
    exec(code, ns)
    return ns


# The first load is the audited one. Later loads find their imports cached, so the best
# of them is the CPU of the module body itself.
watching[0] = True
ns = load_module()
watching[0] = False
if cues_opens[0]:
    events.add(("open", "cues.json opened while loading"))
load = min(timed(load_module)[0] for _ in range(15))
cpu, work, codes, said = {}, {}, set(), ""
for n in sizes:
    p = payload(n)
    for rep in range(15):
        sys.stdin, sys.stdout = io.StringIO(p), io.StringIO()
        cues_opens[0] = 0
        watching[0] = True
        d, rc = timed(ns["main"])
        watching[0] = False
        if cues_opens[0] > 1:
            events.add(("open", "cues.json opened %d times in one call" % cues_opens[0]))
        codes.add(str(rc))
        said = said or sys.stdout.getvalue()
        cpu[str(n)] = min(d, cpu.get(str(n), d))
        d = timed(lambda: inherent(p))[0]
        work[str(n)] = min(d, work.get(str(n), d))
sys.stdin, sys.stdout = sys.__stdin__, sys.__stdout__
imports |= set(sys.modules) - before
print(json.dumps({"imports": sorted(imports), "events": sorted(events), "load": load, "cpu": cpu,
                  "work": work, "codes": sorted(codes), "said": said}))
"""

# The imports and the kind of work a cue is allowed: whatever this loads is free.
STUB = """import json, os, re, sys
from pathlib import Path
def main():
    json.load(sys.stdin)
    for cue in json.loads(Path(__file__).with_name("cues.json").read_text()):
        re.search(cue["pattern"], "x", re.I)
    print(json.dumps({}))
    return 0
"""


def probe(cue=CUE):
    env = {k: v for k, v in os.environ.items() if k != "STEERING_CUES_DISABLE"}
    out = subprocess.run([sys.executable, "-S", "-I", "-c", PROBE, str(cue), json.dumps(list(SIZES))],
                         capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def is_spawning(module):
    return any(module == s or module.startswith(s + ".") for s in SPAWNING)


@functools.lru_cache(maxsize=None)
def baseline_modules():
    """What the probe plus the stub's imports and work load."""
    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "cue"
        stub.write_text(STUB)
        (Path(d) / "cues.json").write_text((CUE.parent / "cues.json").read_text())
        loaded = frozenset(probe(stub)["imports"])
    assert not [m for m in loaded if is_spawning(m)], sorted(loaded)
    return loaded


def extra_imports(result):
    return sorted(set(result["imports"]) - baseline_modules())


def is_foreign(module):
    return module.split(".")[0] not in sys.stdlib_module_names


def seen(kind):
    return lambda r: [detail for k, detail in r["events"] if k == kind]


def times_over(r, small, big, limit):
    a, b = r["cpu"][str(small)], r["cpu"][str(big)]
    return f"{b:.5f}s at {big} chars vs {a:.5f}s at {small}" if b > limit * a else None


def busy_main(r):
    return [f"{r['cpu'][str(n)] / r['work'][str(n)]:.1f}x its work at {n} chars"
            for n in SIZES if r["cpu"][str(n)] > CPU_OVER_WORK * r["work"][str(n)]]


def busy_load(r):
    work = r["work"][str(SIZES[0])]
    return f"{r['load'] / work:.1f}x the smallest work" if r["load"] > LOAD_OVER_WORK * work else None


# Why a cue path is not cheap, one entry per rule. CPU rules use the best of 15 runs, so
# host load does not move them.
RULES = {
    "returns": lambda r: r["codes"] != ["0"] and f"main() returned {r['codes']}",
    "fires": lambda r: "[evidence-before-done]" not in r["said"] and "the cue did not fire",
    "sleep": seen("sleep"),
    "spawn": seen("spawn"),
    "scan": seen("scan"),
    "open": seen("open"),
    "spawning-import": lambda r: [m for m in extra_imports(r) if is_spawning(m)],
    "foreign-import": lambda r: [m for m in extra_imports(r) if is_foreign(m)],
    "stdlib-import": lambda r: [m for m in extra_imports(r) if not is_spawning(m) and not is_foreign(m)],
    "load-cpu": busy_load,
    "main-cpu": busy_main,
    # Text past MAX_CHARS is dropped, so four times the payload must cost about the same.
    "past-cut": lambda r: times_over(r, SIZES[1], SIZES[2], 2),
    # Below the cut, cost may grow at most twice as fast as the payload.
    "growth": lambda r: times_over(r, SIZES[0], SIZES[1], 2 * SIZES[1] / SIZES[0]),
}


def verdict(result):
    found = {name: rule(result) for name, rule in RULES.items()}
    return {name: why for name, why in found.items() if why}


def test_post_tool_use_cue_path_stays_cheap_by_construction():
    assert verdict(probe()) == {}


# The fault space is WHERE a fault sits times WHAT it does. Each cell is planted into a
# copy of the real cue and must be reported by its own rule.
WHERE = {  # (the line of the cue to plant after, indent and guard of the planted statement)
    "top": ("MAX_CHARS = 65536\n", ""),
    "main": ("def main():\n", "    "),
    "gated": ("[:MAX_CHARS]\n        for cue in cues:\n", "            if len(any_text) > 20000: "),
}
WHAT = {  # (one statement, the rule that must report it)
    "burn": ("sum(range(3_000_000))", "main-cpu"),
    "sleep": ("__import__('time').sleep(0.01)", "sleep"),
    "spawn": ("os.system('true')", "spawn"),
    "scan": ("list(os.scandir('.'))", "scan"),
    "open": ("open(__file__).read()", "open"),
    "stdlib-import": ("__import__('decimal')", "stdlib-import"),
    "spawning-import": ("__import__('threading')", "spawning-import"),
    "foreign-import": ("sys.path.insert(0, os.path.dirname(__file__)); __import__('fixture_dep')", "foreign-import"),
}
CELLS = {f"{where}-{what}": (*WHERE[where], stmt, "load-cpu" if (where, what) == ("top", "burn") else rule)
         for where in WHERE for what, (stmt, rule) in WHAT.items()}
# Faults that are not a statement added somewhere: the rules about what the cue does.
OTHERS = {
    "wrong-exit": ("def main():\n", "    ", "return 1", "returns"),
    "early-return": ("def main():\n", "    ", "return 0", "fires"),
    "no-cut": ("MAX_CHARS = 65536\n", "", "MAX_CHARS = 10**9", "past-cut"),
    "quadratic": ("[:MAX_CHARS]\n", "        ", "[any_text[:i] for i in range(0, len(any_text), 4)]", "growth"),
    "cues-read-twice": ("def main():\n", "    ", "Path(__file__).with_name('cues.json').read_text()", "open"),
}
FAULTS = {**CELLS, **OTHERS}


def planted(tmp_path, after, lead, stmt):
    """A copy of the cue with one deliberate fault, next to its cue file."""
    src = CUE.read_text()
    assert src.count(after) == 1, after
    (tmp_path / "cue").write_text(src.replace(after, after + lead + stmt + "\n", 1))
    (tmp_path / "cues.json").write_text((CUE.parent / "cues.json").read_text())
    (tmp_path / "fixture_dep.py").write_text("")
    return tmp_path / "cue"


@pytest.mark.parametrize("fault", FAULTS)
def test_a_planted_fault_is_reported_by_its_rule(tmp_path, fault):
    after, lead, stmt, rule = FAULTS[fault]
    problems = verdict(probe(planted(tmp_path, after, lead, stmt)))
    assert rule in problems, (rule, problems)


@pytest.mark.parametrize("rule", RULES)
def test_every_rule_has_a_planted_fault_that_needs_it(rule):
    """So that deleting any rule turns at least one planted fault red."""
    assert [name for name, fault in FAULTS.items() if fault[3] == rule]
