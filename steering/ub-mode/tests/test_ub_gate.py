"""ub-gate: pins, sandbox, refusal paths, summary, and (when installed) the gates themselves."""

import importlib.machinery
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
GATE = PLUGIN / "bin" / "ub-gate"


def load_gate():
    loader = importlib.machinery.SourceFileLoader("ub_gate", str(GATE))
    spec = importlib.util.spec_from_loader("ub_gate", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def gate(*args, cwd=None, env=None, check=False):
    full = dict(os.environ, **(env or {}))
    return subprocess.run([sys.executable, str(GATE), *args], cwd=cwd, env=full,
                          capture_output=True, text=True, check=check)


def sandbox_available():
    return platform.system() == "Linux" and load_gate().sandbox_works()


def installed():
    return (load_gate().ready_marker()).is_file()


# --- pins ---------------------------------------------------------------

def test_every_dependency_is_pinned_with_hashes():
    text = (PLUGIN / "lock" / "requirements.lock").read_text()
    reqs = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s\\]+) \\\n((?:\s+--hash=sha256:[0-9a-f]{64}.*\n?)+)", text, re.M)
    names = {name for name, _, _ in reqs}
    assert {"tree-sitter", "tree-sitter-language-pack"} <= names
    unpinned = [line for line in text.splitlines() if re.match(r"^[A-Za-z]", line) and "==" not in line]
    assert not unpinned


def test_tools_pinned_to_full_commits_and_bundles_to_sha256():
    pins = json.loads((PLUGIN / "lock" / "pins.json").read_text())
    assert set(pins["tools"]) == {"crapper", "dryer", "mutator"}
    assert all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in pins["tools"].values())
    assert all(re.fullmatch(r"[0-9a-f]{64}", sha) for sha in pins["grammars"]["bundle_sha256"].values())


def test_lock_version_matches_grammar_pin():
    text = (PLUGIN / "lock" / "requirements.lock").read_text()
    pins = json.loads((PLUGIN / "lock" / "pins.json").read_text())
    assert f"tree-sitter-language-pack=={pins['grammars']['package_version']}" in text


# --- refusal paths ----------------------------------------------------------

def test_gates_refuse_until_installed(tmp_path):
    result = gate("crap", env={"UB_GATE_HOME": str(tmp_path)})
    assert result.returncode == 3 and "ub-gate install" in result.stderr


def test_unknown_command_fails():
    assert gate("frobnicate").returncode == 1


def test_no_namespace_stops_unless_network_allowed(monkeypatch):
    mod = load_gate()
    monkeypatch.setattr(mod, "sandbox_works", lambda: False)
    monkeypatch.delenv("UB_GATE_NETWORK", raising=False)
    with pytest.raises(SystemExit) as stop:
        mod.offline_argv(["true"])
    assert stop.value.code == 4
    monkeypatch.setenv("UB_GATE_NETWORK", "allow")
    assert mod.offline_argv(["true"]) == ["true"]


# --- sandbox ------------------------------------------------------------------

NETCHECK = """
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen()
socket.create_connection(s.getsockname()).close()
print("loopback ok")
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3)
    print("EGRESS OPEN")
except OSError as exc:
    print("egress blocked", exc.errno)
"""


@pytest.mark.skipif(not sandbox_available(), reason="needs Linux unprivileged user namespaces")
def test_sandbox_blocks_egress_keeps_loopback_and_drops_caps(tmp_path):
    script = tmp_path / "netcheck.py"
    script.write_text(NETCHECK)
    out = gate("sandbox", "--", sys.executable, "-I", str(script)).stdout
    assert "loopback ok" in out and "egress blocked" in out and "EGRESS OPEN" not in out
    caps = gate("sandbox", "--", "sh", "-c", "grep CapEff /proc/self/status; id -u").stdout
    assert "CapEff:\t0000000000000000" in caps
    assert caps.split()[-1] == str(os.getuid())


# --- summary --------------------------------------------------------------

