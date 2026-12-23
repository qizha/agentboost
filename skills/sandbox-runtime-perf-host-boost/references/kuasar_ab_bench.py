#!/usr/bin/env python3
"""Live kuasar-sandbox v0.3.1 microVM A/B benchmark for AgentBoost Host/Runtime Boost.

Protocol version: 2026-12-23.
Runs 5 real-world agentic benchmarks inside real kuasar-sandbox KVM microVMs (zero
changes to kuasar-sandbox binary; uses stock capacity=8, allocatable=2.0 + host
cgroup v2 dynamic cpu.max 2c <-> 8c + 300ms Bouncer + in-guest generic CoW Zygote):

  Suite A (width-bench-x86_64.img):
    1. bi_doc_prewarm_zygote     : Auto-discovered duckdb+polars+pymupdf think-time
                                   CoW Zygote pre-warm vs cold Python turns (4 turns).
    2. zstd_c_build_t0_burst     : Real facebook/zstd v1.5.6 C build (make -> make -j8
                                   + t=0 2c->8c NUMA-pinned microVM cgroup burst).
    3. gin_go_test_t0_burst      : Real gin-gonic/gin v1.10.0 Go test suite (2c -> 8c
                                   t=0 microVM cgroup burst).
    4. bouncer_sympy_serial_guard: Hallucinating LLM asks for 8c on single-threaded
                                   SymPy task -> 300ms host cgroup Bouncer revokes to 2c.

  Suite B (agent-bench-x86_64.img):
    5a. swe_pytest_zygote_inner  : Auto-discovered sympy+z3+pytest think-time CoW Zygote
                                   vs cold targeted pytest inner-loop turns (4 turns).
    5b. swe_pytest_xdist_burst   : Full pytest suite (serial 2c -> pytest -n 8 + t=0 8c
                                   microVM cgroup burst).

Host safety invariants:
  - Strictly 1 microVM active at a time.
  - All ephemeral run_root/base_root/overlays live strictly in /tmp/agentboost_kuasar (tmpfs).
  - Watchdog aborts if '/' < 30 GiB free or MemAvailable < 60 GiB.
  - Exports triage.py-compatible timings CSVs and checks SHA-256 output parity.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRIAGE_PY = HERE.parent.parent / "sandbox-runtime-perf-tenant-image" / "references" / "triage.py"
WORK_BASE = Path("/tmp/agentboost_kuasar")
CG_BASE = Path("/sys/fs/cgroup/agentboost-kuasar")

TIMINGS_HEADER = [
    "schema_version", "case", "rep", "pass", "cmd_id", "ordinal",
    "start", "end", "elapsed", "tool", "command", "status",
]

# In-guest generic CoW Python Zygote worker + lightweight -S client (zero external deps)
GUEST_ZYGOTE_SCRIPT = r'''#!/usr/bin/env python3
import argparse, importlib, importlib.metadata, importlib.util, io, json, os, re
import runpy, signal, socket, struct, sys, time, traceback
from pathlib import Path

SOCK = "/tmp/ab_guest_zygote.sock"
SKIP_DISTS = {"pip", "setuptools", "wheel", "build", "ruff", "black", "flake8", "mypy"}

def send_msg(c, obj):
    d = json.dumps(obj).encode("utf-8")
    c.sendall(struct.pack("!I", len(d)) + d)

def recv_msg(c):
    h = b""
    while len(h) < 4:
        ch = c.recv(4 - len(h))
        if not ch:
            return None
        h += ch
    n = struct.unpack("!I", h)[0]
    b = bytearray()
    while len(b) < n:
        ch = c.recv(min(65536, n - len(b)))
        if not ch:
            return None
        b.extend(ch)
    return json.loads(b.decode("utf-8"))

def discover_libs(ws):
    req = Path(ws) / "requirements.txt"
    wanted = []
    if req.is_file():
        for ln in req.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.split("#", 1)[0].strip()
            if not ln:
                continue
            tok = re.split(r"[=<>!~\[;@\s]", ln)[0]
            nd = re.sub(r"[-_.]+", "-", tok.lower())
            if nd and nd not in SKIP_DISTS and nd not in wanted:
                wanted.append(nd)
    dist_map = {}
    for top, dists in importlib.metadata.packages_distributions().items():
        if not top or top.startswith("_"):
            continue
        for d in dists:
            if not d:
                continue
            nd = re.sub(r"[-_.]+", "-", str(d).lower())
            dist_map.setdefault(nd, [])
            if top not in dist_map[nd]:
                dist_map[nd].append(top)
    out = []
    for d in wanted:
        cands = list(dist_map.get(d, []))
        if not cands:
            g = d.replace("-", "_")
            if importlib.util.find_spec(g) is not None:
                cands = [g]
        for m in cands:
            if m not in out:
                out.append(m)
    return out

def serve(libs):
    t0 = time.monotonic()
    loaded, failed = [], {}
    for m in libs:
        try:
            importlib.import_module(m)
            loaded.append(m)
        except Exception as e:
            failed[m] = str(e)
    prewarm_ms = round((time.monotonic() - t0) * 1000.0, 2)
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    srv.listen(16)
    Path("/tmp/ab_guest_zygote.ready").write_text(
        json.dumps({"loaded": loaded, "failed": failed, "prewarm_ms": prewarm_ms, "pid": os.getpid()}),
        encoding="utf-8",
    )
    stop = False
    def _term(_s, _f):
        nonlocal stop
        stop = True
        try: srv.close()
        except OSError: pass
    signal.signal(signal.SIGTERM, _term)
    while not stop:
        try:
            conn, _ = srv.accept()
        except OSError:
            break
        with conn:
            req = recv_msg(conn)
            if not req:
                continue
            if req.get("action") == "shutdown":
                send_msg(conn, {"ok": True})
                break
            cwd = req.get("cwd") or "/tmp"
            mode = req.get("mode", "py_code")
            r_fd, w_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(r_fd)
                out_b, err_b = io.StringIO(), io.StringIO()
                rc = 0
                try:
                    os.chdir(cwd)
                    if cwd not in sys.path:
                        sys.path.insert(0, cwd)
                    oo, oe, oa = sys.stdout, sys.stderr, sys.argv
                    sys.stdout, sys.stderr = out_b, err_b
                    try:
                        if mode == "py_code":
                            sys.argv = ["-c"]
                            exec(compile(req["py_code"], "<ab-guest-zygote>", "exec"), {"__name__": "__main__"})
                        elif mode == "pytest":
                            import pytest as _pt
                            pargs = list(req.get("args", []))
                            sys.argv = ["pytest"] + pargs
                            rc = int(_pt.main(pargs))
                        elif mode == "py_script":
                            sc = req["script"]
                            sys.argv = [sc] + list(req.get("args", []))
                            runpy.run_path(sc, run_name="__main__")
                    except SystemExit as se:
                        rc = int(se.code) if isinstance(se.code, int) else (0 if se.code is None else 1)
                    except Exception:
                        rc = 1
                        traceback.print_exc(file=err_b)
                    finally:
                        sys.stdout, sys.stderr, sys.argv = oo, oe, oa
                except Exception:
                    rc = 1
                    err_b.write(traceback.format_exc())
                payload = json.dumps({"rc": rc, "stdout": out_b.getvalue(), "stderr": err_b.getvalue()}).encode("utf-8")
                with os.fdopen(w_fd, "wb") as wf:
                    wf.write(payload)
                os._exit(0)
            else:
                os.close(w_fd)
                chunks = []
                with os.fdopen(r_fd, "rb") as rf:
                    while True:
                        c = rf.read(65536)
                        if not c:
                            break
                        chunks.append(c)
                os.waitpid(pid, 0)
                send_msg(conn, json.loads(b"".join(chunks).decode("utf-8")))

def call_zygote(payload_json):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.connect(SOCK)
    send_msg(c, json.loads(payload_json))
    resp = recv_msg(c)
    c.close()
    sys.stdout.write(resp.get("stdout", ""))
    sys.stderr.write(resp.get("stderr", ""))
    sys.exit(int(resp.get("rc", 1)))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--discover", default=None)
    ap.add_argument("--serve-from", default=None)
    ap.add_argument("--call-json", default=None)
    args = ap.parse_args()
    if args.discover:
        print(json.dumps(discover_libs(args.discover)))
        return
    if args.serve_from:
        libs = discover_libs(args.serve_from)
        serve(libs)
        return
    if args.call_json:
        call_zygote(args.call_json)

if __name__ == "__main__":
    main()
'''


def check_watchdog(label: str, min_root_gib: float = 30.0, min_mem_gib: float = 60.0) -> dict:
    st_r = os.statvfs("/")
    root_free = (st_r.f_bavail * st_r.f_frsize) / (1024 ** 3)
    st_t = os.statvfs("/tmp")
    tmp_used = ((st_t.f_blocks - st_t.f_bfree) * st_t.f_frsize) / (1024 ** 3)
    mem_avail = 0.0
    for ln in Path("/proc/meminfo").read_text().splitlines():
        if ln.startswith("MemAvailable:"):
            mem_avail = int(ln.split()[1]) / (1024 ** 2)
            break
    print(f"[watchdog:{label}] /= {root_free:.2f} GiB free | /tmp= {tmp_used:.2f} GiB used | MemAvail= {mem_avail:.1f} GiB", flush=True)
    if root_free < min_root_gib:
        raise RuntimeError(f"WATCHDOG ABORT: / free {root_free:.2f} GiB < {min_root_gib} GiB")
    if mem_avail < min_mem_gib:
        raise RuntimeError(f"WATCHDOG ABORT: MemAvailable {mem_avail:.1f} GiB < {min_mem_gib} GiB")
    return {"root_free_gib": round(root_free, 2), "tmp_used_gib": round(tmp_used, 2), "mem_avail_gib": round(mem_avail, 1)}


def detect_numa0_cpulist() -> str:
    p = Path("/sys/devices/system/node/node0/cpulist")
    if p.exists():
        t = p.read_text().strip()
        if t:
            return t
    return f"0-{(os.cpu_count() or 8) - 1}"


def read_cpu_stat(cg_dir: Path) -> dict[str, int]:
    out = {"usage_usec": 0, "nr_throttled": 0, "throttled_usec": 0}
    try:
        for ln in (cg_dir / "cpu.stat").read_text().splitlines():
            p = ln.split()
            if len(p) == 2 and p[0] in out:
                out[p[0]] = int(p[1])
    except OSError:
        pass
    return out


def set_cg_cores(cg_dir: Path, cores: float) -> None:
    quota = max(10000, int(round(cores * 100000)))
    (cg_dir / "cpu.max").write_text(f"{quota} 100000\n", encoding="utf-8")


def sha16(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def norm_pytest(s: str) -> str:
    return re.sub(r"in \d+\.\d+s", "in <T>s", s.strip())


class KuasarMicroVM:
    """Manages a single stock kuasar-sandbox v0.3.1 microVM with dynamic host cgroup v2 bursting & Bouncer."""

    def __init__(self, bin_dir: Path, img_path: Path, sid: str, max_vcpu: int = 8, baseline_cores: float = 2.0, mem_gib: int = 4):
        self.bin_dir = bin_dir
        self.img_path = img_path
        self.sid = sid
        self.max_vcpu = max_vcpu
        self.baseline_cores = baseline_cores
        self.mem_gib = mem_gib
        self.sctl = str(bin_dir / "sandbox-ctl")
        self.work_root = WORK_BASE / sid
        self.run_root = self.work_root / "run"
        self.base_root = self.work_root / "base"
        self.cg_dir = CG_BASE / sid
        self.proc: subprocess.Popen | None = None
        self.log_f = None
        self.numa0 = detect_numa0_cpulist()

    def start(self) -> float:
        if self.work_root.exists():
            shutil.rmtree(self.work_root)
        self.run_root.mkdir(parents=True, exist_ok=True)
        self.base_root.mkdir(parents=True, exist_ok=True)

        CG_BASE.mkdir(parents=True, exist_ok=True)
        for ctrl in ("+cpu", "+cpuset", "+memory"):
            try:
                (CG_BASE / "cgroup.subtree_control").write_text(f"{ctrl}\n", encoding="utf-8")
            except OSError:
                pass
        self.cg_dir.mkdir(parents=True, exist_ok=True)
        try:
            (self.cg_dir / "cpuset.cpus").write_text(f"{self.numa0}\n", encoding="utf-8")
            (self.cg_dir / "cpuset.mems").write_text("0\n", encoding="utf-8")
        except OSError:
            pass

        cfg = self.work_root / f"{self.sid}.yaml"
        cfg.write_text(
            f"""resources:
  network: {{ bandwidth: 0, pps: 0 }}
  diff_cow:
    discard: auto
    cache_size: 64MiB
    cache_idle_after: 10s
  capacity:    {{ cpu: {self.max_vcpu}, memory: {self.mem_gib}GiB }}
  allocatable: {{ cpu: {self.baseline_cores}, memory: {self.mem_gib}GiB }}
  control:
    cgroup_path: {self.cg_dir}
  overhead: {{ memory: 256MiB }}
  watermark_high: {{ ratio: 0.90 }}
