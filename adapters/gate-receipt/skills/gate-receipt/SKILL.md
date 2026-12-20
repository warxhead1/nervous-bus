---
name: gate-receipt
description: >
  Records that an exact git tree passed a repo's local gate, so CI on this box skips
  rerunning it on the push to the trunk. Use when wiring a repo's gate script or a
  workflow to receipts, when landing work after a green local gate, or when asking
  whether CI still needs to run for a tree. Don't use to skip a gate that did not run
  green on the committed tree.
---

# gate-receipt

CLI: `gate-receipt` (nervous-bus `adapters/gate-receipt/`). JSON on stdout. Receipts
live in `~/.cache/gate-receipts/<repo>/<suite>/<tree>.json`, keyed by `HEAD^{tree}`.
A squash or fast-forward commit with the same tree finds the receipt. Any other
tree runs CI in full.

| Goal | Command |
|---|---|
| Run a gate and record a pass | `gate-receipt run --suite gate -- <gate cmd>` |
| Record a pass at the end of a gate script | capture `tree=$(git rev-parse HEAD^{tree})` first, then `gate-receipt write --suite gate --expect-tree "$tree"` |
| Ask whether a tree is covered | `gate-receipt check --suite gate [--tree T]` (exit 0 covered, 1 not) |
| Inside a workflow job | `gate-receipt ci --suite gate` writes `skip`, `skip_<suite>` and `tree` to `$GITHUB_OUTPUT` |

`--repo` defaults to the basename of `origin`'s URL, which matches the name part of
`GITHUB_REPOSITORY`.

Rules:
- `write` refuses a dirty tree (untracked files count) and a tree that moved since
  `--expect-tree`. Only a fully green gate writes a receipt.
- `ci` skips only on `push` and `pull_request`. `schedule` and `workflow_dispatch`
  always run. A missing receipt, an unknown tree, or any error means the jobs run.
- After the local gate writes its receipt, land the commit and move on. Never wait
  on or poll CI for checks the receipt covers.

Workflow wiring: a `receipt` job (fork guard, self-hosted, runs `ci`) and, on each
covered job, `needs: receipt` plus
`if: needs.receipt.outputs.skip != 'true' && !cancelled() && <old condition>`.
A job skipped by `if:` reports success to required status checks.
Only cover a job whose commands the local gate runs. A job that reads state outside
the tree (other repos, history scans such as gitleaks) keeps running.
