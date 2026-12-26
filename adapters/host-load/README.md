# host-load

Read-only attribution of host CPU, memory, paging and pressure to PROJECTS and AGENT SESSIONS, plus
detectors for wasted load. Separate from `system-resource` on purpose: that adapter's contract is
"no process inspection". Never signals or reweights anything; `~/.local/bin/game-priority-watch`
owns policy (this adapter only reads its state).

    who-is-loading                       # sample 3s: top projects + flagged inefficiencies (AVG and 1H from
                                         # the timer's history, read-only)
    who-is-loading --json
    who-is-loading --agents [--hours N]  # per agent session; --hours reads history
    who-is-loading --who TEXT            # every process of an agent/project/command
    who-is-loading --record [--emit]     # append to ~/.cache/nervous-bus/host-load/history.sqlite3
    who-is-loading --tune [--hours N]    # history distributions + fire rate of each threshold
    who-is-loading --html out.html --hours 6   # PSI lines + stacked CPU/RSS by project
    cc-bus-dashboard --tab 5             # live tab over the same history

History comes from `systemd/host-load.timer` (copy both units to `~/.config/systemd/user/`,
`systemctl --user daemon-reload`, `systemctl --user enable --now host-load.timer`). 7-day retention.
The unit runs `--record --emit`; one run takes about 6 s wall, 1 s CPU (CPUQuota 15%).

## Scratch: one folder a timer empties

`lane-scratch` makes and prints the folder for a lane's throwaway files, `<root>/<project>/_evidence/<today>/<lane>/scratch`
(root: `LANE_SCRATCH_ROOT`, default `~/data2/orca`). As a SessionStart hook it sets `$LANE_SCRATCH` for every Bash call:

    {"type": "command", "command": "f=$HOME/.local/bin/lane-scratch; [ -x \"$f\" ] && exec \"$f\" --hook; cat >/dev/null", "timeout": 5}

What should stay goes one folder up. The timers that empty idle `scratch` folders are in `cleaners.json`.

## Stalls: which work costs the lanes time

`who-is-loading` answers who uses the machine now. `stalls` answers what made the lanes wait, and what is known about
each cause (skill: `skills/stalls`).

    stalls list --hours 1       # causes, most cost first
    stalls next --by <lane>     # the costliest open one, as a brief for an agent
    stalls shared               # same command, same folder or same file in several lanes
    stalls settle <key> ...     # fixed, limit or wrong, each with its proof
    stalls check                # what the meter saw after each verdict

- `hl_work.py` (`host-work.service`) samples every 2 s and writes one row a minute for each project, lane, kind of work and
  command: core-seconds, memory held, bytes moved, folders written. About 2% of one core.
- `hl_space.py` (`host-space.timer`) walks the disks lane by lane, and a lane again only after it wrote 100 MB or more. The first
  pass over a full disk takes about an hour of low-priority reads.
- `hl_work.py` also records graphics time per command on chips whose driver reports it (amdgpu, i915, xe). NVIDIA's reports none.
- `hl_stalls.py` splits each minute's measured wait (`/proc/pressure`) over what used the resource in that minute, and keeps
  the verdicts in `~/.local/state/nervous-bus/host-load/stalls.sqlite3`. There is no threshold: a cause ranks by its cost.
- `hl_playbook.py` and `hl_brief.py` turn a cause into a prompt.
- `~/.config/nervous-bus/host-load/cleaners.json` names which timer empties which folder:
  `[{"match": "<path glob>", "by": "<unit>", "rule": "<when>"}]`.

- `git-upkeep` (`git-upkeep.timer`, daily) removes a `maintenance.lock` that a killed git left behind and packs the loose objects
  that piled up since. With such a lock git skips its own packing without a word, and every git call gets slower.

Install: copy `systemd/host-work.service`, `systemd/host-space.*` and `systemd/git-upkeep.*` to `~/.config/systemd/user/`, then
`systemctl --user daemon-reload` and `systemctl --user enable --now host-work.service host-space.timer git-upkeep.timer`.

## CPU: NOW vs AVG

NOW is the short sample window. AVG integrates every process, keyed by (pid, start time), over the whole
gap since the previous `--record` run, children's reaped time included (cutime+cstime, subtracted from
the parent for children already seen so nothing is counted twice; reapers such as systemd, dockerd and
containerd-shim get no child credit). `coverage` is observed CPU over host busy CPU from /proc/stat:
the shortfall is processes that started and exited between runs without ever being seen. Gaps over
15 minutes, or across a reboot, fall back to NOW.

## Attribution

Order: model server (`model:<unit>`: llama-server, ollama, vllm or a unit named for one, whatever its cwd) >
docker container owner > cwd under `~/projects/<p>`, `~/data2/worktrees/<p>/...`, `~/data2/orca/<p>` > such a
path in argv > cgroup unit (`unit:<name>`) > `kernel` (kernel threads) > `user-session` > `unknown`. A process
whose cwd is unreadable falls back to its cgroup. The residual `unknown` is printed with its reasons.

