#!/usr/bin/env python3
"""Triage timings for sandbox image optimization (original/replay).

Usage:
    python3 triage.py [E2E_S] [--timings PATH]
                    [--case-status STATUS | --summary SUMMARY_JSON]
                    [--group-by command|tool|both] [--case CASE]
                    [--e2e CASE=SECONDS ...] [--top N] [--global]
                    [--start-end-unit s|ms]
                    [--skip-bad-rows] [--allow-unknown-status]

`start`/`end` are seconds by default; `start_ms`/`end_ms` are always
recognized. Use `--start-end-unit ms` when a harness writes ms into
`start`/`end`.

Reads timings.csv (or --timings PATH). Multi-case default prints per-case top
commands; --global adds the unweighted cross-case summary. See ../SKILL.md
and measurement.md for field definitions and reporting rules.

--summary JSON: {"status": "passed",
                 "cases": {"c1": "passed", "c2": {"status": "failed"}}}
`cases` values may be a scalar status or an object with `status`; null falls
back to the top-level status.

`signature()` is heuristic: `bash -c`, heredoc and complex pipes may merge or
split commands; use `--group-by tool` if the grouping looks wrong.
"""
import collections, csv, json, os, re, shlex, sys

TIME_FIELDS = ("elapsed", "elapsed_s", "elapsed_ms",
               "duration", "duration_ms", "tool_ms")
FAIL = {"fail", "failed", "failure", "error", "timeout", "killed",
        "false", "no", "cancelled", "canceled", "aborted",
        "partial", "incomplete", "invalid", "oom", "segfault"}
SKIP = {"skipped", "not_run"}
OK = {"ok", "passed", "pass", "success", "true", "completed"}


def seconds(row):
    for key in TIME_FIELDS:
        val = row.get(key)
        if val not in (None, ""):
            val = float(val)
            return val / 1000.0 if key.endswith("_ms") else val
    raise ValueError("no time field: " + ",".join(TIME_FIELDS))


def start_end_seconds(row, name, unit="s"):
    ms = row.get(name + "_ms")
    if ms not in (None, ""):
        return float(ms) / 1000.0
    val = row.get(name)
    if val in (None, ""):
        return None
    return float(val) / (1000.0 if unit == "ms" else 1.0)


def pop_arg(args, name):
    if name in args:
        i = args.index(name)
        if i + 1 >= len(args):
            raise SystemExit(f"{name} requires a value")
        val = args[i + 1]
        del args[i:i + 2]
        return val
    return None


args = sys.argv[1:]
if "-h" in args or "--help" in args:
    print(__doc__.strip())
    raise SystemExit(0)
timings_path = pop_arg(args, "--timings") or "timings.csv"
case_status = pop_arg(args, "--case-status")
summary_path = pop_arg(args, "--summary")
group_by = pop_arg(args, "--group-by") or "command"
case_filter = pop_arg(args, "--case")
start_end_unit = pop_arg(args, "--start-end-unit") or "s"
if start_end_unit not in ("s", "ms"):
    raise SystemExit("--start-end-unit must be s|ms")
top_raw = pop_arg(args, "--top")
try:
    top_n = int(top_raw or 10)
except ValueError:
    raise SystemExit(f"--top must be an integer, got {top_raw!r}")
if top_n < 1:
    raise SystemExit("--top must be >= 1")
if group_by not in ("command", "tool", "both"):
    raise SystemExit("--group-by must be command|tool|both")
if not os.path.isfile(timings_path):
    raise SystemExit(f"timings file not found: {timings_path}")

case_status_map = {}
if summary_path:
    try:
        with open(summary_path, encoding="utf-8") as f:
            summary = json.load(f)
    except OSError as e:
        raise SystemExit(f"--summary: {e}")
    except json.JSONDecodeError as e:
        raise SystemExit(f"--summary: invalid JSON: {e}")
    case_status = summary.get("status", case_status)
    cases = summary.get("cases") or {}
    if isinstance(cases, dict):
        for k, v in cases.items():
            case_status_map[str(k)] = v
    else:
        print("WARN: --summary cases must be an object; ignored", file=sys.stderr)
case_status = None if case_status is None else str(case_status)
if case_status and case_status.strip().lower() in FAIL:
    raise SystemExit("case status is failed/partial/invalid; exclude this case")
for c, v in case_status_map.items():
    sv = v.get("status") if isinstance(v, dict) else v
    if sv is not None and str(sv).strip().lower() in FAIL:
        print(f"WARN: case {c} status={sv!r}; excluded", file=sys.stderr)

e2e = None
e2e_map = {}
if args and not args[0].startswith("-"):
    try:
        e2e = float(args[0])
    except ValueError:
        raise SystemExit(f"E2E_S must be a number, got {args[0]!r}")
    del args[0]
