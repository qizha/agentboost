"""Native concurrency for approved, structured tool calls. No command execution here."""
import hashlib
import json
import re
from pathlib import PurePosixPath
from time import perf_counter_ns

_FIXED = re.compile(
    r"(?:^|\s)(?:--(?:(?:num[-_]?)?threads?|workers?|jobs|max-procs|single-thread|"
    r"parallel(?:ism)?)(?:=|\s|$)|-[jTP]|--jobserver-)"
)
_TOOL = re.compile(r"(?:\./|/)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)*")
_OPAQUE = {"sh", "bash", "zsh", "dash", "ksh", "fish", "env", "sudo", "xargs"}


def _digest(argv):
    return hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()


def _eligible(original, approved, insert_at, policy, allowed):
    if isinstance(original, str) or PurePosixPath(original[0]).name in _OPAQUE or any(
            arg in ("-c", "-lc", "-ec", "--command") for arg in original[1:]):
        return "opaque_command"
    if allowed is not True:
        return "not_authorized"
    if not isinstance(approved, (list, tuple)) or original != tuple(approved):
        return "argv_mismatch"
    if type(insert_at) is not int or not 1 <= insert_at <= len(original):
        return "invalid_position"
    if not isinstance(policy, dict) or policy.get("shared_total") is not True:
        return "not_shared_total"
    mode = policy.get("default_parallelism")
    if mode in ("multi", "auto"):
        return "already_parallel"
    if mode != "single":
        return "unknown_default"
    if (policy.get("tool") != original[0] or not _TOOL.fullmatch(original[0])
            or policy.get("instruction_sha256") or policy.get("numeric_block")):
        return "tool_mismatch"
    if policy.get("option") not in ("-j", "-P", "-T", "--threads", "--workers"):
        return "unsupported_option"
    if any(arg == "--" or arg.startswith("@") or _FIXED.search(arg) or "\n" in arg or "\r" in arg
           for arg in original[1:]):
        return "fixed_or_ambiguous_options"
    for key in ("max_workers", "work_units", "worker_bytes", "reserve_bytes"):
        value = policy.get(key)
        if type(value) is not int or value < (0 if key == "reserve_bytes" else 1):
            return "unknown_" + key
    if min(policy["max_workers"], policy["work_units"]) < 2:
        return "no_headroom"
    return None


def _limits(policy, guest):
    try:
        measured = guest() if callable(guest) else guest
    except (OSError, ValueError, RuntimeError):
        return {}, "probe_unavailable"
    if not isinstance(measured, dict):
        return {}, "unknown_capacity"
    affinity = measured.get("affinity")
    quota = measured.get("quota_millis")
    available = measured.get("memory_available_bytes")
    if (type(affinity) is not int or affinity <= 0 or type(quota) is not int
            or quota < -1 or quota == 0):
        return {}, "unknown_capacity"
    if type(available) is not int or available <= 0:
        return {}, "unknown_memory"
    limits = dict(affinity=affinity, tool=policy["max_workers"], work=policy["work_units"],
                  memory=max(0, available - policy["reserve_bytes"]) // policy["worker_bytes"])
    if quota != -1:
        limits["quota"] = quota // 1000
    return limits, "no_headroom" if min(limits.values()) < 2 else None


def dispatch(argv, run, *, enabled, approved_argv=None, insert_at=None, policy=None,
             guest=None, allow_parallel=False):
    """Call run once, including on skips. Never split shell text or retry tool errors."""
    start = perf_counter_ns()
    if isinstance(argv, str):
        original = argv
    elif (isinstance(argv, (list, tuple)) and argv and argv[0]
          and all(isinstance(a, str) and "\0" not in a for a in argv)):
        original = tuple(argv)
    else:
        raise ValueError("expected a command string or structured argv")
    before = _digest(original)
    reason = (_eligible(original, approved_argv, insert_at, policy, allow_parallel)
              if enabled else "disabled")
    limits = {}
    if not reason:
        limits, reason = _limits(policy, guest)
    effective = original
    workers = 0
    if not reason:
        workers = min(limits.values())
        option = policy["option"]
        flag = option + ("=" if option.startswith("--") else "") + str(workers)
        effective = original[:insert_at] + (flag,) + original[insert_at:]
    receipt = dict(version=1, action="skip" if reason else "applied",
                   reason=reason or "shared_total", workers=workers, limits=limits,
                   before_sha256=before, after_sha256=before if reason else _digest(effective),
                   decision_ns=perf_counter_ns() - start)
    return run(effective), receipt
