"""Exercise a real structured tool and verify exact-once work across processes."""
import argparse
import json
import multiprocessing as mp
import os
import subprocess
import sys
import unittest


def _chunk(index, workers, count, barrier, sink):
    # The barrier guarantees that the child processes actually coexist.
    barrier.wait(timeout=10)
    start = count * index // workers
    end = count * (index + 1) // workers
    sink.send((os.getpid(), [(i, i * i) for i in range(start, end)]))
    sink.close()


def _command():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--items", type=int, required=True)
    args = parser.parse_args()
    ctx = mp.get_context("spawn")
    sync = ctx.Barrier(args.workers)
    jobs = []
    try:
        for index in range(args.workers):
            source, sink = ctx.Pipe(duplex=False)
            process = ctx.Process(target=_chunk, args=(index, args.workers, args.items, sync, sink))
            process.start()
            sink.close()
            jobs.append((process, source))
        result = []
        for process, source in jobs:
            if not source.poll(15):
                raise TimeoutError("worker timeout")
            result.append(source.recv())
            process.join(5)
            if process.exitcode != 0:
                raise RuntimeError("worker failed")
        print(json.dumps({"workers": len({pid for pid, _ in result}),
                          "rows": [pair for _, rows in result for pair in rows]}))
    finally:
        for process, source in jobs:
            source.close()
            if process.is_alive():
                process.terminate()
                process.join(5)


class ParallelCommandTest(unittest.TestCase):
    def test_same_work_two_real_workers(self):
        import agentboost

        argv = [sys.executable, "-I", "-B", os.path.abspath(__file__), "--items=257"]
        approved = tuple(argv)
        # Use deterministic limits here. Guest cgroup parsing has separate tests.
        policy = dict(tool=argv[0], option="--workers", max_workers=2,
                      default_parallelism="single", shared_total=True,
                      work_units=257, worker_bytes=32 << 20, reserve_bytes=64 << 20)
        guest = dict(affinity=2, quota_millis=2000, memory_available_bytes=256 << 20)
        calls = []

        def run(args):
            calls.append(args)
            return json.loads(subprocess.check_output(args, timeout=35))

        for modules, n in [((), 1), (("parallel",), 2)]:
            result, receipt = agentboost.load(modules).dispatch(
                argv, run, approved_argv=approved, insert_at=4, policy=policy,
                guest=guest, allow_parallel=True,
            )
            self.assertEqual(result["workers"], n)
            self.assertEqual(result["rows"], [[i, i * i] for i in range(257)])
            self.assertEqual(receipt["action"], "skip" if n == 1 else "applied")
        self.assertEqual(tuple(argv), approved)
        self.assertEqual(calls, [approved, approved[:4] + ("--workers=2",) + approved[4:]])


if __name__ == "__main__":
    _command()
