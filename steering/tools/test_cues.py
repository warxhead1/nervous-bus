"""Every plugin's cues fire on its own should-trigger prompts and stay quiet on the rest."""
import contextlib
import functools
import json
import os
import re
import resource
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


def post_tools(plugin):
    """The tools a plugin has PostToolUse cues for."""
    cues = json.loads((plugin / "hooks" / "cues.json").read_text())
    return sorted({t for c in cues if c.get("event") == "PostToolUse" for t in c.get("tools") or ["Bash"]})


CASES = [(p, tool) for p in PLUGINS for tool in post_tools(p)]
# One line that every plugin's PostToolUse cues answer to.
TRIGGER = "\n1 failed\nsleep 30  # noqa\n"
QUIET = "\nall checks passed\n"  # no cue answers to this: what most real output looks like
STUB_CUES = json.dumps([{"event": "PostToolUse", "pattern": "1 failed", "say": "x"}])
SIZES = (16384, 65536, 262144)  # MAX_CHARS is 65536: the last size is four times past the cut
OPCODES_OVER_STUB = 3   # Python-level work of one cold call, against a stub cue doing the same job
CPU_CEILING = 3         # one cold process against the stub's, for work inside C that no count sees
JOINS = 16              # newlines the cue adds when it joins the pieces of one haystack
SAMPLES = 3             # the cheapest of these is the cost: a busy host only ever adds to it
# Runs the cue in a fresh interpreter started with -S -I (no site preloads), cold, as the
# harness does on every call. Audit events record imports, file opens, directory scans,
# process starts and sockets during module load and during every call. The work itself is
# counted, not timed: executed opcodes, and the length of every string handed to re.
PROBE = r"""
import sys
import builtins, json, io, time, os, re
before = set(sys.modules)
cue_path, payloads = sys.argv[1], json.load(sys.stdin)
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


def importing(name, *args, **kw):    # the cue's own imports, loaded already or not
    if watching[0]:
        imports.add(name)
    return __import__(name, *args, **kw)


def namespace(name):
    return {"__name__": name, "__file__": cue_path,
            "__builtins__": {**vars(builtins), "__import__": importing}}


with open(cue_path) as f:
    code = compile(f.read(), cue_path, "exec")
sys.addaudithook(hook)
opcodes, scanned = [0], [0]


def count(frame, event, arg):
    if event == "call":
        frame.f_trace_opcodes, frame.f_trace_lines = True, False
    elif event == "opcode":
        opcodes[0] += 1
    return count


def measured(fn, at):
    def call(*args, **kw):
        scanned[0] += len(args[at]) if len(args) > at else len(kw.get("string", ""))
        return fn(*args, **kw)
    return call


SUBJECT = {"search": 0, "match": 0, "fullmatch": 0, "findall": 0, "finditer": 0, "split": 0, "sub": 1, "subn": 1}


class Pattern:
    def __init__(self, compiled):
        self._compiled = compiled

    def __getattr__(self, name):
        got = getattr(self._compiled, name)
        return measured(got, SUBJECT[name]) if name in SUBJECT else got


counting = type(re)("re")            # what the cue gets when it imports re
counting.__dict__.update({k: v for k, v in vars(re).items() if not k.startswith("__")})
for name, at in SUBJECT.items():
    setattr(counting, name, measured(getattr(re, name), at + 1))
counting.compile = lambda *a, **k: Pattern(re.compile(*a, **k))


def cold_call(p):
    # what the harness does for one event: run the file afresh as a script
    sys.stdin, sys.stdout = io.StringIO(p), io.StringIO()
    rc = "no exit"
    try:
        exec(code, namespace("__main__"))
    except SystemExit as e:
        rc = e.code
    out = sys.stdout.getvalue()
    sys.stdin, sys.stdout = sys.__stdin__, sys.__stdout__
    return rc, out


def counted(p):
    re.purge()
    opcodes[0] = scanned[0] = cues_opens[0] = 0
    sys.modules["re"] = counting
    watching[0] = True
    sys.settrace(count)
    rc, said = cold_call(p)
    sys.settrace(None)
    watching[0] = False
    sys.modules["re"] = re
    if cues_opens[0] > 1:
        events.add(("open", "cues.json opened %d times in one call" % cues_opens[0]))
    return {"rc": str(rc), "said": said, "opcodes": opcodes[0], "scanned": scanned[0]}


# The first call is the one every real hook makes: a new process, nothing warm yet.
first = counted(next(iter(payloads.values())))
sizes_seen = {n: counted(p) for n, p in payloads.items()}
imports |= set(sys.modules) - before
print(json.dumps({"imports": sorted(imports), "events": sorted(events), "first": first, "sizes": sizes_seen}))
"""