Container owner: a local override (`~/.config/nervous-bus/host-load/container-owners.json`,
`[{"match": "<name glob>", "project": "<repo>"}]`) > a hand-picked container name that starts with a repo in
`~/projects` (`hearthsite-pg`; `tachyonac-pg` is the one repo starting `tachyonac-`) > the compose file's
directory > the compose project label > `container:<name>`. A compose-generated name (`deploy-postgres-1`)
starts with its label and says nothing, so the directory decides. `docker ps` lists the containers; a scope
it missed gets one bounded `docker inspect`.

Dashboard groups: project (repos, their containers included), model, game (Steam, GeForce NOW), service
(`unit:`, `container:`), system (kernel, user-session, unknown, unattributed, ~other).

## Memory: cgroup charges, not RSS

RSS counts a shared page once per process that maps it, so a Postgres container's backends sum to several
times what its cgroup holds. MEM is therefore the cgroup's memory.current minus
inactive_file (the figure `docker stats` shows), CACHE is that inactive_file and SWAP is memory.swap.current.
Each cgroup's own charge (its memory.current minus its children's) is split across the projects of the
processes in it by RSS (swap by VmSwap). A cgroup with no process goes to the one project below it, else to
`unattributed`, itemised by top-level slice (page cache reparented from finished builds lands there). The rows
plus `unattributed` equal the top-level cgroups' memory.current, up to the noise of non-atomic reads. RAM that zram holds for compressed swap is charged to no cgroup and is
reported on its own. RSS/ANON/VmSwap stay in `--json` and history.

The timer also records the top 15 cgroups by memory+swap each run (`cgroup_top` table) and the host totals
(`host_mem`). That replaces `~/.local/bin/host-memory-recorder`: one writer. Disable it once this is live
(`systemctl --user disable --now host-memory-recorder.service`).

## GPU

VRAM per process from `nvidia-smi -q -d PIDS,MEMORY` (graphics and compute contexts; `--query-compute-apps`
misses graphics clients). No query starts while an earlier nvidia-smi sits in D state. VRAM no listed process
explains (driver reserve, pids outside the scan) is `unattributed_mb`.

Agent sessions: key `<project>/<worktree>` or `claude@<project>#<pid>`. Resolved from a live claude/codex
ancestor, else the worktree path in cwd/argv, else (flagged pids only) an allow-listed environ read:
ORCA_WORKTREE_ID, ORCA_PANE_KEY, CODEX_COMPANION_SESSION_ID. Tokens in the environment are never parsed.

## Paging

Swap churn is attributed to who CAUSES it, not just who holds swap: per-process major-fault deltas, leaf
cgroup `memory.stat` deltas (`workingset_refault_anon` is swap thrash, `workingset_refault_file`,
`memory.events high` throttling, `memory.current` growth) and vmstat pswpin/pswpout. A memory_pressure
finding carries these under `evidence.causes`. Per-process `/proc/<pid>/io` read_bytes is recorded as
disk reads and is NOT swap; do not read it as paging.

## Detectors

`orphan_cpu` (busy shell/worktree process reparented to `systemd --user` or pid 1; excused when it is a
unit MainPID, holds a listening socket, leads a small dedicated scope, or has a pidfile newer than the
process; a shell spin loop is excused only as a unit MainPID), `stale_cwd`, `cpu_loop` (>=0.8 core for
>=10 min, ~no io), `duplicate_build` (same tool+verb+project, >=2 top-level; "same target" only when cwd
and args match), `memory_pressure`, `cpu_pressure`. Thresholds: `hl_detect.DEFAULTS`, tuned with
`--tune` against recorded history.

## Outputs

- Bus: `bus.host.load.projects.v1` every `--emit` run (about once a minute): the dashboard table. Rows by
  memory with CPU now (mean since the previous run) and over the last hour, paging, VRAM, containers, the
  game-priority-watch mode and the current warn/crit findings; small rows fold into `~other`. About 6.5 KB.
  Hearth persists it and serves the latest one at `GET /api/system/host-load`.
- Bus: `bus.host.load.finding.v1` on level change only (2-sample confirm, 6 h reminder, recovery event,
  retry on publish failure). Critical orphan_cpu / memory_pressure also publish `bus.notify.v1`.
  Publishing goes through `nervous publish`, never raw XADD.
- Prometheus/Grafana: `nbus_host_load_*` gauges from `adapters/exporter` (reads this history read-only);
  dashboard JSON and scrape/rule files are under `adapters/exporter/`.
- game-priority-watch: POLICY column and mode header from `systemctl --user show` and the last `mode=`
  journal line. Read-only.

Tests: `python3 -m unittest discover -s adapters/host-load -p 'test_*.py'`
