"""Opt-in recognizer for one literal foreground invocation inside a Bash command.

Never evaluate shell syntax or render a replacement shell. A successful decision
inserts one generated numeric option at the original executable's end offset.
"""
import hashlib
import re
from pathlib import Path
from time import perf_counter_ns

from .batches import sample_guest
from .parallel import _digest, _limits
from .tool_policy import _matches_executable, dispatch_process

# A deliberately small grammar. Whole-word quotes are safe only around literal
# tokens. No expansion, continuations, globs, assignments, comments or pipelines.
_WORD = re.compile(r"""(?:[a-zA-Z0-9_+.,:/=@%-]+|"[a-zA-Z0-9_+.,:/=@%-]+"|'[a-zA-Z0-9_+.,:/=@%-]+')""")
_BLANK = re.compile(r"[ \t]+")
_REDIR = re.compile(r"2>&1|[12]?>")
_STATUS = re.compile(
    r'(?:;[ \t]*|\n[ \t]*)echo[ \t]+(?:'
    r'"[A-Za-z0-9_ :=.-]*\$\?"|(?:[A-Za-z0-9_:=.-]+)?\$\?)[ \t]*;?[ \t]*\n?\Z'
)


def _literal(text, offset):
    word = _WORD.match(text, offset)
    if word:
        return word.group().strip("'\""), word.end()
    return "", offset


def _skip_blanks(text, offset):
    space = _BLANK.match(text, offset)
    return space.end() if space else offset


def _parse(text):
    """[cd /dir &&] path [literal ...] [redirect ...] [; echo "status=$?"]."""
    pos = _skip_blanks(text, 0)
    directory = None
    if text.startswith("cd", pos) and _BLANK.match(text, pos + 2):
        directory, pos = _literal(text, _skip_blanks(text, pos + 2))
        pos = _skip_blanks(text, pos)
        if not directory.startswith("/") or not text.startswith("&&", pos):
            return None
        pos = _skip_blanks(text, pos + 2)
    exe, end = _literal(text, pos)
    if "/" not in exe or exe.endswith("/") or "=" in exe:
        return None
    args, redirects = [], {}
    pos = end
    while True:
        start = _skip_blanks(text, pos)
        rest = text[start:]
        if rest in ("", ";", "\n", ";\n") or _STATUS.fullmatch(text, start):
            return directory, exe, end, args, redirects
        redir = _REDIR.match(text, start)
        if redir and (start > pos or redir.group() == ">"):
            fd = "stderr" if redir.group().startswith("2") else "stdout"
            if fd in redirects:
                return None
            pos = redir.end()
            if redir.group() == "2>&1":
                redirects[fd] = "2>&1"
            else:
                target, pos = _literal(text, _skip_blanks(text, pos))
                if not target:
                    return None
                redirects[fd] = target
        elif start > pos and not redirects:
            word, pos = _literal(text, start)
            if not word:
                return None
            args.append(word)
        else:
            return None


def _rule(program, tools, workspace):
    # No basename-only authorization. A relocated binary needs both a trusted
    # operator opt-in and a verified digest, with exactly one applicable rule.
    exact = tools.get(str(program))
    if exact is not None:
        return exact if exact.get("bash") is True else None
    if not program.is_relative_to(workspace):
        return None
    matches = [r for name, r in tools.items()
               if r.get("bash") is True and r.get("bash_relocatable") is True
               and Path(name).name == program.name]
    if matches and all(rule == matches[0] for rule in matches):
        return matches[0]
    return None


_PARALLEL_OPTION = re.compile(
    r"--(?:jobs|threads|workers|processes|numprocesses|max-procs|num-threads|parallelism)|-[jPT]")


