#!/usr/bin/env python3
"""Same-batch interleaved A/B benchmark for AgentBoost Host/Runtime Boost.

Protocol version: 2026-12-23.
Runs three live scenarios inside real Linux cgroup v2 (when run with root/sudo):
  1. swe_r2e_pytest_prewarm    : Generic manifest auto-discovery (packages_distributions) +
                                 think-time CoW Zygote pre-warming -> real `pytest` turns.
  2. parallel_build_t0_burst   : Harness parallel hint (make -j8) + t=0 single-NUMA 2c->8c burst.
  3. bouncer_hallucinated_burst: Hallucinating LLM asks for 8c on serial task -> 300ms Bouncer revokes to 2c.

Exports triage.py-compatible timings CSVs and verifies SHA-256 output equivalence on every run.
All temporary files live strictly in /tmp/agentboost_demo (RAM tmpfs) and are cleaned up on exit.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from harness_client import HarnessBoostClient  # noqa: E402

WORK_ROOT = Path("/tmp/agentboost_demo")
TRIAGE_PY = HERE.parent.parent / "sandbox-runtime-perf-tenant-image" / "references" / "triage.py"

TIMINGS_HEADER = [
    "schema_version",
    "case",
    "rep",
    "pass",
    "cmd_id",
    "ordinal",
    "start",
    "end",
    "elapsed",
    "tool",
    "command",
    "status",
]


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def check_host_safety(min_root_gib: float = 20.0) -> None:
    st = os.statvfs("/")
    free_gib = (st.f_bavail * st.f_frsize) / (1024 ** 3)
    if free_gib < min_root_gib:
        raise RuntimeError(f"Host safety abort: / free {free_gib:.2f} GiB < {min_root_gib} GiB")


def prepare_workspace(root: Path) -> tuple[Path, Path]:
    if root.exists():
        shutil.rmtree(root)
    ws = root / "swe_repo"
    cproj = root / "c_proj"
    (ws / "tests").mkdir(parents=True)
    cproj.mkdir(parents=True)

    # 1. Realistic Python repo (SWE-bench / R2E-bench style) with requirements.txt + pytest tests
    (ws / "requirements.txt").write_text("numpy>=1.24\npillow>=10.0\npytest>=7.0\n", encoding="utf-8")
    (ws / "tests" / "test_repo.py").write_text(
        """import hashlib
import numpy as np
from PIL import Image, ImageFilter


def test_matrix_stats():
    rng = np.random.default_rng(42)
    m = rng.normal(size=(64, 64))
    assert abs(float(m.mean())) < 0.2
    assert float(m.std()) > 0.5


