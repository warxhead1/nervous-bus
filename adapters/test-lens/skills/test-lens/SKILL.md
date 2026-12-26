---
name: test-lens
description: >
  Names the few tests that a change can reach, with their measured times and the command that runs only them,
  in Python, Rust, Go, JavaScript and TypeScript, and judges several finished lanes in one joint run that names the
  lane behind each red test. Use before running tests in a lane, when writing the test part of a dispatch brief, when
  two or more lanes are ready to land, when a suite is slow and you need its slowest tests, or when asking what a test
  covers. Don't use `pick` as the only check before a landing, or any of it to delete tests (use test-overlap).
---

# test-lens

`test-lens` (nervous-bus `adapters/test-lens/`) reads syntax trees and recorded test times. Only `together` runs tests.
JSON on stdout. The first call in a repo parses it (up to 20 s for 4,000 tests), later ones take 1 to 5 s.

| Goal | Command |
|---|---|
| Tests for my change | `test-lens pick`, then run the lines under `run` |
| A wider or narrower set | `--depth 1` tests that name the changed code, `--depth 3` through two others. `tests_within_steps` shows the count for each depth |
| Are these lanes good together? | `test-lens together LANE LANE… --full "<gate>"` (branches, in the order they should land) |
| What tests this function or file? | `test-lens map <name or path>` |
| Where does the test time go? | `test-lens top` |

## Who runs what

- **A lane** runs `test-lens pick` and those commands while it works, plus one plain opening of the product when a
  person will see the change. It lists `for_the_full_run` in its report: changed files that no test maps to.
- **The lead** waits until two or more lanes are ready and runs `test-lens together` once, in the background when the
  suite takes minutes. It merges them into one tree of its own and runs their picked tests, then the whole suite. That one
  green run counts for all of them. Nothing lands by itself: push `head` from `tree` to the trunk after `ok: true`.
- **A lane that clashes** is under `left_out` with the files and the lane it clashes with. The others are judged without it.
- **A red test** is under `red` with `whose`: send it only to that lane. `red_on_the_trunk_too` belongs to the trunk, not to a lane.
- **`flaky`** failed in the crowd and passed by itself on the same tree. No lane caused it: repair the test. Its usual cause is
  a fixed wait of a few seconds on a busy machine.
- **`red_lines_of_no_known_test`** are failures that the map cannot place. Read them in `log` before you call the run good.
- **`not_committed`** counts files that a lane has changed and not committed. The joint run did not see them.
- **A page answers all questions in one opening.** Opening, settling and the first picture of a heavy page take longer than
  most questions. The brief asks for the list of questions first, then one script that answers all of them. The page is
  opened again after the product changed, not for one more look.
- **Shared state** needs isolation, not a turn: own port 0, own temp folder, own database or schema name per test.
  Tests that need one GPU, one phone or one live service belong to the lead's run.

Paste this into a dispatch brief:

> Tests: run `test-lens pick --base <base>` and only the commands under `run`. Do not run the whole suite or the
> repo's gate; the lead runs them once for all lanes (`test-lens together`). Report `for_the_full_run` and any test that
> needed a second try. Before you open a page, write down everything you want to see and measure on it, and let one script
> answer all of it in one opening. Open it again only after the product changed.

## What it cannot see

Names link through imports, so it misses reflection, data files and code that a test starts through a shell. It can
also name a test too many. Python runs can record what each test really executes, which closes most of that gap:
`python3 -m pytest -p bt_testlens` with `PYTHONPATH=<nervous-bus>/adapters/test-lens/pytest-plugin`.
Times come from the `buildtrace` shim. `cargo test -- --quiet` prints no names, so such a run records none.
