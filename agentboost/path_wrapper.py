"""Job-local PATH interception for trusted, explicitly approved parallel tools."""
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from time import monotonic_ns

# The isolated child imports this file directly, without running the package
# initializer. Parent-only modules (including the thread pool) stay out of exec.
if __package__:
    import shutil
    import tempfile
    from contextlib import ExitStack
    from pathlib import Path
    from .parallel import _digest, _eligible, _limits, dispatch
    from .tool_policy import _matches_executable
else:
    def _digest(argv):
        return hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()


def _capacity(snapshot):
    if snapshot is None:
        from .batches import sample_guest
        return sample_guest()
    with open("/proc/self/cgroup") as group:
        if snapshot["group"] != group.read():
            raise ValueError("resource group changed")
    limits = dict(snapshot["limits"])
    limits["affinity"] = min(limits["affinity"], len(os.sched_getaffinity(0)))
    return limits


def _prepare(name, rule, snapshot):
    """Hoist static checks only. Without a trusted snapshot use the full planner."""
    if snapshot is None:
        return None
    if rule["kind"] == "verified_parallel":
        from .bash import _PARALLEL_OPTION
        if (any(type(rule.get(k)) is not int or rule[k] < minimum for k, minimum in
                (("max_workers", 2), ("work_units", 2), ("worker_bytes", 1),
                 ("reserve_bytes", 0), ("insert_at", 1)))
                or rule["max_workers"] > 64 or not isinstance(rule.get("option"), str)
                or not _PARALLEL_OPTION.fullmatch(rule["option"])):
            return None
    else:
        approved = tuple(rule["approved_argv"])
        if (not approved or approved[0] != name or not all(isinstance(a, str) for a in approved)
                or _eligible(approved, approved, rule["insert_at"], rule, True)):
            return None
    limits, reason = _limits(rule, snapshot["limits"])
    return None if reason else limits


