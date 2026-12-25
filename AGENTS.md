# Instructions for agents working a bead

`CLAUDE.md` has the project rules. The repo is public, so read its first critical rule before you add a file.

## Workflow

```bash
bd ready
bd show <id>                  # acceptance criteria and file scope
bd update <id> --claim
# ... do the work ...
scripts/gate.sh
git add <files> && git commit -m "..."
git push
bd close <id> --reason="<what, and how it was verified>"
```

- **hearth-loom workers** push a branch, and the pipeline opens the PR.
- **Interactive sessions** fast-forward `main` after a green gate, with no PR.
- `bd` tracks every bead. Do not keep a second list in markdown.

## Acceptance criteria

Every bead has machine-readable acceptance criteria:

```yaml
acceptance:
  - file_exists: plugin/src/lib.rs
  - command_succeeds: cd plugin && cargo build --target wasm32-wasip1 --release
  - file_contains:
      path: plugin/src/lib.rs
      pattern: "fn pipe(.*PipeMessage)"
  - test_passes: plugin/tests/route_smoke.rs
```

If a bead has none, do not start. File a follow-up bead that asks the proposer (deer-flow) to add them with the `bead-enrichment` skill.

## File scope

A bead names the files you may change. Read anything. If the fix needs another file:

1. Stop.
2. File a new bead and link it with `bd dep add`.
3. Close the current one with `--reason="needs scope expansion, see <new-id>"`.

## Work across two repos

File one bead per repo: the contract, schema or adapter here, and the integration there. Then run `bd dep add <other-repo-bead> <nervous-bus-bead>`, so the integration waits for the contract.

## Schema changes

1. Bump the major version in the filename (`tengine.session.frame.v1.json` to `v2.json`).
2. Keep the old file, marked deprecated, until every known consumer has moved.
3. Record the migration window with `bd remember`.
4. Run `make schemas` and `make channels`.

## When uncertain

- `bd update <id> --add-label human` flags the bead for a person. `bd human list` shows them.
- `bd update <id> --append-notes "..."` leaves context for the next agent.
- Never change behaviour just to make a test pass.
