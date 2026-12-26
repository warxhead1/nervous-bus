"""A finding as a prompt: the evidence, where to look, how to measure, what worked before, and how to close it."""
import time
from pathlib import Path

import hl_playbook
import hl_space
import hl_stalls


def when(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def related(events, key):
    """Verdicts on the same kind of work: same resource and op, any project. This finding's own come first."""
    res, _, op = key.split("/")[:3]
    done = [e for e in events if e["verdict"] in ("fixed", "limit", "wrong") and e["key"].split("/")[0] == res and e["key"].split("/")[2] == op]
    return sorted(done, key=lambda e: (not e["key"].startswith(key), -e["ts"]))[:6]


def brief(finding, meter, events):
    key = finding["key"]
    res, project, op = key.split("/")[:3]
    book, unit, stat = hl_playbook.advice(res, op), finding["unit"], hl_stalls.SIZE[res][0]
    hours = max(0.1, (meter.until - max(meter.since, min(meter.host, default=meter.since))) / 3600)
    out = [f"# Bring down `{key}`", "",
           f"In the last {hours:.1f} h this cost {finding['cost']} {unit}, {finding['share']:.0%} of all `{res}` cost on this machine. "
           f"Size now: {finding.get('size')} ({stat}); largest {finding.get('largest')}.", "",
           "Find the cause and remove it, or prove that this is the best it can be. Do not run fewer agents, and do not slow or "
           "skip their work: the same result has to cost less.", "", "## Evidence", ""]
    if finding["state"] in ("back", "worse"):
        out += [f"**This was settled as `{finding['verdict']['verdict']}` on {when(finding['verdict']['ts'])}, and it came back.** "
                f"Size since then: {finding['size_since']}. Start with what changed after that date.", ""]
    for what, cost, largest in finding.get("commands", []):
        c = meter.cmd.get((project, what))
        out.append(f"- `{what}`: {cost} {unit}, largest {largest}" + (f". Runs as `{c['line'][:300]}` in `{c['cwd']}`" if c else ""))
    out += ["", "Lanes: " + ", ".join(f"{lane} {c}" for lane, c in finding.get("lanes", []))]
    if res == "space":
        for u in meter.held.get((project, op), {}).get("units", [])[:8]:
            mark = hl_space.kept(u["path"])
            out.append(f"- {u['mb'] / 1000:.1f} GB, untouched for {u['untouched_days']} days: `{u['path']}`. Cleaner: {u['cleaner'] or 'none known'}"
                       + (f". **Marked to keep:** {mark}" if mark else ""))
            inside = hl_space.folders(meter.space, u["path"]) if meter.space and u["mb"] > 1000 else []
            out += [f"  - large files: {mb / 1000:.1f} GB in `{p}`" for p, mb in inside if mb > 200]
        twice = [c for c in hl_space.copies(meter.space, project) if c["kind"] == op][:8] if meter.space else []
        out += [f"- kept {c['copies']} times, {c['wasted_mb'] / 1000:.1f} GB more than one copy: `{c['name']}`, such as `{c['paths'][0]}` and `{c['paths'][1]}`"
                for c in twice if c["wasted_mb"] > 50]
        idle = meter.held.get((project, op), {}).get("idle_mb", {})
        out.append("Untouched: " + ", ".join(f"{v / 1000:.1f} GB for {d}+ days" for d, v in idle.items()))
    else:
        out.append("Worst minutes: " + ", ".join(f"{when(ts)} ({c} {unit})" for ts, c in finding.get("worst", [])))
    lanes = {n for n, _ in finding.get("lanes", [])}
    if res == "disk":
        folders = {}
        for w in meter.wrote:
            if w["project"] == project and w["lane"] in lanes:
                folders[w["folder"]] = folders.get(w["folder"], 0) + w["mb"]
        out += [f"- wrote about {mb:.0f} MB to `{f}`" for f, mb in sorted(folders.items(), key=lambda x: -x[1])[:6]]
    if res == "memory" and meter.spill():
        files = [f"`{line.split()[0]}`" for line in Path("/proc/swaps").read_text().splitlines()[1:] if line.split()[1] == "file"]
        out.append("Memory that no longer fitted in compressed RAM went to {}: {} MB a minute in the tenth of the minutes that stalled most, {} MB in "
                   "the others. Every program waits for those writes, so a slow or busy disk there makes the stall long.".format(
                       " and ".join(files) or "no swap file", *meter.spill()))
    if res in ("disk", "memory"):
        out.append("Disks: " + "; ".join(
            f"{d.get('mount', n)} {d.get('full', 0):.0%} full, busy {d['busy_share']:.0%}, {d['written_gb']} GB written, a write takes {d['write_ms']} ms"
            for n, d in meter.disk_state().items()))
    if res in ("time", "repeat"):
        jobs = sorted((j for j in meter.jobs if j["project"] == project and j["kind"] == op), key=lambda j: j["start"] - j["end"])[:6]
        out += [f"- {j['end'] - j['start']:.0f} s in {j['lane']}, {j['core_s']} core-s {j['ops']}"
                + (f", against {j['against']}" if j["against"] else "") + f": `{j['suite']}`" for j in jobs]
    out += ["", "## Where to look", *(f"- {x}" for x in book["look"]), "", "## How to measure", *(f"- {x}" for x in book["measure"]),
            "- Measure before you change anything, and again with the same command after it.", "", "## What usually helps", *(f"- {x}" for x in book["try"])]
    known = related(events, key)
    if known:
        out += ["", "## What is already known about this kind of work"]
        for e in known:
            said = {"fixed": f"fixed: {e.get('did')} ({e.get('before')} to {e.get('after')})",
                    "limit": f"limit: {e.get('why')} Best measured: {e.get('best')}. Tried: {e.get('tried')}",
                    "wrong": f"wrong charge: {e.get('why')} Real cause: {e.get('cause')}"}[e["verdict"]]
            out.append(f"- `{e['key']}`, {when(e['ts'])}: {said}")
    out += ["", "## How to close it", "",
            f"Sizes are in this finding's unit: {stat}. Add `/<command>` to the key to settle one command of it.", "",
            "Fixed. The meter checks the claim against the days after it, and opens the finding again if the size returns:", "",
            f"    stalls settle '{key}' fixed --did \"<what changed>\" --after <size> --commit <sha>", "",
            "At its limit. Only with proof, because nobody looks again until it gets worse:", *(f"- {x}" for x in book["limit"]),
            "- Two real attempts, with their numbers. An idea that was not tried is no proof.", "",
            f"    stalls settle '{key}' limit --why \"<what sets the floor>\" --best <size> --tried \"<attempt: result; attempt: result>\" --unless \"<what would change this>\"", "",
            "Charged to the wrong cause:", "", f"    stalls settle '{key}' wrong --why \"<how you know>\" --cause \"<the real one>\""]
    return "\n".join(out) + "\n"
