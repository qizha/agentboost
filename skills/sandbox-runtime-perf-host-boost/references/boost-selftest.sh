#!/bin/sh
# Automated selftest for sandbox-runtime-perf-host-boost (no root required).
# Tests: generic importlib.metadata package resolution, command AST hinting,
# graceful fallback, live CoW Zygote fork isolation, python script.py & pytest dispatch.
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"

python3 - "$DIR" <<'PY'
import os, shutil, socket, subprocess, sys, tempfile
from pathlib import Path

ref_dir = Path(sys.argv[1])
sys.path.insert(0, str(ref_dir))
from harness_client import HarnessBoostClient, detect_workspace_libs, infer_cmd_hint

tmp = Path(tempfile.mkdtemp(prefix="agentboost_selftest_"))
try:
    # 1. Generic manifest resolution via importlib.metadata.packages_distributions()
    (tmp / "requirements.txt").write_text("numpy>=1.24\npillow==10.3.0\n# comment\n", encoding="utf-8")
    libs = detect_workspace_libs(tmp)
    assert "numpy" in libs and "PIL" in libs and "pytest" in libs, f"unexpected libs: {libs}"

    # 2. Command AST hint + safe rewrite + transparent Zygote routing
    cmd, hint = infer_cmd_hint(["make", "all"], burst_cores=8, allow_rewrite=True)
    assert cmd == ["make", "-j8", "all"] and hint["cores"] == 8, (cmd, hint)
    cmd_p, hint_p = infer_cmd_hint(["pytest", "tests/"], burst_cores=8)
    assert cmd_p == ["pytest", "tests/"] and hint_p["use_zygote"] is True, (cmd_p, hint_p)
    cmd_s, hint_s = infer_cmd_hint(["python3", "run.py"], burst_cores=8)
    assert hint_s["use_zygote"] is True, (cmd_s, hint_s)

    # 3. Graceful fallback when AGENTBOOST_HOST_URL is unset
    fb = HarnessBoostClient(sandbox_id="fb", host_url="")
    r_fb = fb.exec_python("print('ok-fallback')", cwd=str(tmp))
    assert r_fb["returncode"] == 0 and r_fb["stdout"].strip() == "ok-fallback" and r_fb.get("fallback") is True

    # 4. Live daemon + generic CoW Zygote (fork isolation + script.py + pytest dispatch)
    (tmp / "hello_script.py").write_text("import sys; print('script:' + sys.argv[1])\n", encoding="utf-8")
    (tmp / "test_mini.py").write_text("def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    daemon = subprocess.Popen(
        [sys.executable, str(ref_dir / "boost_daemon.py"), "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        ready = daemon.stdout.readline()
        assert "listening on" in ready, f"daemon failed: {ready}"
        cli = HarnessBoostClient(sandbox_id="st-1", host_url=f"http://127.0.0.1:{port}", burst_cores=8, python_bin=sys.executable)
        pw = cli.on_workspace_open(tmp, wait=True)
        assert pw.get("status") == "ready" and "pytest" in pw.get("libs", []), pw

        # Turn 1 mutates env; Turn 2 must NOT see it (CoW fork isolation)
        r1 = cli.exec_python("import os; os.environ['LEAK_TEST']='dirty'; print('t1')", cwd=str(tmp), use_zygote=True)
        r2 = cli.exec_python("import os; print(os.environ.get('LEAK_TEST', 'clean'))", cwd=str(tmp), use_zygote=True)
        assert r1["returncode"] == 0 and r1["zygote_used"] is True, r1
        assert r2["returncode"] == 0 and r2["zygote_used"] is True and r2["stdout"].strip() == "clean", r2

        # Transparent python3 script.py dispatch via Zygote
        r_sc = cli.exec_cmd(["python3", "hello_script.py", "r2e"], cwd=str(tmp))
        assert r_sc["returncode"] == 0 and r_sc["zygote_used"] is True and r_sc["stdout"].strip() == "script:r2e", r_sc

        # Transparent pytest dispatch via Zygote
        r_pt = cli.exec_cmd(["pytest", "test_mini.py", "-q", "--no-header"], cwd=str(tmp))
        assert r_pt["returncode"] == 0 and r_pt["zygote_used"] is True and "1 passed" in r_pt["stdout"], r_pt

        cli.cleanup()
    finally:
        daemon.terminate()
        daemon.wait(timeout=3)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("selftest ok")
PY
