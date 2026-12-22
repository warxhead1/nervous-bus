# neon-run

Blocking-free CLI so any orchestrator (Claude Code workflows, Codex, cron, or a plain shell) can drive one Orca agy worker lane. Python 3 stdlib only.

```sh
neon-run start --repo <path> --spec <file> [--base origin/main] [--name N] [--model gemini-4-neon-medium] [--agent antigravity] [--objective TEXT]
neon-run wait <run> [--timeout 9m] [--keep-worker]
neon-run reply <run> --text TEXT
neon-run status <run>
neon-run release <run> [--unsaved]
```

Every command emits one JSON object on stdout and writes diagnostics to stderr. Each command reads `ORCA_CLI_COMMAND` (default `orca`).

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success (`start`, `reply`, `status`, `release` that closed the terminal, `wait` returning `done` with `outcome: "succeeded"`, `pending`, or `question`) |
| `1` | Negative result (`wait` returning `done` with `outcome: "failed"` or `escalation`; `release` that left the terminal open; missing worker/run) |
| `2` | Usage error (bad flags, invalid timeout, missing spec file, repo not registered in Orca) |
| `3` | Orca unreachable (CLI missing, daemon not reachable, non-JSON response) |

## Commands

### `start`

Creates a dedicated Orca run (`orca orchestration run-create`) and launches one worker on a new top-level worktree (`orca orchestration worker-start --worktree new-top-level --run <run>`).

Before it starts the worker, `start` runs `git -C <repo> fetch origin --quiet`, because Orca resolves `--base` from local refs without fetching and a stale `origin/main` put a lane two PRs behind. A failed fetch is an error naming the repo, and no lane starts. `base_sha` is what `--base` resolved to.

Output:

```json
{"run": "run_abc123", "dispatch": "ctx_def456", "terminal": "term_789", "worktree": "/path/to/worktree", "branch": "neon-task", "base_sha": "0123abc..."}
```

### `wait`

Blocks at most `--timeout` (default `9m`, hard-capped at `9m50s` / `590000` ms so calling shell tools with a 10-minute deadline never kill the process) on:

```sh
orca orchestration check --run <run> --wait --types worker_done,question,escalation --timeout-ms <ms> --full --json
```

Only messages belonging to `<run>` are consumed. Output is one of:

```json
{"state": "pending"}
{"state": "done", "outcome": "succeeded", "branch": "neon-task", "sha": "abc1234", "files": ["a.py"], "body": "...", "released": true}
{"state": "question", "id": "msg_123", "body": "Which base branch?"}
{"state": "escalation", "body": "Blocked: missing dependency"}
```

On `done`, `wait` closes the worker's terminal so the agent process ends. The worktree and branch stay. `released` says whether the close worked. Pass `--keep-worker` to send the same worker another task. An `escalation` whose body carries a plan quota message also has `quotaResetsIn`, for example `"125h34m43s"`.

### `reply`

Looks up the run's active dispatch via `orca orchestration worker-list --run <run>` and delivers `--text` through `orca orchestration send --to dispatch:<id>`.

Output:

```json
{"ok": true, "run": "run_abc123", "dispatch": "ctx_def456", "messageId": "msg_456"}
```

### `status`

Reads `worker-list --run <run>` and `check --run <run> --peek --full` so the caller can inspect worker liveness and unread messages without consuming mail. When a live worker's screen shows a plan quota message, `state` is `stalled_quota` and `quotaResetsIn` holds the delay the message names.

### `release`

Closes the terminal of a worker that will not report, for example one stalled on quota after its last push. It first checks the worktree: no uncommitted change, and `HEAD` on a remote branch. If either check fails it closes nothing and exits `1`. `--unsaved` closes anyway.

After the close it fetches origin in the worktree and removes the worktree with `orca worktree rm --worktree path:<p> --json` (never `--force`, never `--delete-branch`) when all of these hold: clean including untracked files, a non-default branch with commits of its own, and `HEAD` an ancestor of origin's default branch (the branch itself need not be on origin: lanes land straight on the trunk). Otherwise it keeps the worktree and says why in `remove_reason` (not merged yet, dirty, never pushed, or Orca refused because a session is live). A worktree that any running process has as its cwd (scan of `/proc/*/cwd`) is never removed and reports `in use`; `reap` skips it the same way. A lane released before its PR merges keeps its worktree and `reap` collects it later. `--keep-worktree` skips removal.

Output:

```json
{"run": "run_abc123", "terminal": "term_789", "worktree": "/path/to/worktree", "clean": true, "pushed": true, "closed": true, "reason": "", "removed": true}
```

### `reap`

`neon-run reap [--repo PATH] [--apply]` walks `orca worktree list --json` and fetches each repo once. Without `--apply` it prints JSON and removes nothing: `candidates` (each with the `reason` it qualifies) and `skipped` (each with the `rule` it failed). A worktree is a candidate only when it is not the primary checkout or a folder workspace, its directory is a git worktree, `git status --porcelain` is empty, its branch is not the default branch and exists on origin, and `HEAD` is an ancestor of `origin/<default>`. With `--apply` each candidate is removed by its own `orca worktree rm --worktree path:<p> --json` call, never forced; an Orca refusal (a live terminal or agent session) moves it to `skipped`, and `removed` lists the rest. `--repo` limits the run to the repo at that path.

`reap` reads Orca's full worktree list, so it collects worktrees from every launcher: `neon-run`, the orchestration skill's `worker-start`, `orca worktree create`, and the Orca UI. `systemd/orca-worktree-reap.{service,timer}` runs `reap --apply` hourly and logs its JSON to the journal. The unit sets `ORCA_CLI_COMMAND` to the shim because bare `orca` on the systemd PATH is the GNOME screen reader. Install:

```
cp adapters/neon-run/systemd/orca-worktree-reap.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now orca-worktree-reap.timer
journalctl --user -u orca-worktree-reap -n 50
```

## Using with a Claude Code workflow

A lightweight Claude Code workflow can run one `haiku` subagent per lane in a simple loop:

1. The `haiku` lane agent calls `neon-run start --repo <repo> --spec <spec>` and captures `run`.
2. It loops `neon-run wait <run> --timeout 9m` while `state == "pending"`, returning the JSON payload to the orchestrating script as soon as `state` is `done`, `question`, or `escalation`.
3. When `state == "question"`, the script hands the question body to an `opus` agent, passes the answer back via `neon-run reply <run> --text "<answer>"`, and resumes the `haiku` wait loop until `done` or `escalation`.

## Tests

```sh
python3 -m pytest adapters/neon-run -q
```

Tests run against a fake `orca` executable placed on `PATH` that records every argv invocation and returns canned JSON. No live Orca runtime is required.

## Grounding

`start` appends a `kb brief --project <repo dir name> "<spec's first heading>"` section to a copy
of the spec (`<spec>.grounded.md`) and hands that copy to the worker. The section holds vault hits
plus, for a repo listed under `codegraph.repos` in `~/.config/kb/config.yaml`, codegraph symbols with
`file:line` and impact. If kb fails or prints nothing, the original spec goes out unchanged.
`--no-ground` skips it. `NEON_KB_CMD` overrides the kb command.