def _verified(command, original, location, rule, guest, end, info, result, cwd, directory):
    """Use only a job-bound validation receipt. No probes of unfamiliar code here."""
    # A literal "cd <same cwd> &&" may precede the independently verified
    # command. The parser and caller already checked both paths, including
    # symlinks. Require the exact verified command after that one prefix.
    before = hashlib.sha256(command.encode()).hexdigest()
    body = command
    if directory is not None:
        prefix = "cd " + str(location) + " && "
        if str(cwd) != str(location) or not command.startswith(prefix):
            return result("different_invocation")
        body = command[len(prefix):]
    if (rule.get("bash_relocatable") or rule.get("immutable_inputs") is not True
            or rule.get("cwd") != str(location)
            or rule.get("argv_sha256") != _digest(original)
            or rule.get("command_sha256") != hashlib.sha256(body.encode()).hexdigest()):
        return result("different_invocation")
    if (not all(isinstance(rule.get(k), str) and re.fullmatch("[0-9a-f]{64}", rule[k])
                for k in ("scope_sha256", "proof_sha256", "help_sha256"))
            or any(type(rule.get(k)) is not int or rule[k] < minimum for k, minimum in
                   (("max_workers", 2), ("work_units", 2), ("worker_bytes", 1),
                    ("reserve_bytes", 0), ("insert_at", 1)))
            or rule["max_workers"] > 64 or rule["insert_at"] > len(original)
            or not isinstance(rule.get("option"), str)
            or not _PARALLEL_OPTION.fullmatch(rule["option"])):
        return result("invalid_evidence")
    if not _matches_executable(original[0], rule.get("sha256")):
        return result("executable_mismatch")
    limits, reason = _limits(rule, guest)
    info.update(limits=limits, proof_sha256=rule["proof_sha256"], source="verified_help")
    n = rule["max_workers"]
    if reason or min(limits.values()) < n:
        return result(reason or "untested_parallelism")
    i = rule["insert_at"]
    for arg in original[1:i]:
        word, end = _literal(command, _skip_blanks(command, end))
        if word != arg:
            return result("different_invocation")
    option = rule["option"]
    token = option + ("=" if option.startswith("--") else "") + str(n)
    effective = (*original[:i], token, *original[i:])
    changed = command[:end] + " " + token + command[end:]
    info.update(program=original[0], cwd=str(location), program_sha256=rule["sha256"],
                original_argv=list(original), effective_argv=list(effective),
                insert_at=end, before_sha256=before, verified_body_sha256=rule["command_sha256"],
                after_sha256=hashlib.sha256(changed.encode()).hexdigest())
    return result("verified_parallelism", changed, n)


def plan_bash(command, *, cwd, workspace, tools, guest=sample_guest):
    """Use the same executable, version, workload and capacity checks as argv tools."""
    begin = perf_counter_ns()
    info = {}

    def result(reason, effective=command, workers=0):
        return effective, dict(action="applied" if workers else "skip", reason=reason,
                               workers=workers, decision_ns=perf_counter_ns() - begin,
                               original_command=command, effective_command=effective, **info)

    if not tools:
        return result("disabled")
    if not command or len(command) > 16384:
        return result("unsupported_length")
    parsed = _parse(command)
    if parsed is None:
        return result("unsupported_shell")
    directory, exe, end, args, redirects = parsed
    base = Path(workspace)
    location = Path(directory or cwd)
    program = location / exe
    if (not base.is_absolute() or base == Path("/") or not location.is_absolute()
            or not location.is_relative_to(base) or ".." in program.parts
            or ".." in location.parts or (not program.is_absolute())):
        return result("unknown_directory")
    rule = _rule(program, tools, base)
    if not rule or rule.get("kind") not in ("sysbench", "xz", "zstd", "verified_parallel"):
        return result("unregistered_program")
    try:
        if (location.resolve(strict=True) != location or not location.is_dir()
                or program.resolve(strict=True) != program):
            return result("indirect_path")
    except (OSError, RuntimeError):
        return result("unresolved_path")
    original = (str(program), *args)
    if rule["kind"] == "verified_parallel":
        if redirects or exe != str(program):
            return result("different_invocation")
        return _verified(command, original, location, rule, guest, end, info, result, cwd, directory)
    effective, rec = dispatch_process(original, tuple, tools={str(program): rule}, guest=guest)
    info.update(cwd=str(location), program=str(program), redirections=redirects,
                original_argv=list(original), effective_argv=list(effective), limits=rec["limits"])
    if rec["action"] != "applied":
        return result(rec["reason"])
    if (effective[0:1] + effective[2:] != original
            or not re.fullmatch(r"(?:--threads=|-T)[1-9][0-9]*", effective[1])):
        raise ValueError("unexpected concurrency option")
    changed = command[:end] + " " + effective[1] + command[end:]
    info.update(program_sha256=rule["sha256"], insert_at=end,
                before_sha256=hashlib.sha256(command.encode()).hexdigest(),
                after_sha256=hashlib.sha256(changed.encode()).hexdigest())
    return result(rec["reason"], changed, rec["workers"])