def test_summary_digests_metrics(tmp_path):
    metrics = tmp_path / ".metrics"
    (metrics / "mutate").mkdir(parents=True)
    (metrics / "crap.edn").write_text(
        '{:entries [{:name "place" :namespace "demo.Board" :complexity 3 :coverage 75.0 :crap 3.1}\n'
        '           {:name "walk" :namespace "demo" :complexity 12 :coverage 0.0 :crap 156.0}]}\n')
    (metrics / "dry.edn").write_text('{:candidates [{:score 1.0 :language "go"} {:score 0.85 :language "go"}]}\n')
    # The snapshot shape from mutator's README, including the :outcomes map.
    (metrics / "mutate" / "demo.edn").write_text(
        '{:version 1\n :source "src/demo/board.py"\n :namespace "demo.board.Board"\n'
        ' :outcomes {"[\\"src/demo/board.py\\",\\"demo.board.Board\\",\\"defn/place\\",10,11,\\">\\",\\">=\\"]" :survived '
        '"[\\"src/demo/board.py\\",\\"demo.board.Board\\",\\"defn/place\\",12,13,\\"<\\",\\"<=\\"]" :killed}\n'
        ' :forms [{:id "defn/place" :kind "defn" :file "src/demo/board.py" :line 2 :end-line 4\n'
        '          :hash "abc" :killed 3 :survived 1 :uncovered 2 :sites 6}\n'
        '         {:id "defn-/_hide" :kind "defn-" :killed 0 :survived 0 :uncovered 1 :sites 1}]}\n')
    report = json.loads(gate("summary", cwd=tmp_path, check=True).stdout)
    assert report["crap"]["functions"] == 2 and report["crap"]["over_10"] == 1
    assert report["crap"]["worst"][0]["name"] == "walk"
    assert report["dry"] == {"pairs": 2, "at_1.0": 1}
    assert report["mutate"] == {"killed": 3, "survived": 1, "uncovered": 3, "score": 0.75}


# --- the gates, when the tools are installed ---------------------------------

needs_tools = pytest.mark.skipif(not (sandbox_available() and installed()),
                                 reason="run `ub-gate install` on a Linux host to exercise the gates")

HELPER = '''
def load_state(path):
    if not path.exists():
        return {}
    try:
        with path.open() as f:
            return json.load(f)
    except Exception:
        return {}
'''

COPY = HELPER.replace("load_state", "read_board_state")


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                   capture_output=True)


@needs_tools
def test_dry_against_repo_finds_a_copy_of_existing_code_that_changed_alone_misses(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "old.py").write_text("import json\n" + HELPER)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "pkg" / "new.py").write_text("import json\n" + COPY)
    against = gate("dry", "--since", "HEAD", "--against-repo", cwd=tmp_path)
    alone = gate("dry", "--changed", cwd=tmp_path)
    assert against.returncode == 0, against.stderr
    assert "pkg/new.py" in against.stdout and "pkg/old.py" in against.stdout
    assert "DUPLICATE" not in alone.stdout


GO_ADULT = "package kat\n\nfunc Adult(age int) bool {\n\treturn age >= 18\n}\n"
GO_WEAK = 'package kat\n\nimport "testing"\n\nfunc TestAdult(t *testing.T) {\n\tif !Adult(30) || Adult(5) {\n\t\tt.Fatal("x")\n\t}\n}\n'
GO_STRONG = GO_WEAK.replace("Adult(5)", "Adult(5) || !Adult(18) || Adult(17)")