# The imports and the kind of work a cue is allowed: whatever this loads is free.
STUB = """import json, os, re, sys
from pathlib import Path
def main():
    ev = json.load(sys.stdin)
    cues = json.loads(Path(__file__).with_name("cues.json").read_text())
    for cue in cues:
        if cue.get("event") == "PostToolUse":
            re.search(cue["pattern"], ev["tool_response"]["stdout"][:65536], re.I)
    print(json.dumps({}))
    return 0
if __name__ == "__main__":
    sys.exit(main())
"""


def payload(n, tool="Bash", line=TRIGGER):
    """One event of n characters of output, and as many of new input for tools that write."""
    text = "x" * (min(n, 65536) - 100) + line + "x" * max(0, n - 65536)
    wrote = {"file_path": "a.py", "new_string": text, "edits": [{"new_string": text}]}
    return json.dumps({"hook_event_name": "PostToolUse", "tool_name": tool,
                       "tool_input": {"command": "pytest"} if tool == "Bash" else wrote,
                       "tool_response": {"stdout": text}})


def cue_env():
    return {k: v for k, v in os.environ.items() if k != "STEERING_CUES_DISABLE"}


def process_cpu(cue, tool="Bash", size=SIZES[1], line=TRIGGER):
    """CPU seconds of one cold cue process, and its children."""
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    done = subprocess.run([sys.executable, "-S", "-I", str(cue)], input=payload(size, tool, line),
                          capture_output=True, text=True, env=cue_env(), timeout=300)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert done.returncode == 0, done.stderr
    return after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime


def probe(cue=CUE, tool="Bash", line=TRIGGER):
    out = subprocess.run([sys.executable, "-S", "-I", "-c", PROBE, str(cue)],
                         input=json.dumps({str(n): payload(n, tool, line) for n in SIZES}),
                         capture_output=True, text=True, env=cue_env(), timeout=300)
    assert out.returncode == 0, out.stderr
    return {**json.loads(out.stdout), "tool": tool, "line": line, "cues": (Path(cue).parent / "cues.json").read_text()}


def cpu_ratio(cue, tool="Bash", line=TRIGGER):
    """The cue's CPU against the stub's, at the cut and past it, whichever is worse."""
    # The baseline never runs a plugin's own regexes: a slow one must show against it.
    with stub_cue(STUB_CUES) as base:
        worst = 0
        for size in SIZES[1:]:
            cost = min(process_cpu(base, tool, size, line) for _ in range(SAMPLES))
            assert cost > 0, "the stub cue took no measurable CPU"
            worst = max(worst, min(process_cpu(cue, tool, size, line) for _ in range(SAMPLES)) / cost)
        return worst


@contextlib.contextmanager
def stub_cue(cues):
    with tempfile.TemporaryDirectory() as d:
        cue = Path(d) / "cue"
        cue.write_text(STUB)
        (Path(d) / "cues.json").write_text(cues)
        yield cue


def is_spawning(module):
    return any(module == s or module.startswith(s + ".") for s in SPAWNING)


def applying(tool, cues):
    """The cue file cut down to the PostToolUse cues that run for this tool."""
    return json.dumps([c for c in json.loads(cues)
                       if c.get("event") == "PostToolUse" and tool in (c.get("tools") or [tool])])


@functools.lru_cache(maxsize=None)
def stub(tool, cues, line=TRIGGER):
    """What the probe sees for a cue that does only the unavoidable job, compiling the same
    patterns, which is Python-level work."""
    with stub_cue(applying(tool, cues)) as cue:
        result = probe(cue, tool, line)
    assert not [m for m in result["imports"] if is_spawning(m)], result["imports"]
    return result


