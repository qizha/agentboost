"""Compile a trusted public job description into optional foreground tool steps.

No discovery, execution, model calls, tool names or expected results here.
The job owner attests that these are precisely the requested operations.
"""
import hashlib
import json
from pathlib import PurePosixPath
import re
import shlex


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _path(name, root):
    return (isinstance(name, str) and len(name) <= 512
            and bool(re.fullmatch(r"/(?:[a-zA-Z0-9_+.-]+/)*[a-zA-Z0-9_+.-]+", name))
            and not set(name.split("/")) & {".", ".."}
            and (root is None or PurePosixPath(root) in PurePosixPath(name).parents))


def _literal(task, name):
    return re.search(r"(?<![\w./+-])" + re.escape(name) + r"(?=$|[\s,;`'\")]|\.(?:\s|$))", task)


def compile_steps(*, approved, task, tools, scope, argv, script=None):
    """Return no plan on binding drift. Never infer a command from free-form text."""
    if (not isinstance(approved, dict) or set(approved) - {"archive", "output_dir", "task_sha256"}
            or not isinstance(task, str) or not 0 < len(task) <= 32768
            or approved.get("task_sha256") != _sha(task)
            or not isinstance(scope, str) or not re.fullmatch("[a-f0-9]{64}", scope)
            or not isinstance(tools, dict) or not isinstance(argv, (list, tuple)) or not argv
            or not all(isinstance(x, str) and x and not re.search(r"[\x00-\x1f]", x) for x in argv)):
        return None
    rule = tools.get(argv[0])
    if not isinstance(rule, dict):
        return None
    cwd = rule.get("cwd")
    if (rule.get("kind") != "verified_parallel" or rule.get("immutable_inputs") is not True
            or rule.get("scope_sha256") != scope or rule.get("bash") is not True
            or rule.get("bash_relocatable") or not _path(cwd, None)
            or not _path(argv[0], cwd) or rule.get("argv_sha256") != _sha(json.dumps(argv, separators=(",", ":")))
            or rule.get("command_sha256") != _sha(shlex.join(argv))
            or not all(isinstance(rule.get(k), str) and re.fullmatch("[a-f0-9]{64}", rule[k])
                       for k in ("sha256", "help_sha256", "proof_sha256"))):
        return None
    if script is not None:
        if rule.get("path_wrapper") is not True or not _path(script, cwd):
            return None
        command = "bash " + script
    else:
        command = shlex.join(argv)
    if len(command) > 2048 or not _literal(task, command):
        return None
    steps = []
    if "archive" in approved:
        src = approved["archive"]
        if not _path(src, cwd) or not src.endswith((".tar.gz", ".tgz")) or not _literal(task, src):
            return None
        steps.append(dict(kind="extract", command=f"tar -xzf {src} -C {cwd}"))
    steps.append(dict(kind="execute", command=command))
    if "output_dir" in approved:
        out = approved["output_dir"]
        if not _path(out, cwd) or not _literal(task, out):
            return None
        steps.append(dict(kind="count", command=f"find {out} -type f | wc -l"))
    # Native clients may embed the unchanged task as a JSON string in a larger message.
    # Bind the entire text, without transmitting a second copy or any historical result.
    markers = []
    for text in dict.fromkeys((task.strip(), json.dumps(task.strip(), ensure_ascii=False)[1:-1])):
        if command in text:
            markers.append(dict(offset=text.index(command), length=len(text), sha256=_sha(text)))
    return dict(version=1, scope=scope, cwd=cwd, steps=steps, markers=markers)