def test_image_pipeline():
    rng = np.random.default_rng(7)
    arr = rng.integers(0, 255, size=(96, 96, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB").filter(ImageFilter.GaussianBlur(radius=1.5))
    out = np.asarray(img, dtype=np.float32)
    digest = hashlib.sha256(out.tobytes()).hexdigest()[:16]
    assert len(digest) == 16
    assert out.shape == (96, 96, 3)
""",
        encoding="utf-8",
    )

    # 2. Real 24-file C project for parallel make -j8 vs serial make
    objs = []
    for i in range(24):
        name = f"mod_{i:02d}"
        objs.append(f"{name}.o")
        code = [f"#include <stdint.h>\nuint64_t fn_{i:02d}(uint64_t x) {{"]
        code.append("  uint64_t acc = x ^ 0x9e3779b97f4a7c15ULL;")
        for k in range(1, 220):
            code.append(f"  acc = (acc * {(k * 17 + i * 3 + 1)}ULL + {(k * 31 + i)}ULL) ^ (acc >> {(k % 13) + 1});")
        code.append("  return acc;\n}")
        (cproj / f"{name}.c").write_text("\n".join(code) + "\n", encoding="utf-8")

    decls = "\n".join(f"uint64_t fn_{i:02d}(uint64_t x);" for i in range(24))
    calls = "\n".join(f"  s ^= fn_{i:02d}(s + {i + 1}ULL);" for i in range(24))
    (cproj / "main.c").write_text(
        f"#include <stdio.h>\n#include <stdint.h>\n{decls}\nint main(void) {{\n"
        f"  uint64_t s = 42;\n{calls}\n  printf(\"%llu\\n\", (unsigned long long)s);\n  return 0;\n}}\n",
        encoding="utf-8",
    )
    all_objs = " ".join(objs + ["main.o"])
    (cproj / "Makefile").write_text(
        f"CC=gcc\nCFLAGS=-O2 -Wall\n\napp: {all_objs}\n\t$(CC) $(CFLAGS) -o app {all_objs}\n\n"
        f"%.o: %.c\n\t$(CC) $(CFLAGS) -c $< -o $@\n\nclean:\n\trm -f *.o app\n",
        encoding="utf-8",
    )
    return ws, cproj


SERIAL_HALLUCINATED_CODE = """
import hashlib
x = b"agentboost-serial-seed"
for i in range(3200000):
    x = hashlib.sha256(x).digest()
print(x.hex()[:16])
"""


def sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def normalize_pytest_out(stdout: str) -> str:
    # Strip variable timing suffix (e.g., "in 0.03s") so SHA-256 compares exact pass/fail outcome
    return re.sub(r"in \d+\.\d+s", "in <T>s", stdout.strip())


def start_daemon(port: int, baseline_cores: float, burst_cores: float) -> subprocess.Popen:
    cmd = [
        sys.executable,
        str(HERE / "boost_daemon.py"),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--baseline-cores", str(baseline_cores),
        "--max-burst-cores", str(burst_cores),
        "--bouncer-grace-ms", "300",
        "--bouncer-revoke-threshold", "1.5",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = proc.stdout.readline() if proc.stdout else ""
    if not line or "listening on" not in line:
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        raise RuntimeError(f"daemon failed to start: {line} {err}")
    print(line.strip(), flush=True)
    return proc


def run_ab(reps: int, baseline_cores: float, burst_cores: int, keep_artifacts: bool) -> int:
    check_host_safety()
    ws, cproj = prepare_workspace(WORK_ROOT)
    port = find_free_port()
    daemon = start_daemon(port, baseline_cores=baseline_cores, burst_cores=float(burst_cores))
    url = f"http://127.0.0.1:{port}"

    base_client = HarnessBoostClient(sandbox_id="sbx-baseline", host_url=url, burst_cores=burst_cores)
    boost_client = HarnessBoostClient(sandbox_id="sbx-boost", host_url=url, burst_cores=burst_cores)

    base_rows: list[dict] = []
    boost_rows: list[dict] = []
    results = {
        "swe_r2e_pytest_prewarm": {"base": [], "boost": [], "parity": True},
        "parallel_build_t0_burst": {"base": [], "boost": [], "parity": True, "active_cores_boost": []},
        "bouncer_hallucinated_burst": {"base": [], "boost": [], "parity": True, "revoked": [], "revoked_at_ms": [], "observed_cores": []},
    }

    try:
        health = boost_client.health() or {}
        if not health.get("cgroup_active"):
            print("WARN: cgroup v2 is NOT active (run with sudo for real cgroup CPU bursting & Bouncer!)", flush=True)

        # Generic manifest scan (zero hardcoded packages!) during simulated LLM think time
        pw = boost_client.on_workspace_open(ws, wait=False)
        print(f"[think-time hook] auto-discovered & pre-warming: {pw}", flush=True)
        time.sleep(0.7)

        for rep in range(1, reps + 1):
            order = ("base", "boost") if rep % 2 == 1 else ("boost", "base")

            # --- Case 1: Generic SWE/R2E `pytest` turns (4 consecutive targeted test turns) ---
            hashes_c1 = {}
            for arm in order:
                client = base_client if arm == "base" else boost_client
                rows_dst = base_rows if arm == "base" else boost_rows
                turn_total = 0.0
                out_accum = []
                for idx in range(4):
                    t_s = time.monotonic()
                    if arm == "base":
                        res = client.exec_cmd(
                            ["pytest", "tests/test_repo.py", "-q", "--no-header"],
                            cwd=str(ws),
                            compute_hint={"cores": int(baseline_cores), "use_zygote": False},
                            auto_parallel=False,
                        )
                    else:
                        # Harness automatically detects `pytest` and routes via CoW Zygote
                        res = client.exec_cmd(
                            ["pytest", "tests/test_repo.py", "-q", "--no-header"],
                            cwd=str(ws),
                            compute_hint=None,
                        )
                    t_e = time.monotonic()
                    assert res["returncode"] == 0, f"Case 1 failed ({arm}): {res['stdout']} {res['stderr']}"
                    if arm == "boost":
                        assert res["zygote_used"] is True, f"Expected Zygote dispatch for pytest, got: {res}"
                    turn_total += res["elapsed_s"]
                    out_accum.append(normalize_pytest_out(res["stdout"]))
                    rows_dst.append({
                        "schema_version": "1",
                        "case": "swe_r2e_pytest_prewarm",
                        "rep": rep,
                        "pass": 1,
                        "cmd_id": f"pytest_turn_{idx+1}",
                        "ordinal": idx + 1,
                        "start": f"{t_s:.6f}",
                        "end": f"{t_e:.6f}",
                        "elapsed": f"{res['elapsed_s']:.6f}",
                        "tool": "pytest_zygote" if res.get("zygote_used") else "pytest_cold",
                        "command": "pytest tests/test_repo.py -q --no-header",
                        "status": "passed",
                    })
                results["swe_r2e_pytest_prewarm"][arm].append(turn_total)
                hashes_c1[arm] = sha256_str("\n".join(out_accum))
            if hashes_c1["base"] != hashes_c1["boost"]:
                results["swe_r2e_pytest_prewarm"]["parity"] = False

            # --- Case 2: Parallel Build + t=0 Single-NUMA Burst (2c -> 8c) ---
            hashes_c2 = {}
            for arm in order:
                subprocess.run(["make", "clean"], cwd=str(cproj), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                client = base_client if arm == "base" else boost_client
                rows_dst = base_rows if arm == "base" else boost_rows
                t_s = time.monotonic()
                if arm == "base":
                    res = client.exec_cmd(
                        ["make"],
                        cwd=str(cproj),
                        compute_hint={"cores": int(baseline_cores), "use_zygote": False},
                        auto_parallel=False,
                    )
                else:
                    res = client.exec_cmd(["make"], cwd=str(cproj), compute_hint=None, auto_parallel=True)
                t_e = time.monotonic()
                assert res["returncode"] == 0, f"Case 2 failed ({arm}): {res['stderr']}"
                run_app = subprocess.run([str(cproj / "app")], stdout=subprocess.PIPE, text=True, check=True)
                hashes_c2[arm] = sha256_str(run_app.stdout.strip())
                results["parallel_build_t0_burst"][arm].append(res["elapsed_s"])
                if arm == "boost":
                    results["parallel_build_t0_burst"]["active_cores_boost"].append(res["avg_active_cores"])
                rows_dst.append({
                    "schema_version": "1",
                    "case": "parallel_build_t0_burst",
                    "rep": rep,
                    "pass": 1,
                    "cmd_id": "make_build",
                    "ordinal": 1,
                    "start": f"{t_s:.6f}",
                    "end": f"{t_e:.6f}",
                    "elapsed": f"{res['elapsed_s']:.6f}",
                    "tool": "make",
                    "command": " ".join(res.get("effective_cmd", ["make"])),
                    "status": "passed",
                })
            if hashes_c2["base"] != hashes_c2["boost"]:
                results["parallel_build_t0_burst"]["parity"] = False

            # --- Case 3: Hallucinating LLM Safety Test (Bouncer revokes 8c -> 2c at ~300ms) ---
            hashes_c3 = {}
            for arm in order:
                client = base_client if arm == "base" else boost_client
                rows_dst = base_rows if arm == "base" else boost_rows
                t_s = time.monotonic()
                if arm == "base":
                    res = client.exec_python(
                        SERIAL_HALLUCINATED_CODE,
                        cwd=str(ws),
                        cores=burst_cores,
                        use_zygote=False,
                        bouncer=False,
                    )
                else:
                    res = client.exec_python(
                        SERIAL_HALLUCINATED_CODE,
                        cwd=str(ws),
                        cores=burst_cores,
                        use_zygote=False,
                        bouncer=True,
                    )
                    results["bouncer_hallucinated_burst"]["revoked"].append(bool(res["bouncer_revoked"]))
                    if res["revoked_at_ms"] is not None:
                        results["bouncer_hallucinated_burst"]["revoked_at_ms"].append(res["revoked_at_ms"])
                    if res["bouncer_observed_cores"] is not None:
                        results["bouncer_hallucinated_burst"]["observed_cores"].append(res["bouncer_observed_cores"])
                t_e = time.monotonic()
                assert res["returncode"] == 0, f"Case 3 failed ({arm}): {res['stderr']}"
                hashes_c3[arm] = sha256_str(res["stdout"].strip())
                results["bouncer_hallucinated_burst"][arm].append(res["elapsed_s"])
                rows_dst.append({
                    "schema_version": "1",
                    "case": "bouncer_hallucinated_burst",
                    "rep": rep,
                    "pass": 1,
                    "cmd_id": "serial_sha_loop",
                    "ordinal": 1,
                    "start": f"{t_s:.6f}",
                    "end": f"{t_e:.6f}",
                    "elapsed": f"{res['elapsed_s']:.6f}",
                    "tool": "python_serial",
                    "command": "python3 serial_sha256.py",
                    "status": "passed",
                })
            if hashes_c3["base"] != hashes_c3["boost"]:
                results["bouncer_hallucinated_burst"]["parity"] = False

        base_csv = WORK_ROOT / "timings_baseline.csv"
        boost_csv = WORK_ROOT / "timings_boost.csv"
        for path, rows in ((base_csv, base_rows), (boost_csv, boost_rows)):
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=TIMINGS_HEADER)
                w.writeheader()
                w.writerows(rows)

        triage_ok = False
        if TRIAGE_PY.is_file():
            for tag, p in (("baseline", base_csv), ("boost", boost_csv)):
                tp = subprocess.run(
                    [sys.executable, str(TRIAGE_PY), "--timings", str(p), "--global"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                assert tp.returncode == 0, f"triage.py failed on {tag}: {tp.stderr}"
            triage_ok = True

        c1_b = statistics.mean(results["swe_r2e_pytest_prewarm"]["base"])
        c1_o = statistics.mean(results["swe_r2e_pytest_prewarm"]["boost"])
        c2_b = statistics.mean(results["parallel_build_t0_burst"]["base"])
        c2_o = statistics.mean(results["parallel_build_t0_burst"]["boost"])
        c2_ac = statistics.mean(results["parallel_build_t0_burst"]["active_cores_boost"])
        c3_b = statistics.mean(results["bouncer_hallucinated_burst"]["base"])
        c3_o = statistics.mean(results["bouncer_hallucinated_burst"]["boost"])
        c3_rev_rate = sum(results["bouncer_hallucinated_burst"]["revoked"]) / max(1, reps)
        c3_rev_ms = round(statistics.mean(results["bouncer_hallucinated_burst"]["revoked_at_ms"]), 1) if results["bouncer_hallucinated_burst"]["revoked_at_ms"] else None
        c3_obs_c = round(statistics.mean(results["bouncer_hallucinated_burst"]["observed_cores"]), 2) if results["bouncer_hallucinated_burst"]["observed_cores"] else None

        print("\n=== AgentBoost Host/Runtime Same-Batch A/B Summary ===")
        print(f"cgroup_v2_active : {health.get('cgroup_active')} | numa0_cpuset: {health.get('numa0_cpulist')} | reps: {reps}")
        print(f"triage.py check  : {'PASS' if triage_ok else 'SKIPPED'}")
        print("-" * 78)
        print(
            f"[1] Generic SWE/R2E `pytest` Pre-Warm (4 `pytest` turns, auto-discovered libs)\n"
            f"    Baseline (2c cold)  : {c1_b:.3f} s\n"
            f"    Host Boost (Zygote) : {c1_o:.3f} s  ({c1_b / max(1e-6, c1_o):.1f}x faster) | SHA-256 parity: {results['swe_r2e_pytest_prewarm']['parity']}"
        )
        print(
            f"[2] Parallel Skill + t=0 Burst (24-file gcc -O2 Makefile)\n"
            f"    Baseline (2c serial): {c2_b:.3f} s\n"
            f"    Host Boost (8c -j8) : {c2_o:.3f} s  ({c2_b / max(1e-6, c2_o):.1f}x faster, avg_active_cores={c2_ac:.2f}) | SHA-256 parity: {results['parallel_build_t0_burst']['parity']}"
        )
        print(
            f"[3] Hallucinating LLM Safety Test (serial task wrongly requests {burst_cores}c)\n"
            f"    No Bouncer wall     : {c3_b:.3f} s (held {burst_cores}c quota full duration)\n"
            f"    Bouncer ON wall     : {c3_o:.3f} s | revoked: {int(c3_rev_rate*100)}% | revoked_at: {c3_rev_ms} ms | observed: {c3_obs_c}c -> clamped to {baseline_cores}c | SHA-256 parity: {results['bouncer_hallucinated_burst']['parity']}"
        )
        print("-" * 78)

        all_parity = all(results[k]["parity"] for k in results)
        if not all_parity:
            raise SystemExit("FAIL: SHA-256 output parity mismatch!")
        if health.get("cgroup_active") and c3_rev_rate < 1.0:
            raise SystemExit("FAIL: Bouncer did not revoke hallucinated 8c request!")
        return 0
    finally:
        base_client.cleanup()
        boost_client.cleanup()
        daemon.terminate()
        try:
            daemon.wait(timeout=3)
        except subprocess.TimeoutExpired:
            daemon.kill()
        if not keep_artifacts and WORK_ROOT.exists():
            shutil.rmtree(WORK_ROOT, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run live AgentBoost Host/Runtime A/B demo")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--baseline-cores", type=float, default=2.0)
    ap.add_argument("--burst-cores", type=int, default=8)
    ap.add_argument("--keep-artifacts", action="store_true")
    args = ap.parse_args()
    return run_ab(args.reps, args.baseline_cores, args.burst_cores, args.keep_artifacts)


if __name__ == "__main__":
    raise SystemExit(main())
