---
name: test-overlap
description: Finds redundant tests by evidence: per-test coverage overlap, copied test code, per-test cost, and a mutation kill matrix that shows which tests catch a bug no other test catches. Works on Go, Rust, Python, and any runner that writes lcov. Use when a gate is slow and you suspect tests re-test the same paths, when reviewing a lane that added tests, or as a gate step that warns when a new test adds no unique coverage. Don't use it to delete tests on its own say-so. A coverage candidate is only a hypothesis until `mutate` confirms it.
---

# test-overlap

```bash
test-overlap cover --work W --out W/cov.json [selectors]   # Go packages, cargo -p names, or pytest paths
test-overlap overlap W/cov.json [more cov.json] [--mutation W/mut.json]
test-overlap dry                                            # copied test code, grouped
test-overlap mutate --cov W/cov.json FILE.go                # kill matrix, slow: two or three hot files only
test-overlap check --base origin/main --work W              # gate step: warn on new tests with no unique coverage
test-overlap cost go-test.json junit.xml durations.txt      # per-test seconds from existing logs
```

Put `--work` on data2 (`/home/eric/data2/orca/<project>/_evidence/<date>/<lane>/scratch/`),
never in the checkout. Run heavy passes in
`systemd-run --user --scope --slice-inherit -p MemorySwapMax=0`.

## Reading the signals

- **`removable_set`** is the greedy set you could drop and keep every covered line. Its
  `share_of_seconds` is the coverage-level upper bound on savings.
- **`dominated_by`** names one test that covers everything this one does. `identical: true` means
  the same lines exactly. Same lines do not prove the same assertions: a symlink input and a plain
  path can run the same Go blocks and test different behaviour.
- **`mutate`** is the decisive signal. A test with zero unique kills over a file, whose kills other
  tests also make, is a removal candidate there. `overlap --mutation` folds the matrix in. It
  reports `confirmed` candidates and `refuted` ones (covered nothing new but killed a mutant
  alone). Its `precision` says how far to trust coverage alone in that repo.
- **`confirmed.by_target`** gives each target file's confirmed seconds with its run's `mutants` and
  `killed`. A test that kills nothing in its target's run counts as confirmed. When that run
  killed only a few mutants, the confirmation is weak: forge's model.py had 4 mutants, 1 killed.
- Pick mutation targets from coverage: the files covered by the most tests per unit.
- A Python cover run is about 2x the plain suite time. Go and Rust run one process per test, and
  a Rust test also pays one `llvm-cov export` (2 to 25 s on a large binary). `--jobs N` runs N at
  once. Per-test seconds then grow with load, so rank savings from a serial run.

## Gate step

Run `check` after the lane's own tests pass, on the packages the lane touched:

```bash
test-overlap check --base origin/main --work "$scratch/to" ./internal/foo/...   # Go
test-overlap check --base origin/main --work "$scratch/to" my-crate             # Rust
test-overlap check --base origin/main --work "$scratch/to" tests/test_foo.py    # Python
```

It exits 0 and lists warnings. `--strict` exits 1 on any warning. A warning means the new test
runs no line the old tests miss. Either it asserts something new (then say so in the commit, or
run `mutate` on the file to prove it), or fold it into the test it duplicates.