while "--e2e" in args:
    i = args.index("--e2e")
    if i + 1 >= len(args):
        raise SystemExit("--e2e requires CASE=SECONDS")
    item = args[i + 1]
    del args[i:i + 2]
    if "=" not in item:
        raise SystemExit(f"--e2e must be CASE=SECONDS, got {item!r}")
    c, s = item.rsplit("=", 1)          # case 名可以含 =
    try:
        e2e_map[c] = float(s)
    except ValueError:
        raise SystemExit(f"--e2e seconds must be a number, got {s!r}")
skip_bad = "--skip-bad-rows" in args
if skip_bad:
    args.remove("--skip-bad-rows")
allow_unknown = "--allow-unknown-status" in args
if allow_unknown:
    args.remove("--allow-unknown-status")
show_global = "--global" in args
if show_global:
    args.remove("--global")
if args:
    raise SystemExit(f"unknown args: {' '.join(args)}")


def case_status_for(case):
    val = case_status_map.get(case)
    if isinstance(val, dict):
        val = val.get("status")
    if val is None:
        val = case_status
    return None if val is None else str(val)


warned = set()


def status_ok(r):
    cs = case_status_for(r.get("case", "all"))
    if cs is not None and cs.strip().lower() in FAIL:
        return False
    status = (r.get("status") or "").strip().lower()
    if not status:
        if cs is None:
            if "missing" not in warned:
                print("WARN: row status missing; excluded "
                      "(pass --case-status/--summary)", file=sys.stderr)
                warned.add("missing")
            return False
        status = cs.strip().lower()
    try:
        num = float(status)
        numeric = True
    except ValueError:
        numeric = False
    if status.startswith("rc=") and status[3:].lstrip("-").isdigit():
        numeric, num = True, float(status[3:])
    if (numeric and num != 0) or status in FAIL or status in SKIP:
        return False
    if status and not numeric and status not in OK:
        if not allow_unknown:
            if status not in warned:
                print(f"WARN: unknown status={status!r}; excluded", file=sys.stderr)
                warned.add(status)
            return False
        if status not in warned:
            print(f"WARN: unknown status={status!r}; included by flag", file=sys.stderr)
            warned.add(status)
    return True


with open(timings_path, newline="", encoding="utf-8") as f:
    rows = list(csv.DictReader(f))
ok = [r for r in rows if status_ok(r)
      and str(r.get("verified", "")).strip().lower() not in ("false", "0", "no")
      and (case_filter is None or r.get("case", "all") == case_filter)]
if not ok:
    raise SystemExit("no ok rows")


def signature(row):
    cmd = (row.get("command") or "").strip()
    if not cmd:
        return row.get("tool") or row.get("name") or f"ordinal:{row.get('ordinal', '?')}"
    while True:                       # 跳过 cd ... && / env / sudo / timeout
        m = re.match(r"^\s*cd\s+[^&]+\s*&&\s*", cmd)
        if m:
            cmd = cmd[m.end():]; continue
        break
    try:
        parts = shlex.split(cmd)
    except ValueError:
        parts = cmd.split()
    while parts:
        if parts[0] == "env":
            parts = parts[1:]; continue
        if re.match(r"^[A-Za-z_]\w*=", parts[0]):
            parts = parts[1:]; continue
        if parts[0] == "sudo":
            parts = parts[1:]
            while parts and parts[0].startswith("-"):
                if parts[0] in ("-u", "-g") and len(parts) > 1:
                    parts = parts[2:]
                else:
                    parts = parts[1:]
            continue
        if parts[0] == "timeout":
            parts = parts[1:]
            while parts and parts[0].startswith("-"):
                if parts[0] in ("-s", "-k") and len(parts) > 1:
                    parts = parts[2:]
                else:
                    parts = parts[1:]
            if parts and re.match(r"^\d", parts[0]):
                parts = parts[1:]
            continue
        break
    if not parts:
        return "?"
    exe = os.path.basename(parts[0])
    if re.match(r"^python[\d.]*$", exe) and "-m" in parts:
        i = parts.index("-m")
        return f"python -m {parts[i + 1]}" if i + 1 < len(parts) else "python -m"
    if exe in {"npm", "yarn", "pnpm"} and "run" in parts:
        i = parts.index("run")
        return f"{exe} run {parts[i + 1]}" if i + 1 < len(parts) else f"{exe} run"
    if exe == "node" and "-e" in parts:
        i = parts.index("-e")
        code = parts[i + 1] if i + 1 < len(parts) else ""
        return "node -e " + re.sub(r"\d+", "#", code[:40])
    sig = [exe]
    for p in parts[1:]:
        if not p.startswith("-"):
            sig.append(p); break
    return re.sub(r"\d+", "#", " ".join(sig))


