"""Tool rules are independent of case IDs, filenames and event counts."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agentboost.tool_policy import dispatch_process


class ToolPolicyTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name).resolve()
        tool = self.home / "tool"
        tool.write_bytes(b"fixture for executable identity only")
        tool.chmod(0o700)
        self.exe = str(tool)
        self.rule = dict(kind="sysbench", version="1.0.20", max_workers=6,
                         sha256=hashlib.sha256(tool.read_bytes()).hexdigest(),
                         worker_bytes=128, reserve_bytes=128)
        self.tools = {self.exe: self.rule}
        self.probe = Mock(return_value=dict(affinity=6, quota_millis=4500,
                                            memory_available_bytes=512))
        self.send = Mock(return_value=73)

    def invoke(self, args, *, reason=None, workers=0, enabled=True):
        self.send.reset_mock()
        self.probe.reset_mock()
        argv = [self.exe, *args]
        original = tuple(argv)
        result, receipt = dispatch_process(argv, self.send, tools=self.tools,
                                           guest=self.probe, enabled=enabled)
        self.assertEqual(result, 73)
        self.assertEqual(tuple(argv), original)
        self.assertGreaterEqual(receipt["decision_ns"], 0)
        self.assertNotIn(self.exe, repr(receipt))
        self.assertEqual(receipt["workers"], workers)
        if workers:
            option = "--threads=" if self.rule["kind"] == "sysbench" else "-T"
            self.send.assert_called_once_with((self.exe, option + str(workers), *args))
            self.probe.assert_called_once_with()
            self.assertEqual(receipt["action"], "applied")
            self.assertNotEqual(receipt["before_sha256"], receipt["after_sha256"])
        else:
            self.send.assert_called_once_with(original)
            self.assertEqual(receipt["action"], "skip")
            if reason:
                self.assertEqual(receipt["reason"], reason)
            self.assertEqual(receipt["before_sha256"], receipt["after_sha256"])

    def test_new_event_totals_and_resource_limits(self):
        args = ["cpu", "--events=4719", "--time=0", "--cpu-max-prime=391", "run"]
        self.invoke(args, workers=3)
        self.probe.return_value["memory_available_bytes"] = 4096
        self.invoke(["cpu", "--time=0", "--events=7642", "run"], workers=4)
        self.invoke(["cpu", "--events=2", "--time=0", "run"], workers=2)
        self.probe.return_value["quota_millis"] = 1000
        self.invoke(args, reason="no_headroom")

    def test_ambiguous_or_existing_options_pass_through_without_probing(self):
        args = ["cpu", "--events=500", "--time=0", "run"]
        for extra in ("--threads=1", "--threads=4", "--time=0", "--events=0",
                      "--report-interval=1", "--", "-T8", "--cpu-max-prime=1"):
            self.invoke(args[:-1] + [extra, "run"])
            self.probe.assert_not_called()
        for other in (["cpu", "--events=500", "run"], ["cpu", "--events=0", "--time=0", "run"],
                      ["cpu", "--time=20", "--events=500", "run"], ["memory", *args[1:]]):
            self.invoke(other)
            self.probe.assert_not_called()
        self.rule["default_parallelism"] = "auto"
        self.invoke(args, reason="already_parallel")
        self.probe.assert_not_called()

    def test_manifest_and_disabled(self):
        args = ["cpu", "--events=2000", "--time=0", "run"]
        self.invoke(args, enabled=False, reason="disabled")
        self.rule["version"] = "2.0.0"
        self.invoke(args, reason="unsupported_version")
        self.rule.update(version="1.0.20", min_events=2001)
        self.invoke(args, reason="small_workload")
        self.rule["min_events"] = 100
        Path(self.exe).write_bytes(b"different binary")
        self.invoke(args, reason="executable_mismatch")
        self.tools.clear()
        self.invoke(args, reason="unknown_tool")
        self.probe.assert_not_called()

    @patch.dict(os.environ, {}, clear=True)
    def test_compression_preserves_files_and_uses_input_size(self):
        self.rule.update(default_parallelism="single", unit_bytes=64)
        for kind, version in [("xz", "5.4.1"), ("zstd", "1.5.5")]:
            with self.subTest(kind=kind):
                self.rule.update(kind=kind, version=version, allow_equivalent_output=False)
                source = self.home / ("first time " + kind + ".dat")
                source.write_bytes(b"d" * 177)
                args = ["-2", "--stdout", str(source)]
                self.invoke(args, reason="exact_output_required")
                self.rule["allow_equivalent_output"] = True
                self.invoke(args, workers=2)
                new = self.home / ("new." + kind + ".dat")
                new.write_bytes(b"b" * 411)
                self.invoke(["-k", str(new)], workers=3)
                self.invoke(["-d", *args])
                self.invoke(["-T0", *args])
                self.invoke(["-qT2", *args])
                self.invoke([*args, str(new)], reason="multiple_inputs")
                self.invoke(["--stdout", "relative.dat"])
                if kind == "xz":
                    self.invoke([str(source)])
                    with patch.dict(os.environ, {"XZ_OPT": "-T4"}):
                        self.invoke(args, reason="environment_options")
                else:
                    self.invoke(["-o", str(new) + ".out", str(new)], workers=3)
                new.write_bytes(b"x")
                self.invoke(["-k", str(new)], reason="small_workload")
                self.probe.assert_not_called()

    def test_opaque_and_failure_never_replayed(self):
        text = "cd /tmp && something | command"
        got, receipt = dispatch_process(text, self.send, tools=self.tools, guest=self.probe)
        self.assertEqual((got, receipt["reason"]), (73, "opaque_command"))
        self.send.assert_called_once_with(text)
        self.probe.assert_not_called()
        self.send.side_effect = TimeoutError("timeout")
        with self.assertRaises(TimeoutError):
            self.invoke(["cpu", "--events=3417", "--time=0", "run"])
        self.send.assert_called_once()
