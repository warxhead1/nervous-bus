"""GPU memory per process from `nvidia-smi -q -d PIDS,MEMORY`, graphics and compute both.

`--query-compute-apps` lists only compute contexts, so it misses graphics clients (plasmashell, firefox) that
hold VRAM next to the game. The text `-q` report lists both and returns in ~25 ms. A previous nvidia-smi
stuck in D state means the driver is wedged, and a new query would hang too, so none is started then.
"""
import re
import subprocess

TIMEOUT_S = 3.0
PID = re.compile(r"^\s*Process ID\s*:\s*(\d+)")
USED = re.compile(r"^\s*Used GPU Memory\s*:\s*(\d+)\s*MiB")
FB = re.compile(r"^\s*FB Memory Usage")
FIELD = re.compile(r"^\s*(Total|Used|Free|Reserved)\s*:\s*(\d+)\s*MiB")


def _run():
    return subprocess.run(["nvidia-smi", "-q", "-d", "PIDS,MEMORY"], capture_output=True, text=True,
                          timeout=TIMEOUT_S, check=True).stdout


def parse(text):
    """-> {"total_mb", "used_mb", "procs": {pid: mb}} from one `-q -d PIDS,MEMORY` report (first GPU block
    only for the totals; every GPU's processes)."""
    procs, fb, in_fb, pid = {}, {}, False, None
    for line in text.splitlines():
        if FB.match(line):
            in_fb = not fb
            continue
        m = FIELD.match(line)
        if in_fb and m:
            fb[m.group(1).lower()] = int(m.group(2))
            if len(fb) == 4:
                in_fb = False
            continue
        m = PID.match(line)
        if m:
            pid = int(m.group(1))
            continue
        m = USED.match(line)
        if m and pid is not None:
            procs[pid] = procs.get(pid, 0) + int(m.group(1))
            pid = None
    return {"total_mb": fb.get("total"), "used_mb": fb.get("used"), "procs": procs}


def query(procs, runner=None):
    """One bounded query. {"state": "ok", ...parse} or {"state": "unavailable", "reason"}."""
    if any(p.comm == "nvidia-smi" and p.state == "D" for p in procs.values()):
        return {"state": "unavailable", "reason": "nvidia-smi stuck in D state"}
    try:
        out = parse((runner or _run)())
    except FileNotFoundError:
        return {"state": "unavailable", "reason": "no nvidia-smi"}
    except Exception as e:
        return {"state": "unavailable", "reason": type(e).__name__}
    return {"state": "ok", **out}


def attribute(gpu, procs):
    """-> ({project: mb}, unattributed_mb). Unattributed is VRAM no listed process explains (driver, other
    users' contexts) plus pids this scan did not see."""
    if gpu.get("state") != "ok":
        return {}, None
    rows, unseen = {}, 0
    for pid, mb in gpu["procs"].items():
        p = procs.get(pid)
        if p is None:
            unseen += mb
        else:
            rows[p.project] = rows.get(p.project, 0) + mb
    listed = sum(gpu["procs"].values())
    return rows, unseen + max(0, (gpu.get("used_mb") or listed) - listed)