@needs_tools
@pytest.mark.skipif(shutil.which("go") is None, reason="needs go")
def test_mutate_survivor_on_weak_test_killed_by_boundary_test(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/kat\n\ngo 1.22\n")
    (tmp_path / "adult.go").write_text(GO_ADULT)
    (tmp_path / "adult_test.go").write_text(GO_WEAK)
    weak = gate("mutate-go", "adult.go", cwd=tmp_path)
    assert weak.returncode == 3 and "SURVIVED" in weak.stdout, weak.stdout + weak.stderr
    (tmp_path / "adult_test.go").write_text(GO_STRONG)
    strong = gate("mutate-go", "adult.go", cwd=tmp_path)
    assert strong.returncode == 0 and "SURVIVED" not in strong.stdout, strong.stdout + strong.stderr


@needs_tools
def test_a_parser_bundle_that_differs_from_the_pin_is_refused(monkeypatch):
    mod = load_gate()
    real = mod.venv()
    monkeypatch.setattr(mod, "venv", lambda: real)
    mod.PINS["grammars"]["bundle_sha256"][mod.platform_key()] = "0" * 64
    with pytest.raises(SystemExit) as stop:
        mod.verify_grammars()
    assert stop.value.code == 5


def test_default_memory_cap_is_half_the_host_ram_with_an_8g_floor(tmp_path):
    g = load_gate()

    def host(kb):
        f = tmp_path / f"meminfo{kb}"
        f.write_text(f"MemTotal:       {kb} kB\nMemFree:        1 kB\n")
        return str(f)
    assert g.default_memory_max(host(64 * 1024 * 1024)) == "32768M"   # a 64 GB host fits a 28 GB link
    assert g.default_memory_max(host(8 * 1024 * 1024)) == "8192M"     # a small host keeps the floor
    assert g.default_memory_max(str(tmp_path / "absent")) == "8192M"
    (tmp_path / "junk").write_text("nothing here")
    assert g.default_memory_max(str(tmp_path / "junk")) == "8192M"


def test_memory_cap_defaults_to_the_host_derived_value_and_can_be_turned_off(monkeypatch):
    g = load_gate()
    monkeypatch.delenv("UB_GATE_MEMORY_MAX", raising=False)
    assert g.memory_cap() == g.default_memory_max()
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "2G")
    assert g.memory_cap() == "2G"
    for off in ("off", "OFF", "infinity", ""):
        monkeypatch.setenv("UB_GATE_MEMORY_MAX", off)
        assert g.memory_cap() is None


def test_capped_argv_wraps_in_a_scope_with_the_cap(monkeypatch):
    g = load_gate()
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "3G")
    monkeypatch.setattr(g, "scope_works", lambda cap: cap == "3G")
    argv = g.capped_argv(["cargo", "test"])
    assert argv[:2] == ["systemd-run", "--user"]
    assert "MemoryMax=3G" in argv and "MemorySwapMax=0" in argv and "OOMPolicy=continue" in argv
    assert argv[-3:] == ["--", "cargo", "test"]


def test_run_offline_goes_through_the_capped_scope(monkeypatch):
    g = load_gate()
    monkeypatch.delenv("UB_GATE_MEMORY_MAX", raising=False)
    monkeypatch.setattr(g, "scope_works", lambda cap: True)
    monkeypatch.setattr(g, "offline_argv", lambda argv: ["unshare", *argv])
    seen = {}

    class Done:
        returncode = 0

    def fake_run(argv, env=None, **kw):
        seen["argv"], seen["env"] = argv, env
        return Done()
    monkeypatch.setattr(g.subprocess, "run", fake_run)
    assert g.run_offline(["mutator", "x.py"]) == 0
    assert seen["argv"][:2] == ["systemd-run", "--user"] and f"MemoryMax={g.default_memory_max()}" in seen["argv"]
    assert seen["argv"][-3:] == ["unshare", "mutator", "x.py"]


def test_capped_argv_runs_bare_without_a_scope_or_with_the_cap_off(monkeypatch, capsys):
    g = load_gate()
    monkeypatch.setattr(g, "scope_works", lambda cap: False)
    monkeypatch.delenv("UB_GATE_MEMORY_MAX", raising=False)
    assert g.capped_argv(["x"]) == ["x"]
    assert f"MemoryMax={g.default_memory_max()}" in capsys.readouterr().err
    monkeypatch.setattr(g, "scope_works", lambda cap: True)
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "off")
    assert g.capped_argv(["x"]) == ["x"]


@pytest.mark.skipif(not (platform.system() == "Linux" and load_gate().scope_works()),
                    reason="needs a systemd user scope")
