"""Experiment-only scheduling for an already authorized, finite work list.

The caller owns identity, cancellation, the immutable snapshot and separate
output capture. Never use this on a live shell stream or during exact replay.
"""
import hashlib
import re
from time import perf_counter_ns

from .batches import sample_guest

# Only a single literal stdin program, with no expansion or trailing command.
_LITERAL = re.compile(
    r"(?:cd /workspace && )?(/[a-zA-Z0-9_./-]+/python(?:3(?:\.\d+)?)?) - << *"
    r"'([A-Za-z_][A-Za-z0-9_]*)'\n(.+)\n\2\n?", re.DOTALL)


def _variant(suite, text, tools, guest, max_workers):
    if ("parallel" not in suite.modules or max_workers == 1 or not tools
            or len(text) > 65536 or "\r" in text):
        return text, None
    match = _LITERAL.fullmatch(text)
    if not match or match[2] in match[3].split("\n"):
        return text, None
    program, delimiter, script = match.groups()
    rule = tools.get(program)
    if not isinstance(rule, dict) or rule.get("kind") != "python_map":
        return text, None
    if type(rule.get("max_workers")) is int:
        rule = dict(rule, max_workers=min(rule["max_workers"], max_workers))
    effective, receipt = suite.dispatch_process(
        [program, "-c", script], tuple, tools={program: rule}, guest=guest)
    # The program remains on stdin, exactly as submitted. Only the interior
    # of the quoted literal can vary in the derived, operator-enabled arm.
    if receipt["action"] == "applied":
        if delimiter in effective[2].split("\n"):
            return text, dict(action="skip", reason="delimiter_collision", workers=0)
        text = text[:match.start(3)] + effective[2] + text[match.end(3):]
    return text, receipt


def execute(suite, commands, invoke, *, immutable_snapshot=False, tools=None,
            max_workers=1, worker_bytes=None, reserve_bytes=0, guest=sample_guest):
    """Call invoke(ordinal, text) once per item. None marks a serial barrier.

    invoke must raise on an unexpected exit. For barriers, the caller runs the
    original item under its ordinary policy. Receipts contain no script text.
    """
    if not isinstance(commands, (list, tuple)):
        raise TypeError("expected an ordered command list")
    if type(max_workers) is not int or max_workers < 1:
        raise ValueError("invalid worker limit")
    commands = tuple(commands)
    if not all(c is None or isinstance(c, str) for c in commands):
        raise TypeError("commands must be strings or None")
    safe = immutable_snapshot is True
    groups = suite.independent_groups(commands) if safe and max_workers > 1 else []
    groups = {g[0]: g for g in groups}
    results, events = [], []
    i = 1
    while i <= len(commands):
        order = groups.get(i, [i])
        before = perf_counter_ns()
        receipt = None
        if len(order) > 1:
            produced, waves = suite.run_batches(
                order, lambda j: invoke(j, commands[j - 1]), guest=guest,
                max_workers=max_workers, worker_bytes=worker_bytes, reserve_bytes=reserve_bytes)
            results.extend(produced)
        else:
            text, waves = commands[i - 1], []
            if safe and text:
                original = text
                text, receipt = _variant(suite, text, tools, guest, max_workers)
                if receipt is not None:
                    receipt["input_sha256"] = hashlib.sha256(original.encode()).hexdigest()
                    receipt["effective_sha256"] = hashlib.sha256(text.encode()).hexdigest()
            results.append(invoke(i, text))
        events.append(dict(ordinals=order, waves=waves, decision=receipt,
                           elapsed_ns=perf_counter_ns() - before))
        i += len(order)
    return results, events
