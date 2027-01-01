"""Exercise job-local PATH lookup on Linux with real subprocesses and live limits."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from agentboost import load
from agentboost.bash import plan_bash
from agentboost.batches import sample_guest
from agentboost.parallel import _digest


# The private stand-in streams binary input unmodified to stdout. The separate
# NUL-delimited witness records individual argv entries, the PID and the PATH
# actually seen by the executable, independently of the launcher's receipt.
PROGRAM = r'''#!/bin/sh
printf '%s\000' "$$" "$PWD" "$PATH" "$@" >&2
if [ "${REENTER:-}" = yes ]; then
    unset REENTER
    exec make all
fi
cat
if [ -n "${DIE_BY:-}" ]; then kill -s "$DIE_BY" "$$"; fi
exit "${RC:-0}"
'''
PAYLOAD = b"line one\n\x00tool input\xff\n"
SCOPE = "a" * 64


def digest(value):
    return hashlib.sha256(value).hexdigest()


class TestPathWrapper(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="test-path-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir(mode=0o700)
        self.make = self.bin / "make"
        self.make.write_text(PROGRAM)
        self.make.chmod(0o700)
        self.script = self.root / "build.sh"
        self.script.write_text('#!/bin/sh\nexec make "$@"\n')
        self.script.chmod(0o700)
        # No shell profile, MAKEFLAGS or other host overrides are inherited.
        self.env = {"PATH": str(self.bin) + ":/usr/bin:/bin"}
        self.rule = dict(kind="path_parallel", tool="make", version="fixture-1",
                         cwd=str(self.root), scope_sha256=SCOPE, immutable_inputs=True,
                         sha256=digest(self.make.read_bytes()), approved_argv=["make", "all"],
                         shared_total=True, default_parallelism="single", option="-j",
                         insert_at=1, max_workers=4, work_units=8,
                         worker_bytes=1 << 20, reserve_bytes=8 << 20)

    def wrapped(self, enabled=True, **changes):
        suite = load(["path_wrapper"] if enabled else [])
        return suite.wrap_environment(self.env, tools={str(self.make): dict(self.rule, **changes)},
                                      verified_scope=SCOPE)

    def workers(self):
        guest = sample_guest()
        quota = guest["quota_millis"]
        budget = (guest["memory_available_bytes"] - self.rule["reserve_bytes"]) // self.rule["worker_bytes"]
        n = min(4, guest["affinity"], 4 if quota == -1 else quota // 1000, budget)
        self.assertGreaterEqual(n, 2, "requires measured multi-core guest capacity: " + str(guest))
        return n

    def invoke(self, env, argv, args, *, cwd=None, code=0, path=None, nested=False):
        directory = cwd or self.root
        process = subprocess.run(argv, cwd=directory, env=env, input=PAYLOAD,
                                 capture_output=True, timeout=10)
        self.assertEqual(process.returncode, code, process.stderr[:300])
        self.assertEqual(process.stdout, PAYLOAD)
        fields = process.stderr.decode().split("\0")
        pid = int(fields[0])
        header = [str(pid), str(directory), path or self.env["PATH"]]
        expected = header + list(args)
        if nested:
            expected += header + ["all"]
        self.assertEqual(fields, expected + [""])
        return pid

    def event(self, read, action):
        notes = read()
        self.assertEqual(len(notes), 1)
        row = notes[0]
        self.assertEqual(row["action"], action)
        self.assertEqual(row["program"], "make")
        self.assertGreaterEqual(row["ready_ns"], row["start_ns"])
        return row

    def test_name_direct_and_in_script(self):
        n = self.workers()
        for cmd in (["make", "all"], ["./build.sh", "all"]):
            with self.subTest(cmd=cmd), self.wrapped() as (env, read):
                pid = self.invoke(env, cmd, ["-j" + str(n), "all"])
                row = self.event(read, "applied")
                self.assertEqual(row["pid"], pid)
                self.assertEqual(row["workers"], n)
                self.assertEqual(row["path"], str(self.make))
                self.assertEqual(row["scope_sha256"], SCOPE)

    def test_slash_paths_do_not_use_path(self):
        with self.wrapped() as (env, read):
            for path in ("bin/make", "./bin/make", str(self.make)):
                # No launcher runs here, so the original arguments and the
                # caller's augmented PATH both pass straight through.
                self.invoke(env, [path, "all"], ["all"], path=env["PATH"])
            self.assertEqual(read(), [])

    def test_activation_and_removal_are_job_local(self):
        original = dict(self.env)
        parent_path = os.environ.get("PATH")
        with self.wrapped() as (env, read):
            prefix, rest = env["PATH"].split(os.pathsep, 1)
            self.assertEqual(rest, original["PATH"])
            self.assertTrue((Path(prefix) / "make").is_file())
            self.assertEqual(self.env, original)
            self.assertEqual(os.environ.get("PATH"), parent_path)
            self.invoke(original, ["make", "all"], ["all"])
            self.assertEqual(read(), [])
        self.assertFalse(Path(prefix).exists())
        self.assertEqual(self.env, original)
        self.assertEqual(digest(self.make.read_bytes()), self.rule["sha256"])
        with self.wrapped(enabled=False) as (env, read):
            self.assertEqual(env, original)
            self.invoke(env, ["./build.sh", "all"], ["all"])
            self.assertEqual(read(), [])

    def test_stdin_stdout_stderr_and_failure_status(self):
        n = self.workers()
        with self.wrapped() as (env, read):
            pid = self.invoke(dict(env, RC="23"), ["make", "all"], [f"-j{n}", "all"], code=23)
            self.assertEqual(self.event(read, "applied")["pid"], pid)

    def test_signal_exit_is_not_translated_to_an_exit_code(self):
        n = self.workers()
        for name in ("TERM", "PIPE"):
            with self.subTest(name=name), self.wrapped() as (env, read):
                pid = self.invoke(dict(env, DIE_BY=name), ["make", "all"], [f"-j{n}", "all"],
                                  code=-getattr(signal, "SIG" + name))
                self.assertEqual(self.event(read, "applied")["pid"], pid)

    def test_recursive_lookup_sees_original_path(self):
        n = self.workers()
        with self.wrapped() as (env, read):
            self.invoke(dict(env, REENTER="yes"), ["make", "all"], [f"-j{n}", "all"], nested=True)
            self.event(read, "applied")

    def test_no_override_of_explicit_concurrency_or_make_flags(self):
        for args in (["-j2", "all"], ["-j", "1", "all"], ["--jobs=3", "all"],
                     ["all", "MAKEFLAGS=-j2"]):
            with self.subTest(args=args), self.wrapped(approved_argv=["make", *args]) as (env, read):
                self.invoke(env, ["make", *args], args)
                self.event(read, "skip")
        for key in ("MAKEFLAGS", "GNUMAKEFLAGS", "MFLAGS", "MAKELEVEL"):
            with self.subTest(key=key), self.wrapped() as (env, read):
                value = "1" if key == "MAKELEVEL" else "-j2"
                self.invoke(dict(env, **{key: value}), ["make", "all"], ["all"])
                self.event(read, "skip")

    def test_unapproved_arguments_are_passed_literally(self):
        args = ["all", "a b", "x;y", "$HOME", "", "name=value"]
        with self.wrapped() as (env, read):
            self.invoke(env, ["make", *args], args)
            self.event(read, "skip")

    def test_invalid_registration_does_not_shadow_tool(self):
        for fields in (dict(scope_sha256="c"*64), dict(sha256="0"*64),
                       dict(version=""), dict(immutable_inputs=False), dict(tool="other")):
            with self.subTest(fields=fields), self.wrapped(**fields) as (env, read):
                self.assertEqual(env, self.env)
                self.invoke(env, ["make", "all"], ["all"])
                self.assertEqual(read(), [])

    def test_recheck_program_after_install(self):
        with self.wrapped() as (env, read):
            self.make.write_text(PROGRAM + "\n# updated\n")
            self.invoke(env, ["make", "all"], ["all"])
            self.assertEqual(self.event(read, "skip")["reason"], "executable_changed")

    def test_workspace_and_capacity_restrictions(self):
        with self.wrapped() as (env, read):
            self.invoke(env, ["make", "all"], ["all"], cwd=self.bin)
            self.assertEqual(self.event(read, "skip")["reason"], "other_directory")
        with self.wrapped(worker_bytes=1 << 60) as (env, read):
            self.invoke(env, ["make", "all"], ["all"])
            self.event(read, "skip")

    def verified(self, *, capacity=None, **changes):
        # Same shape as discovery.inventory, with no hand-written approved_argv.
        path = self.bin / "newtool"
        path.write_text(PROGRAM)
        path.chmod(0o700)
        argv = [str(path), "input", "output"]
        rule = dict(kind="verified_parallel", path_wrapper=True, bash=True,
                    immutable_inputs=True, version="fixture-2", scope_sha256=SCOPE,
                    sha256=digest(path.read_bytes()), cwd=str(self.root),
                    option="--jobs", insert_at=1, max_workers=2, work_units=4,
                    worker_bytes=1 << 20, reserve_bytes=8 << 20,
                    command_sha256=digest(shlex.join(argv).encode()), argv_sha256=_digest(argv),
                    proof_sha256="d"*64, help_sha256="e"*64)
        rule.update(changes)
        return load(["path_wrapper"]).wrap_environment(
            self.env, tools={str(path): rule}, verified_scope=SCOPE, capacity=capacity)

    def test_qualified_by_name_and_compact_receipt(self):
        capacity = Mock(return_value=dict(affinity=4, quota_millis=4000,
                                          memory_available_bytes=1 << 30))
        with self.verified(capacity=capacity) as (env, read):
            pid = self.invoke(env, ["/bin/sh", "-c", "exec newtool input output"],
                              ["--jobs=2", "input", "output"])
            row, = read()
            self.assertEqual((row["pid"], row["action"], row["workers"]), (pid, "applied", 2))
            self.assertEqual(row["proof_sha256"], "d"*64)
            self.assertEqual(row["before_sha256"], _digest(["newtool", "input", "output"]))
            self.assertEqual(row["after_sha256"], _digest(["newtool", "--jobs=2", "input", "output"]))
            self.assertNotIn('"input"', json.dumps(row))
            self.assertNotIn('"output"', json.dumps(row))
            self.assertFalse(any("argv" in key or "command" in key for key in row))
            capacity.assert_called_once_with()

    def test_verified_rule_needs_opt_in_scope_and_proof(self):
        for changed in (dict(path_wrapper=False), dict(scope_sha256="b"*64),
                        dict(bash_relocatable=True), dict(proof_sha256=""), dict(bash=False)):
            with self.subTest(changed=changed), self.verified(**changed) as (env, read):
                self.assertEqual(env, self.env)
                self.assertEqual(read(), [])

    def test_verified_original_arguments_are_required(self):
        for args in (["other", "output"], ["--jobs=3", "input", "output"]):
            with self.subTest(args=args), self.verified() as (env, read):
                self.invoke(env, ["newtool", *args], args)
                row, = read()
                self.assertEqual(row["action"], "skip")
                self.assertEqual(row["before_sha256"], row["after_sha256"])

    def test_verified_rule_never_uses_untested_concurrency(self):
        limits = dict(affinity=4, quota_millis=3000, memory_available_bytes=1 << 30)
        with self.verified(max_workers=4, capacity=limits) as (env, read):
            self.invoke(env, ["newtool", "input", "output"], ["input", "output"])
            row, = read()
            self.assertEqual((row["action"], row["workers"]), ("skip", 0))

    def test_fast_entry_does_not_import_suite_and_preserves_timing(self):
        limits = dict(affinity=4, quota_millis=4000, memory_available_bytes=1 << 30)
        with self.verified(capacity=limits) as (env, read):
            script = Path(env["PATH"].split(os.pathsep)[0]) / "newtool"
            source = script.read_text()
            marker = "start=time.monotonic_ns()\n"
            self.assertEqual(source.count(marker), 1)
            self.assertLess(source.index(marker), source.index("from path_wrapper import"))
            # An import trap in the disposable entry catches even lazy imports.
            trap = ("def deny(event, args):\n"
                    "    if event == 'import' and args[0].split('.')[0] in "
                    "('agentboost', 'concurrent', 'dataclasses', 'tempfile'):\n"
                    "        raise SystemExit(93)\n"
                    "sys.addaudithook(deny)\n")
            script.write_text(source.replace(marker, marker + trap))
            self.invoke(env, ["newtool", "input", "output"], ["--jobs=2", "input", "output"])
            row, = read()
            self.assertEqual(row["reason"], "verified_parallelism")
            self.assertLessEqual(row["decision_ns"], row["ready_ns"] - row["start_ns"])
            self.assertEqual(row["limits"]["quota"], 4)

    def test_fast_entry_rejects_stale_evidence_and_changed_invocation(self):
        limits = dict(affinity=4, quota_millis=4000, memory_available_bytes=1 << 30)
        for changes in (dict(argv_sha256="9"*64), dict(command_sha256="9"*64),
                        dict(option="--unsupported"), dict(insert_at=9)):
            with self.subTest(changes=changes), self.verified(capacity=limits, **changes) as (env, read):
                self.invoke(env, ["newtool", "input", "output"], ["input", "output"])
                row, = read()
                self.assertEqual(row["action"], "skip")
                self.assertEqual(row["before_sha256"], row["after_sha256"])
        with self.verified(capacity=limits) as (env, read):
            self.invoke(env, ["newtool", "--jobs=1", "input", "output"], ["--jobs=1", "input", "output"])
            (self.bin / "newtool").write_text(PROGRAM + "\n# different binary\n")
            self.invoke(env, ["newtool", "input", "output"], ["input", "output"])
            self.assertEqual([row["reason"] for row in read()],
                             ["different_invocation", "executable_mismatch"])

    def test_fast_entry_checks_live_affinity(self):
        limits = dict(affinity=4, quota_millis=4000, memory_available_bytes=1 << 30)
        with self.verified(capacity=limits) as (env, read):
            core = min(os.sched_getaffinity(0))
            proc = subprocess.run(["newtool", "input", "output"], cwd=self.root,
                                  env=env, input=PAYLOAD, capture_output=True, timeout=10,
                                  preexec_fn=lambda: os.sched_setaffinity(0, {core}))
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, PAYLOAD)
            self.assertNotIn(b"--jobs", proc.stderr)
            row, = read()
            self.assertEqual((row["action"], row["limits"]["affinity"]), ("skip", 1))

    def test_no_wrapper_if_probe_or_temporary_directory_unavailable(self):
        with self.verified(capacity=Mock(side_effect=OSError())) as (env, read):
            self.assertEqual(env, self.env)
            self.assertEqual(read(), [])
        with patch("agentboost.path_wrapper.tempfile.TemporaryDirectory", side_effect=OSError()):
            with self.verified() as (env, read):
                self.assertEqual(env, self.env)
                self.assertEqual(read(), [])

    def test_bash_and_wrapper_have_disjoint_rewrite_paths(self):
        n = self.workers()
        # An independently verified literal absolute invocation for the Bash
        # planner. The PATH wrapper only receives by-name invocations.
        argv = [str(self.make), "all"]
        direct = " ".join(argv)
        bash_rule = dict(self.rule, bash=True, kind="verified_parallel", max_workers=n,
                         command_sha256=digest(direct.encode()),
                         argv_sha256=digest(json.dumps(argv, separators=(",", ":")).encode()),
                         proof_sha256="d"*64, help_sha256="e"*64)
        for cmd in ("make all", "./build.sh all", direct):
            with self.subTest(cmd=cmd), self.wrapped() as (env, read):
                changed, plan = plan_bash(cmd, cwd=str(self.root), workspace=str(self.root),
                                          tools={str(self.make): bash_rule})
                self.invoke(env, ["/bin/bash", "-c", changed], [f"-j{n}", "all"],
                            path=env["PATH"] if cmd == direct else self.env["PATH"])
                self.assertEqual(plan["action"], "applied" if cmd == direct else "skip")
                if cmd == direct:
                    self.assertEqual(read(), [])
                else:
                    self.event(read, "applied")


if __name__ == "__main__":
    unittest.main()
