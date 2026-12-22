#!/bin/sh
# triage.py 回归自检：ms 单位、per-rep 分母、status 缺失。
# 用法：sh references/triage-selftest.sh
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp -d /tmp/triage-selftest.XXXXXX)
trap 'rm -rf "$tmp"' EXIT

fail=0
check() {
  if ! printf '%s' "$2" | grep -q -- "$1"; then
    echo "FAIL: $3" >&2
    fail=1
  fi
}

# 1) start/end 为 ms：--start-end-unit ms 后 makespan 应为 3.00s
cat > "$tmp/ms.csv" <<'EOF'
case,rep,pass,command,status,start,end,elapsed_ms
A,0,0,"x",ok,0,2000,2000
A,0,0,"y",ok,2000,3000,1000
EOF
out=$(python3 triage.py --timings "$tmp/ms.csv" --case-status passed \
        --start-end-unit ms 10)
check 'makespan_mean=3.00s' "$out" "ms start/end"

# 2) 某命令在部分 rep 缺失：分母应为 per-rep 总时间均值 2.5s
cat > "$tmp/partial.csv" <<'EOF'
case,rep,pass,command,status,elapsed
A,0,0,"a",ok,1
A,0,0,"b",ok,2
A,1,0,"a",ok,2
EOF
out=$(python3 triage.py --timings "$tmp/partial.csv" --case-status passed 10 2>/dev/null)
check 'group=60.0%' "$out" "per-rep total a"
check 'group=80.0%' "$out" "per-rep total b"

# 3) status 缺失：warn 并跳过；全部缺失则 no ok rows
cat > "$tmp/nostatus.csv" <<'EOF'
case,rep,pass,command,elapsed
A,0,0,"x",1
EOF
if python3 triage.py --timings "$tmp/nostatus.csv" >/dev/null 2>"$tmp/err"; then
  echo "FAIL: missing status should exit nonzero" >&2
  fail=1
fi
if ! grep -q 'row status missing' "$tmp/err"; then
  echo "FAIL: missing status warning" >&2
  fail=1
fi

# 4) 全 0 elapsed：不能 ZeroDivisionError；group=N/A
cat > "$tmp/zero.csv" <<'EOF'
case,rep,pass,command,status,elapsed
A,0,0,"a",ok,0
A,0,0,"b",ok,0
EOF
out=$(python3 triage.py --timings "$tmp/zero.csv" --case-status passed 2>&1)
check 'group=N/A' "$out" "zero elapsed"

# 5) start_ms/end_ms 自动换算
cat > "$tmp/startms.csv" <<'EOF'
case,rep,pass,command,status,start_ms,end_ms,elapsed_ms
A,0,0,"x",ok,0,2000,2000
A,0,0,"y",ok,2000,3000,1000
EOF
out=$(python3 triage.py --timings "$tmp/startms.csv" --case-status passed 10)
check 'makespan_mean=3.00s' "$out" "start_ms/end_ms"

# 6) 多 case --global 与 --summary per-case status
cat > "$tmp/multi.csv" <<'EOF'
case,rep,pass,command,status,elapsed
A,0,0,"x",ok,1
B,0,0,"y",ok,2
EOF
out=$(python3 triage.py --timings "$tmp/multi.csv" --case-status passed --global)
check 'global (unweighted across cases)' "$out" "global summary"
cat > "$tmp/summary.json" <<'EOF'
{"status": "passed", "cases": {"A": {"status": "failed"}, "B": "passed"}}
EOF
out=$(python3 triage.py --timings "$tmp/multi.csv" --summary "$tmp/summary.json" 2>&1)
check 'WARN: case A status=' "$out" "summary per-case status"

# 7) 非法 --start-end-unit 与全坏行 + --skip-bad-rows 必须失败
if python3 triage.py --timings "$tmp/zero.csv" --start-end-unit nope >/dev/null 2>&1; then
  echo "FAIL: invalid --start-end-unit should exit nonzero" >&2
  fail=1
fi
cat > "$tmp/bad.csv" <<'EOF'
case,rep,pass,command,status,elapsed
A,0,0,"a",ok,abc
A,0,0,"b",ok,def
EOF
if python3 triage.py --timings "$tmp/bad.csv" --case-status passed \
    --skip-bad-rows >/dev/null 2>&1; then
  echo "FAIL: all-bad rows should exit nonzero" >&2
  fail=1
fi

if [ "$fail" -ne 0 ]; then
  exit 1
fi
echo "selftest ok"