def group_key(row):
    if group_by == "tool":
        return row.get("tool") or row.get("name") or "unknown"
    if group_by == "both":
        return f"{row.get('tool') or '?'} :: {signature(row)}"
    return signature(row)


groups = collections.defaultdict(list)
for r in ok:
    groups[(r.get("case", "all"), r.get("rep", "0"),
            r.get("pass", "0"))].append(r)
case_names = sorted({k[0] for k in groups})
bad_rows = [0]


def summarize(group_list, e2e_val, check_partial=True):
    cmd_totals = collections.defaultdict(list)
    cmd_reps = collections.defaultdict(set)
    group_totals = []
    makespans = []
    max_cmd = 0
    valid = 0
    for rs in group_list:
        sums = collections.Counter()
        starts, ends = [], []
        rep = ((rs[0].get("case", "all"), rs[0].get("rep", "0"),
                rs[0].get("pass", "0")) if rs else ("all", "0", "0"))
        for r in rs:
            try:
                sums[group_key(r)] += seconds(r)
                valid += 1
            except (TypeError, ValueError):
                if not skip_bad:
                    raise
                bad_rows[0] += 1
                continue
            try:
                s = start_end_seconds(r, "start", start_end_unit)
                e = start_end_seconds(r, "end", start_end_unit)
                if s is not None and e is not None:
                    starts.append(s)
                    ends.append(e)
            except (TypeError, ValueError):
                pass
        for name, s in sums.items():
            cmd_totals[name].append(s)
            cmd_reps[name].add(rep)
        group_totals.append(sum(sums.values()))
        max_cmd = max(max_cmd, max(sums.values(), default=0))
        if starts and ends:
            makespans.append(max(ends) - min(starts))
    means = {name: sum(v) / len(v) for name, v in cmd_totals.items()}
    total = (sum(group_totals) / len(group_totals)) if group_totals else 0.0
    reps = {rep for reps in cmd_reps.values() for rep in reps}
    missing = {name: sorted(reps - rs) for name, rs in cmd_reps.items()
               if reps - rs}
    if check_partial and missing and total > 0:
        detail = "; ".join(f"{name} missing {m}"
                           for name, m in sorted(missing.items()))
        print("WARN: partial commands (group% may not sum to 100%): "
              + detail, file=sys.stderr)
    mk = sum(makespans) / len(makespans) if makespans else None
    if mk is not None and max_cmd > 0 and mk < max_cmd:
        if "makespan_small" not in warned:
            print("WARN: makespan < max command time; start/end may be incomplete",
                  file=sys.stderr)
            warned.add("makespan_small")
    if mk is not None and total > 0 and mk > total * 10:
        if "makespan_unit" not in warned:
            print("WARN: makespan >> command total; check start/end units "
                  "(--start-end-unit ms)", file=sys.stderr)
            warned.add("makespan_unit")
    return means, total, mk, e2e_val, valid


def print_summary(title, means, total, mk, e2e_val, top):
    if title:
        print(title)
    for name, s in sorted(means.items(), key=lambda kv: -kv[1])[:top]:
        pct = f"{s / total * 100:.1f}%" if total else "N/A"
        sum_e2e = f"{s / e2e_val * 100:.1f}%" if e2e_val else "N/A"
        mk_e2e = f"{mk / e2e_val * 100:.1f}%" if (e2e_val and mk) else "N/A"
        print(f"{s:.2f}s\tgroup={pct}\tsum/e2e={sum_e2e}\t"
              f"group_makespan/e2e={mk_e2e}\t{name}")
    if mk is not None:
        print(f"makespan_mean={mk:.2f}s")


per_case_top = min(5, top_n)
empty_cases = 0
for case in case_names:
    group_list = [rs for (c, _rep, _pass), rs in groups.items() if c == case]
    case_e2e = e2e_map.get(case)
    if case_e2e is None and len(case_names) == 1:
        case_e2e = e2e
    means, total, mk, e2e_val, valid = summarize(group_list, case_e2e)
    if not valid:
        print(f"WARN: case {case} has no valid rows", file=sys.stderr)
        empty_cases += 1
        continue
    print_summary(f"== case {case}", means, total, mk, e2e_val, per_case_top)

if show_global and len(case_names) > 1:
    means, total, mk, e2e_val, valid = summarize(list(groups.values()), None,
                                                 check_partial=False)
    if valid:
        print_summary("== global (unweighted across cases)",
                      means, total, mk, e2e_val, top_n)
    else:
        print("WARN: global has no valid rows", file=sys.stderr)
if bad_rows[0]:
    print(f"WARN: {bad_rows[0]} bad rows skipped", file=sys.stderr)
if empty_cases == len(case_names):
    raise SystemExit("no ok rows")

