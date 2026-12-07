#!/usr/bin/env bash
# Run the session-mining suites in a fresh container: an unprivileged user with an
# empty home, and a read-only copy of this checkout so nothing is left on the runner.
#
#   tools/ci_reflex_recorder.sh <python image>
#
# redis: recorder.py imports it at module level. jsonschema: the synthesis tests
# validate payloads against schemas/. httpx is left out: the tier2 tests inject a fake.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

docker run --rm -v "$repo:/src:ro" "$1" bash -c '
set -euo pipefail
useradd -m tester
cp -r /src /home/tester/nbus
chown -R tester:tester /home/tester/nbus
exec su tester -c "
  set -euo pipefail
  export PATH=/usr/local/bin:\$PATH
  test \"\$(command -v python)\" = /usr/local/bin/python
  cd /home/tester/nbus
  python -m venv /home/tester/venv
  . /home/tester/venv/bin/activate
  python -m pip install --quiet pytest redis jsonschema
  (cd adapters/reflex-recorder && python -m pytest -q -p no:cacheprovider)
  python -m pytest -q -p no:cacheprovider adapters/transcripts adapters/pattern-watchdog
"
'
