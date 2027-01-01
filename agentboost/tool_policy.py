"""First-use decisions from a trusted guest tool inventory, never a case ID.

The caller owns execution authorization, immutable binaries, cwd, environment
and output checks. A skip preserves the original invocation, it is not a denial.
"""
import hashlib
import os
import re
import stat
from pathlib import Path
from time import perf_counter_ns

from .parallel import _digest, _limits, dispatch


_VERSIONS = {
    "sysbench": re.compile(r"1\.0\.[0-9]+"),
    "xz": re.compile(r"5\.[24]\.[0-9]+"),
    "zstd": re.compile(r"1\.5\.[0-9]+"),
}
_ENV_OPTIONS = {"xz": ("XZ_OPT", "XZ_DEFAULTS"),
                "zstd": ("ZSTD_NBTHREADS", "ZSTD_CLEVEL")}
_THREADS = re.compile(r"^(?:-T|--(?:threads?|num-threads|single-thread|workers)(?:=|$))")


def _matches_executable(path, expected):
    if not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected):
        return False
    try:
        if not stat.S_ISREG(os.stat(path).st_mode) or not os.access(path, os.X_OK):
            return False
        digest = hashlib.sha256()
        with open(path, "rb") as binary:
            for chunk in iter(lambda: binary.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest() == expected
    except OSError:
        return False


def _cpu(args, rule):
    # A time limit may stop a slower run before the same event count.
    # Only match the ordered positional pair. Validated options may precede,
    # separate or follow those words. Never reorder the caller's argv.
    if len(args) < 4 or [a for a in args if not a.startswith("--")] != ["cpu", "run"]:
        return 0, "unsupported_command"
    fields = {}
    for arg in args:
        if arg in ("cpu", "run"):
            continue
        item = re.fullmatch(r"--(events|time|cpu-max-prime)=(0|[1-9][0-9]{0,9})", arg)
        if not item or item[1] in fields:
            return 0, "ambiguous_arguments"
        fields[item[1]] = int(item[2])
    events = fields.get("events", 0)
    if (not 0 < events <= 2147483647 or fields.get("time") != 0
            or not 2 <= fields.get("cpu-max-prime", 10000) <= 2147483647):
        return 0, "not_shared_total"
    floor = rule.get("min_events", 2)
    if type(floor) is not int or floor < 1 or events < floor:
        return 0, "small_workload"
    return events, None


def _compress(args, rule):
    # Multi-threaded compression can change the compressed byte stream.
    kind = rule["kind"]
    if rule.get("allow_equivalent_output") is not True:
        return 0, "exact_output_required"
    if rule.get("default_parallelism") != "single":
        return 0, "unknown_default"
    if any(name in os.environ for name in _ENV_OPTIONS[kind]):
        return 0, "environment_options"
    source = output = None
    flags = set()
    it = iter(args)
    for arg in it:
        if arg.startswith("/"):
            if source is not None:
                return 0, "multiple_inputs"
            source = arg
            continue
        if arg == "-o" and kind == "zstd":
            output = next(it, "")
            if not output.startswith("/"):
                return 0, "ambiguous_arguments"
            flag = "output"
        elif re.fullmatch("-[1-9]", arg):
            flag = "level"
        else:
            flag = {"--stdout": "stdout", "-k": "keep", "--keep": "keep",
                    "-q": "quiet", "--quiet": "quiet", "--compress": "compress",
                    "-z": "compress"}.get(arg)
        if not flag or flag in flags:
            return 0, "ambiguous_arguments"
        flags.add(flag)
    if (not source or output == source or (output and "stdout" in flags)
            or (kind == "xz" and not flags.intersection(("keep", "stdout")))):
        return 0, "ambiguous_arguments"
    try:
        info = os.stat(source, follow_symlinks=False)
    except OSError:
        return 0, "input_unavailable"
    if not stat.S_ISREG(info.st_mode):
        return 0, "input_unavailable"
    # A scheduling estimate, not a claim about the encoder's actual block size.
    unit = rule.get("unit_bytes", 8 << 20)
    if type(unit) is not int or unit <= 0 or info.st_size < 2 * unit:
        return 0, "small_workload"
    return info.st_size // unit, None


def _policy(argv, tools):
    if isinstance(argv, str):
        return None, "opaque_command"
    if not argv or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv):
        raise ValueError("expected structured arguments")
    exe, *args = argv
    rule = tools.get(exe) if isinstance(tools, dict) else None
    if not os.path.isabs(exe) or not isinstance(rule, dict):
        return None, "unknown_tool"
    kind, version = rule.get("kind"), rule.get("version")
    if (not isinstance(kind, str) or kind not in _VERSIONS or not isinstance(version, str)
            or not _VERSIONS[kind].fullmatch(version)):
        return None, "unsupported_version"
    if rule.get("default_parallelism", "single") != "single":
        return None, "already_parallel"
    if any(_THREADS.match(arg) for arg in args):
        return None, "fixed_or_ambiguous_options"
    if any("\n" in arg or "\r" in arg for arg in args):
        return None, "ambiguous_arguments"
    units, reason = (_cpu if kind == "sysbench" else _compress)(args, rule)
    if reason:
        return None, reason
    if not _matches_executable(exe, rule.get("sha256")):
        return None, "executable_mismatch"
    return dict(tool=exe, option="--threads" if kind == "sysbench" else "-T",
                shared_total=True, default_parallelism="single", work_units=units,
                worker_bytes=rule.get("worker_bytes"), reserve_bytes=rule.get("reserve_bytes"),
                max_workers=rule.get("max_workers")), None


