# timings.csv 导出（通用适配器）

> 其他 Agent 用例的 harness 字段不同；按 `measurement.md` §1.1/§1.2 映射。
> 没有逐命令计时先埋点；不要用 case 级汇总硬猜热点。

## 输入约定

- 每个 case 有 `tool_events`：`seq`、`tool`、`args`、`duration_ms`、`success`，
  可选 `start_ms`/`end_ms`。
- 包装层提供 `case`/`rep`/`pass`；`invalid`/`failed` 标 `verified=false`。
- 布尔值接受 `true/false`、`"true"/"false"`、`1/0`、`"yes"/"no"`；未知值报错。

## 导出模板

```python
import csv, os, tempfile

def _bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "ok", "passed", "success"):
        return True
    if text in ("0", "false", "no", "n", "", "none", "null"):
        return False
    raise ValueError(f"unknown boolean: {value!r}")

def _num(value, default=0.0):
    return default if value in (None, "") else float(value)

def export(cases, path="timings.csv"):
    rows = []
    for c in cases:
        case = c.get("case_id") or c.get("name") or "all"
        invalid = _bool(c.get("invalid")) or _bool(c.get("failed"))
        for e in c.get("tool_events", []):
            args = e.get("args") or ""
            command = args if isinstance(args, str) else " ".join(map(str, args))
            row = {
                "schema_version": 1, "case": case,
                "rep": c.get("rep") or 0, "pass": c.get("pass") or 0,
                "cmd_id": e.get("seq"), "ordinal": e.get("seq"),
                "tool": e.get("tool"), "command": command,
                "status": "ok" if _bool(e.get("success")) else "rc=1",
                "verified": "false" if invalid else "true",
                "elapsed": _num(e.get("duration_ms")) / 1000.0,
            }
            if e.get("start_ms") is not None and e.get("end_ms") is not None:
                row["start"] = _num(e.get("start_ms")) / 1000.0
                row["end"] = _num(e.get("end_ms")) / 1000.0
            rows.append(row)
    if not rows:
        raise SystemExit("no tool_events")
    fields = []
    for row in rows:
        for k in row:
            if k not in fields:
                fields.append(k)
    outdir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(outdir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=outdir, prefix=".timings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
```

- `start`/`end` 写秒；若 harness 只有 ms，写 `start_ms`/`end_ms` 或全部转秒。
- 失败/超时/跳过保留 `status`；不要静默丢弃。
- 多 rep/多 pass 必须保留字段；并行写独立文件后原子合并。
- 临时文件建在目标目录，避免跨文件系统 `EXDEV`；写后 `chmod 0644`。
- 没有逐命令 `elapsed`/`status`：先埋点，不要进入 triage。

