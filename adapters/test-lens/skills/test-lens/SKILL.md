---
name: test-lens
description: >
  Names the few tests that a change can reach, with their measured times and the command that runs only them,
  in Python, Rust, Go, JavaScript and TypeScript. Use before running tests in a lane, when writing the test part
  of a dispatch brief, when a suite is slow and you need its slowest tests, or when asking what a test covers.
  Don't use it as the only check before a landing (the lead runs the whole suite once for all lanes), or to
  delete tests (use test-overlap).
---

# test-lens

`test-lens` (nervous-bus `adapters/test-lens/`) reads syntax trees and recorded test times. It runs no test.
JSON on stdout. The first call in a repo parses it (up to 20 s for 4,000 tests), later ones take 1 to 5 s.

| Goal | Command |
|---|---|
| Tests for my change | `test-lens pick`, then run the lines under `run` |
| A wider or narrower set | `--depth 1` tests that name the changed code, `--depth 3` through two others. `tests_within_steps` shows the count for each depth |
| What tests this function or file? | `test-lens map <name or path>` |
| Where does the test time go? | `test-lens top` |

## Who runs what

- **A lane** runs `test-lens pick` and those commands while it works, plus one plain opening of the product when a
  person will see the change. It lists `for_the_full_run` in its report: changed files that no test maps to.
- **The lead** merges the lanes' branches into one tree and runs the whole suite there once. That one green run counts
  for all of them (skill `gate-receipt`). A red test goes back to the lane whose change reaches it:
  `test-lens map <test's subject>`.
- **Shared state** needs isolation, not a turn: own port 0, own temp folder, own database or schema name per test.
  Tests that need one GPU, one phone or one live service belong to the lead's run.

Paste this into a dispatch brief:

> Tests: run `test-lens pick --base <base>` and only the commands under `run`. Do not run the whole suite or the
> repo's gate; the lead runs them once for all lanes. Report `for_the_full_run` and any test that needed a second try.

## What it cannot see

Names link through imports, so it misses reflection, data files and code that a test starts through a shell. It can
also name a test too many. Python runs can record what each test really executes, which closes most of that gap:
`python3 -m pytest -p bt_testlens` with `PYTHONPATH=<nervous-bus>/adapters/test-lens/pytest-plugin`.
Times come from the `buildtrace` shim. `cargo test -- --quiet` prints no names, so such a run records none.