def extra_imports(result):
    return sorted(set(result["imports"]) - set(stub(result["tool"], result["cues"], result["line"])["imports"]))


def is_foreign(module):
    return module.split(".")[0] not in sys.stdlib_module_names


def seen(kind):
    return lambda r: [detail for k, detail in r["events"] if k == kind]


def wrong_answer(r, n, got):
    if r["line"] == QUIET:
        return got["said"] and f"a cue at {n} chars of output no cue matches"
    return f"[{r['plugin']}]" not in got["said"] and f"no cue at {n} chars"


def per_size(why):
    """A rule over each payload size: why(n, what was seen at n) is a message or None."""
    return lambda r: [m for n in SIZES if (m := why(r, n, r["sizes"][str(n)]))]


def too_many_opcodes(r):
    base = stub(r["tool"], r["cues"], r["line"])
    calls = [("the first call", r["first"], base["first"])]
    calls += [(f"{n} chars", r["sizes"][str(n)], base["sizes"][str(n)]) for n in SIZES]
    return [f"{got['opcodes']} opcodes at {where}, limit {OPCODES_OVER_STUB * least['opcodes']}"
            for where, got, least in calls if got["opcodes"] > OPCODES_OVER_STUB * least["opcodes"]]


def too_many_scanned(r, n, got):
    # Past the cut the stub hands each of the tool's cues one full cut, and no more.
    limit = stub(r["tool"], r["cues"], r["line"])["sizes"][str(SIZES[-1])]["scanned"]
    limit += JOINS * len(json.loads(applying(r["tool"], r["cues"])))
    return got["scanned"] > limit and f"{got['scanned']} chars handed to re at {n} chars, limit {limit}"


def grows_past_cut(r):
    cut, past = (r["sizes"][str(n)]["opcodes"] for n in SIZES[1:])
    return past > cut and f"{cut} opcodes at the cut, {past} past it"


# Why a cue path is not cheap, one entry per rule. All but the CPU ceiling are counts, so
# they come out the same however loaded the host is.
RULES = {
    "returns": per_size(lambda r, n, got: got["rc"] != "0" and f"exit {got['rc']} at {n} chars"),
    "fires": per_size(wrong_answer),
    "sleep": seen("sleep"),
    "spawn": seen("spawn"),
    "scan": seen("scan"),
    "open": seen("open"),
    "spawning-import": lambda r: [m for m in extra_imports(r) if is_spawning(m)],
    "foreign-import": lambda r: [m for m in extra_imports(r) if is_foreign(m)],
    "stdlib-import": lambda r: [m for m in extra_imports(r) if not is_spawning(m) and not is_foreign(m)],
    "opcodes": too_many_opcodes,
    "grows-past-cut": grows_past_cut,
    "regex-chars": per_size(too_many_scanned),
    "cpu-ceiling": lambda r: r["cpu"] > CPU_CEILING and f"{r['cpu']:.1f}x the CPU of the stub cue",
}


def judge(cue=CUE, tool="Bash", plugin="evidence-before-done"):
    """The problems on output a cue matches and on output no cue matches."""
    found = {}
    for label, line in (("", TRIGGER), ("quiet ", QUIET)):
        result = {**probe(cue, tool, line), "cpu": cpu_ratio(cue, tool, line)}
        found.update({label + rule: why for rule, why in verdict(result, plugin).items()})
    return found


def verdict(result, plugin="evidence-before-done"):
    result = {**result, "plugin": plugin}
    found = {name: rule(result) for name, rule in RULES.items()}
    return {name: why for name, why in found.items() if why}


@pytest.mark.parametrize("plugin,tool", CASES, ids=[f"{p.name}-{t}" for p, t in CASES])
def test_post_tool_use_cue_path_stays_cheap_by_construction(plugin, tool):
    """Not seen: C-level work under the CPU ceiling, UserPromptSubmit, blocking waits."""
    assert judge(plugin / "hooks" / "cue", tool, plugin.name) == {}


