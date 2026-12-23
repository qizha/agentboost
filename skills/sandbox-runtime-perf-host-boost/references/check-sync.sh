#!/bin/sh
# Consistency check for sandbox-runtime-perf-host-boost (mirrors tenant-image check-sync.sh).
set -eu
cd "$(dirname "$0")/.."

fail=0
need() {
  if ! grep -q -- "$1" "$2"; then
    echo "MISSING: $1 in $2" >&2
    fail=1
  fi
}

# Protocol version sync
for f in SKILL.md references/protocol.md references/boost_daemon.py references/harness_client.py references/demo_ab.py references/kuasar_ab_bench.py; do
  if ! grep -q '2026-12-23' "$f"; then
    echo "VERSION MISMATCH: $f" >&2
    fail=1
  fi
done

# Required entry references
for term in 'references/protocol.md' 'references/boost_daemon.py' 'references/harness_client.py' 'references/demo_ab.py' 'references/kuasar_ab_bench.py' 'references/boost-selftest.sh' 'references/check-sync.sh'; do
  need "$term" SKILL.md
done

# Required protocol keywords
for f in SKILL.md references/protocol.md; do
  for term in '/prewarm' '/exec' 'compute_hint' 'AGENTBOOST_HOST_URL' 'timings.csv'; do
    need "$term" "$f"
  done
done

# Python syntax check
for py in references/boost_daemon.py references/harness_client.py references/demo_ab.py references/kuasar_ab_bench.py; do
  if ! python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$py"; then
    echo "SYNTAX ERROR: $py" >&2
    fail=1
  fi
done

# Run regression selftest
if ! sh references/boost-selftest.sh >/dev/null; then
  echo "boost selftest failed" >&2
  fail=1
fi

if [ "$fail" -ne 0 ]; then
  exit 1
fi
echo "sync ok"
