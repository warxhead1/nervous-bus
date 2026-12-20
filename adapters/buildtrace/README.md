# buildtrace

Publishes every build and test run on the host to the bus. The recorder is the static Go binary
`buildtrace` (source: claude-hook-fast `cmd/buildtrace`, `internal/buildtrace`). This adapter is
its bus side: the schemas, the user timer, and the contract consumers read.

    buildtrace exec -- cargo test        # what a shim does: run, wait4, append one JSON line
    buildtrace query --since 24h         # totals per repo and worktree, slowest verbs, cache, who
    buildtrace query --since 2h --runs   # the raw records, one JSON object per line
    buildtrace publish --dry-run         # what the timer would send

## Data path

1. Hot path. `go`, `make`, `npm`, `pytest`, `python3`/`python` (only `-m pytest`) and `blender`
   (only `-b`) in `~/.local/bin` are copies of `buildtrace`. Each finds the next tool of its name
   on PATH, forks it, reads identity while it runs and appends one line to
   `~/data2/buildtrace/spool/runs-YYYY-MM-DD.jsonl` (UTC day) with O_APPEND. No network, no
   Python, no bus call. If the spool cannot be opened the tool is exec'd untraced. Kill switches:
   `BUILDTRACE_OFF=1` or the file `~/data2/buildtrace/off`.
2. Publisher. `systemd/buildtrace-publish.timer` runs `buildtrace publish` every 60 s at Nice 19
   (idle IO, CPUQuota 10%). It reads each spool file from a byte cursor
   (`~/data2/buildtrace/publish-cursor.json`, inode-checked). It adds HEAD's tree hash with one
   `git cat-file --batch-check` per repo. It joins the cargo-pool decision from
   `~/data2/cargo-build/events.jsonl` on pid within 30 s. Then it pipes batches of 200
   through one `nervous publish-batch bus.build.run.v1` each. The cursor moves only after a batch
   is accounted for, so a failed batch is retried and nothing goes out twice. A torn last line
   waits for the next run. Spool files past 90 days are deleted once fully published.
3. Summary. After a run that sent new events, and at least every 15 minutes, the publisher sends
   one `bus.build.summary.v1`: the 24 h `buildtrace query` result (top 10 per list, 3 worktrees
   per repo).

## Channels

- `bus.build.run.v1`: one event per run.
  - run: tool, verb, redacted argv, start, wall_s, user_s, sys_s, max_rss_kb, exit, signal, cwd.
  - git: toplevel, repo, branch, head, tree, worktree, worktree_name, common_dir, canonical, bare.
  - who: label, claude_session, codex_session, lane, orca_worktree, unit, agent, ci, chain.
  - cache: the sccache delta for cargo runs of 2 s or more, and the cargo_pool decision.
  - parent: the traced run it ran inside.
- `bus.build.summary.v1`: the rolling 24 h table. A dashboard reads the latest event only.

For Hearth's Floor: persist `bus.build.summary.v1` the way `bus.host.load.projects.v1` is
persisted, and serve the latest at `GET /api/system/builds` (not built yet). Per-run drill-down
reads `bus.build.run.v1` history or `buildtrace query --runs`.

## Install

    make -C ~/projects/claude-hook-fast install-buildtrace   # binary + shim copies in ~/.local/bin
    cp adapters/buildtrace/systemd/buildtrace-publish.{service,timer} ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now buildtrace-publish.timer

Gate scripts and cargo are traced by calling `buildtrace exec` themselves (a shim cannot take a
path like `scripts/gate.sh`). cargo goes through `~/.local/bin/cargo` (hearth `scripts/cargo-pool`),
which execs the real cargo through `buildtrace exec --tool cargo`, so the run carries the
pid the cargo-pool event names. `CARGO_POOL_BUILDTRACE=` (empty) turns that off.

Tests: `python3 -m pytest tests/test_buildtrace_schemas.py` covers the schemas here. The recorder
and publisher tests are `go test ./internal/buildtrace` in claude-hook-fast.
