import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import agentboost
from agentboost.probe import cpu_quota, memory_available, sample


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.suite = agentboost.load(["parallel"])
        self.argv = ["./input/tool", "work", "--events=100000"]
        self.policy = dict(tool=self.argv[0], option="--threads", shared_total=True,
                           default_parallelism="single", max_workers=4, work_units=100000,
                           worker_bytes=128, reserve_bytes=64)
        self.cap = dict(affinity=8, quota_millis=3500, memory_available_bytes=4096)
        self.probe = Mock(return_value=self.cap)
        self.run = Mock(return_value=42)

    def send(self, **changes):
        kw = dict(approved_argv=tuple(self.argv), insert_at=1, policy=self.policy,
                  guest=self.probe, allow_parallel=True)
        kw.update(changes)
        self.run.reset_mock()
        return self.suite.dispatch(self.argv, self.run, **kw)

    def skip(self, reason=None, **changes):
        _, receipt = self.send(**changes)
        self.run.assert_called_once_with(tuple(self.argv))
        self.assertEqual(receipt["action"], "skip")
        if reason:
            self.assertEqual(receipt["reason"], reason)
        self.assertEqual(receipt["before_sha256"], receipt["after_sha256"])

    def test_applies_once_to_copy(self):
        before = self.argv.copy()
        result, receipt = self.send()
        self.assertEqual(result, 42)
        self.assertEqual(before, self.argv)
        self.run.assert_called_once_with((before[0], "--threads=3", *before[1:]))
        self.assertNotEqual(receipt["before_sha256"], receipt["after_sha256"])
        self.assertEqual((receipt["action"], receipt["workers"]), ("applied", 3))
        self.assertNotIn(self.argv[0], repr(receipt))
        self.probe.assert_called_once_with()

    def test_short_options(self):
        self.argv = ["/usr/bin/python3", "task.py"]
        self.policy.update(tool=self.argv[0], option="-T")
        self.send(insert_at=2, guest=dict(self.cap, quota_millis=-1))
        self.run.assert_called_once_with((*self.argv, "-T4"))

    def test_memory_and_work_limit(self):
        self.cap["memory_available_bytes"] = 320
        self.assertEqual(self.send()[1]["workers"], 2)
        self.cap["memory_available_bytes"] = 319
        self.skip("no_headroom")
        self.cap["memory_available_bytes"] = 4096
        self.policy["work_units"] = 2
        self.assertEqual(self.send()[1]["workers"], 2)

    def test_early_skip(self):
        for change in [dict(insert_at=0), dict(insert_at=9), dict(approved_argv=["other"]),
                       dict(allow_parallel=False), dict(allow_parallel=1),
                       dict(policy=dict(self.policy, default_parallelism="auto")),
                       dict(policy=dict(self.policy, default_parallelism="multi")),
                       dict(policy=dict(self.policy, shared_total=False)),
                       dict(policy=dict(self.policy, worker_bytes=0)),
                       dict(policy=dict(self.policy, option="--other"))]:
            self.skip(**change)
        for arg in ("-j4", "-T0", "-P", "--threads=1", "--num-threads", "--", "-c", "@file"):
            self.argv.append(arg)
            self.skip()
            self.argv.pop()
        self.probe.assert_not_called()

    def test_opaque(self):
        script = "one | two"
        out, receipt = self.suite.dispatch(script, lambda x: x)
        self.assertIs(out, script)
        self.assertEqual(receipt["reason"], "opaque_command")
        self.argv = ["bash", "-x", "task.sh"]
        self.skip("opaque_command")
        self.probe.assert_not_called()

    def test_unknown(self):
        self.skip("unknown_capacity", guest=dict(self.cap, quota_millis=0))
        self.skip("no_headroom", guest=dict(self.cap, affinity=1))
        self.skip("unknown_memory", guest=dict(affinity=4, quota_millis=-1))
        self.probe.side_effect = TimeoutError
        self.skip("probe_unavailable")

    def test_no_retry_on_error(self):
        self.run.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.send()
        self.run.assert_called_once()

    def test_disabled(self):
        self.suite = agentboost.load()
        self.skip("disabled")
        self.probe.assert_not_called()
        self.assertEqual(self.suite.prompt(), "")
        self.assertEqual(self.suite.references(), {})
        with self.assertRaises(RuntimeError):
            self.suite.triage("unread")


