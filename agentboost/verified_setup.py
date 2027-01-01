"""Trusted, bounded startup guidance for repeatable tasks. No probes or I/O."""
import hashlib
from pathlib import PurePosixPath
import re
import shlex

from .parallel import _digest

_HEX = re.compile(r"[a-f0-9]{64}")
_PROGRAM = re.compile(r"/(?:[A-Za-z0-9_+.-]+/)*[A-Za-z0-9_+.-]+")


def hint(*, tools, scope, argv, public_task):
    """Describe a qualified executable already disclosed in the public instruction.

    The launcher owns the immutable current scope and the validated original
    argument vector. No help text, arguments or historical output enter the hint.
    """
    if (not isinstance(tools, dict) or not isinstance(public_task, str)
            or not isinstance(scope, str) or not _HEX.fullmatch(scope)
            or not isinstance(argv, (tuple, list)) or not argv
            or not all(isinstance(x, str) and "\x00" not in x for x in argv)):
        return ""
    exe = argv[0]
    if (len(exe) > 96 or not _PROGRAM.fullmatch(exe)
            or any(p in ("", ".", "..") for p in exe.split("/")[1:])
            or not re.search(r"(?<![\w.+/-])" + re.escape(exe) + r"(?![\w.+/-])", public_task)):
        return ""
    rule = tools.get(exe)
    if (not isinstance(rule, dict) or rule.get("kind") != "verified_parallel"
            or rule.get("immutable_inputs") is not True or rule.get("bash") is not True
            or rule.get("bash_relocatable") or rule.get("scope_sha256") != scope
            or rule.get("argv_sha256") != _digest(argv)
            or rule.get("command_sha256") != hashlib.sha256(shlex.join(argv).encode()).hexdigest()
            or not all(isinstance(rule.get(k), str) and _HEX.fullmatch(rule[k])
                       for k in ("sha256", "help_sha256", "proof_sha256"))):
        return ""
    cwd = rule.get("cwd")
    if (not isinstance(cwd, str) or not _PROGRAM.fullmatch(cwd)
            or str(PurePosixPath(cwd)) != cwd or ".." in cwd.split("/")
            or PurePosixPath(cwd) not in PurePosixPath(exe).parents):
        return ""
    return (f"Verified setup: {exe} and the requested flags have been tested. "
            "Do the required setup, run the specified command directly in plain Bash, "
            "then perform the requested checks. Skip searches, help and trial runs "
            "unless explicitly required or a step fails.")
