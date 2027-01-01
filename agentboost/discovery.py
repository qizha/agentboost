"""Offline, model-free qualification for new literal Bash commands.

Only a trusted launcher may call this on a disposable copy of a repeatable job.
The launcher owns execution, isolation, environment, resource limits and scoring.
Never execute help text. No job command runs here without an explicit evaluator.
"""
import hashlib
import math
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns

from .bash import _PARALLEL_OPTION, _parse
from .parallel import _digest, _limits, _FIXED, _OPAQUE
from .tool_policy import _matches_executable

_HEX = re.compile(r"[0-9a-f]{64}")
_PLACEHOLDER = r"(?:[A-Z][A-Z0-9_-]*|numprocesses|#[0-9]*|<\w+>|\d+)"
_HEADER = re.compile(r"^\s*(?:-[a-zA-Z](?:\s+\[?[a-zA-Z]+\]?)?[, ]+)?"
                     r"(?P<opt>--[a-z][a-z-]+|-[jPT])"
                     r"(?:\[?=|[ \t]+\[?|(?<=-[jPT]))" + _PLACEHOLDER + r"\]?(?=[, \t]|$)")
_RISK = re.compile(r"\b(?:per[- ](?:thread|worker|process|job)|(?:each|every) "
                   r"(?:thread|worker|process|job)|unlimited by default)\b", re.I)
_CONFLICT = re.compile(r"^(?:--(?:numprocesses|processes|parallel|jobs|threads|workers|max-procs|"
                       r"num-threads|single-thread|jobserver[^=]*)(?:=|$)|-[a-zA-Z]*[jnPT]\d*$)")


def discover_option(text):
    """Parse option declarations, not examples, filenames or narrative suggestions."""
    if not isinstance(text, str) or len(text) > 65536 or "\0" in text:
        return None, "bad_help"
    seen = set()
    for line in text.splitlines():
        if len(line) > 512:
            continue
        match = _HEADER.match(line)
        if match and _PARALLEL_OPTION.fullmatch(match["opt"]):
            if _RISK.search(line):
                return None, "per_worker_risk"
            seen.add(match["opt"])
    if len(seen) != 1:
        return None, "ambiguous_help" if seen else "no_parallel_option"
    return seen.pop(), None


@dataclass(frozen=True)
class Trial:
    """Measurements from the independent evaluator, never the tool's own success claim."""
    exit_code: int
    passed: bool
    completed: tuple       # one ID per actually completed work item, including duplicates
    result_sha256: str     # canonical deliverables chosen by the original evaluator
    wall_s: float
    cpu_s: float           # child + descendants, after reaping
    active_workers: int    # peak concurrent workers observed by the evaluator


