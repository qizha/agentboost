"""Bash planning may add one option to a verified program, preserving the shell."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agentboost.bash import plan_bash


CPU = "cpu --cpu-max-prime=10000 --events=100000 --time=0 run"


class BashPlanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "output").mkdir()
        self.guest = dict(affinity=8, quota_millis=4000, memory_available_bytes=8 << 30)
        self.tools = {}
        self.program = self.register("work/input/sysbench")
        self.cmd = f"{self.program} {CPU}"

    def register(self, name, kind="sysbench", version="1.0.20"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # A non-zero child exit distinguishes child status from the trailing echo.
        path.write_bytes(b'#!/bin/sh\npwd\nprintf "%s\\n" "$@"\necho diagnostic >&2\nexit 17\n')
        path.chmod(0o700)
        self.tools[str(path)] = dict(
            bash=True, kind=kind, version=version, default_parallelism="single",
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(), max_workers=4,
            worker_bytes=128 << 20, reserve_bytes=256 << 20,
        )
        return str(path)

    def check(self, command, expected=None, workers=0):
        result, plan = plan_bash(command, cwd=str(self.root), workspace=str(self.root),
                                 tools=self.tools, guest=self.guest)
        self.assertEqual(result, command if expected is None else expected)
        self.assertEqual(plan["original_command"], command)
        self.assertEqual(plan["effective_command"], result)
        self.assertEqual(plan["action"], "applied" if workers else "skip")
        self.assertEqual(plan["workers"], workers)
        self.assertTrue(plan["reason"])
        self.assertGreaterEqual(plan["decision_ns"], 0)
        return plan

    def test_option_order_preserves_original_words(self):
        for args in ("cpu run --cpu-max-prime=10000 --events=100000 --time=0",
                     "--time=0 cpu --events=500 run", "cpu --time=0 run --events=500"):
            command = f'cd {self.root}/work && ./input/sysbench {args} > result 2>&1; echo "EXIT=$?"'
            self.check(command, command.replace("sysbench ", "sysbench --threads=4 "), 4)
        for args in ("cpu run run", "run cpu", "cpu run other", "cpu cpu run",
                     "cpu --threads=1 run", "cpu run --events=3", "cpu run --"):
            self.check(f"{self.program} {args} --events=500 --time=0")
        self.check(f"{self.program} --version")

    def test_three_recorded_bash_forms(self):
        a = self.register("extracted/input/sysbench")
        b = self.register("extract/input/sysbench")
        out = self.root / "output/stdout.txt"
        for program, cwd, command in (
            (a, self.root / "extracted",
             f'cd {self.root}/extracted && ./input/sysbench {CPU} > {out} '
             '2>/tmp/sysbench_stderr.txt; echo "EXIT_CODE=$?"'),
            (b, self.root / "extract/input",
             f'cd {self.root}/extract/input && ./sysbench {CPU} > {out} 2>&1; echo "EXIT_CODE=$?"'),
            (self.program, self.root,
             f'{self.cmd} > {out} 2> {self.root}/work/stderr.txt; echo "exit=$?"'),
        ):
            with self.subTest(command=command):
                changed = command.replace(CPU, "--threads=4 " + CPU)
                row = self.check(command, changed, 4)
                self.assertEqual(row["program"], program)
                self.assertEqual(row["cwd"], str(cwd))
                self.assertEqual(row["program_sha256"], self.tools[program]["sha256"])
                self.assertEqual(row["redirections"]["stdout"], str(out))
                self.assertEqual(row["before_sha256"], hashlib.sha256(command.encode()).hexdigest())
                self.assertEqual(row["after_sha256"], hashlib.sha256(changed.encode()).hexdigest())
                self.check(changed)
        self.assertFalse(out.exists())

    def test_native_shell_keeps_workdir_outputs_and_exit_status(self):
        stdout, stderr = self.root / "output/stdout.txt", self.root / "work/stderr.txt"
        original = (f'cd {self.root}/work && ./input/sysbench  {CPU} > {stdout} '
                    f'2>{stderr}; echo "EXIT_CODE=$?"')
        effective = original.replace("sysbench", "sysbench --threads=4")
        self.check(original, effective, 4)
        for command, added in [(original, []), (effective, ["--threads=4"])]:
            proc = subprocess.run(["/bin/sh", "-c", command], cwd=self.root,
                                  capture_output=True, text=True, check=True, timeout=5)
            self.assertEqual((proc.stdout, proc.stderr), ("EXIT_CODE=17\n", ""))
            self.assertEqual(stderr.read_text(), "diagnostic\n")
            self.assertEqual(stdout.read_text().splitlines(),
                             [str(self.root / "work"), *added, *CPU.split()])

    def test_skip_shell_syntax_outside_the_supported_subset(self):
        for command in (
            self.cmd + " | cat", self.cmd + " && true", self.cmd + " || false",
            self.cmd + "; echo done", self.cmd + " &", self.cmd + "\necho done",
            self.cmd + " > $OUT", self.cmd + " > $(pwd)/output/out",
            self.cmd + ' 2> "`pwd`/log"', self.cmd + " > >(cat)",
            self.cmd + "; echo \"exit=$? $(date)\"",
            self.cmd.replace("100000", "$EVENTS"), self.cmd.replace("100000", "${EVENTS}"),
            f"cd $DIR && {self.cmd}", f"cd {self.root}/missing && {self.cmd}",
            f"env A=1 {self.cmd}", f"echo '{self.cmd}'", f"({self.cmd})",
            f"sysbench {CPU}", f"{self.root}/unregistered {CPU}",
        ):
            with self.subTest(command=command):
                self.check(command)

    def test_require_explicit_permission_and_matching_executable(self):
        rule = self.tools[self.program]
        del rule["bash"]
        self.check(self.cmd)
        rule["bash"] = False
        self.check(self.cmd)
        rule["bash"] = True
        link = self.root / "link"
        link.symlink_to(self.program)
        self.tools[str(link)] = rule
        self.check(f"{link} {CPU}")
        Path(self.program).write_bytes(b"changed")
        self.check(self.cmd)
        self.tools.clear()
        self.check(self.cmd)

    def test_relocated_copy_requires_unique_permission_and_digest(self):
        relocated = self.register("other/input/sysbench")
        del self.tools[relocated]
        cmd = f"{relocated} {CPU}"
        self.check(cmd)
        rule = self.tools[self.program]
        rule["bash_relocatable"] = True
        self.check(cmd, f"{relocated} --threads=4 {CPU}", 4)
        self.tools[str(self.root / "alt/sysbench")] = dict(rule, max_workers=2)
        self.check(cmd)
        del self.tools[str(self.root / "alt/sysbench")]
        self.tools[relocated] = dict(rule, bash=False)
        self.check(cmd)
        del self.tools[relocated]
        Path(relocated).write_bytes(b"unrecognized binary")
        self.check(cmd)
        with tempfile.TemporaryDirectory() as outside:
            external = Path(outside).resolve() / "sysbench"
            external.write_bytes(Path(self.program).read_bytes())
            external.chmod(0o700)
            self.check(f"{external} {CPU}")

    def test_fixed_parallelism_workload_and_resource_budget(self):
        for flag in ("--threads=1", "--threads=8", "--threads 4", "-T2", "--num-threads=4"):
            with self.subTest(flag=flag):
                self.check(f"{self.program} {flag} {CPU}")
        self.check(self.cmd.replace("--time=0", "--time=10"))
        self.check(self.cmd.replace("--events=100000", "--events=0"))
        self.guest["quota_millis"] = 2500
        self.check(self.cmd, f"{self.program} --threads=2 {CPU}", 2)
        self.guest["quota_millis"] = 1000
        self.check(self.cmd)
        self.guest.update(quota_millis=4000, memory_available_bytes=384 << 20)
        self.check(self.cmd)

    @patch.dict(os.environ, {}, clear=True)
    def test_encoders_need_explicit_output_equivalence(self):
        source = self.root / "input.bin"
        source.write_bytes(b"a" * 512)
        for kind, version in (("xz", "5.4.1"), ("zstd", "1.5.5")):
            with self.subTest(kind=kind):
                exe = self.register(kind, kind, version)
                self.tools[exe]["unit_bytes"] = 64
                args = f"--stdout {source} > {self.root}/output/compressed"
                self.check(f"{exe} {args}")
                self.tools[exe]["allow_equivalent_output"] = True
                self.check(f"{exe} {args}", f"{exe} -T4 {args}", 4)
                self.check(f"{exe} -T0 {args}")