def test_a_runaway_inside_the_cap_is_killed_and_the_caller_survives(monkeypatch):
    g = load_gate()
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "64M")
    hog = [sys.executable, "-c", "b=[]\nwhile True: b.append(bytearray(16<<20))"]
    r = subprocess.run(g.capped_argv(hog), capture_output=True, timeout=60)
    assert r.returncode == -9  # SIGKILL from the scope's OOM killer, not a Python error
    ok = subprocess.run(g.capped_argv([sys.executable, "-c", "print(len(bytearray(8<<20)))"]),
                        capture_output=True, text=True, timeout=60)
    assert ok.returncode == 0 and ok.stdout.strip() == str(8 << 20)


@pytest.mark.skipif(not (platform.system() == "Linux" and load_gate().scope_works()),
                    reason="needs a systemd user scope")
def test_a_killed_child_leaves_its_parent_running_in_the_scope(monkeypatch):
    """The mutator's shape: a parent runs a test child that blows the cap. The
    parent must survive and see the kill, so it can count the mutant."""
    g = load_gate()
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "96M")
    parent = [sys.executable, "-c",
              "import subprocess,sys\n"
              "r=subprocess.run([sys.executable,'-c','b=[]\\nwhile True: b.append(bytearray(16<<20))'])\n"
              "print('child', r.returncode)"]
    r = subprocess.run(g.capped_argv(parent), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "child -9"


@pytest.mark.skipif(not (platform.system() == "Linux" and load_gate().scope_works()),
                    reason="needs a systemd user scope")
def test_an_unparseable_cap_is_not_reported_as_active():
    g = load_gate()
    assert g.scope_works("8G") is True
    assert g.scope_works("8GB") is False


def test_an_unparseable_cap_stops_the_run_instead_of_running_uncapped(monkeypatch):
    g = load_gate()
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "4GB")
    monkeypatch.setattr(g, "scope_works", lambda cap=None: cap in (None, g.DEFAULT_MEMORY_MAX))
    with pytest.raises(SystemExit) as e:
        g.capped_argv(["true"])
    assert e.value.code == 2


def test_no_scope_at_all_still_runs_uncapped(monkeypatch, capsys):
    g = load_gate()
    monkeypatch.setenv("UB_GATE_MEMORY_MAX", "4GB")
    monkeypatch.setattr(g, "scope_works", lambda cap="8G": False)
    assert g.capped_argv(["true"]) == ["true"]
    assert "without the memory cap" in capsys.readouterr().err


def test_cargo_stays_offline_only_when_no_namespace_blocks_the_network(monkeypatch):
    g = load_gate()
    assert "CARGO_NET_OFFLINE" not in g.offline_env(True)
    assert g.offline_env(True)["GOPROXY"] == "off"
    assert g.offline_env(False)["CARGO_NET_OFFLINE"] == "true"
    seen = {}

    class Done:
        returncode = 0
    monkeypatch.setattr(g, "capped_argv", lambda argv: argv)
    monkeypatch.setattr(g, "offline_argv", lambda argv: ["unshare", *argv])
    monkeypatch.setattr(g.subprocess, "run", lambda argv, env=None, **kw: seen.update(env=env) or Done())
    monkeypatch.delenv("CARGO_NET_OFFLINE", raising=False)
    g.run_offline(["cargo", "test"])
    assert "CARGO_NET_OFFLINE" not in seen["env"]


@needs_tools
def test_python_mutant_is_killed_when_tests_import_from_the_resolved_real_tree(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (tmp_path / "absv.py").write_text("def absv(x):\n    if x < 0:\n        return -x\n    return x\n")
    (tmp_path / "test_absv.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "import absv\n\ndef test_neg():\n    assert absv.absv(-5) == 5\n\ndef test_pos():\n    assert absv.absv(4) == 4\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    run = gate("mutate", "--no-coverage", "absv.py", cwd=tmp_path, env={"UB_GATE_MEMORY_MAX": "off"})
    assert "KILLED    absv.py:3" in run.stdout, run.stdout + run.stderr