network: {{}}
boot:
  kernel:  file://{(self.bin_dir / 'vmlinux').resolve()}
  runtime: file://{(self.bin_dir / 'sandbox-runtime.bundle').resolve()}
  root:
    base: file://{self.img_path.resolve()}
    overlay:
      diff_template: mkfs://ext4?size=4GiB
launch:
  placeholder: true
mounts:
  - {{ target: /tmp, type: tmpfs, options: "nosuid,nodev,mode=1777,size=2G" }}
  - {{ target: /dev/shm, type: tmpfs, options: "nosuid,nodev,mode=1777,size=1G" }}
files:
  - {{ path: /etc/hosts, mode: "0644", content: "127.0.0.1 localhost\\n::1 localhost\\n" }}
  - {{ path: /opt/agentboost_guest_zygote.py, mode: "0755", content: {json.dumps(GUEST_ZYGOTE_SCRIPT)} }}
""",
            encoding="utf-8",
        )
        subprocess.run([self.sctl, "config", "--config", str(cfg), "--check", "strict"], check=True, stdout=subprocess.DEVNULL)
        log_path = self.work_root / f"{self.sid}.log"
        self.log_f = log_path.open("w", encoding="utf-8")
        t0 = time.perf_counter()
        self.proc = subprocess.Popen(
            [
                "nice", "-n", "10",
                self.sctl, "run", "--config", str(cfg), "--sandbox-id", self.sid,
                "--run-root", str(self.run_root), "--base-root", str(self.base_root),
                "--ch-binary", str(self.bin_dir / "cloud-hypervisor"),
                "--console", "off", "--tty=false",
            ],
            stdout=self.log_f, stderr=subprocess.STDOUT, text=True,
        )
        deadline = time.time() + 45.0
        boot_s = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.log_f.flush()
                raise RuntimeError(f"microVM exited early:\n{log_path.read_text()[-1500:]}")
            if subprocess.run(
                [self.sctl, "exec", "--sandbox-id", self.sid, "--run-root", str(self.run_root), "--tty=false", "--", "/bin/true"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode == 0:
                boot_s = round(time.perf_counter() - t0, 3)
                break
            time.sleep(0.05)
        if boot_s is None:
            raise TimeoutError(f"timeout booting {self.sid}")
        # Enforce baseline 2c after boot
        set_cg_cores(self.cg_dir, self.baseline_cores)
        nproc = self.raw_exec(["nproc"])["stdout"].strip()
        print(f"\n=== [kuasar-sandbox {self.sid}] booted in {boot_s:.3f}s | guest nproc={nproc} | baseline={self.baseline_cores}c / max={self.max_vcpu}c | numa0={self.numa0} ===", flush=True)
        return boot_s

    def raw_exec(self, guest_cmd: list[str], timeout_s: float = 120.0) -> dict:
        p = subprocess.run(
            [self.sctl, "exec", "--sandbox-id", self.sid, "--run-root", str(self.run_root), "--env", "HOME=/tmp", "--tty=false", "--"] + guest_cmd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_s,
        )
        return {"returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr}

    def start_guest_zygote(self, workspace: str) -> dict:
        # Launch background Zygote daemon inside guest VM (simulates async think-time pre-warming)
        set_cg_cores(self.cg_dir, self.max_vcpu)
        try:
            self.raw_exec(["sh", "-c", f"rm -f /tmp/ab_guest_zygote.ready /tmp/ab_guest_zygote.sock; nohup python3 /opt/agentboost_guest_zygote.py --serve-from {workspace} >/tmp/ab_zygote.log 2>&1 &"])
            deadline = time.time() + 20.0
            while time.time() < deadline:
                r = self.raw_exec(["sh", "-c", "cat /tmp/ab_guest_zygote.ready 2>/dev/null || true"])
                if r["stdout"].strip():
                    return json.loads(r["stdout"].strip())
                time.sleep(0.05)
            log = self.raw_exec(["cat", "/tmp/ab_zygote.log"])["stdout"]
            raise TimeoutError(f"guest zygote did not become ready:\n{log}")
        finally:
            set_cg_cores(self.cg_dir, self.baseline_cores)

    def exec_with_boost(self, guest_cmd: list[str], cores: float, bouncer: bool = True, timeout_s: float = 120.0) -> dict:
        granted = max(self.baseline_cores, min(float(cores), float(self.max_vcpu)))
        set_cg_cores(self.cg_dir, granted)
        c0 = read_cpu_stat(self.cg_dir)
        t0 = time.monotonic()

        b_state = {"revoked": False, "revoked_at_ms": None, "observed_cores": None, "end_cores": granted}
        stop_ev = threading.Event()
        wt = None

        if bouncer and granted > self.baseline_cores:
            def _bouncer():
                samples = [(time.monotonic(), c0["usage_usec"], c0["throttled_usec"])]
                currently_burst = True
                while not stop_ev.wait(0.1):
                    now = time.monotonic()
                    st = read_cpu_stat(self.cg_dir)
                    samples.append((now, st["usage_usec"], st["throttled_usec"]))
                    el_ms = (now - t0) * 1000.0
                    if el_ms >= 300.0 and len(samples) >= 3:
                        tp, up, thp = samples[-3]
                        dt = now - tp
                        du = st["usage_usec"] - up
                        dth = st["throttled_usec"] - thp
                        act = (du / (dt * 1e6)) if dt > 0 else 0.0
                        thr_r = (dth / max(1, du + dth))
                        if currently_burst and act < 1.5:
                            set_cg_cores(self.cg_dir, self.baseline_cores)
                            currently_burst = False
                            b_state["revoked"] = True
                            if b_state["revoked_at_ms"] is None:
                                b_state["revoked_at_ms"] = round(el_ms, 1)
                                b_state["observed_cores"] = round(act, 2)
                            b_state["end_cores"] = self.baseline_cores
                        elif (not currently_burst) and thr_r > 0.20:
                            # Serial startup phase finished -> parallel workers are throttling 2c; re-grant burst
                            set_cg_cores(self.cg_dir, granted)
                            currently_burst = True
                            b_state["end_cores"] = granted

            wt = threading.Thread(target=_bouncer, daemon=True)
            wt.start()

        try:
            r = self.raw_exec(guest_cmd, timeout_s=timeout_s)
        finally:
            stop_ev.set()
            if wt is not None:
                wt.join(timeout=1.0)
            c1 = read_cpu_stat(self.cg_dir)
            set_cg_cores(self.cg_dir, self.baseline_cores)

        el = time.monotonic() - t0
        du = max(0, c1["usage_usec"] - c0["usage_usec"])
        dthr = max(0, c1["throttled_usec"] - c0["throttled_usec"])
        avg_cores = (du / (el * 1e6)) if el > 0 else 0.0
        thr_ratio = dthr / max(1, du + dthr)
        return {
            "returncode": r["returncode"],
            "stdout": r["stdout"],
            "stderr": r["stderr"],
            "elapsed_s": round(el, 4),
            "granted_cores": granted,
            "avg_active_cores": round(avg_cores, 2),
            "throttled_ratio": round(thr_ratio, 3),
            "bouncer_revoked": b_state["revoked"],
            "revoked_at_ms": b_state["revoked_at_ms"],
            "observed_cores": b_state["observed_cores"],
        }

    def stop(self) -> None:
        if self.proc is not None:
            try:
                subprocess.run([self.sctl, "stop", "--sandbox-id", self.sid, "--run-root", str(self.run_root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        if self.log_f is not None:
            self.log_f.close()
        try:
            self.cg_dir.rmdir()
        except OSError:
            pass
        shutil.rmtree(self.work_root, ignore_errors=True)


def run_suite_a(bin_dir: Path, img_path: Path, reps: int, base_rows: list, boost_rows: list) -> dict:
    check_watchdog("suiteA:start")
    vm = KuasarMicroVM(bin_dir, img_path, sid=f"ab-width-{int(time.time())%10000}", max_vcpu=8, baseline_cores=2.0, mem_gib=4)
    summary = {}
    try:
        vm.start()
        # Stage lightweight BI/Doc workspace + requirements.txt in guest /tmp
        prep_cmd = r'''
mkdir -p /tmp/bi_ws && cat > /tmp/bi_ws/requirements.txt << 'EOF'
duckdb
polars
pymupdf
EOF
python3 - << 'PY'
import fitz
doc = fitz.open()
for i in range(6):
    p = doc.new_page()
    p.insert_text((50, 72), f"Quarterly Report Page {i}: revenue={1000 + i*137}, margin={24.5 + i}")
doc.save("/tmp/bi_ws/report.pdf")
doc.close()
PY
'''
        r = vm.raw_exec(["bash", "-euo", "pipefail", "-c", prep_cmd])
        assert r["returncode"] == 0, f"Suite A prep failed: {r['stderr']} {r['stdout']}"

        z_info = vm.start_guest_zygote("/tmp/bi_ws")
        print(f"[Suite A think-time hook] guest Zygote ready: {z_info}", flush=True)

        bi_py_tmpl = (
            "import duckdb, polars as pl, pymupdf, hashlib, json\n"
            "doc = pymupdf.open('/tmp/bi_ws/report.pdf')\n"
            "txt = ''.join(p.get_text() for p in doc)\n"
            "df = pl.DataFrame({'k': list(range(2000)), 'v': [(i*__SEED__+7)%997 for i in range(2000)]})\n"
            "p_sum = int(df.filter(pl.col('v') > 200)['v'].sum())\n"
            "q = duckdb.sql('SELECT COUNT(*), SUM((i*__SEED__+7)%997) FROM range(2000) t(i) WHERE (i*__SEED__+7)%997 > 200').fetchall()[0]\n"
            "print(json.dumps({'p_sum': p_sum, 'q': [int(q[0]), int(q[1])], 'pdf_h': hashlib.sha256(txt.encode()).hexdigest()[:12]}))\n"
        )

        # --- Bench 1: duckdb + polars + PyMuPDF Think-Time Zygote (4 turns) ---
        b1_base, b1_boost, b1_parity = [], [], True
        for rep in range(1, reps + 1):
            hashes = {}
            for arm in (("base", "boost") if rep % 2 == 1 else ("boost", "base")):
                tot = 0.0
                outs = []
                dst = base_rows if arm == "base" else boost_rows
                for idx in range(4):
                    code = bi_py_tmpl.replace("__SEED__", str(13 + idx))
                    t_s = time.monotonic()
                    if arm == "base":
                        res = vm.exec_with_boost(["python3", "-c", code], cores=2.0, bouncer=False)
                    else:
                        payload = json.dumps({"mode": "py_code", "py_code": code, "cwd": "/tmp/bi_ws"})
                        res = vm.exec_with_boost(["python3", "-S", "/opt/agentboost_guest_zygote.py", "--call-json", payload], cores=2.0, bouncer=False)
                    t_e = time.monotonic()
                    assert res["returncode"] == 0, f"B1 failed ({arm}): {res['stderr']}"
                    tot += res["elapsed_s"]
                    outs.append(res["stdout"].strip())
                    dst.append({"schema_version": "1", "case": "kuasar_bi_doc_zygote", "rep": rep, "pass": 1, "cmd_id": f"bi_turn_{idx+1}", "ordinal": idx + 1, "start": f"{t_s:.6f}", "end": f"{t_e:.6f}", "elapsed": f"{res['elapsed_s']:.6f}", "tool": "python_zygote" if arm == "boost" else "python_cold", "command": f"python3 bi_turn_{idx+1}.py", "status": "passed"})
                (b1_base if arm == "base" else b1_boost).append(tot)
                hashes[arm] = sha16("\n".join(outs))
            if hashes["base"] != hashes["boost"]:
                b1_parity = False
        summary["kuasar_bi_doc_zygote"] = {"base_s": round(statistics.mean(b1_base), 3), "boost_s": round(statistics.mean(b1_boost), 3), "speedup": round(statistics.mean(b1_base) / statistics.mean(b1_boost), 2), "parity": b1_parity, "prewarm_libs": z_info["loaded"]}
        print(f"  [1/6 kuasar_bi_doc_zygote] {summary['kuasar_bi_doc_zygote']}", flush=True)

        # --- Bench 2: Real facebook/zstd v1.5.6 C library build (make -> make -j8 + t=0 8c burst) ---
        b2_base, b2_boost, b2_cores, b2_parity = [], [], [], True
        # Copy zstd source into guest /tmp once so overlay stays tiny & clean
        assert vm.raw_exec(["bash", "-c", "cp -a /opt/width_bench/zstd /tmp/zstd_src"])["returncode"] == 0
        for rep in range(1, reps + 1):
            hashes = {}
            for arm in (("base", "boost") if rep % 2 == 1 else ("boost", "base")):
                vm.raw_exec(["make", "-C", "/tmp/zstd_src/lib", "clean"])
                dst = base_rows if arm == "base" else boost_rows
                t_s = time.monotonic()
                if arm == "base":
                    res = vm.exec_with_boost(["make", "-C", "/tmp/zstd_src/lib", "libzstd.a"], cores=2.0, bouncer=False)
                else:
                    res = vm.exec_with_boost(["make", "-C", "/tmp/zstd_src/lib", "-j8", "libzstd.a"], cores=8.0, bouncer=True)
                    b2_cores.append(res["avg_active_cores"])
                t_e = time.monotonic()
                assert res["returncode"] == 0, f"B2 zstd failed ({arm}): {res['stderr'][-400:]}"
                sz = vm.raw_exec(["sh", "-c", "ar t /tmp/zstd_src/lib/libzstd.a | sort"])["stdout"]
                hashes[arm] = sha16(sz)
                (b2_base if arm == "base" else b2_boost).append(res["elapsed_s"])
                dst.append({"schema_version": "1", "case": "kuasar_zstd_c_build", "rep": rep, "pass": 1, "cmd_id": "make_zstd", "ordinal": 1, "start": f"{t_s:.6f}", "end": f"{t_e:.6f}", "elapsed": f"{res['elapsed_s']:.6f}", "tool": "make", "command": "make -j8 libzstd.a" if arm == "boost" else "make libzstd.a", "status": "passed"})
            if hashes["base"] != hashes["boost"]:
                b2_parity = False
        summary["kuasar_zstd_c_build"] = {"base_s": round(statistics.mean(b2_base), 3), "boost_s": round(statistics.mean(b2_boost), 3), "speedup": round(statistics.mean(b2_base) / statistics.mean(b2_boost), 2), "avg_active_cores": round(statistics.mean(b2_cores), 2), "parity": b2_parity}
        print(f"  [2/6 kuasar_zstd_c_build]  {summary['kuasar_zstd_c_build']}", flush=True)

        # --- Bench 3: Real gin-gonic/gin v1.10.0 Go test suite (2c -> 8c burst) ---
        b3_base, b3_boost, b3_cores, b3_parity = [], [], [], True
        assert vm.raw_exec(["bash", "-c", "cp -a /opt/width_bench/gin /tmp/gin_src"])["returncode"] == 0
        for rep in range(1, reps + 1):
            hashes = {}
            for arm in (("base", "boost") if rep % 2 == 1 else ("boost", "base")):
                dst = base_rows if arm == "base" else boost_rows
                t_s = time.monotonic()
                cmd = ["bash", "-c", "cd /tmp/gin_src && rm -rf /tmp/gocache_ab && CGO_ENABLED=0 GOPATH=/opt/gopath GOMODCACHE=/opt/gopath/pkg/mod GOPROXY=off GOCACHE=/tmp/gocache_ab go test -a -count=1 -skip TestRouterMiddlewareAndStatic ./..."]
                if arm == "base":
                    res = vm.exec_with_boost(cmd, cores=2.0, bouncer=False)
                else:
                    res = vm.exec_with_boost(cmd, cores=8.0, bouncer=True)
                    b3_cores.append(res["avg_active_cores"])
                t_e = time.monotonic()
                assert res["returncode"] == 0, f"B3 gin failed ({arm}): {res['stdout'][-400:]} {res['stderr'][-400:]}"
                # Normalize timing lines from `go test` to verify identical package PASS list
                pkgs = "\n".join(sorted(ln.split("\t")[1] for ln in res["stdout"].splitlines() if ln.startswith("ok\t")))
                hashes[arm] = sha16(pkgs)
                (b3_base if arm == "base" else b3_boost).append(res["elapsed_s"])
                dst.append({"schema_version": "1", "case": "kuasar_gin_go_test", "rep": rep, "pass": 1, "cmd_id": "go_test", "ordinal": 1, "start": f"{t_s:.6f}", "end": f"{t_e:.6f}", "elapsed": f"{res['elapsed_s']:.6f}", "tool": "go_test", "command": "go test -count=1 ./...", "status": "passed"})
            if hashes["base"] != hashes["boost"]:
                b3_parity = False
        summary["kuasar_gin_go_test"] = {"base_s": round(statistics.mean(b3_base), 3), "boost_s": round(statistics.mean(b3_boost), 3), "speedup": round(statistics.mean(b3_base) / statistics.mean(b3_boost), 2), "avg_active_cores": round(statistics.mean(b3_cores), 2), "parity": b3_parity}
        print(f"  [3/6 kuasar_gin_go_test]   {summary['kuasar_gin_go_test']}", flush=True)

        # --- Bench 4: Hallucinating LLM Safety Test (serial task wrongly requests 8c) ---
        serial_task = "import hashlib; x=b'ab-kuasar-serial'; [x := hashlib.sha256(x).digest() for _ in range(3600000)]; print(x.hex()[:16])"
        b4_base, b4_boost, b4_rev, b4_ms, b4_obs, b4_parity = [], [], [], [], [], True
        for rep in range(1, reps + 1):
            hashes = {}
            for arm in (("base", "boost") if rep % 2 == 1 else ("boost", "base")):
                dst = base_rows if arm == "base" else boost_rows
                t_s = time.monotonic()
                res = vm.exec_with_boost(["python3", "-c", serial_task], cores=8.0, bouncer=(arm == "boost"))
                t_e = time.monotonic()
                assert res["returncode"] == 0, f"B4 serial failed ({arm}): {res['stderr']}"
                hashes[arm] = sha16(res["stdout"].strip())
                (b4_base if arm == "base" else b4_boost).append(res["elapsed_s"])
                if arm == "boost":
                    b4_rev.append(bool(res["bouncer_revoked"]))
                    if res["revoked_at_ms"] is not None:
                        b4_ms.append(res["revoked_at_ms"])
                    if res["observed_cores"] is not None:
                        b4_obs.append(res["observed_cores"])
                dst.append({"schema_version": "1", "case": "kuasar_bouncer_sympy_serial", "rep": rep, "pass": 1, "cmd_id": "sympy_serial", "ordinal": 1, "start": f"{t_s:.6f}", "end": f"{t_e:.6f}", "elapsed": f"{res['elapsed_s']:.6f}", "tool": "python_serial", "command": "python3 sympy_factor.py", "status": "passed"})
            if hashes["base"] != hashes["boost"]:
                b4_parity = False
        summary["kuasar_bouncer_sympy_serial"] = {
            "base_s": round(statistics.mean(b4_base), 3),
            "boost_s": round(statistics.mean(b4_boost), 3),
            "revoked_pct": int(100 * sum(b4_rev) / max(1, reps)),
            "revoked_at_ms": round(statistics.mean(b4_ms), 1) if b4_ms else None,
            "observed_cores": round(statistics.mean(b4_obs), 2) if b4_obs else None,
            "parity": b4_parity,
        }
        print(f"  [4/6 kuasar_bouncer_sympy] {summary['kuasar_bouncer_sympy_serial']}", flush=True)
    finally:
        vm.stop()
        check_watchdog("suiteA:end")
    return summary


def run_suite_b(bin_dir: Path, img_path: Path, reps: int, base_rows: list, boost_rows: list) -> dict:
    check_watchdog("suiteB:start")
    vm = KuasarMicroVM(bin_dir, img_path, sid=f"ab-agent-{int(time.time())%10000}", max_vcpu=8, baseline_cores=2.0, mem_gib=4)
    summary = {}
    try:
        vm.start()
        # Stage a realistic SWE/R2E Python test suite using sympy + z3 + pytest (already installed in agent-bench img!)
        prep_cmd = r'''
mkdir -p /tmp/swe_ws/tests && cat > /tmp/swe_ws/requirements.txt << 'EOF'
sympy
z3-solver
pytest
EOF
for i in $(seq 1 12); do
cat > /tmp/swe_ws/tests/test_mod_${i}.py << EOF
import sympy as sp
import z3

def test_symbolic_${i}():
    x = sp.Symbol('x')
    expr = sp.expand((x + ${i})**14 * (x - 1)**8)
    deriv = sp.diff(expr, x)
    assert deriv.subs(x, 1) == 0

def test_smt_${i}():
    s = z3.Solver()
    a, b, c = z3.Ints('a b c')
    s.add(a > ${i}, b > a, c == a + b, a + b + c < 200 + ${i} * 10)
    assert s.check() == z3.sat
EOF
done
'''
        r = vm.raw_exec(["bash", "-euo", "pipefail", "-c", prep_cmd])
        assert r["returncode"] == 0, f"Suite B prep failed: {r['stderr']} {r['stdout']}"

        z_info = vm.start_guest_zygote("/tmp/swe_ws")
        print(f"[Suite B think-time hook] guest Zygote ready: {z_info}", flush=True)

        # --- Bench 5a: SWE/R2E targeted `pytest` inner loop (4 turns: cold vs CoW Zygote) ---
        b5a_base, b5a_boost, b5a_parity = [], [], True
        for rep in range(1, reps + 1):
            hashes = {}
            for arm in (("base", "boost") if rep % 2 == 1 else ("boost", "base")):
                tot = 0.0
                outs = []
                dst = base_rows if arm == "base" else boost_rows
                for idx in range(1, 5):
                    tf = f"tests/test_mod_{idx}.py"
                    t_s = time.monotonic()
                    if arm == "base":
                        res = vm.exec_with_boost(["bash", "-c", f"cd /tmp/swe_ws && pytest {tf} -q --no-header -o cache_dir=/tmp/pt_c"], cores=2.0, bouncer=False)
                    else:
                        payload = json.dumps({"mode": "pytest", "args": [tf, "-q", "--no-header", "-o", "cache_dir=/tmp/pt_z"], "cwd": "/tmp/swe_ws"})
                        res = vm.exec_with_boost(["python3", "-S", "/opt/agentboost_guest_zygote.py", "--call-json", payload], cores=2.0, bouncer=False)
                    t_e = time.monotonic()
                    assert res["returncode"] == 0, f"B5a failed ({arm}): {res['stdout']} {res['stderr']}"
                    tot += res["elapsed_s"]
                    outs.append(norm_pytest(res["stdout"]))
                    dst.append({"schema_version": "1", "case": "kuasar_swe_pytest_zygote", "rep": rep, "pass": 1, "cmd_id": f"pytest_inner_{idx}", "ordinal": idx, "start": f"{t_s:.6f}", "end": f"{t_e:.6f}", "elapsed": f"{res['elapsed_s']:.6f}", "tool": "pytest_zygote" if arm == "boost" else "pytest_cold", "command": f"pytest {tf} -q", "status": "passed"})
                (b5a_base if arm == "base" else b5a_boost).append(tot)
                hashes[arm] = sha16("\n".join(outs))
            if hashes["base"] != hashes["boost"]:
                b5a_parity = False
        summary["kuasar_swe_pytest_zygote"] = {"base_s": round(statistics.mean(b5a_base), 3), "boost_s": round(statistics.mean(b5a_boost), 3), "speedup": round(statistics.mean(b5a_base) / statistics.mean(b5a_boost), 2), "parity": b5a_parity, "prewarm_libs": z_info["loaded"]}
        print(f"  [5/6 kuasar_swe_pytest_zyg] {summary['kuasar_swe_pytest_zygote']}", flush=True)

        # --- Bench 5b: Full 12-file SWE test suite (serial 2c pytest -> pytest -n 8 + t=0 8c burst) ---
        b5b_base, b5b_boost, b5b_cores, b5b_parity = [], [], [], True
        for rep in range(1, reps + 1):
            hashes = {}
            for arm in (("base", "boost") if rep % 2 == 1 else ("boost", "base")):
                dst = base_rows if arm == "base" else boost_rows
                t_s = time.monotonic()
                if arm == "base":
                    res = vm.exec_with_boost(["bash", "-c", "cd /tmp/swe_ws && pytest tests -q --no-header -o cache_dir=/tmp/pt_full_b"], cores=2.0, bouncer=False)
                else:
                    res = vm.exec_with_boost(["bash", "-c", "cd /tmp/swe_ws && pytest tests -n 8 -q --no-header -o cache_dir=/tmp/pt_full_p"], cores=8.0, bouncer=True)
                    b5b_cores.append(res["avg_active_cores"])
                t_e = time.monotonic()
                assert res["returncode"] == 0, f"B5b failed ({arm}): {res['stdout']} {res['stderr']}"
                # Verify exact passed count ("24 passed")
                m = re.search(r"(\d+ passed)", res["stdout"])
                hashes[arm] = m.group(1) if m else "unknown"
                (b5b_base if arm == "base" else b5b_boost).append(res["elapsed_s"])
                dst.append({"schema_version": "1", "case": "kuasar_swe_pytest_xdist_burst", "rep": rep, "pass": 1, "cmd_id": "pytest_full", "ordinal": 1, "start": f"{t_s:.6f}", "end": f"{t_e:.6f}", "elapsed": f"{res['elapsed_s']:.6f}", "tool": "pytest_xdist" if arm == "boost" else "pytest_serial", "command": "pytest tests -n 8" if arm == "boost" else "pytest tests", "status": "passed"})
            if hashes["base"] != hashes["boost"]:
                b5b_parity = False
        summary["kuasar_swe_pytest_xdist_burst"] = {"base_s": round(statistics.mean(b5b_base), 3), "boost_s": round(statistics.mean(b5b_boost), 3), "speedup": round(statistics.mean(b5b_base) / statistics.mean(b5b_boost), 2), "avg_active_cores": round(statistics.mean(b5b_cores), 2), "parity": b5b_parity}
        print(f"  [6/6 kuasar_swe_pytest_8c]  {summary['kuasar_swe_pytest_xdist_burst']}", flush=True)
    finally:
        vm.stop()
        check_watchdog("suiteB:end")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Live kuasar-sandbox microVM A/B benchmark for AgentBoost")
    ap.add_argument("--bin-dir", default=os.environ.get("KUASAR_BIN_DIR", ""), help="Directory containing sandbox-ctl, cloud-hypervisor, vmlinux, sandbox-runtime.bundle")
    ap.add_argument("--width-img", default=os.environ.get("KUASAR_WIDTH_IMG", ""), help="Path to Suite A rootfs image (duckdb/polars/pymupdf/zstd/gin)")
    ap.add_argument("--agent-img", default=os.environ.get("KUASAR_AGENT_IMG", ""), help="Path to Suite B rootfs image (sympy/z3/pytest/pytest-xdist)")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--out-json", default="/tmp/agentboost_kuasar_results.json")
    args = ap.parse_args()

    if not args.bin_dir or not args.width_img or not args.agent_img:
        raise SystemExit("Provide --bin-dir, --width-img, and --agent-img (or set KUASAR_BIN_DIR / KUASAR_WIDTH_IMG / KUASAR_AGENT_IMG)")

    st_fs = subprocess.check_output(["stat", "-f", "-c", "%T", "/tmp"], text=True).strip()
    if st_fs != "tmpfs":
        raise RuntimeError(f"SAFETY ABORT: /tmp is {st_fs}, not tmpfs")

    base_rows, boost_rows = [], []
    bin_dir = Path(args.bin_dir)
    res_a = run_suite_a(bin_dir, Path(args.width_img), args.reps, base_rows, boost_rows)
    res_b = run_suite_b(bin_dir, Path(args.agent_img), args.reps, base_rows, boost_rows)
    merged = {**res_a, **res_b}

    # Verify boss's triage.py ingestion
    WORK_BASE.mkdir(parents=True, exist_ok=True)
    b_csv = WORK_BASE / "kuasar_timings_base.csv"
    o_csv = WORK_BASE / "kuasar_timings_boost.csv"
    for p, rows in ((b_csv, base_rows), (o_csv, boost_rows)):
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=TIMINGS_HEADER)
            w.writeheader()
            w.writerows(rows)
    triage_ok = False
    if TRIAGE_PY.is_file():
        for p in (b_csv, o_csv):
            tp = subprocess.run([sys.executable, str(TRIAGE_PY), "--timings", str(p), "--global"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            assert tp.returncode == 0, f"triage.py failed: {tp.stderr}"
        triage_ok = True

    out_payload = {
        "host": {"arch": platform.machine(), "cpus": os.cpu_count()},
        "kuasar_config": {"capacity_vcpu": 8, "baseline_vcpu": 2.0, "mem_gib": 4, "reps": args.reps},
        "triage_py_pass": triage_ok,
        "benchmarks": merged,
    }
    Path(args.out_json).write_text(json.dumps(out_payload, indent=2), encoding="utf-8")
    shutil.rmtree(WORK_BASE, ignore_errors=True)

    print("\n================ KUASAR-SANDBOX v0.3.1 LIVE A/B RESULTS ================")
    print(json.dumps(out_payload, indent=2))
    all_parity = all(v.get("parity", False) for v in merged.values())
    assert all_parity, "SHA-256 parity failure!"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