def _python_map(argv, run, rule, guest, start):
    """The executor, never a tool argument, attests immutable inputs and imports."""
    from . import py_map

    def skip(reason):
        result, row = dispatch(argv, run, enabled=False)
        row["reason"] = reason
        return result, row

    if (len(argv) != 3 or argv[1] != "-c" or not os.path.isabs(argv[0])
            or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", os.path.basename(argv[0]))
            or not isinstance(argv[2], str) or "\x00" in argv[2]):
        return skip("unsupported_python_invocation")
    if (rule.get("immutable_inputs") is not True or rule.get("allow_equivalent_output") is not True
            or rule.get("default_parallelism") != "single"
            or not re.fullmatch(r"3\.(?:9|1[0-4])\.\d+", str(rule.get("version")))):
        return skip("unconfirmed_python_policy")
    if any(type(rule.get(k)) is not int or rule[k] < lo for k, lo in (
            ("max_workers", 2), ("worker_bytes", 1), ("reserve_bytes", 0))):
        return skip("invalid_python_budget")
    ceiling = min(rule["max_workers"], 64)
    changed, mode = py_map.rewrite(argv[2], ceiling)
    if mode == "skip":
        return skip("unsupported_python_loop")
    if not _matches_executable(argv[0], rule.get("sha256")):
        return skip("executable_mismatch")
    limits, reason = _limits(dict(rule, work_units=ceiling), guest)
    if reason:
        return skip(reason)
    workers = min(limits.values())
    if workers != ceiling:
        changed, mode = py_map.rewrite(argv[2], workers)
    if mode == "skip" or len(changed.encode()) >= 120000:
        return skip("unsupported_python_loop")
    effective = (*argv[:2], changed)
    digest = hashlib.sha256(Path(py_map.__file__).read_bytes()).hexdigest()
    row = dict(version=1, action="applied", reason="python_" + mode,
               workers=workers, limits=limits, rewrite_sha256=digest,
               before_sha256=_digest(argv), after_sha256=_digest(effective),
               decision_ns=perf_counter_ns() - start)
    return run(effective), row


def dispatch_process(argv, run, *, tools, guest, enabled=True):
    """Select eligible native options from a host-supplied tool manifest.

    Execute in the same guest as run. Only list a binary when the task permits
    varying native concurrency. Each entry binds kind/version to its SHA-256
    and supplies max_workers, worker_bytes and reserve_bytes. Encoders also
    need default_parallelism='single' and allow_equivalent_output=True.
    """
    if enabled is not True:
        return dispatch(argv, run, enabled=False)
    start = perf_counter_ns()
    original = tuple(argv) if isinstance(argv, (list, tuple)) else argv
    if (isinstance(original, tuple) and original and isinstance(original[0], str)
            and isinstance(tools, dict)):
        rule = tools.get(original[0])
        if isinstance(rule, dict) and rule.get("kind") == "python_map":
            return _python_map(original, run, rule, guest, start)
    policy, reason = _policy(original, tools)
    elapsed = perf_counter_ns() - start
    result, receipt = dispatch(original, run, enabled=policy is not None,
                               approved_argv=original, insert_at=1, policy=policy,
                               guest=guest, allow_parallel=policy is not None)
    if reason:
        receipt["reason"] = reason
    receipt["decision_ns"] += elapsed
    return result, receipt
