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

python3 tools/check_self_hosted_guard.py
python3 -m unittest tools/test_check_self_hosted_guard.py
python3 -m unittest adapters/ci-watch/test_fork_guard.py
python3 tools/check_private_schema_leak.py
python3 -m unittest discover -s adapters/host-load -p 'test_*.py'
python3 -m unittest discover -s adapters/needs-you -p 'test_*.py'
python3 -m unittest discover -s adapters/argshape -p 'test_*.py'
python3 -m unittest discover -s adapters/system-resource -p 'test_*.py'
python3 -m unittest discover -s adapters/gate-receipt -p 'test_*.py'
python3 tools/setup.py test

if [ -z "${GATE_NO_RECEIPT:-}" ]; then
  python3 adapters/gate-receipt/gate_receipt.py write --suite gate --expect-tree "$tree"
fi