class SuiteTests(unittest.TestCase):
    def test_guidance_and_resources(self):
        both = agentboost.load(["guidance", "skill", "image"])
        self.assertIn("鲲鹏", both.prompt())
        self.assertIn("限定范围", both.prompt())
        self.assertNotIn("并发按沙箱规格", both.prompt())
        self.assertIn("并发按沙箱规格", agentboost.load(["guidance"]).prompt())
        self.assertEqual(agentboost.load(["image"]).prompt(), "")
        self.assertIn("agentboost/image.py", both.references())
        self.assertEqual(len(both.references()), 9)
        with self.assertRaises(ValueError):
            agentboost.load(["unspecified"])

    def test_original_triage(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "timings.csv"
            path.write_text("case,rep,pass,command,elapsed,status,verified\n"
                            "x,1,1,good,0.25,ok,true\nx,1,1,bad,10.0,failed,false\n")
            out = agentboost.load(["triage"]).triage(path, top=1)
            self.assertIn("good", out)
            self.assertNotIn("bad", out)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        (self.root / "p/leaf").mkdir(parents=True)
        (self.root / "cgroup.controllers").write_text("cpu memory")
        self.info = "MemAvailable:   100 kB\n"

    def test_v2(self):
        (self.root / "p/leaf/cpu.max").write_text("max 100000")
        (self.root / "p/cpu.max").write_text("175000 100000")
        self.assertEqual(cpu_quota("0::/p/leaf", self.root), 1750)
        (self.root / "p/leaf/memory.max").write_text("max")
        (self.root / "p/memory.max").write_text("10000")
        (self.root / "p/memory.current").write_text("400")
        self.assertEqual(memory_available("0::/p/leaf", self.root, self.info), 9600)
        self.assertEqual(memory_available("0::/", self.root, self.info), 102400)
        self.assertEqual(memory_available("0::/../", self.root, self.info), 0)

    def test_v1_hybrid(self):
        (self.root / "cpu/f").mkdir(parents=True)
        for d, quota in [("cpu", "-1"), ("cpu/f", "200000")]:
            (self.root / d / "cpu.cfs_quota_us").write_text(quota)
            (self.root / d / "cpu.cfs_period_us").write_text("100000")
        (self.root / "memory").mkdir()
        (self.root / "memory/memory.limit_in_bytes").write_text("8192")
        (self.root / "memory/memory.usage_in_bytes").write_text("4096")
        entries = "0::/\n1:cpu,cpuacct:/f\n2:memory:/"
        self.assertEqual(cpu_quota(entries, self.root), 2000)
        self.assertEqual(memory_available(entries, self.root, self.info), 4096)

    def test_private_leaf_inherits_only_undelegated_controllers(self):
        control = self.root / "cgroup.subtree_control"
        (self.root / "cpu.max").write_text("200000 100000")
        (self.root / "memory.max").write_text("10400")
        (self.root / "memory.current").write_text("400")
        control.write_text("io")
        self.assertEqual(cpu_quota("0::/p", self.root), 2000)
        self.assertEqual(memory_available("0::/p", self.root, self.info), 10000)
        control.write_text("cpu io")
        with self.assertRaises(OSError):
            cpu_quota("0::/p", self.root)
        self.assertEqual(memory_available("0::/p", self.root, self.info), 10000)
        control.write_text("memory")
        with self.assertRaises(OSError):
            memory_available("0::/p", self.root, self.info)
        self.assertEqual(cpu_quota("0::/p", self.root), 2000)

    def test_unverified_hierarchy_does_not_supply_capacity(self):
        with self.assertRaises(OSError):
            cpu_quota("0::/p", self.root)
        (self.root / "cgroup.subtree_control").write_text("")
        for entry in ("0::/p/leaf", "0::/absent"):
            with self.assertRaises(OSError):
                cpu_quota(entry, self.root)
        self.assertEqual(cpu_quota("0::/p", self.root), -1)
        self.assertEqual(memory_available("0::/p", self.root, self.info), 102400)

    def test_private_group_live_counters(self):
        from agentboost.probe import _private_limits
        names = ("cpu.max", "memory.max", "memory.current")
        fds = []
        for name, value in zip(names, ("250000 100000", "50000", "7000")):
            f = self.root / "p" / name
            f.write_text(value)
            fd = os.open(f, os.O_RDONLY)
            self.addCleanup(os.close, fd)
            fds.append(fd)
        self.assertEqual(_private_limits("0::/p", self.root, fds)[2], "7000")
        (self.root / "p/memory.current").write_text("12000")
        self.assertEqual(_private_limits("0::/p", self.root, fds)[2], "12000")
        with self.assertRaises(ValueError):
            _private_limits("0::/p", self.root, fds[::-1])
        with self.assertRaises(ValueError):
            _private_limits("0::/other", self.root, fds)
        os.set_inheritable(fds[0], True)
        with self.assertRaises(ValueError):
            _private_limits("0::/p", self.root, fds)

    def test_private_limits_intersect_visible_parent(self):
        pid = os.getpid()
        ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
        with patch("agentboost.probe._private_limits") as read, \
                patch("agentboost.probe.cpu_quota", return_value=3200), \
                patch("agentboost.probe.memory_available", return_value=4096):
            def measured():
                row = sample(pid, ticks, limit_fds=(3, 4, 5))
                return row["quota_millis"], row["memory_available_bytes"]
            read.return_value = ("200000 100000", "3072", "1024")
            self.assertEqual(measured(), (2000, 2048))
            read.return_value = ("max 100000", "max", "8192")
            self.assertEqual(measured(), (3200, 4096))
            read.return_value = ("400000 100000", "6000", "7999")
            self.assertEqual(measured(), (3200, 0))
            read.return_value = ("bad 0", "bad", "0")
            self.assertEqual(measured(), (0, 0))

    def test_wrong_identity(self):
        with self.assertRaises(RuntimeError):
            sample(os.getpid(), "0")
