#!/usr/bin/env bash
# Runs the tests against real stores it starts itself: the core tier, with --full both tiers.
# Other arguments go to pytest, such as a file or -k "<part of a test name>".
set -euo pipefail
cd "$(dirname "$0")/.."

python="${PYTHON:-python3}"
export ESDM_EXTENSIONS="$(scripts/spec-pin.sh)"
args=()
for arg in "$@"; do
    if [ "$arg" = --full ]; then export ESDM_TEST_TIER=full; else args+=("$arg"); fi
done

if [ -z "${ESDM2PYTHON_TEST_PG:-}" ]; then
    trap 'scripts/stores.sh down' EXIT
    eval "$(scripts/stores.sh up)"
fi
"$python" -m pytest "${args[@]}"
