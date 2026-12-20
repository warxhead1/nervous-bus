#!/usr/bin/env bash
# Run the session-mining suites in a fresh container: an unprivileged user with an
# empty home, and a read-only copy of this checkout so nothing is left on the runner.
#
#   tools/ci_reflex_recorder.sh <python image>
#
# redis: recorder.py imports it at module level. jsonschema: the synthesis tests
# validate payloads against schemas/. httpx is left out: the tier2 tests inject a fake.
#
# The test container installs from a read-only wheel cache, so it downloads nothing and its home
# stays empty. A separate short container fills the cache with `pip download` when it is missing
# a wheel or older than NBUS_WHEEL_MAX_AGE_DAYS (default 7), so new releases still reach CI.
# NBUS_WHEEL_CACHE picks the cache directory (default ~/data2/cache/nbus-wheels, one subdirectory per image).
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image="$1"
deps="pytest redis jsonschema"
cache="${NBUS_WHEEL_CACHE:-$HOME/data2/cache/nbus-wheels}/${image//[^A-Za-z0-9.]/_}"
max_age_days="${NBUS_WHEEL_MAX_AGE_DAYS:-7}"
mkdir -p "$cache"

# The stamp holds the dependency list it was filled for and is touched only after a complete download,
# so a fresh stamp with the same list means every wheel, transitive ones included, is in the cache.
cache_ok() {
  [ "$(cat "$cache/.filled" 2>/dev/null)" = "$deps" ] && [ -n "$(find "$cache/.filled" -mtime "-$max_age_days")" ]
}

# One fill at a time: a push run and a pull request run can start together on the same runner.
(
  flock 9
  if ! cache_ok; then
    docker run --rm --user "$(id -u):$(id -g)" -v "$cache:/wheels" -e HOME=/tmp "$image" \
      python -m pip download --quiet --disable-pip-version-check -d /wheels $deps
    echo "$deps" >"$cache/.filled"
  fi
) 9>"$cache/.lock"

docker run --rm -v "$repo:/src:ro" -v "$cache:/wheels:ro" -e PIP_NO_INDEX=1 -e PIP_FIND_LINKS=/wheels "$image" bash -c '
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
  python -m pip install --quiet '"$deps"'
  (cd adapters/reflex-recorder && python -m pytest -q -p no:cacheprovider)
  python -m pytest -q -p no:cacheprovider adapters/transcripts adapters/pattern-watchdog
"
'
