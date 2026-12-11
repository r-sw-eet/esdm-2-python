#!/usr/bin/env bash
# Both conformance levels for this repo's targets: C4 (golden replay, scripts/conformance_c4.py) per app, then
# level 2 (load conformance, `esdm-bench conform` from ../esdm-bench) per target and app.
#
#   scripts/conformance-full.sh                    # todo directory search library external-systems
#   scripts/conformance-full.sh library search     # only these apps
#   L2_ONLY=1 scripts/conformance-full.sh library  # skip C4
#
# Exit 0 when both levels pass, 1 when a check fails, 2 when the bench cannot be built.
set -uo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
BENCH="${ESDM_BENCH:-$REPO/../esdm-bench}"
TARGETS=(python-postgres python-esdb)
APPS=("$@")
[ ${#APPS[@]} -gt 0 ] || APPS=(todo directory search library external-systems)
fail=0

if [ -z "${L2_ONLY:-}" ]; then
  for app in "${APPS[@]}"; do python3 scripts/conformance_c4.py "$app" || fail=1; done
fi

# Level 2 knows these apps; the others have C4 only.
l2=()
for app in "${APPS[@]}"; do
  case "$app" in todo|directory|search|library|external-systems) l2+=("$app") ;; esac
done
if [ ${#l2[@]} -gt 0 ]; then
  [ -x "$BENCH/target/release/esdm-bench" ] || (cd "$BENCH" && cargo build --release) || exit 2
  for t in "${TARGETS[@]}"; do
    (cd "$BENCH" && ./target/release/esdm-bench conform --target "$t" --app "$(IFS=,; echo "${l2[*]}")") || fail=1
  done
fi
exit $fail
