"""Every plugin's cues fire on its own should-trigger prompts and stay quiet on the rest."""
import json
import subprocess
import sys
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


SPAWNING = ("subprocess", "socket", "ssl", "urllib", "http", "asyncio", "multiprocessing", "threading")


def test_post_tool_use_cue_path_stays_cheap_by_construction():
    """A cue that became slow does so by starting a process, scanning directories,
    reading more than its cue file, or importing something heavy. Each is asserted
    directly, so host load cannot change the verdict."""
    import builtins
    import importlib.machinery
    import importlib.util
    import io
    import os
    from contextlib import redirect_stdout
    from unittest import mock

    ebd = ROOT / "evidence-before-done" / "hooks" / "cue"
    payload = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                          "tool_input": {"command": "pytest"}, "tool_response": {"stdout": "x" * 100000 + "\n1 failed"}})
    loader = importlib.machinery.SourceFileLoader("cue_perf", str(ebd))
    spec = importlib.util.spec_from_loader("cue_perf", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    def run_once():
        with mock.patch.object(sys, "stdin", io.StringIO(payload)), redirect_stdout(io.StringIO()):
            assert mod.main() == 0

    run_once()  # warm-up: lazy imports and caches settle before counting
    opened, forbidden = [], []

    real_open = builtins.open

    def counting_open(file, *a, **kw):
        opened.append(os.fspath(file) if not isinstance(file, int) else file)
        return real_open(file, *a, **kw)

    def forbid(name):
        def f(*a, **kw):
            forbidden.append(name)
            raise AssertionError(f"cue path called {name}")
        return f

    with mock.patch.object(builtins, "open", counting_open), \
            mock.patch("io.open", counting_open), \
            mock.patch.object(subprocess, "Popen", forbid("subprocess.Popen")), \
            mock.patch.object(os, "system", forbid("os.system")), \
            mock.patch.object(os, "scandir", forbid("os.scandir")), \
            mock.patch.object(os, "listdir", forbid("os.listdir")), \
            mock.patch.object(os, "walk", forbid("os.walk")):
        run_once()
    assert not forbidden, forbidden
    assert [Path(o).name for o in opened if not isinstance(o, int)] == ["cues.json"], opened

    # Imports run on every hook call, so a heavy one is a per-call cost.
    probe = (
        "import sys, importlib.machinery as m\n"
        "before = set(sys.modules)\n"
        f"m.SourceFileLoader('cue_imports', {str(ebd)!r}).load_module()\n"
        "print(' '.join(sorted({n.split('.')[0] for n in set(sys.modules) - before})))\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    new = set(out.stdout.split())
    assert not new & set(SPAWNING), sorted(new & set(SPAWNING))
    assert new <= set(sys.stdlib_module_names) | {"cue_imports"}, sorted(new - set(sys.stdlib_module_names))
