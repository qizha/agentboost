from collections import Counter
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from agentboost.batches import run_batches


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.capacity = dict(affinity=8, quota_millis=4500, memory_available_bytes=640)
        self.options = dict(guest=self.capacity, max_workers=8, worker_bytes=100,
                            reserve_bytes=100)

    def run_wave(self, n, call=lambda i: i, **options):
        return run_batches(range(n), call, **{**self.options, **options})

    def test_unseen_inputs_are_not_duplicated_and_results_keep_order(self):
        seen = []
        def work(i):
            seen.append(i)
            return i * i
        with patch("agentboost.batches.monotonic", side_effect=[0, 1, 1, 2, 2, 3]):
            result, rows = self.run_wave(9, work)
        self.assertEqual(Counter(seen), Counter(range(9)))
        self.assertEqual(result, [i*i for i in range(9)])
        self.assertEqual([r["workers"] for r in rows], [2, 4, 3])
        self.assertEqual([r["throughput"] for r in rows], [2, 4, 3])
        self.assertEqual(rows[0]["limits"]["quota"], 4)
        self.assertEqual(rows[-1]["next_workers"], 0)

    def test_consecutive_small_batches_do_not_stay_at_two_forever(self):
        times = [0, .03, 1, 1.03, 2, 2.03, 3, 3.03, 4, 4.04]
        with patch("agentboost.batches.monotonic", side_effect=times):
            results, rows = self.run_wave(16)
        self.assertEqual(results, list(range(16)))
        self.assertEqual([r["workers"] for r in rows], [2, 2, 4, 4, 4])
        self.assertAlmostEqual(rows[1]["sample_s"], .06)
        self.assertEqual(rows[1]["reason"], "try_more")

    def test_no_gain_reduces_only_future_work(self):
        with patch("agentboost.batches.monotonic", side_effect=[0, 1, 1, 3, 3, 4, 4, 5]):
            _, rows = self.run_wave(10)
        self.assertEqual([r["workers"] for r in rows], [2, 4, 2, 2])
        self.assertEqual(rows[1]["reason"], "no_throughput_gain")

    def test_uneven_or_short_samples_do_not_trigger_growth(self):
        with patch("agentboost.batches.monotonic", side_effect=[0, 1, 1, 1.01, 2, 3]):
            _, rows = self.run_wave(6, units=lambda item: 9 if not item else 1)
        self.assertEqual(rows[0]["reason"], "uneven_work")
        self.assertEqual(rows[0]["units"], 10)
        self.assertEqual(rows[1]["reason"], "short_batch")
        self.assertEqual([r["workers"] for r in rows], [2, 2, 2])

    def test_stalls_reduce_concurrency_and_counter_resets_are_ignored(self):
        for key in ("io_pressure", "memory_pressure", "cpu_throttled"):
            def snap(n):
                return {**self.capacity, key + "_us": n}
            probe = Mock(side_effect=[snap(50000), snap(400000), snap(60000), snap(5),
                                      snap(5), snap(5)])
            with patch("agentboost.batches.monotonic", side_effect=[0, 1, 1, 2, 2, 3]):
                _, rows = self.run_wave(4, guest=probe)
            self.assertEqual(rows[0]["reason"], key)
            self.assertEqual(rows[0]["pressure_ratios"][key], .35)
            self.assertEqual(rows[1]["pressure_ratios"], {})
            self.assertEqual([r["workers"] for r in rows], [2, 1, 1])

    def test_capacity_change_and_unavailable_probes(self):
        low = dict(self.capacity, memory_available_bytes=210)
        probe = Mock(side_effect=[self.capacity, low, low, low, low, low])
        _, rows = self.run_wave(4, guest=probe)
        self.assertEqual([r["workers"] for r in rows], [2, 1, 1])
        for guest in (None, Mock(side_effect=TimeoutError), dict(self.capacity, affinity=1),
                      dict(self.capacity, quota_millis=850), dict(self.capacity, io_pressure=True)):
            _, rows = self.run_wave(3, guest=guest)
            self.assertTrue(all(r["workers"] == 1 for r in rows))

    def test_skips_and_invalid_input(self):
        probe = Mock(side_effect=AssertionError("unexpected probe"))
        for changes in (dict(enabled=False), dict(worker_bytes=None), dict(max_workers=1)):
            result, rows = self.run_wave(4, guest=probe, **changes)
            self.assertEqual(result, list(range(4)))
            self.assertEqual(rows[0]["workers"], 1)
        self.assertEqual(self.run_wave(0, guest=probe), ([], []))
        self.assertEqual(self.run_wave(1, guest=probe)[0], [0])
        work = Mock()
        for options in (dict(units=lambda i: float("nan") if i else 1), dict(max_workers=0),
                        dict(min_batch_s=-1), dict(reserve_bytes=-10)):
            with self.assertRaises(ValueError):
                self.run_wave(3, work, **options)
        work.assert_not_called()

    def test_do_not_retry_or_dispatch_next_wave_after_failure(self):
        started = []
        def fail(i):
            started.append(i)
            if i == 0:
                raise subprocess.CalledProcessError(2, ["tool"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_wave(8, fail)
        self.assertEqual(started.count(0), 1)
        self.assertTrue(set(started) <= {0, 1})

    def test_two_subprocess_callbacks_overlap_and_return_in_order(self):
        barrier = threading.Barrier(2, timeout=10)
        def invoke(i):
            barrier.wait()
            return subprocess.check_output(
                [sys.executable, "-I", "-B", "-c", "import sys; print(sys.argv[1])", str(i)],
                timeout=10, text=True).strip()
        result, rows = self.run_wave(2, invoke)
        self.assertEqual(result, ["0", "1"])
        self.assertEqual(rows[0]["workers"], 2)
        self.assertGreater(rows[0]["elapsed_s"], 0)