def qualify(argv, *, cwd, sha256, scope_sha256, items, budget, guest,
            help_reader, evaluate, isolated=False, cache=None, cache_only=False):
    """Return (rule or None, audit). The caller supplies bounded callbacks, no agent input.

    scope_sha256 pins the immutable data, dependencies, environment, scorer and
    evaluation contract. Cache is an optional private launcher-owned mapping.
    Never take it, the binary digest or the isolation assertion from a tool request.
    """
    start = perf_counter_ns()
    audit = dict(model_calls=0, cache_hit=False, trials=0)

    def finish(reason, rule=None):
        audit.update(reason=reason, elapsed_ns=perf_counter_ns() - start)
        return rule, audit

    if isolated is not True or not isinstance(scope_sha256, str) or not _HEX.fullmatch(scope_sha256):
        return finish("requires_isolated_snapshot")
    if (not isinstance(argv, (tuple, list)) or not argv
            or not all(isinstance(x, str) and x and "\x00" not in x for x in argv)):
        return finish("unsupported_command")
    argv = tuple(argv)
    command = shlex.join(argv)
    parsed = _parse(command) if len(command) <= 16384 else None
    if (not parsed or parsed[0] or parsed[4] or (parsed[1], *parsed[3]) != argv
            or Path(argv[0]).name in _OPAQUE or not Path(argv[0]).is_absolute()
            or str(Path(argv[0]).resolve()) != argv[0]
            or not Path(cwd).is_absolute() or str(Path(cwd).resolve()) != str(cwd)):
        return finish("unsupported_command")
    if any(a.startswith("@") or a in ("-c", "-lc", "--", "--help", "--version")
           or _FIXED.search(a) or _CONFLICT.match(a) for a in argv[1:]):
        return finish("fixed_or_ambiguous_options")
    if not _matches_executable(argv[0], sha256):
        return finish("executable_mismatch")
    if (not isinstance(items, (list, tuple)) or not all(isinstance(x, str) and x for x in items)
            or len(set(items)) != len(items) or len(items) < 2):
        return finish("unproven_work")
    if not isinstance(budget, dict) or any(
            type(budget.get(k)) is not int or budget[k] < minimum for k, minimum in
            (("max_workers", 2), ("worker_bytes", 1), ("reserve_bytes", 0))):
        return finish("bad_budget")
    policy = dict(max_workers=min(64, budget["max_workers"]), worker_bytes=budget["worker_bytes"],
                  reserve_bytes=budget["reserve_bytes"], work_units=len(items))
    limits, reason = _limits(policy, guest)
    if reason:
        return finish(reason)
    n = policy["max_workers"] = min(limits.values())
    expected = sorted(items)
    key = _digest(["discovery-v1", sha256, scope_sha256, str(cwd), argv, expected, policy])
    if cache is not None and key in cache:
        audit["cache_hit"] = True
        reason, rule = cache[key]
        return finish(reason, dict(rule) if rule else None)

    if cache_only:
        return finish('cache_miss')

    def remember(reason, rule=None):
        if cache is not None:
            cache[key] = (reason, dict(rule) if rule else None)
        return finish(reason, rule)

    # An isolated interpreter invocation identifies the module or script, not
    # the parallelism flag. All other supported executables take a leading option.
    slot = 1
    if argv[1:2] == ("-I",):
        slot = 4 if argv[2:3] == ("-m",) else 3
        if len(argv) < slot or argv[slot-1].startswith("-"):
            return finish("unsupported_command")
    elif "-m" in argv[1:] and Path(argv[0]).name.startswith("python"):
        return finish("unsupported_command")
    try:
        text = help_reader((*argv[:slot], "--help"))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return finish("help_unavailable")
    option, reason = discover_option(text)
    audit["discovery_ns"] = perf_counter_ns() - start
    if reason:
        return remember(reason)
    token = option + ("=" if option.startswith("--") else "") + str(n)
    candidate = (*argv[:slot], token, *argv[slot:])
    audit.update(option=option, workers=n, help_sha256=hashlib.sha256(text.encode()).hexdigest())
    evidence = []
    for accelerated in (False, True, True, False):
        audit["trials"] += 1
        try:
            row = evaluate(candidate if accelerated else argv)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return finish("trial_failed")
        if (not isinstance(row, Trial) or row.exit_code != 0 or row.passed is not True
                or not isinstance(row.result_sha256, str) or not _HEX.fullmatch(row.result_sha256)
                or type(row.active_workers) is not int or row.active_workers < 1
                or not all(type(x) in (float, int) and math.isfinite(x) and x > 0
                           for x in (row.wall_s, row.cpu_s))):
            return finish("trial_failed")
        if (not isinstance(row.completed, (list, tuple))
                or not all(isinstance(i, str) for i in row.completed)
                or sorted(row.completed) != expected):
            return finish("work_mismatch")
        if evidence and row.result_sha256 != evidence[0][1]:
            return finish("result_mismatch")
        cores = row.cpu_s / row.wall_s
        if not accelerated and (cores > 1.15 or row.active_workers > 1):
            return remember("already_parallel")
        if accelerated and (cores < 1.25 or row.active_workers < 2):
            return remember("no_multicore_evidence")
        if row.active_workers > n:
            return finish("excess_workers")
        evidence.append((accelerated, row.result_sha256, row.wall_s, row.cpu_s, row.active_workers))
    if any(evidence[b][2] >= .95 * evidence[a][2] for a, b in ((0, 1), (3, 2))):
        return remember("no_repeatable_gain")
    if not _matches_executable(argv[0], sha256):
        return finish("executable_mismatch")
    rule = dict(policy, kind="verified_parallel", bash=True, immutable_inputs=True,
                option=option, insert_at=slot, sha256=sha256, cwd=str(cwd),
                argv_sha256=_digest(argv), command_sha256=hashlib.sha256(command.encode()).hexdigest(),
                help_sha256=audit["help_sha256"], scope_sha256=scope_sha256,
                proof_sha256=_digest([key, candidate, audit["help_sha256"], evidence]))
    return remember("verified_parallelism", rule)


def inventory(argv, rule, *, scope_sha256):
    """Bind only to the matching, trusted immutable job at launch."""
    if (not rule or rule.get("scope_sha256") != scope_sha256
            or rule.get("argv_sha256") != _digest(tuple(argv))):
        return {}
    return {argv[0]: dict(rule)}
