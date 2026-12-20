# test-overlap

Finds tests that catch no bug the rest of the suite would miss, in Go, Rust, Python, and any
runner that writes lcov (TypeScript through c8). JSON on stdout. See `SKILL.md` for usage.

- `cover` runs each test alone and records the source lines or blocks it executes. Test code is
  left out: `_test.go`, `test_*.py`, `tests/`, `#[cfg(test)]` blocks, and files that a
  `#[cfg(test)] mod x;` line pulls in. Child processes count: Go builds get `GOFLAGS=-cover` and
  `GOCOVERDIR`, Python children get coverage's `patch = subprocess` plus a `sitecustomize` hook
  that tags them with the parent test's id, and Rust exports every built executable as an object.
- Coverage is not assertion. Two tests can run the same lines and check different behaviour, so
  coverage candidates need `mutate` before anyone deletes a test.
- `overlap` names tests with no unique coverage, tests that one other test covers completely, and
  a greedy removal set. The set drops the slowest test first and keeps every covered unit.
- `mutate` runs `ub-gate mutate` with this tool as its test command. Each mutant runs only the
  tests that cover its line, with no fail-fast, so the report has a full kill matrix.
- `check --base REF` is the gate step: it warns about tests added since REF that add no unique
  coverage.
- Rust builds go to their own target and build dir under `--work`, so the cargo pool shim passes
  them through (hearth#1131: pooled test binaries keep the first worktree's paths).
- Python needs coverage.py 7.10 or newer. When the interpreter lacks it, the first `cover` run
  installs it into `~/.cache/test-overlap/py<ver>/` with uv or pip.
- `mutate` leaves `.metrics/` and `target/mutation-workers/` in the root, as `ub-gate` does. Run it
  in a scratch worktree.
- Tests: `python3 -m unittest discover -s adapters/test-overlap -p 'test_*.py'`.
