"""Tests for adapters/forge against fake `agy` and `blender` executables on PATH.

The live smoke test runs real Blender: `pytest -m live` (CI runs `-m "not live"`).
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forge as f

ADAPTER_DIR = Path(__file__).resolve().parent
CLI = ADAPTER_DIR / "forge"

PNG_HELPER = r"""
import struct, zlib
def png(w=4, h=3):
    def chunk(t, b):
        c = struct.pack(">I", len(b)) + t + b
        return c + struct.pack(">I", zlib.crc32(t + b) & 0xffffffff)
    raw = b"".join(b"\x00" + b"\x80\x80\x80\xff" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
"""

FAKE_AGY = "#!/usr/bin/env python3\n" + PNG_HELPER + r"""
import json, os, re, struct, sys, time
mode = os.environ.get("FAKE_AGY_MODE", "ok")
prompt = sys.argv[sys.argv.index("-p") + 1]
name = re.search(r"save it as (\S+) in", prompt).group(1)
t0 = time.time()
state = os.environ.get("FAKE_AGY_STATE")
call = 1
if state:  # one counter per image, so parallel first calls never share a file
    os.makedirs(state, exist_ok=True)
    counter = os.path.join(state, name)
    call = int(open(counter).read()) + 1 if os.path.exists(counter) else 1
    open(counter, "w").write(str(call))
if mode == "timeout":
    time.sleep(30)
elif mode == "never" or (mode == "missing" and name == "ref_02.png"):
    pass
elif mode == "miss_first" and call == 1:
    time.sleep(0.2)
elif mode == "bad_first" and call == 1:
    open(name, "wb").write(b"not a png at all")
elif mode == "bad":
    open(name, "wb").write(b"not a png at all")
elif mode == "truncated":
    open(name, "wb").write(png()[:-20])
elif mode in ("copy_size", "resize"):
    w, h = struct.unpack(">II", open("input_01.png", "rb").read()[16:24])
    open(name, "wb").write(png(w + (mode == "resize"), h))
else:
    open(name, "wb").write(png())
log = os.environ.get("FAKE_AGY_LOG")
if log:
    rec = {"name": name, "call": call, "t0": t0, "t1": time.time(), "prompt": prompt,
           "model": sys.argv[sys.argv.index("--model") + 1], "argv": sys.argv[1:],
           "cwd_files": sorted(os.listdir("."))}
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, (json.dumps(rec) + "\n").encode())
    os.close(fd)
"""

FAKE_BLENDER = "#!/usr/bin/env python3\n" + PNG_HELPER + r"""
import json, os, sys, time
mode = os.environ.get("FAKE_BLENDER_MODE", "ok")
argv = sys.argv[1:]
script = os.path.basename(argv[argv.index("--python") + 1])
rest = argv[argv.index("--") + 1:]
opt = dict(zip([k.lstrip("-") for k in rest[::2]], rest[1::2]))
if script == "forge_render.py":
    if mode == "render_fail":
        sys.exit(1)
    open(os.path.join(opt["out"], "sheet.png"), "wb").write(png(70, 20))
    json.dump({"engine": "FAKE", "triangles": 12, "bounds_min": [-1, -1, -1], "bounds_max": [1, 1, 1],
               "extent": [2, 2, 2], "views": ["front"]}, open(os.path.join(opt["out"], "render_info.json"), "w"))
elif script == "forge_compose.py":
    open(opt["out"], "wb").write(png(90, 20))
else:
    if mode == "timeout":
        time.sleep(30)
    if mode == "crash":
        sys.stderr.write("Traceback: boom\n")
        sys.exit(1)
    if mode != "no_glb":
        open(os.path.join(os.environ["FORGE_OUT"], "model.glb"), "wb").write(b"glTF")
