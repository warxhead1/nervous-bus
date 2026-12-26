#!/usr/bin/env bash
# Local gate: the same commands as the CI jobs that skip on a `gate` receipt
# (runner-guard, no-private-schema-leak, host-load, system-resource), plus the portable suites.
# A fully green run on a clean, committed tree writes the receipt.
#
#   scripts/gate.sh            run the gate, write the receipt on success
#   GATE_NO_RECEIPT=1 ...      run without writing one
# buildtrace records the gate run. The line does nothing when buildtrace is absent or already wraps it.
[ "${BUILDTRACE_GATE:-}" = "$0" ] || ! command -v buildtrace >/dev/null 2>&1 ||
  BUILDTRACE_GATE="$0" exec buildtrace exec --tool gate.sh --verb gate --dir "${0%/*}" -- "$BASH" "$0" "$@"
set -euo pipefail
cd "$(dirname "$0")/.."
tree="$(git rev-parse 'HEAD^{tree}')"

# Every stage owns its temp dirs, so they run side by side; each log prints in stage order and
# any red stage turns the gate red. The suites write 64 MB at most, but in thousands of small databases
# and repositories that each wait for the disk, so they get a folder in RAM.
logs="$(mktemp -d /dev/shm/gate.XXXXXX)"
trap 'rm -rf "$logs"' EXIT
export TMPDIR="$logs"
stages=(
  "python3 tools/check_self_hosted_guard.py"
  "python3 -m unittest tools/test_check_self_hosted_guard.py"
  "python3 -m unittest adapters/ci-watch/test_fork_guard.py"
  "python3 tools/check_private_schema_leak.py"
  "python3 -m unittest discover -s adapters/host-load -p test_*.py"
  "python3 -m unittest discover -s adapters/needs-you -p test_*.py"
  "python3 -m unittest discover -s adapters/argshape -p test_*.py"
  "python3 -m unittest discover -s adapters/system-resource -p test_*.py"
  "python3 -m unittest discover -s adapters/gate-receipt -p test_*.py"
  "python3 -m pytest -q -p no:cacheprovider adapters/grove adapters/lessons adapters/test-lens"
  "python3 tools/setup.py test"
)
pids=()
for i in "${!stages[@]}"; do
  # shellcheck disable=SC2086
  set -f; ${stages[$i]} >"$logs/$i.log" 2>&1 & pids+=($!); set +f
done
red=0
for i in "${!stages[@]}"; do
  rc=0; wait "${pids[$i]}" || rc=$?
  echo "+ ${stages[$i]}"; cat "$logs/$i.log"
  if [ "$rc" -ne 0 ]; then echo "GATE RED: ${stages[$i]} exited $rc" >&2; red=1; fi
done
[ "$red" -eq 0 ] || exit 1

if [ -z "${GATE_NO_RECEIPT:-}" ]; then
  python3 adapters/gate-receipt/gate_receipt.py write --suite gate --expect-tree "$tree"
fi