@pytest.mark.parametrize("plugin,tool", CASES, ids=[f"{p.name}-{t}" for p, t in CASES])
def test_a_second_scan_of_each_cue_is_reported(tmp_path, plugin, tool):
    hooks = plugin / "hooks"
    again = "re.search(cue['pattern'], hay, re.I)"
    cue = planted(tmp_path, "if not hay:\n                continue\n", "            ", again, hooks)
    assert "regex-chars" in verdict({**probe(cue, tool, QUIET), "cpu": 0}, plugin.name)


def test_a_burn_that_runs_only_when_no_cue_matches_is_reported(tmp_path):
    burn = "re.search(cue['pattern'], hay, re.I) or sum(range(30_000_000))"
    cue = planted(tmp_path, "if not hay:\n                continue\n", "            ", burn)
    assert not RULES["cpu-ceiling"]({"cpu": cpu_ratio(cue)})
    assert "quiet cpu-ceiling" in judge(cue)


def with_more_cues(tmp_path, plugin, more):
    """A copy of a plugin's cue with extra entries in its cue file."""
    hooks = ROOT / plugin / "hooks"
    (tmp_path / "cue").write_bytes((hooks / "cue").read_bytes())
    (tmp_path / "cues.json").write_text(json.dumps(json.loads((hooks / "cues.json").read_text()) + more))
    return tmp_path / "cue"


def test_a_slow_regex_in_another_plugins_cue_file_is_reported(tmp_path):
    slow = {"event": "PostToolUse", "pattern": "x{1,600}y", "say": "never"}  # backtracks at every start
    cue = with_more_cues(tmp_path, "remediation-ladder", [slow])
    assert RULES["cpu-ceiling"]({"cpu": cpu_ratio(cue)})


def test_more_cheap_cues_stay_green(tmp_path):
    more = [{"event": "PostToolUse", "tools": ["Bash"], "pattern": rf"\bzzq{i}\b", "say": "never"}
            for i in range(5)]
    assert judge(with_more_cues(tmp_path, "remediation-ladder", more), "Bash", "remediation-ladder") == {}


def test_every_tool_a_plugin_runs_the_cue_for_is_judged():
    wired = {(plugin, tool) for plugin in PLUGINS
             for entry in json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"].get("PostToolUse", [])
             if any(h.get("command", "").endswith("/hooks/cue") for h in entry["hooks"])
             for tool in entry["matcher"].split("|")}
    assert set(CASES) == wired


def test_a_failing_cue_is_not_measured(tmp_path):
    (tmp_path / "cue").write_text("raise SystemExit(1)\n")
    with pytest.raises(AssertionError):
        process_cpu(tmp_path / "cue")


@pytest.mark.parametrize("module", ["time", "io"])
def test_an_import_the_probe_already_holds_is_still_reported(tmp_path, module):
    cue = planted(tmp_path, "def main():\n", "    ", f"import {module}")
    assert module in verdict({**probe(cue), "cpu": 0})["stdlib-import"]


# The fault space is WHERE a fault sits times WHAT it does. Each cell is planted into a
# copy of the real cue and must be reported by its own rule.
WHERE = {  # (the line of the cue to plant after, indent and guard of the planted statement)
    "top": ("MAX_CHARS = 65536\n", ""),
    "main": ("def main():\n", "    "),
    "gated": ("[:MAX_CHARS]\n", "        if len(any_text) > 20000: "),
    "script": ('if __name__ == "__main__":\n', "    "),
}
WHAT = {  # (one statement, the rule that must report it)
    "burn": ("sum(1 for _ in range(100_000))", "opcodes"),
    # The three kinds of work no count sees:
    "c-burn": ("sum(range(20_000_000))", "cpu-ceiling"),
    "backtracking": ("re.search('(a+)+$', 'a' * 22 + '!')", "cpu-ceiling"),
    "c-copies": ("sum(map(len, map(('x' * 150_000).__getitem__, map(slice, range(150_000), [None] * 150_000))))",
                 "cpu-ceiling"),
    "sleep": ("__import__('time').sleep(0.01)", "sleep"),
    "spawn": ("os.system('true')", "spawn"),
    "scan": ("list(os.scandir('.'))", "scan"),
    "open": ("open(__file__).read()", "open"),
    "stdlib-import": ("__import__('decimal')", "stdlib-import"),
    "spawning-import": ("__import__('threading')", "spawning-import"),
    "foreign-import": ("sys.path.insert(0, os.path.dirname(__file__)); __import__('fixture_dep')", "foreign-import"),
}
CELLS = {f"{where}-{what}": (*WHERE[where], stmt, rule)
         for where in WHERE for what, (stmt, rule) in WHAT.items()}
