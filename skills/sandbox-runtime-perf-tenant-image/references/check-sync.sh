#!/bin/sh
# 检查 skill 多文件的一致性：版本号、关键字段、多用例清单、triage 参数、归档引用。
# 用法：sh references/check-sync.sh
set -eu
cd "$(dirname "$0")/.."

fail=0
need() {
  if ! grep -q -- "$1" "$2"; then
    echo "MISSING: $1 in $2" >&2
    fail=1
  fi
}

# 协议版本必须一致
for f in SKILL.md references/measurement.md references/kunpeng-tuning.md; do
  if ! grep -q '2026-12-22' "$f"; then
    echo "VERSION MISMATCH: $f" >&2
    fail=1
  fi
done

# 关键字段/口径必须同时出现在入口与测量协议
for f in SKILL.md references/measurement.md; do
  for term in image_kind exec_overhead_s entry_s CACHE_VERSION LD_PRELOAD; do
    need "$term" "$f"
  done
done
need '--start-end-unit' references/measurement.md

# 入口必须引用导出适配器和 triage 自检
for term in 'timings-export.md' 'triage-selftest.sh'; do
  need "$term" SKILL.md
done

# 多用例组合清单必须一致（SKILL.md §8.1 与 runbook 第 9 步）
for f in SKILL.md references/runbook.md; do
  for term in 'locale/线程/GC' '参考产物'; do
    need "$term" "$f"
  done
done

# runbook 必须覆盖 triage 新参数和导出适配器
for term in '--global' '--timings' '--e2e' '--start-end-unit' 'timings-export.md'; do
  need "$term" references/runbook.md
done

# timings 导出适配器必须保留关键字段
for term in 'timings.csv' 'start_ms' 'elapsed'; do
  need "$term" references/timings-export.md
done

# demos 必须保留 PGO 清理、golden 归一化和构建流水线
for term in 'rm -rf /tmp/pgo' 'byte_diff_ratio' 'docker export' 'mkfs.erofs' '回滚'; do
  need "$term" references/demos.md
done

# triage.py 语法与关键参数
if ! python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' \
    references/triage.py; then
  echo "triage.py syntax error" >&2
  fail=1
fi
for term in '--timings' '--global' '--e2e' '--help' '--start-end-unit'; do
  need "$term" references/triage.py
done

# triage 回归自检（ms 单位 / per-rep 分母 / status 缺失）
if ! sh references/triage-selftest.sh >/dev/null; then
  echo "triage selftest failed" >&2
  fail=1
fi

# 不允许依赖归档目录
if grep -R '\.\./archive' SKILL.md references >/dev/null 2>&1; then
  echo "ARCHIVE REFERENCE FOUND" >&2
  fail=1
fi

if [ "$fail" -ne 0 ]; then
  exit 1
fi
echo "sync ok"

