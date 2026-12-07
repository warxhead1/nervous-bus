---
name: neon-review
description: Adversarial review of a branch by a Neon medium agent, returned as JSON with a PASS or FAIL verdict. Use before any rapid-dev merge, and on Claude-built branches as the opposite-brain review. Works from any harness (Claude Code, Codex, cron, shell).
---

# neon-review

Run `neon-review` from `adapters/neon-review/`. JSON on stdout, errors on stderr, `neon-review --help` is the reference.

```sh
neon-review --repo <dir> --base origin/main [--spec <file>] [--depth medium|ub] [--model M] [--timeout S] [--out FILE]
```

A branch in rapid development merges once this returns `"verdict": "PASS"`. It builds one prompt from `rubric.md` and names the diff, diff stat, commit log and spec as files, so large diffs work. It runs `agy -p` inside the repo.

## When to run it

- Before every rapid-dev merge, after the author's own tests are green.
- On Claude-built branches, so a different model family reviews them.
- Use `--depth ub` for branches that change logic, state or security. The tool itself runs `ub-gate crap` and `ub-gate dry`, and `ub-gate mutate` on the two changed source files with the most added lines, then hands the JSON to the reviewer (its sandbox cannot reach the ub-gate install). A gate that cannot run exits `3`. Python mutation reports only uncovered sites when the `coverage` package is missing. `NEON_REVIEW_MUTATE_TIMEOUT` (seconds, default 900) bounds each mutate run. It needs `ub-gate` installed and costs several minutes more.
- Pass `--spec` with the bead, issue or brief so each of its items becomes a spec row.

## Reading the result

| Field | Meaning |
|---|---|
| `verdict` | `PASS`, `FAIL`, `unparsed` (no final `VERDICT:` line, or PASS without a `COUNTS:` line), `timeout`, or `stalled` |
| `reviewer_counts` | the reviewer's own `COUNTS:` tally, which fails a PASS that reports any BLOCKER or HIGH whatever the layout |
| `findings[]` | `severity` (BLOCKER, HIGH, MEDIUM, NIT), `claim`, `where` (file:line), `fix` |
| `spec_rows[]` | `row`, `status` (landed, not landed, landed differently), `detail` |
| `raw_path` | the full review text, kept outside the checkout |
| `gates` | at `ub` depth, the crap, dry and mutate results the reviewer received |

Exit codes: `0` PASS, `1` FAIL, `unparsed`, `timeout` or `stalled`, `2` usage, `3` agy (or `ub-gate` at `ub` depth) unreachable.

A review that ends with no output is run once more in two cases: headless mode denied a tool call, or the model quota is spent and resets within 15 minutes (`NEON_REVIEW_QUOTA_WAIT_MAX` seconds, `0` turns the wait off). The tool waits for the reset first. Any other empty result is exit `3` at once.

A run is stalled when its log shows no new model call or shell command, and agy prints nothing, for 10 minutes (`NEON_REVIEW_STALL` seconds, `0` turns it off). A stalled run is run once more. A single command that runs longer than that window counts as a stall, so raise the window for such a review.

agy writes to `agy-<attempt>.stdout`, `.stderr` and `.log` in the work directory while it runs. Read them to see what a live or cut run was doing. The result names the last attempt's files as `agy_stdout`, `agy_stderr` and `agy_log`.

`unparsed`, `timeout` and `stalled` are never a pass. Read `raw_path`, then rerun. A reviewer PASS that lists any BLOCKER or HIGH finding, or whose `COUNTS:` line reports one, is reported as FAIL with a `note`. `findings[]` comes from a layout parser and is best effort, so read `raw_path` when it looks short.

## The loop

1. Run `neon-review` on the branch.
2. On a non-zero exit with `findings`, send every BLOCKER and HIGH finding (claim, `where`, `fix`) back to the author lane. MEDIUM findings go back too unless there is a stated reason to defer.
3. The author fixes on the branch and adds the test each finding names.
4. Rerun. Merge only on exit `0`.

A finding that cannot be shown is a question: the reviewer lists it as a question, and the author answers it in the next commit body. Do not edit the rubric to make a branch pass.

## Notes

- The reviewer edits nothing on the branch. Gate output (`.metrics/`, `target/`) that this run creates is removed afterwards.
- Raw text and input files go to `NEON_REVIEW_SCRATCH`, else `$XDG_CACHE_HOME/neon-review`, else `~/.cache/neon-review`. A scratch dir inside the repo is refused.
- Uncommitted changes are not reviewed: the diff is `<base>...HEAD`. Commit first.
- Keep specs free of private paths and secrets when the repo is public.