# Faults that are not a statement added somewhere: the rules about what the cue does.
OTHERS = {
    "edge-burn": ("def main():\n", "    ", "sum(range(3_800_000))", "cpu-ceiling"),
    "burn-past-the-cut": ("[:MAX_CHARS]\n", "        ",
                          "if len(str(ev.get('tool_response'))) > 250000: sum(range(20_000_000))", "cpu-ceiling"),
    "state-on-an-imported-module": ("MAX_CHARS = 65536\n", "", "if not hasattr(json, '_warm'):\n"
                                    "    json._warm = 1\n    for _ in range(200_000): pass", "opcodes"),
    "wrong-exit": ("def main():\n", "    ", "return 1", "returns"),
    "early-return": ("def main():\n", "    ", "return 0", "fires"),
    "stops-firing-on-big-text": ("[:MAX_CHARS]\n", "        ", "if len(any_text) > 20000: return 0", "fires"),
    "lazy-first-call": ("MAX_CHARS = 65536\n", "", "_INIT = []\ndef _init():\n    if not _INIT:\n"
                        "        for _ in range(200_000): pass\n        _INIT.append(1)\n_init()", "opcodes"),
    "no-cut": ("MAX_CHARS = 65536\n", "", "MAX_CHARS = 10**9", "regex-chars"),
    "walks-the-whole-event": ("[:MAX_CHARS]\n", "        ", "for _ in str(ev)[::64]: pass", "grows-past-cut"),
    "cues-read-twice": ("def main():\n", "    ", "Path(__file__).with_name('cues.json').read_text()", "open"),
}
FAULTS = {**CELLS, **OTHERS}


def planted(tmp_path, after, lead, stmt, hooks=CUE.parent):
    """A copy of the cue with one deliberate fault, next to its cue file."""
    src = (hooks / "cue").read_text()
    assert src.count(after) == 1, after
    (tmp_path / "cue").write_text(src.replace(after, after + lead + stmt + "\n", 1))
    (tmp_path / "cues.json").write_text((hooks / "cues.json").read_text())
    (tmp_path / "fixture_dep.py").write_text("")
    return tmp_path / "cue"


@pytest.mark.parametrize("fault", FAULTS)
def test_a_planted_fault_is_reported_by_its_rule(tmp_path, fault):
    after, lead, stmt, rule = FAULTS[fault]
    cue = planted(tmp_path, after, lead, stmt)
    # Each fault needs one of the two measurements, so only that one is taken.
    if rule == "cpu-ceiling":
        assert RULES[rule]({"cpu": cpu_ratio(cue)})
    else:
        problems = verdict({**probe(cue), "cpu": 0})
        assert rule in problems, (rule, problems)


@pytest.mark.parametrize("rule", RULES)
def test_every_rule_has_a_planted_fault_that_needs_it(rule):
    """So that deleting any rule turns at least one planted fault red."""
    assert [name for name, fault in FAULTS.items() if fault[3] == rule]


def differing_copies(root):
    """Plugin cue hooks that are not the probed one, so its cost says nothing about them."""
    return sorted(p.parents[1].name for p in root.glob("*/hooks/cue") if p.read_bytes() != CUE.read_bytes())


def test_every_plugin_ships_the_probed_cue():
    assert len(list(ROOT.glob("*/hooks/cue"))) == len(PLUGINS)
    assert differing_copies(ROOT) == []


def test_a_modified_copy_is_reported(tmp_path):
    for name, extra in (("same", b""), ("changed", b"# changed\n")):
        hook = tmp_path / name / "hooks" / "cue"
        hook.parent.mkdir(parents=True)
        hook.write_bytes(CUE.read_bytes() + extra)
    assert differing_copies(tmp_path) == ["changed"]