def _fast_plan(real, argv, rule, snapshot, limits):
    """Fast path for literal argv only. Return None to consult the original planner."""
    started = monotonic_ns()
    verified = rule["kind"] == "verified_parallel"
    if verified:
        job = (real, *argv[1:])
        # The intersection of Bash's literal grammar and unquoted shlex.join.
        # Anything else, including redirects, goes through the regular parser.
        command = " ".join(job)
        if (len(command) > 16384 or "=" in real or rule["cwd"] == "/"
                or rule["insert_at"] > len(job)
                or any(not re.fullmatch(r"[a-zA-Z0-9_+.,:/=@%-]+", a) for a in job)
                or os.path.realpath(real) != real or os.path.realpath(rule["cwd"]) != rule["cwd"]
                or _digest(job) != rule["argv_sha256"]
                or hashlib.sha256(command.encode()).hexdigest() != rule["command_sha256"]):
            return None
    elif tuple(rule["approved_argv"]) != argv:
        return None
    if not stat.S_ISREG(os.stat(real).st_mode) or not os.access(real, os.X_OK):
        return None
    digest = hashlib.sha256()
    with open(real, "rb") as binary:
        for chunk in iter(lambda: binary.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != rule["sha256"]:
        return None
    live = _capacity(snapshot)
    limits = dict(limits, affinity=live["affinity"])
    n = min(limits.values())
    if n < 2 or (verified and n != rule["max_workers"]):
        return None
    flag = rule["option"]
    token = flag + ("=" if flag.startswith("--") else "") + str(n)
    i = rule["insert_at"]
    return (*argv[:i], token, *argv[i:]), dict(
        action="applied", reason="verified_parallelism" if verified else "shared_total",
        workers=n, limits=limits, decision_ns=monotonic_ns() - started)


def _plan(real, argv, rule, env, snapshot, prepared):
    if os.getcwd() != rule["cwd"]:
        return argv, {"reason": "other_directory"}
    if argv[0] in ("make", "gmake") and (
            any(env.get(k) for k in ("MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL"))
            or any(a.startswith("-") or a.partition("=")[0] in (
                "MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "MAKE")
                   for a in argv[1:])):
        return argv, {"reason": "make_options_or_recursion"}

    if prepared is not None:
        fast = _fast_plan(real, argv, rule, snapshot, prepared)
        if fast is not None:
            return fast
    from agentboost.path_wrapper import _full_plan
    return _full_plan(real, argv, rule, snapshot)


def _full_plan(real, argv, rule, snapshot):
    def guest():
        return _capacity(snapshot)

    if rule["kind"] == "verified_parallel":
        # Reuse the original qualification and its exact tested worker count.
        # Only the program name is resolved. Never evaluate or run shell text.
        from shlex import join
        from .bash import plan_bash
        command = join((real, *argv[1:]))
        _, plan = plan_bash(command, cwd=rule["cwd"], workspace=rule["cwd"],
                            tools={real: rule}, guest=guest)
        effective = argv
        if plan["action"] == "applied":
            effective = (argv[0], *plan["effective_argv"][1:])
        return effective, {k: plan[k] for k in ("action", "reason", "workers", "decision_ns", "limits")
                           if k in plan}
    if not _matches_executable(real, rule["sha256"]):
        return argv, {"reason": "executable_changed"}
    return dispatch(argv, tuple, enabled=True, approved_argv=rule["approved_argv"],
                    insert_at=rule["insert_at"], policy=rule, guest=guest,
                    allow_parallel=True)


def _launch(directory, name, start, spec_sha):
    """Run in the launcher process only. Never spawn a shell or retry a failed exec."""
    with open(directory + "/rules.json", "rb") as stream:
        raw = stream.read()
    spec = json.loads(raw)
    prefix = directory + "/bin"
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                 if p != prefix)
    registered, rule = spec["tools"][name]
    real = registered
    original = (name, *sys.argv[1:])
    effective = original
    decision_start = monotonic_ns()
    try:
        if hashlib.sha256(raw).hexdigest() != spec_sha or env["PATH"] != spec["path"]:
            import shutil
            real = shutil.which(name, path=env["PATH"])
            if not real:
                raise SystemExit(127)
            note = {"reason": "path_changed"}
        else:
            effective, note = _plan(real, original, rule, env, spec["capacity"], spec["prepared"][name])
    except Exception:
        note = {"reason": "probe_failed"}
    try:
        note.update(version=1, limits=note.get("limits", {}), pid=os.getpid(),
                    program=name, path=registered, program_version=rule["version"],
                    proof_sha256=rule.get("proof_sha256"), scope_sha256=rule["scope_sha256"],
                    before_sha256=_digest(original), after_sha256=_digest(effective),
                    action=note.get("action", "skip"), workers=note.get("workers", 0),
                    decision_ns=note.get("decision_ns", monotonic_ns() - decision_start),
                    start_ns=start, ready_ns=monotonic_ns())
        event = directory + "/event-" + os.urandom(16).hex()
        with os.fdopen(os.open(event, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(json.dumps(note, separators=(",", ":")).encode())
    except OSError:
        effective = original
    # Python ignores SIGPIPE. Match a native child launched from a shell.
    import _signal as signal
    for sig in ("SIGPIPE", "SIGXFSZ", "SIGXFZ"):
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), signal.SIG_DFL)
    try:
        os.execve(real, effective, env)
    except FileNotFoundError:
        raise SystemExit(127)
    except OSError:
        raise SystemExit(126)


def _approved(name, rule):
    if rule.get("kind") == "verified_parallel":
        return (rule.get("path_wrapper") is True and rule.get("bash") is True
                and not rule.get("bash_relocatable")
                and all(isinstance(rule.get(key), str) and re.fullmatch("[a-f0-9]{64}", rule[key])
                        for key in ("proof_sha256", "help_sha256", "argv_sha256", "command_sha256")))
    return (rule.get("kind") == "path_parallel" and rule.get("tool") == name
            and isinstance(rule.get("approved_argv"), (list, tuple)))


@contextmanager
def environment(env, *, tools, verified_scope, enabled=False, capacity=None):
    """Yield (child env, receipts reader). Wait for the child before leaving the scope.

    Trust comes from a launcher-owned scope, original absolute PATH and inventory,
    never from command text. An explicitly approved full argv is required per name.
    A launcher with private cgroup handles may supply measured limits or a
    callback. Only a same-cgroup numeric snapshot is passed to the child.
    """
    child = dict(env)
    path = child.get("PATH", "")
    python = sys.executable
    if (not enabled or not path or not tools or not isinstance(verified_scope, str)
            or not re.fullmatch("[a-f0-9]{64}", verified_scope)
            or any(not os.path.isabs(p) for p in path.split(os.pathsep))
            or not python or not os.path.isabs(python) or re.search(r"\s", python)
            or len(os.fsencode(python)) > 115):
        yield child, lambda: []
        return
    selected = {}
    for real, rule in tools.items():
        name = Path(real).name
        if (not isinstance(rule, dict) or rule.get("scope_sha256") != verified_scope
                or rule.get("immutable_inputs") is not True or not isinstance(rule.get("version"), str)
                or not rule["version"] or not _approved(name, rule)
                or not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name)
                or name in ("bash", "sh", "python", "python3", "env", "sudo")
                or not isinstance(rule.get("cwd"), str) or not os.path.isabs(rule["cwd"])
                or type(rule.get("insert_at")) is not int
                or shutil.which(name, path=path) != real
                or not _matches_executable(real, rule.get("sha256"))):
            continue
        selected[name] = (real, rule)
    if not selected:
        yield child, lambda: []
        return
    snapshot = None
    if capacity is not None:
        try:
            values = capacity() if callable(capacity) else capacity
            limits = {key: values[key] for key in ("affinity", "quota_millis", "memory_available_bytes")}
            if not all(type(v) is int for v in limits.values()):
                raise ValueError("invalid resource snapshot")
            snapshot = dict(group=Path("/proc/self/cgroup").read_text(), limits=limits)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            yield child, lambda: []
            return
    with ExitStack() as stack:
        try:
            tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="agentboost-path-"))
            root = Path(tmp).resolve()
            if os.pathsep in str(root):
                raise ValueError("unsupported PATH separator in temporary directory")
            (root / "bin").mkdir(mode=0o700)
            prepared = {name: _prepare(name, rule, snapshot) for name, (_, rule) in selected.items()}
            spec = json.dumps(dict(path=path, tools=selected, capacity=snapshot,
                                   prepared=prepared), separators=(",", ":")).encode()
            (root / "rules.json").write_bytes(spec)
            spec_sha = hashlib.sha256(spec).hexdigest()
            package = str(Path(__file__).resolve().parent.parent)
            for name in selected:
                script = root / "bin" / name
                script.write_text(
                    f"#!{python} -ISB\nimport time,sys\nstart=time.monotonic_ns()\n"
                    f"sys.path.insert(0,{package!r})\n"
                    f"sys.path.insert(0,{str(Path(package) / 'agentboost')!r})\n"
                    "from path_wrapper import _launch\n"
                    "sys.path.pop(0)\n"
                    f"_launch({str(root)!r},{name!r},start,{spec_sha!r})\n")
                script.chmod(0o700)
                if not os.access(script, os.X_OK):
                    raise PermissionError("no executable temporary directory")
        except (OSError, ValueError, TypeError):
            yield child, lambda: []
            return
        child["PATH"] = str(root / "bin") + os.pathsep + path

        def receipts():
            rows = []
            for path in root.glob("event-*"):
                try:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
                        continue
                    row = json.loads(path.read_bytes())
                    if not isinstance(row, dict) or type(row.get("start_ns")) is not int:
                        continue
                    real, rule = selected[row["program"]]
                    if (row.get("path") == real and row.get("scope_sha256") == verified_scope
                            and row.get("proof_sha256") == rule.get("proof_sha256")):
                        rows.append({key: row[key] for key in (
                            "version", "limits", "pid", "program", "program_version", "path", "proof_sha256",
                            "scope_sha256", "action", "reason", "workers", "before_sha256",
                            "after_sha256", "start_ns", "ready_ns", "decision_ns")})
                except (ValueError, OSError, KeyError, TypeError):
                    continue
            return sorted(rows, key=lambda r: r["start_ns"])
        yield child, receipts
