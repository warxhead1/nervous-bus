# nervous-bus

CloudEvents-lite pub/sub over Redis Streams, with an SDK per language. It turns separate projects into one observable ecosystem.

`AGENTS.md` is the contract for bead work: acceptance criteria, file scope, cross-repo pairing. It also binds an interactive session that works a bead.

## How an event travels

`sdk/shell/nervous publish <channel> <json>` appends the envelope to `~/.cache/nervous-bus/debug.jsonl`, then XADDs it to `nbus:<channel>` and `nbus:all`. `adapters/redis-mirror/` mirrors producers that only write the file. Both validate against `schemas/`, and a violation goes to `nbus:bus.dead_letter`. Consumers that need at-least-once delivery use XREADGROUP consumer groups.

## Critical rules

- **This repo is public.** Trading data, account or venue data, proprietary parameters, private integrations and internal diagnostics never go in it. Private schemas go in the overlay with `nervous schema install <path>`. The overlay is `$NERVOUS_HOME/schemas/` (default `~/.config/nervous-bus/schemas/`), and it wins over a repo schema for the same channel.
- **Check `schemas/README.md`, "Known private prefixes", before you `git add` a schema.** `.gitignore` and the `no-private-schema-leak` check only block prefixes listed in `tools/private_schema_prefixes.txt`. Add a new private subsystem there first. When in doubt, use the overlay.
- **Schema first, code second.** `schemas/<channel>.v<n>.json` exists before anything publishes to the channel. A breaking change is a new major version, never an edit. The `schema-coverage` workflow fails when deer-flow or kb emits a channel with no schema. `tools/schema_coverage_allowlist.txt` is only for channels that never cross the bus.
- **Never bypass `nervous publish`.** A direct `zellij pipe` or `redis-cli XADD` skips validation. In-process producers use `sdk/rust/` or `sdk/go/`. Do not add Python to `sdk/python/nbus.py`: it is a shim that `~/.local/bin/deer-bus-listen` links to.
- **The zellij plugin only routes.** It has a small ring buffer, no business logic and no validation.
- **deer-flow is a consumer, not a peer.** The bus has no auth: it is for one user on one machine.
- **Pane tagging with OSC 133 marks must be opt-in** if it is ever added.

## Commands

```bash
scripts/gate.sh             # the local gate. A green run on a committed tree writes a receipt, so CI skips it
make test                   # portable suites
make test-<suite>           # one suite. List them with: python3 tools/setup.py test --list
make schemas                # validate schemas/*.json as Draft 2020-12
make channels               # regenerate schemas/CHANNELS.md after a schema change
make lint
make plugin                 # zellij plugin, target wasm32-wasip1
cd sdk/rust && cargo test
make doctor                 # check deps, links and hooks
```

## Conventions

- Channel: `<project>.<subsystem>.<event>`, lowercase with dots. Schema file: `<channel>.v<major>.json`.
- Source URI: `/<project>/<subsystem>`, a path with no host.
- IDs are ULIDs. Times are RFC3339 in UTC.

## Dashboards to check before re-deriving

- `~/.cache/nervous-bus/ci-watch/report.md`: CI health
- `~/.cache/nervous-bus/staleness/report.md`: stale producers and schemas
- `~/.cache/nervous-bus/dlq/summary.json`: dead letters

## Who is on the bus

- **tengine** emits `tengine.session.*`. **kb** emits knowledge-base lifecycle events.
- **deer-flow** consumes everything through `/api/bus/sse` and emits `deer-flow.thread.*`.
- Private integrations live in `$NERVOUS_HOME/adapters/`, with their service units.
- **hearth-loom is retired** (Eric, 2026-12-25). Do not build on the `loom.*`, `loomie.*` or `hearth-loom.*` channels. Their schemas and adapters are still in the tree.

## Left out on purpose

- **Persistence:** events are ephemeral. A consumer stores what it needs.
- **Replay:** the bus is not a journal. deer-flow's `/api/threads/search` replays agent threads.

## Beads

Track work that outlives the session in `bd`. `bd prime` prints the workflow. Use `bd remember` for project knowledge that other agents need. Claude Code's own memory directory is separate.