"""

FAKE_GATE = r"""
import json, sys
print(json.dumps({"ok": "--fail" not in open(sys.argv[3]).read(), "path": sys.argv[1]}))
sys.exit(1 if "--fail" in open(sys.argv[3]).read() else 0)
"""


def _exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _exe(bindir / "agy", FAKE_AGY)
    _exe(bindir / "blender", FAKE_BLENDER)
    e = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", FORGE_NETNS="off")
    e.pop("FORGE_MESH_GATE", None)
    e["FORGE_GPU_PROBE_CMD"] = "true"  # unit tests never open a real driver
    e["FORGE_GPU_LOCK"] = str(tmp_path / "gpu.lock")  # never contend with a real render
    return e


def forge(env, *args, limit=60):
    r = subprocess.run([str(CLI), *map(str, args)], env=env, capture_output=True, text=True, timeout=limit)
    return r.returncode, json.loads(r.stdout) if r.stdout.strip() else None, r.stderr


@pytest.fixture()
def prompt(tmp_path):
    p = tmp_path / "prompt.txt"
    p.write_text("A wooden crate, three-quarter view, plain background")
    return p


def test_ref_ok(env, prompt, tmp_path):
    out = tmp_path / "refs"
    rc, j, _ = forge(env, "ref", "--prompt-file", prompt, "--out", out, "--n", 2)
    assert rc == 0 and j["ok"]
    side = json.loads((out / "asset.json").read_text())
    assert side["ai_generated"] is True and side["player_facing"] is False
    assert side["model"] == "gemini-4-neon-medium" and "crate" in side["prompt"]
    assert set(side["files"]) == {"ref_01.png", "ref_02.png"}
    import hashlib
    assert side["files"]["ref_01.png"] == hashlib.sha256((out / "ref_01.png").read_bytes()).hexdigest()


def test_ref_missing_file(env, prompt, tmp_path):
    env["FAKE_AGY_MODE"] = "missing"
    rc, j, _ = forge(env, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--n", 2)
    assert rc == 1 and not j["ok"]
    assert j["errors"][0]["file"] == "ref_02.png" and "missing" in j["errors"][0]["reason"]
    assert [f["file"] for f in j["files"]] == ["ref_01.png"]


def calls(env):
    return [json.loads(line) for line in Path(env["FAKE_AGY_LOG"]).read_text().splitlines()]


@pytest.fixture()
def logged(env, tmp_path):
    env["FAKE_AGY_LOG"] = str(tmp_path / "agy.log")
    env["FAKE_AGY_STATE"] = str(tmp_path / "agy-state")
    return env


def test_ref_retries_an_image_agy_did_not_write(logged, prompt, tmp_path):
    logged["FAKE_AGY_MODE"] = "miss_first"
    out = tmp_path / "refs"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", out, "--n", 3)
    assert rc == 0 and j["ok"] and j["errors"] == []
    assert [(x["file"], x["attempts"]) for x in j["files"]] == [(f"ref_0{i}.png", 2) for i in (1, 2, 3)]
    assert json.loads((out / "asset.json").read_text())["attempts"] == {f"ref_0{i}.png": 2 for i in (1, 2, 3)}
    retries = sorted((c for c in calls(logged) if c["call"] == 2), key=lambda c: c["t0"])
    assert len(retries) == 3
    assert all(a["t1"] <= b["t0"] for a, b in zip(retries, retries[1:])), "retries must run one at a time"


def test_ref_retries_an_invalid_png(logged, prompt, tmp_path):
    logged["FAKE_AGY_MODE"] = "bad_first"
    out = tmp_path / "refs"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", out)
    assert rc == 0 and j["files"][0]["attempts"] == 2
    assert f.check_png(out / "ref_01.png") == (4, 3)


@pytest.mark.parametrize("retries,attempts", [(0, 1), (1, 2), (2, 3), (4, 5)])
def test_ref_stops_after_its_retries(logged, prompt, tmp_path, retries, attempts):
    logged["FAKE_AGY_MODE"] = "missing"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--n", 2,
                     "--retries", retries)
    assert rc == 1 and not j["ok"]
    assert [(e["file"], e["attempts"]) for e in j["errors"]] == [("ref_02.png", attempts)]
    assert [x["attempts"] for x in j["files"]] == [1]
    assert sum(c["name"] == "ref_02.png" for c in calls(logged)) == attempts
    assert json.loads((tmp_path / "r" / "asset.json").read_text())["attempts"]["ref_02.png"] == attempts


def test_ref_default_is_two_retries(logged, prompt, tmp_path):
    logged["FAKE_AGY_MODE"] = "never"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", tmp_path / "r")
    assert rc == 1 and j["errors"][0]["attempts"] == 3


def test_ref_never_retries_a_timeout(logged, prompt, tmp_path):
    logged["FAKE_AGY_MODE"] = "timeout"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--timeout", 1)
    assert rc == 1 and j["errors"][0]["attempts"] == 1


def test_ref_a_file_from_an_earlier_run_is_not_this_runs(logged, prompt, tmp_path):
    out = tmp_path / "refs"
    forge(logged, "ref", "--prompt-file", prompt, "--out", out)
    logged["FAKE_AGY_MODE"] = "never"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", out, "--retries", 0)
    assert rc == 1 and j["files"] == [] and not (out / "ref_01.png").exists()


def test_ref_a_miss_keeps_the_agy_stdout(logged, prompt, tmp_path):
    logged["FAKE_AGY_MODE"] = "never"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--retries", 0)
    assert rc == 1 and "stdout_tail" in j["errors"][0] and j["errors"][0]["agy_exit"] == 0


def test_ref_rejects_negative_retries(env, prompt, tmp_path):
    rc, _, _ = forge(env, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--retries", -1)
    assert rc == 2


def render(path: Path, w=5, h=4) -> Path:
    ns: dict = {}
    exec(PNG_HELPER, ns)
    path.write_bytes(ns["png"](w, h))
    return path


def test_ref_image_reaches_agy_and_asset_json(logged, prompt, tmp_path):
    import hashlib
    src = render(tmp_path / "blockout.png", 5, 4)
    out = tmp_path / "refs"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", out, "--n", 2, "--image", src)
    assert rc == 0 and j["ok"]
    want = "sha256:" + hashlib.sha256(src.read_bytes()).hexdigest()
    assert [(i["id"], i["sha256"], i["width"], i["height"], i["source"]) for i in j["inputs"]] == [
        ("input_01.png", want, 5, 4, str(src))]
    assert json.loads((out / "asset.json").read_text())["parents"] == j["inputs"]
    assert (out / "input_01.png").read_bytes() == src.read_bytes()
    for c in calls(logged):
        assert "input_01.png" in c["cwd_files"], "agy reads the input from its working directory"
        assert "input_01.png" in c["prompt"] and "crate" in c["prompt"]
        assert f"save it as {c['name']} in" in c["prompt"]


def test_ref_image_is_repeatable_and_ordered(logged, prompt, tmp_path):
    a, b = render(tmp_path / "a.png", 3, 3), render(tmp_path / "b.png", 6, 2)
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--image", a, "--image", b)
    assert rc == 0
    assert [(i["id"], i["source"], i["width"]) for i in j["inputs"]] == [
        ("input_01.png", str(a), 3), ("input_02.png", str(b), 6)]
    c = calls(logged)[0]
    assert "input_01.png, input_02.png" in c["prompt"] and {"input_01.png", "input_02.png"} <= set(c["cwd_files"])


@pytest.mark.parametrize("mode,same", [("copy_size", True), ("resize", False)])
def test_ref_image_reports_whether_the_output_kept_the_input_size(logged, prompt, tmp_path, mode, same):
    logged["FAKE_AGY_MODE"] = mode
    src = render(tmp_path / "in.png", 5, 4)
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--image", src)
    assert rc == 0
    x = j["files"][0]
    assert x["same_size_as_input"] == {"input_01.png": same}
    assert (x["width"], x["height"]) == ((5, 4) if same else (6, 4))


def test_ref_without_an_image_names_no_input(logged, prompt, tmp_path):
    out = tmp_path / "refs"
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", out)
    assert rc == 0 and j["inputs"] == [] and "same_size_as_input" not in j["files"][0]
    assert json.loads((out / "asset.json").read_text())["parents"] == []
    c = calls(logged)[0]
    assert "Input images" not in c["prompt"] and c["cwd_files"] == ["ref_01.png"]


def test_ref_image_in_the_out_dir_is_not_copied_onto_itself(logged, prompt, tmp_path):
    out = tmp_path / "refs"
    out.mkdir()
    src = render(out / "input_01.png")
    rc, j, _ = forge(logged, "ref", "--prompt-file", prompt, "--out", out, "--image", src)
    assert rc == 0 and j["inputs"][0]["source"] == str(src)


def test_ref_missing_or_bad_image_is_usage_and_runs_nothing(logged, prompt, tmp_path):
    notpng = tmp_path / "x.png"
    notpng.write_bytes(b"not a png")
    out = tmp_path / "refs"
    for bad in (tmp_path / "nope.png", notpng):
        rc, j, err = forge(logged, "ref", "--prompt-file", prompt, "--out", out, "--image", bad)
        assert rc == 2 and not j["ok"] and "input image" in j["reason"]
    assert not out.exists() and not Path(logged["FAKE_AGY_LOG"]).exists()


@pytest.mark.parametrize("mode", ["bad", "truncated"])
def test_ref_bad_png(env, prompt, tmp_path, mode):
    env["FAKE_AGY_MODE"] = mode
    rc, j, _ = forge(env, "ref", "--prompt-file", prompt, "--out", tmp_path / "r")
    assert rc == 1 and j["errors"][0]["file"] == "ref_01.png"


def test_ref_timeout(env, prompt, tmp_path):
    env["FAKE_AGY_MODE"] = "timeout"
    rc, j, _ = forge(env, "ref", "--prompt-file", prompt, "--out", tmp_path / "r", "--timeout", 1)
    assert rc == 1 and "timed out" in j["errors"][0]["reason"]


def test_ref_usage_and_unreachable(env, prompt, tmp_path):
    rc, _, _ = forge(env, "ref", "--prompt-file", tmp_path / "nope", "--out", tmp_path / "r")
    assert rc == 2
    env["PATH"] = str(tmp_path / "empty")
    os.makedirs(env["PATH"])
    r = subprocess.run(["/usr/bin/python3", "-I", str(ADAPTER_DIR / "forge.py"), "ref", "--prompt-file",
                        str(prompt), "--out", str(tmp_path / "r")], env=env, capture_output=True, text=True)
    assert r.returncode == 3


def test_no_args_is_usage(env):
    r = subprocess.run([str(CLI)], env=env, capture_output=True, text=True)
    assert r.returncode == 2


@pytest.fixture()
def script(tmp_path):
    s = tmp_path / "model.py"
    s.write_text("# fake, the fake blender ignores the body\n")
    return s


def test_blend_ok(env, script, tmp_path):
    out = tmp_path / "asset"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", out)
    assert rc == 0 and j["ok"]
    assert j["polycount"] == 12 and j["bounds"]["extent"] == [2, 2, 2]
    assert (out / "model.glb").is_file() and (out / "sheet.png").is_file()
    assert {"script_seconds", "render_seconds"} <= set(j["timings"])
    assert j["network_isolation"].startswith("none")


def test_blend_reports_isolation(env, script, tmp_path):
    env["FORGE_NETNS"] = "auto"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", tmp_path / "a")
    assert rc == 0
    assert j["network_isolation"] == "unshare -rn" or "unavailable" in j["network_isolation"]


def test_blend_timeout(env, script, tmp_path):
    env["FAKE_BLENDER_MODE"] = "timeout"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", tmp_path / "a", "--timeout", 1)
    assert rc == 1 and "timed out" in j["reason"]


def test_blend_no_glb(env, script, tmp_path):
    env["FAKE_BLENDER_MODE"] = "no_glb"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", tmp_path / "a")
    assert rc == 1 and "model.glb" in j["reason"]


def test_blend_crash_and_render_fail(env, script, tmp_path):
    env["FAKE_BLENDER_MODE"] = "crash"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", tmp_path / "a")
    assert rc == 1 and "boom" in j["stderr_tail"]
    env["FAKE_BLENDER_MODE"] = "render_fail"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", tmp_path / "b")
    assert rc == 1 and "render failed" in j["reason"]


def test_blend_stale_glb_not_reused(env, script, tmp_path):
    out = tmp_path / "a"
    out.mkdir()
    (out / "model.glb").write_bytes(b"old")
    env["FAKE_BLENDER_MODE"] = "no_glb"
    rc, j, _ = forge(env, "blend", "--script", script, "--out", out)
    assert rc == 1


def test_gate_skipped_without_env(env, tmp_path):
    rc, j, _ = forge(env, "gate", tmp_path / "x.glb", "--profile", tmp_path / "p.toml")
    assert rc == 0 and j["status"] == "skipped"


def test_gate_passthrough(env, tmp_path):
    gate = tmp_path / "gate.py"
    gate.write_text(FAKE_GATE)
    env["FORGE_MESH_GATE"] = str(gate)
    glb = tmp_path / "x.glb"
    glb.write_bytes(b"glTF")
    prof = tmp_path / "p.toml"
    prof.write_text("[mesh]\n")
    rc, j, _ = forge(env, "gate", glb, "--profile", prof)
    assert rc == 0 and j["ok"] is True
    prof.write_text("--fail\n")
    rc, j, _ = forge(env, "gate", glb, "--profile", prof)
    assert rc == 1 and j["ok"] is False


def test_compare(env, prompt, tmp_path):
    refs = tmp_path / "refs"
    forge(env, "ref", "--prompt-file", prompt, "--out", refs, "--n", 2)
    sheet = tmp_path / "sheet.png"
    ns: dict = {}
    exec(PNG_HELPER, ns)
    sheet.write_bytes(ns["png"](70, 20))
    out = tmp_path / "cmp.png"
    rc, j, _ = forge(env, "compare", sheet, refs, "--out", out)
    assert rc == 0 and j["compare"] == str(out) and len(j["refs"]) == 2
    assert f.check_png(out) == (90, 20)


def test_compare_bad_sheet(env, prompt, tmp_path):
    refs = tmp_path / "refs"
    forge(env, "ref", "--prompt-file", prompt, "--out", refs)
    bad = tmp_path / "sheet.png"
    bad.write_bytes(b"junk")
    rc, j, _ = forge(env, "compare", bad, refs)
    assert rc == 1


CUBE = """
import bpy, os
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_cube_add(size=2)
out = os.environ["FORGE_OUT"]
bpy.ops.export_scene.gltf(filepath=os.path.join(out, "model.glb"), export_format="GLB")
"""


@pytest.mark.live
@pytest.mark.skipif(shutil.which("blender") is None, reason="blender not installed")
def test_live_cube(tmp_path):
    s = tmp_path / "cube.py"
    s.write_text(CUBE)
    out = tmp_path / "cube"
    e = dict(os.environ)
    # real Blender takes minutes on a loaded host: the harness limit must exceed forge's own two 240 s runs
    rc, j, err = forge(e, "blend", "--script", s, "--out", out, "--timeout", 240, limit=600)
    assert rc == 0, (j, err)
    assert j["polycount"] == 12
    assert j["bounds"]["extent"] == pytest.approx([2, 2, 2], abs=1e-3)
    assert f.check_png(out / "sheet.png") == (384 * 7, 384 * 2)
    refs = tmp_path / "refs"
    refs.mkdir()
    shutil.copy(out / "views" / "color_front.png", refs / "ref_01.png")
    rc, j, err = forge(e, "compare", out / "sheet.png", refs, limit=300)
    assert rc == 0, (j, err)


# ---------------------------------------------------------------- GPU driver probe

@pytest.fixture()
def probe_env(env, tmp_path):
    """env whose blender records every launch; a plain file stands in for /dev/nvidiactl."""
    calls = tmp_path / "blender_calls"
    _exe(tmp_path / "bin" / "blender", f"#!/bin/sh\necho called >> {calls}\nexit 1\n")
    dev = tmp_path / "nvidiactl"
    dev.write_text("")
    env["FORGE_GPU_DEVICE"] = str(dev)
    env["FORGE_GPU_PROBE_TIMEOUT"] = "60"   # a passing probe is never raced against a loaded box
    env["FORGE_GPU_PROBE_CMD"] = "true"
    env["calls"] = str(calls)
    return env


def _blend_args(tmp_path):
    s = tmp_path / "s.py"
    s.write_text("# fake\n")
    return ("blend", "--script", s, "--out", tmp_path / "out")


def _run(env, args):
    return subprocess.run([str(CLI), *map(str, args)], env=env, capture_output=True, text=True, timeout=600)


def test_probe_hang_fails_fast_without_blender(probe_env, tmp_path):
    import time
    probe_env["FORGE_GPU_PROBE_CMD"] = "sleep 600"
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = "1"
    t0 = time.monotonic()
    r = _run(probe_env, _blend_args(tmp_path))
    assert time.monotonic() - t0 < 300   # the probe sleeps 600 s, so returning proves it was abandoned
    assert r.returncode == 3 and json.loads(r.stdout)["ok"] is False
    assert "GPU driver is not responding" in r.stderr
    assert not Path(probe_env["calls"]).exists()


def test_probe_hang_guards_compare(probe_env, tmp_path):
    probe_env["FORGE_GPU_PROBE_CMD"] = "sleep 600"
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = "1"
    png = tmp_path / "x.png"
    png.write_bytes(_png())
    refs = tmp_path / "refs"
    refs.mkdir()
    (refs / "ref_01.png").write_bytes(_png())
    r = _run(probe_env, ("compare", png, refs))
    assert r.returncode == 3 and json.loads(r.stdout)["ok"] is False
    assert "GPU driver is not responding" in r.stderr
    assert not Path(probe_env["calls"]).exists()


def test_probe_hang_guards_gate(probe_env, tmp_path):
    probe_env["FORGE_GPU_PROBE_CMD"] = "sleep 600"
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = "1"
    gate = tmp_path / "gate.py"
    gate.write_text("")
    probe_env["FORGE_MESH_GATE"] = str(gate)
    glb = tmp_path / "m.glb"
    glb.write_text("x")
    r = _run(probe_env, ("gate", glb, "--profile", glb))
    assert "mesh_gate" not in r.stderr
    assert r.returncode == 3 and json.loads(r.stdout)["ok"] is False
    assert "GPU driver is not responding" in r.stderr


def test_probe_ok_lets_blender_launch(probe_env, tmp_path):
    _run(probe_env, _blend_args(tmp_path))
    assert Path(probe_env["calls"]).read_text().strip() == "called"


def test_probe_skipped_without_device_node(probe_env, tmp_path):
    probe_env["FORGE_GPU_DEVICE"] = str(tmp_path / "absent")
    probe_env["FORGE_GPU_PROBE_CMD"] = "sleep 600"
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = "1"
    _run(probe_env, _blend_args(tmp_path))
    assert Path(probe_env["calls"]).exists()


def test_probe_device_treats_empty_as_default():
    import importlib.util
    spec = importlib.util.spec_from_file_location("forge_mod", Path(__file__).with_name("forge.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.probe_device({"FORGE_GPU_DEVICE": ""}) == "/dev/nvidiactl"
    assert m.probe_device({}) == "/dev/nvidiactl"
    assert m.probe_device({"FORGE_GPU_DEVICE": "/x/y"}) == "/x/y"


def _png():
    ns: dict = {}
    exec(PNG_HELPER, ns)
    return ns["png"]()


def test_probe_default_opener_runs_against_device_file(probe_env, tmp_path):
    del probe_env["FORGE_GPU_PROBE_CMD"]
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = "60"  # this test needs the real python child to finish, even on a loaded host
    r = _run(probe_env, _blend_args(tmp_path))
    assert Path(probe_env["calls"]).exists(), r.stderr


def test_probe_default_opener_failure_blocks_blender(probe_env, tmp_path):
    del probe_env["FORGE_GPU_PROBE_CMD"]
    probe_env["FORGE_GPU_DEVICE"] = str(tmp_path)  # a directory: O_RDWR open fails
    r = _run(probe_env, _blend_args(tmp_path))
    assert r.returncode == 3 and "GPU driver is not responding" in r.stderr
    assert not Path(probe_env["calls"]).exists()


def test_probe_nonzero_exit_blocks_blender(probe_env, tmp_path):
    probe_env["FORGE_GPU_PROBE_CMD"] = "false"
    r = _run(probe_env, _blend_args(tmp_path))
    assert r.returncode == 3 and not Path(probe_env["calls"]).exists()


@pytest.mark.parametrize("cmd", ["   ", "sh -c 'unclosed"])
def test_probe_bad_cmd_is_a_json_failure(probe_env, tmp_path, cmd):
    probe_env["FORGE_GPU_PROBE_CMD"] = cmd
    r = _run(probe_env, _blend_args(tmp_path))
    assert r.returncode == 2 and json.loads(r.stdout)["ok"] is False
    assert not Path(probe_env["calls"]).exists()


@pytest.mark.parametrize("val", ["nan", "inf"])
def test_probe_nonfinite_timeout_still_bounds_a_hang(probe_env, tmp_path, val):
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = val
    probe_env["FORGE_GPU_PROBE_CMD"] = "sleep 600"
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = "1"
    r = _run(probe_env, _blend_args(tmp_path))  # falls back to 5 s
    assert r.returncode == 3 and not Path(probe_env["calls"]).exists()


@pytest.mark.parametrize("val", ["-1", "0", "abc"])
def test_probe_bad_timeout_falls_back(probe_env, tmp_path, val):
    probe_env["FORGE_GPU_PROBE_TIMEOUT"] = val
    _run(probe_env, _blend_args(tmp_path))
    assert Path(probe_env["calls"]).exists()


def test_probe_timeout_kills_killable_child(probe_env, tmp_path):
    import time
    pidfile = tmp_path / "probe.pid"
    probe_env["FORGE_GPU_PROBE_CMD"] = f"sh -c 'echo $$ > {pidfile}; exec sleep 600'"
    _run(probe_env, _blend_args(tmp_path))
    pid = int(pidfile.read_text())
    for _ in range(40):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            return
        if state in ("Z", "X"):  # dead, awaiting a reaper (none in some sandboxes)
            return
        time.sleep(0.1)
    pytest.fail("probe child still alive after timeout")


def until_waiting_for_lock(p, timeout=120):
    """Read the child's stderr until forge says it is waiting; return what it printed.

    A fixed sleep cannot tell a child that is waiting from one still starting up on a loaded host."""
    import select
    import time
    said, deadline = "", time.monotonic() + timeout
    while "waiting for another forge render" not in said:
        left = deadline - time.monotonic()
        assert left > 0 and p.poll() is None, f"forge never reported waiting for the lock: {said!r}"
        if select.select([p.stderr], [], [], min(left, 1.0))[0]:
            line = p.stderr.readline()
            assert line, f"forge exited without waiting for the lock: {said!r}"
            said += line
    return said


def test_a_second_render_waits_for_the_gpu_lock(probe_env, tmp_path):
    import fcntl
    import time
    held = open(probe_env["FORGE_GPU_LOCK"], "a")
    fcntl.flock(held, fcntl.LOCK_EX)
    p = subprocess.Popen([str(CLI), *map(str, _blend_args(tmp_path))], env=probe_env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        said = until_waiting_for_lock(p)
        time.sleep(0.5)
        assert p.poll() is None, "blend ran while another render held the lock"
        assert not Path(probe_env["calls"]).exists()
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()
    _, err = p.communicate(timeout=60)
    assert "waiting for another forge render" in said + err
    assert Path(probe_env["calls"]).exists()


def test_the_gpu_lock_is_free_after_a_render(probe_env, tmp_path):
    import fcntl
    _run(probe_env, _blend_args(tmp_path))
    with open(probe_env["FORGE_GPU_LOCK"], "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if forge left it held


def test_the_lock_wait_gives_up_after_its_timeout(probe_env, tmp_path):
    import fcntl
    probe_env["FORGE_GPU_LOCK_TIMEOUT"] = "0.5"
    held = open(probe_env["FORGE_GPU_LOCK"], "a")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        r = _run(probe_env, _blend_args(tmp_path))
    finally:
        held.close()
    assert r.returncode == 3
    assert "held the GPU lock" in (r.stdout + r.stderr)
    assert not Path(probe_env["calls"]).exists()


def test_a_lock_path_that_is_a_directory_fails_cleanly(probe_env, tmp_path):
    d = tmp_path / "lockdir"
    d.mkdir()
    probe_env["FORGE_GPU_LOCK"] = str(d)
    r = _run(probe_env, _blend_args(tmp_path))
    assert r.returncode == 2
    assert "cannot open the forge GPU lock" in (r.stdout + r.stderr)
    assert not Path(probe_env["calls"]).exists()


def test_compare_also_waits_for_the_gpu_lock(probe_env, tmp_path):
    import fcntl
    import time
    png = _png()
    sheet = tmp_path / "sheet.png"
    sheet.write_bytes(png)
    refs = tmp_path / "refs"
    refs.mkdir()
    (refs / "ref_01.png").write_bytes(png)
    held = open(probe_env["FORGE_GPU_LOCK"], "a")
    fcntl.flock(held, fcntl.LOCK_EX)
    p = subprocess.Popen([str(CLI), "compare", str(sheet), str(refs)], env=probe_env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        said = until_waiting_for_lock(p)
        time.sleep(0.5)
        assert p.poll() is None, "compare ran while another render held the lock"
        assert not Path(probe_env["calls"]).exists()
    finally:
        held.close()
    _, err = p.communicate(timeout=60)
    assert "waiting for another forge render" in said + err
    assert Path(probe_env["calls"]).exists()
