"""Control independent calls in one task using only completed, useful work."""
from concurrent.futures import ThreadPoolExecutor
import math
import os
from pathlib import Path
from time import monotonic

from .parallel import _limits
from .probe import _controller, sample


# Fractions of a batch interval, not historical averages or latency attribution.
_PRESSURE = {"memory_pressure": .01, "io_pressure": .10, "cpu_throttled": .20}


def sample_guest():
    """Sample locally in the executing guest. PSI is optional on Linux guests."""
    proc = Path("/proc/self")
    ticks = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    result = sample(os.getpid(), ticks)
    group = _controller((proc / "cgroup").read_text(), Path("/sys/fs/cgroup"), "cpu")
    if not group or not group[2]:
        return result
    for name, filename, prefix in (("io_pressure", "io.pressure", "some "),
                                   ("memory_pressure", "memory.pressure", "some "),
                                   ("cpu_throttled", "cpu.stat", "throttled_usec ")):
        try:
            lines = (group[1] / filename).read_text().splitlines()
            for line in lines:
                if line.startswith(prefix):
                    result[name + "_us"] = int(line.split()[-1].split("=")[-1])
                    break
        except (OSError, ValueError):
            continue
    return result


def _read(guest, policy):
    try:
        raw = guest() if callable(guest) else guest
    except (OSError, ValueError, RuntimeError):
        return {}, {}, "probe_unavailable"
    limits, reason = _limits(policy, raw)
    return raw if isinstance(raw, dict) else {}, limits, reason


def _pressure(before, after, elapsed):
    ratios = {}
    flags = []
    for name, threshold in _PRESSURE.items():
        key = name + "_us"
        a, b = before.get(key), after.get(key)
        if type(a) is int and type(b) is int and b >= a >= 0 and elapsed > 0:
            ratios[name] = (b - a) / (elapsed * 1e6)
        if after.get(name) is True or ratios.get(name, 0) >= threshold:
            flags.append(name)
    return flags, ratios


def _cap(limits):
    # With uncertain capacity keep the caller's ordinary single execution.
    return max(1, min(limits.values(), default=1))


def _positive(weight):
    if type(weight) not in (float, int) or not math.isfinite(weight) or weight <= 0:
        raise ValueError("expected positive finite work units")
    return weight


def run_batches(items, run_one, *, guest=sample_guest, max_workers, worker_bytes,
                reserve_bytes, units=None, min_batch_s=.05, enabled=True):
    """Schedule a finite set of independent calls and return results in input order.

    run_one owns subprocess creation, timeout, exit checks and cleanup. An exception
    waits for in-flight siblings, then propagates without retry or further dispatch.
    worker_bytes is an upper estimate for one call, including its child processes.
    Pass units(item) for comparable work (e.g. input bytes instead of file count).
    """
    if (type(max_workers) is not int or max_workers < 1 or type(reserve_bytes) is not int
            or reserve_bytes < 0 or type(enabled) is not bool
            or type(min_batch_s) not in (int, float) or not math.isfinite(min_batch_s)
            or min_batch_s < 0):
        raise ValueError("invalid batch constraints")
    work = tuple(items)
    if not work:
        return [], []
    weights = [_positive(units(item)) for item in work] if units else [1] * len(work)
    policy = dict(work_units=len(work), max_workers=max_workers, worker_bytes=worker_bytes,
                  reserve_bytes=reserve_bytes)
    serial = None
    if not enabled:
        serial = "disabled"
    elif max_workers == 1 or len(work) == 1:
        serial = "single"
    elif type(worker_bytes) is not int or worker_bytes <= 0:
        serial = "unknown_worker_memory"

    results, receipts = [], []
    target, cooldown, trial, partial = 2, 0, None, None
    # The pool only launches independent tool calls. No synthetic warm-up or
    # duplicated partial work. At most one call per worker per wave.
    with ThreadPoolExecutor(max_workers=min(max_workers, len(work))) as pool:
        while len(results) < len(work):
            start = len(results)
            remaining = len(work) - start
            if serial:
                before, limits, constraint = {}, {}, serial
                workers, count = 1, remaining
            else:
                before, limits, constraint = _read(guest, policy)
                workers = min(target, _cap(limits), remaining)
                if any(before.get(k) is True for k in _PRESSURE):
                    workers = 1
                    constraint = "pressure_at_start"
                count = workers
            batch = work[start:start + count]
            sizes = weights[start:start + count]
            amount = sum(sizes)
            then = monotonic()
            if workers == 1:
                results.extend(run_one(item) for item in batch)
            else:
                results.extend(pool.map(run_one, batch))
            elapsed = monotonic() - then
            throughput = amount / elapsed if elapsed > 0 else None
            left = len(work) - len(results)
            after, end_limits, end_reason = ({}, {}, serial) if serial else _read(guest, policy)
            flags, ratios = _pressure(before, after, elapsed)
            budget = min(left, _cap(end_limits))
            next_target, reason = workers, "hold"
            baseline, trial = trial, None
            # Combine short consecutive batches at the same concurrency. Never
            # repeat an item to acquire a long enough throughput measurement.
            sample_seconds, sample_units = elapsed, amount
            typical = amount / count
            if partial and workers == partial[0] and .5 <= typical / partial[1] <= 2:
                sample_seconds += partial[2]
                sample_units += partial[3]
            partial = None
            speed = sample_units / sample_seconds if sample_seconds > 0 else None
            if not left:
                next_target, reason = 0, serial or "complete"
            elif flags:
                next_target, reason = max(1, workers // 2), flags[0]
                cooldown = 2
            elif _cap(end_limits) < workers:
                next_target, reason = _cap(end_limits), end_reason or "capacity_drop"
                cooldown = 1
            elif cooldown:
                cooldown -= 1
                reason = "hold_after_backoff"
            elif max(sizes) > 2 * min(sizes) or (baseline and
                    not .5 <= typical / baseline[2] <= 2):
                reason = "uneven_work"
            elif sample_seconds < min_batch_s or speed is None:
                reason = "short_batch"
                partial = (workers, typical, sample_seconds, sample_units)
                trial = baseline
            elif baseline and workers > baseline[0] and speed < baseline[1] * 1.05:
                next_target, reason = baseline[0], "no_throughput_gain"
                cooldown = 2
            elif workers < budget:
                next_target, reason = min(2 * workers, budget), "try_more"
                trial = (workers, speed, typical)
            target = min(next_target, budget)
            receipts.append(dict(batch=len(receipts) + 1, start=start, count=count,
                                 workers=workers, elapsed_s=elapsed, units=amount,
                                 throughput=throughput, reason=reason, next_workers=target,
                                 sample_s=sample_seconds, sample_throughput=speed,
                                 limits=limits, constraint=constraint, end_limits=end_limits,
                                 pressure=flags, pressure_ratios=ratios))
    return results, receipts
