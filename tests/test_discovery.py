"""Offline discovery, equivalence checks and reuse of a verified Bash plan."""
from dataclasses import replace
import hashlib
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import Mock

from agentboost.bash import plan_bash
from agentboost.discovery import Trial, discover_option, inventory, qualify


class OptionDiscoveryTest(unittest.TestCase):
    def test_help_declarations(self):
        for text, option in (
            ("  --threads=#     concurrency", "--threads"),
            ("  -j N    run N jobs", "-j"),
            ("  --jobs=N", "--jobs"),
            ("  -j [N], --jobs[=N]    Allow N jobs at once", "--jobs"),
            ("  -j WORKERS, --workers WORKERS\n    Run concurrently", "--workers"),
            ("  --numprocesses=numprocesses", "--numprocesses"),
            ("  --processes=PROCESSES", "--processes"),
            ("  -P MAX, --max-procs=MAX", "--max-procs"),
            ("  --threads <number>\n  --threads=COUNT", "--threads"),
        ):
            with self.subTest(text=text):
                self.assertEqual(discover_option(text), (option, None))

    def test_unusable_help(self):
        for text, reason in (
            (None, "bad_help"), (b"--jobs=N", "bad_help"),
            ("--jobs=N\x00", "bad_help"), ("--jobs=N\n" + "x" * 65536, "bad_help"),
            ("--jobs=N " + "x" * 512, "no_parallel_option"),
            ("Example: run --jobs=4\n  --job-name=N", "no_parallel_option"),
            ("--threads=N\n--jobs=N", "ambiguous_help"),
            ("--jobs=N iterations per worker", "per_worker_risk"),
            ("--threads=#   EACH THREAD gets the full input", "per_worker_risk"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(discover_option(text), (None, reason))


class QualificationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.exe = self.root / "unfamiliar"
        self.exe.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.exe.chmod(0o700)
        self.argv = (str(self.exe), "input", "output")
        self.items = ("a", "b", "c", "d")
        self.scope = "a" * 64
        self.guest = dict(affinity=8, quota_millis=4000, memory_available_bytes=2048 << 20)
        self.budget = dict(max_workers=8, worker_bytes=128 << 20, reserve_bytes=256 << 20)
        self.base = Trial(0, True, self.items, "b" * 64, 4.0, 3.8, 1)
        self.fast = replace(self.base, completed=self.items[::-1], wall_s=1.2,
                            cpu_s=4.1, active_workers=4)
        self.help = Mock(return_value="--jobs=N   number of jobs")
        self.evaluate = Mock(side_effect=[self.base, self.fast, self.fast, self.base])
        self.args = dict(cwd=str(self.root), sha256=hashlib.sha256(self.exe.read_bytes()).hexdigest(),
                         items=self.items, budget=self.budget, guest=self.guest,
                         scope_sha256=self.scope, help_reader=self.help,
                         evaluate=self.evaluate, isolated=True)

    def qualify(self, argv=None, **kw):
        return qualify(self.argv if argv is None else argv, **{**self.args, **kw})

    def plan(self, rule, command=None, guest=None, cwd=None):
        return plan_bash(command or shlex.join(self.argv), cwd=cwd or self.root,
                         workspace=self.root, tools={str(self.exe): rule},
                         guest=self.guest if guest is None else guest)

    def test_abba_and_bash_use_same_candidate(self):
        rule, audit = self.qualify()
        self.assertEqual((audit["reason"], audit["trials"], audit["model_calls"]),
                         ("verified_parallelism", 4, 0))
        self.help.assert_called_once_with((str(self.exe), "--help"))
        candidate = (str(self.exe), "--jobs=4", "input", "output")
        self.assertEqual([call.args[0] for call in self.evaluate.call_args_list],
                         [self.argv, candidate, candidate, self.argv])
        tools = inventory(self.argv, rule, scope_sha256=self.scope)
        self.assertEqual(tools, {str(self.exe): rule})
        changed, rec = self.plan(tools[str(self.exe)])
        self.assertEqual(changed, shlex.join(candidate))
        self.assertEqual((rec["workers"], rec["source"]), (4, "verified_help"))
        self.assertEqual(rec["proof_sha256"], rule["proof_sha256"])
        self.assertEqual(rec["effective_argv"], list(candidate))

    def test_isolated_module_and_script_insert_after_entrypoint(self):
        for entry in (("-I", "-m", "batch"), ("-I", "batch.py")):
            prefix = (str(self.exe), *entry)
            original = (*prefix, "input")
            candidate = (*prefix, "-j4", "input")
            read = Mock(return_value="-j N    number of jobs")
            run = Mock(side_effect=[self.base, self.fast, self.fast, self.base])
            rule, _ = self.qualify(original, help_reader=read, evaluate=run)
            read.assert_called_once_with((*prefix, "--help"))
            self.assertEqual(run.call_args_list[1].args[0], candidate)
            self.assertEqual(self.plan(rule, shlex.join(original))[0], shlex.join(candidate))

    def test_no_callbacks_without_trusted_scope_work_or_capacity(self):
        for kw, reason in (
            (dict(isolated=False), "requires_isolated_snapshot"),
            (dict(scope_sha256="x"), "requires_isolated_snapshot"),
            (dict(sha256="c" * 64), "executable_mismatch"),
            (dict(items=["x", "x"]), "unproven_work"), (dict(items=["x"]), "unproven_work"),
            (dict(budget=dict(self.budget, worker_bytes=0)), "bad_budget"),
            (dict(budget=dict(self.budget, max_workers=True)), "bad_budget"),
            (dict(guest=dict(self.guest, quota_millis=1900)), "no_headroom"),
            (dict(guest=dict(self.guest, memory_available_bytes=384 << 20)), "no_headroom"),
            (dict(guest=dict(self.guest, affinity=1)), "no_headroom"),
            (dict(guest={}), "unknown_capacity"),
        ):
            with self.subTest(kw=kw):
                self.assertEqual(self.qualify(**kw)[1]["reason"], reason)
        self.help.assert_not_called()
        self.evaluate.assert_not_called()

    def test_reject_conflicts_and_nonliteral_commands_before_help(self):
        for flag in ("-j", "-j4", "-P2", "-T4", "-n", "--threads=1", "--workers",
                     "--processes=3", "--numprocesses=2", "--jobserver-auth=1", "-c",
                     "--", "@args", "--version", "--help"):
            with self.subTest(flag=flag):
                self.assertEqual(self.qualify((*self.argv, flag))[1]["reason"],
                                 "fixed_or_ambiguous_options")
        link = self.root / "link"
        link.symlink_to(self.exe)
        for command in (("./unfamiliar",), (str(link),), (str(self.exe), "-I", "-m"),
                        (*self.argv, "$(date)"), (*self.argv, "x" * 16384)):
            self.assertEqual(self.qualify(command)[1]["reason"], "unsupported_command")
        self.help.assert_not_called()
        self.evaluate.assert_not_called()

    def test_help_failure_never_trials(self):
        self.help.side_effect = TimeoutError()
        self.assertEqual(self.qualify()[1]["reason"], "help_unavailable")
        self.evaluate.assert_not_called()

    def test_reject_changed_work_even_with_passing_score(self):
        for row, reason in (
            (replace(self.fast, completed=self.items * 4), "work_mismatch"),
            (replace(self.fast, completed=("a", "b", "b", "d")), "work_mismatch"),
            (replace(self.fast, completed=("a", "b")), "work_mismatch"),
            (replace(self.fast, result_sha256="c" * 64), "result_mismatch"),
            (replace(self.fast, passed=False), "trial_failed"),
            (replace(self.fast, exit_code=1), "trial_failed"),
            (replace(self.fast, wall_s=float("nan")), "trial_failed"),
            (replace(self.fast, cpu_s=0), "trial_failed"),
            (replace(self.fast, active_workers=5), "excess_workers"),
            (replace(self.fast, active_workers=1), "no_multicore_evidence"),
            (replace(self.fast, cpu_s=1.1), "no_multicore_evidence"),
        ):
            with self.subTest(row=row):
                rule, audit = self.qualify(evaluate=Mock(side_effect=[self.base, row]))
                self.assertIsNone(rule)
                self.assertEqual((audit["reason"], audit["trials"]), (reason, 2))

    def test_skip_already_parallel_and_unrepeatable_savings(self):
        for row in (replace(self.base, active_workers=2), replace(self.base, cpu_s=7.0)):
            run = Mock(return_value=row)
            self.assertEqual(self.qualify(evaluate=run)[1]["reason"], "already_parallel")
            run.assert_called_once_with(self.argv)
        slow = replace(self.fast, wall_s=3.9, cpu_s=7.0)
        run = Mock(side_effect=[self.base, self.fast, slow, self.base])
        self.assertEqual(self.qualify(evaluate=run)[1]["reason"], "no_repeatable_gain")

    def test_cache_hit_is_private_and_invalidated_by_changed_job(self):
        cache = {}
        rule, _ = self.qualify(cache=cache)
        rule["max_workers"] = 99
        again, audit = self.qualify(cache=cache)
        self.assertTrue(audit["cache_hit"])
        self.assertEqual((again["max_workers"], audit["trials"]), (4, 0))
        self.assertEqual((self.help.call_count, self.evaluate.call_count), (1, 4))
        for kw in (dict(scope_sha256="c" * 64), dict(items=("a", "b", "c", "x")),
                   dict(argv=(*self.argv, "extra")), dict(guest=dict(self.guest, affinity=2))):
            read = Mock(return_value="no flags")
            self.assertFalse(self.qualify(cache=cache, help_reader=read, **kw)[1]["cache_hit"])
            self.assertTrue(self.qualify(cache=cache, help_reader=read, **kw)[1]["cache_hit"])
            self.assertEqual(read.call_count, 1)
        self.assertEqual(self.evaluate.call_count, 4)

    def test_allow_only_identical_directory_prefix(self):
        rule, _ = self.qualify()
        body = shlex.join(self.argv)
        prefix = f"cd {self.root} && "
        original = prefix + body
        effective, plan = self.plan(rule, original)
        self.assertEqual(effective, prefix + shlex.join([self.argv[0], "--jobs=4", *self.argv[1:]]))
        self.assertEqual(plan["before_sha256"], hashlib.sha256(original.encode()).hexdigest())
        self.assertEqual(plan["after_sha256"], hashlib.sha256(effective.encode()).hexdigest())
        self.assertEqual(plan["verified_body_sha256"], rule["command_sha256"])
        self.assertEqual(plan["proof_sha256"], rule["proof_sha256"])
        self.assertEqual(self.plan(rule, original, cwd=self.root / "other")[0], original)
        for sample in (original+"; echo $?", original+" 2>&1", original+" > file",
                       original+" | cat", original+" changed", original+" --jobs=2",
                       prefix+original, "cd .. && "+body, prefix+" "+body,
                       f"cd {self.root}/sub && "+body):
            self.assertEqual(self.plan(rule, sample)[0], sample)
        self.assertEqual(self.plan(dict(rule, command_sha256="a"*64), original)[0], original)
        self.assertEqual(self.plan(rule, original, guest=dict(self.guest, affinity=1))[0], original)

    def test_recheck_scope_invocation_binary_and_capacity(self):
        rule, _ = self.qualify()
        self.assertFalse(inventory(self.argv, rule, scope_sha256="d" * 64))
        self.assertFalse(inventory((*self.argv, "other"), rule, scope_sha256=self.scope))
        for suffix in (" other", " > file", "; echo $?", " | cat", " --jobs=2"):
            command = shlex.join(self.argv) + suffix
            self.assertEqual(self.plan(rule, command)[0], command)
        other = self.root / "other"
        other.mkdir()
        self.assertEqual(self.plan(rule, cwd=other)[1]["reason"], "different_invocation")
        self.assertEqual(self.plan(rule, guest=dict(self.guest, affinity=2))[1]["reason"],
                         "untested_parallelism")
        for change in (dict(option="--jobs;echo"), dict(proof_sha256=""), dict(insert_at=99)):
            self.assertEqual(self.plan(dict(rule, **change))[1]["reason"], "invalid_evidence")
        self.exe.write_bytes(b"#!/bin/sh\nexit 1\n")
        self.assertEqual(self.plan(rule)[1]["reason"], "executable_mismatch")


    def test_lookup_miss_never_retrains(self):
        self.assertEqual(self.qualify(cache={}, cache_only=True)[1]["reason"], "cache_miss")
        self.help.assert_not_called()
        self.evaluate.assert_not_called()

    def test_evaluation_failure_is_not_an_approval(self):
        for evaluator, reason in (
                (Mock(side_effect=TimeoutError()), "trial_failed"),
                (Mock(return_value=replace(self.base, completed=None)), "work_mismatch")):
            self.assertEqual(self.qualify(evaluate=evaluator)[1]["reason"], reason)
