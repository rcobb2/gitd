#!/usr/bin/env bash
# Runs the tests: ./test.sh [quick]. Needs blood 0.0.25, git, python3, curl, and age + ssh-keygen for the secret tests.
set -u
cd "$(dirname "$0")"
export BLOOD_TOOLCHAIN_AUTO=1
logs=$(mktemp -d); bin=$logs/gitd; failed=0
step() {
  local name=$1; shift
  local t=$SECONDS
  if "$@" >"$logs/$name.log" 2>&1; then echo "ok    $name ($((SECONDS - t))s)"
  else echo "FAIL  $name: $logs/$name.log"; failed=1; fi
}
step check blood check
step build blood build -o "$bin"
[ $failed = 0 ] || exit 1
step unit blood test
suites="e2e access worker"
[ "${1:-}" = quick ] || suites="$suites swarm swarm_run server publish secret sync sync_faults shadow"
for s in $suites; do step "$s" python3 -I "tests/$s.py" "$bin"; done
if [ "${1:-}" != quick ]; then step sync_model python3 -I tests/sync_model.py "$bin" --seed 1 --rounds 3 --ops 12; fi
if [ $failed = 0 ]; then rm -rf "$logs"; echo "all passed"; fi
exit $failed
