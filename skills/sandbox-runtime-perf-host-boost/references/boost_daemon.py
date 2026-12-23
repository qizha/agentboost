#!/usr/bin/env python3
"""AgentBoost Host/Runtime Control-Plane Daemon (cgroup v2 + Generic CoW Zygote + Bouncer).

Protocol version: 2026-12-23.
Zero external dependencies (Python 3 stdlib + Linux cgroup v2).
Supports any per-sandbox Python interpreter (venv/conda/system) and transparently
dispatches python -c, python script.py, python -m <mod>, and pytest via CoW fork.
"""
from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import runpy
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SOCK_DIR = Path("/tmp/agentboost_sockets")
CGROUP_ROOT = Path("/sys/fs/cgroup/agentboost")


# ---------------------------------------------------------------------------
# Framing helpers for Zygote Unix Domain Socket IPC
# ---------------------------------------------------------------------------

def send_msg(conn: socket.socket, payload: dict) -> None:
    data = json.dumps(payload).encode("utf-8")
    conn.sendall(struct.pack("!I", len(data)) + data)


def recv_msg(conn: socket.socket) -> dict | None:
    hdr = b""
    while len(hdr) < 4:
        chunk = conn.recv(4 - len(hdr))
        if not chunk:
            return None
        hdr += chunk
    length = struct.unpack("!I", hdr)[0]
    buf = bytearray()
    while len(buf) < length:
        chunk = conn.recv(min(65536, length - len(buf)))
        if not chunk:
            return None
        buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


# ---------------------------------------------------------------------------
# Generic CoW Python Zygote Worker (runs inside sandbox's own Python + cgroup)
# ---------------------------------------------------------------------------

def run_zygote_worker(sock_path: str, libs: list[str]) -> int:
    t0 = time.monotonic()
    loaded = []
    failed = {}
    for mod in libs:
        try:
            importlib.import_module(mod)
            loaded.append(mod)
        except Exception as exc:
            failed[mod] = str(exc)
    prewarm_ms = (time.monotonic() - t0) * 1000.0

    sp = Path(sock_path)
    if sp.exists():
        sp.unlink()
    sp.parent.mkdir(parents=True, exist_ok=True)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(16)

    sys.stdout.write(
        json.dumps(
            {
                "ready": True,
                "python_bin": sys.executable,
                "prewarm_ms": round(prewarm_ms, 2),
                "loaded": loaded,
                "failed": failed,
            }
        )
        + "\n"
    )
    sys.stdout.flush()

    stop_flag = False

    def _handle_term(_signum, _frame):
        nonlocal stop_flag
        stop_flag = True
        try:
            srv.close()
        except OSError:
            pass

    signal.signal(signal.SIGTERM, _handle_term)
    signal.signal(signal.SIGINT, _handle_term)

    while not stop_flag:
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
            mode = req.get("mode") or "py_code"
            t_dispatch = time.monotonic()

            r_fd, w_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                # Fresh CoW child: zero state bleed between turns
                os.close(r_fd)
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                rc = 0
                t_entry = time.monotonic()
                try:
                    os.chdir(cwd)
                    if cwd not in sys.path:
                        sys.path.insert(0, cwd)
                    old_out, old_err, old_argv = sys.stdout, sys.stderr, sys.argv
                    sys.stdout, sys.stderr = out_buf, err_buf
                    try:
                        if mode == "py_code":
                            sys.argv = ["-c"] + list(req.get("args", []))
                            ns = {"__name__": "__main__"}
                            exec(compile(req.get("py_code", ""), "<agentboost-zygote>", "exec"), ns)
                        elif mode == "pytest":
                            import pytest as _pytest  # already hot if pre-warmed

                            pargs = list(req.get("args", []))
                            sys.argv = ["pytest"] + pargs
                            rc = int(_pytest.main(pargs))
                        elif mode == "py_script":
                            script = str(req["script"])
                            sargs = list(req.get("args", []))
                            script_dir = str(Path(script).resolve().parent)
                            if script_dir not in sys.path:
                                sys.path.insert(0, script_dir)
                            sys.argv = [script] + sargs
                            runpy.run_path(script, run_name="__main__")
                        elif mode == "py_module":
                            mod_name = str(req["module"])
                            margs = list(req.get("args", []))
                            sys.argv = [mod_name] + margs
                            runpy.run_module(mod_name, run_name="__main__", alter_sys=True)
                        else:
                            raise ValueError(f"unknown zygote mode: {mode}")
                    except SystemExit as se:
                        rc = int(se.code) if isinstance(se.code, int) else (0 if se.code is None else 1)
                    except Exception:
                        rc = 1
                        traceback.print_exc(file=err_buf)
                    finally:
                        sys.stdout, sys.stderr, sys.argv = old_out, old_err, old_argv
                except Exception:
                    rc = 1
                    err_buf.write(traceback.format_exc())

                res = {
                    "returncode": rc,
                    "stdout": out_buf.getvalue(),
                    "stderr": err_buf.getvalue(),
                    "entry_s": max(0.0, t_entry - t_dispatch),
                    "child_wall_s": max(0.0, time.monotonic() - t_entry),
                }
                data = json.dumps(res).encode("utf-8")
                with os.fdopen(w_fd, "wb") as wf:
                    wf.write(data)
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
                try:
                    res = json.loads(b"".join(chunks).decode("utf-8"))
                except Exception as exc:
                    res = {
                        "returncode": 1,
                        "stdout": "",
                        "stderr": f"zygote child ipc error: {exc}",
                        "entry_s": 0.0,
                        "child_wall_s": 0.0,
                    }
                send_msg(conn, res)

    try:
        if sp.exists():
            sp.unlink()
    except OSError:
        pass
    return 0


# ---------------------------------------------------------------------------
# Linux cgroup v2 Manager (single-NUMA pinning + elastic cpu.max + cpu.stat)
# ---------------------------------------------------------------------------

def detect_numa0_cpulist() -> str:
    p = Path("/sys/devices/system/node/node0/cpulist")
    if p.exists():
        txt = p.read_text(encoding="utf-8").strip()
        if txt:
            return txt
    ncpu = os.cpu_count() or 4
    return f"0-{ncpu - 1}"


class CgroupManager:
    def __init__(self, root: Path = CGROUP_ROOT):
        self.root = root
        self.numa0_cpulist = detect_numa0_cpulist()
        self.active = False
        self.cpuset_active = False
        self._init_root()

    def _init_root(self) -> None:
        if os.geteuid() != 0 or not Path("/sys/fs/cgroup/cgroup.controllers").exists():
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            for ctrl in ("+cpu", "+cpuset"):
                try:
                    (self.root / "cgroup.subtree_control").write_text(f"{ctrl}\n", encoding="utf-8")
                except OSError:
                    pass
            enabled = (self.root / "cgroup.subtree_control").read_text(encoding="utf-8").split()
            self.active = "cpu" in enabled
            self.cpuset_active = "cpuset" in enabled
        except OSError:
            self.active = False

    def ensure_sandbox(self, sid: str, baseline_cores: float) -> Path | None:
        if not self.active:
            return None
        cg = self.root / sid
        cg.mkdir(parents=True, exist_ok=True)
        if self.cpuset_active:
            try:
                (cg / "cpuset.cpus").write_text(f"{self.numa0_cpulist}\n", encoding="utf-8")
                (cg / "cpuset.mems").write_text("0\n", encoding="utf-8")
            except OSError:
                pass
        self.set_cores(sid, baseline_cores)
        return cg

    def set_cores(self, sid: str, cores: float) -> None:
        if not self.active:
            return
        cg = self.root / sid
        quota_us = max(10000, int(round(cores * 100000)))
        (cg / "cpu.max").write_text(f"{quota_us} 100000\n", encoding="utf-8")

    def attach_pid(self, sid: str, pid: int) -> None:
        if not self.active:
            return
        cg = self.root / sid
        (cg / "cgroup.procs").write_text(f"{pid}\n", encoding="utf-8")

    def read_cpu_stat(self, sid: str) -> dict[str, int]:
        out = {"usage_usec": 0, "nr_throttled": 0, "throttled_usec": 0}
        if not self.active:
            return out
        p = self.root / sid / "cpu.stat"
        if not p.exists():
            return out
        try:
            for ln in p.read_text(encoding="utf-8").splitlines():
                parts = ln.split()
                if len(parts) == 2 and parts[0] in out:
                    out[parts[0]] = int(parts[1])
        except OSError:
            pass
        return out

    def remove_sandbox(self, sid: str) -> None:
        if not self.active:
            return
        cg = self.root / sid
        if cg.exists():
            try:
                cg.rmdir()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Command -> Zygote Dispatch Parser (pytest, python script.py, python -m, -c)
# ---------------------------------------------------------------------------

def parse_cmd_for_zygote(cmd: list[str] | None, py_code: str | None) -> dict | None:
    if py_code is not None:
        return {"mode": "py_code", "py_code": py_code, "args": []}
    if not cmd:
        return None
    exe = Path(cmd[0]).name
    rest = cmd[1:]
    if exe in ("pytest", "py.test"):
        return {"mode": "pytest", "args": rest}
    if exe in ("python", "python3") or exe.startswith("python3."):
        if not rest:
            return None
        if rest[0] == "-c" and len(rest) >= 2:
            return {"mode": "py_code", "py_code": rest[1], "args": rest[2:]}
        if rest[0] == "-m" and len(rest) >= 2:
            if rest[1] == "pytest":
                return {"mode": "pytest", "args": rest[2:]}
            return {"mode": "py_module", "module": rest[1], "args": rest[2:]}
        if not rest[0].startswith("-"):
            return {"mode": "py_script", "script": rest[0], "args": rest[1:]}
    return None


# ---------------------------------------------------------------------------
# Sandbox Runtime State & Bouncer Watchdog
# ---------------------------------------------------------------------------

class SandboxEntry:
    def __init__(self, sid: str):
        self.sid = sid
        self.lock = threading.Lock()
        self.zygote_proc: subprocess.Popen | None = None
        self.zygote_sock: str | None = None
        self.zygote_python: str | None = None
        self.zygote_libs: set[str] = set()
        self.prewarm_ms: float = 0.0
        self.prewarm_thread: threading.Thread | None = None


class BoostController:
    def __init__(
        self,
        baseline_cores: float = 2.0,
        max_burst_cores: float = 8.0,
        bouncer_grace_ms: float = 300.0,
        bouncer_poll_ms: float = 100.0,
        bouncer_revoke_threshold: float = 1.5,
    ):
        self.baseline_cores = baseline_cores
        self.max_burst_cores = max_burst_cores
        self.bouncer_grace_ms = bouncer_grace_ms
        self.bouncer_poll_ms = bouncer_poll_ms
        self.bouncer_revoke_threshold = bouncer_revoke_threshold
        self.cg = CgroupManager()
        self.sandboxes: dict[str, SandboxEntry] = {}
        self.global_lock = threading.Lock()
        SOCK_DIR.mkdir(parents=True, exist_ok=True)

    def _get_sandbox(self, sid: str) -> SandboxEntry:
        with self.global_lock:
            if sid not in self.sandboxes:
                self.sandboxes[sid] = SandboxEntry(sid)
                self.cg.ensure_sandbox(sid, self.baseline_cores)
            return self.sandboxes[sid]

    def _stop_zygote(self, entry: SandboxEntry) -> None:
        if entry.zygote_proc is not None:
            if entry.zygote_sock and Path(entry.zygote_sock).exists():
                try:
                    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c.settimeout(1.0)
                    c.connect(entry.zygote_sock)
                    send_msg(c, {"action": "shutdown"})
                    recv_msg(c)
                    c.close()
                except OSError:
                    pass
            try:
                entry.zygote_proc.terminate()
                entry.zygote_proc.wait(timeout=2)
            except Exception:
                try:
                    entry.zygote_proc.kill()
                except Exception:
                    pass
            entry.zygote_proc = None
            entry.zygote_libs = set()
            entry.zygote_python = None
            if entry.zygote_sock and Path(entry.zygote_sock).exists():
                try:
                    Path(entry.zygote_sock).unlink()
                except OSError:
                    pass
            entry.zygote_sock = None

    def _do_prewarm(self, entry: SandboxEntry, libs: list[str], python_bin: str | None) -> dict:
        py_exe = str(Path(python_bin).resolve()) if python_bin else sys.executable
        with entry.lock:
            req_set = set(libs)
            if (
                entry.zygote_proc is not None
                and entry.zygote_proc.poll() is None
                and entry.zygote_python == py_exe
                and req_set.issubset(entry.zygote_libs)
            ):
                return {
                    "status": "ready",
                    "cached": True,
                    "sandbox_id": entry.sid,
                    "python_bin": py_exe,
                    "libs": sorted(entry.zygote_libs),
                    "prewarm_ms": entry.prewarm_ms,
                    "zygote_pid": entry.zygote_proc.pid,
                }
            self._stop_zygote(entry)
            sock_path = str(SOCK_DIR / f"{entry.sid}_{os.getpid()}.sock")
            cmd = [py_exe, __file__, "--zygote-worker", sock_path, "--libs", ",".join(libs)]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.cg.attach_pid(entry.sid, proc.pid)
            line = proc.stdout.readline() if proc.stdout else ""
            if not line:
                err = proc.stderr.read() if proc.stderr else ""
                proc.kill()
                raise RuntimeError(f"zygote failed to start ({py_exe}): {err}")
            info = json.loads(line)
            entry.zygote_proc = proc
            entry.zygote_sock = sock_path
            entry.zygote_python = py_exe
            entry.zygote_libs = set(info.get("loaded", []))
            entry.prewarm_ms = float(info.get("prewarm_ms", 0.0))
            return {
                "status": "ready",
                "cached": False,
                "sandbox_id": entry.sid,
                "python_bin": py_exe,
                "libs": sorted(entry.zygote_libs),
                "failed": info.get("failed", {}),
                "prewarm_ms": entry.prewarm_ms,
                "zygote_pid": proc.pid,
            }

    def prewarm(self, sid: str, libs: list[str], python_bin: str | None = None, wait: bool = True) -> dict:
        entry = self._get_sandbox(sid)
        if wait:
            return self._do_prewarm(entry, libs, python_bin)
        t = threading.Thread(target=self._do_prewarm, args=(entry, libs, python_bin), daemon=True)
        entry.prewarm_thread = t
        t.start()
        return {"status": "warming", "sandbox_id": sid, "python_bin": python_bin or sys.executable, "libs": libs}

    def exec_task(
        self,
        sid: str,
        cmd: list[str] | None,
        py_code: str | None,
        cwd: str,
        compute_hint: dict | None,
        timeout_s: float = 120.0,
    ) -> dict:
        entry = self._get_sandbox(sid)
        if entry.prewarm_thread is not None and entry.prewarm_thread.is_alive():
            entry.prewarm_thread.join(timeout=15.0)

        hint = compute_hint or {}
        req_cores = float(hint.get("cores", self.baseline_cores))
        granted_cores = max(self.baseline_cores, min(req_cores, self.max_burst_cores))
        want_zygote = bool(hint.get("use_zygote", False))
        hint_libs = set(hint.get("libs", []))
        enable_bouncer = bool(hint.get("bouncer", True))

        t0 = time.monotonic()
        self.cg.ensure_sandbox(sid, granted_cores)
        self.cg.set_cores(sid, granted_cores)
        stat_before = self.cg.read_cpu_stat(sid)

        bouncer_state = {
            "revoked": False,
            "revoked_at_ms": None,
            "observed_cores": None,
            "effective_end_cores": granted_cores,
        }
        stop_ev = threading.Event()
        watchdog_thread = None

        if enable_bouncer and self.cg.active and granted_cores > self.baseline_cores:
            def _bouncer():
                samples: list[tuple[float, int, int]] = [(time.monotonic(), stat_before["usage_usec"], stat_before["throttled_usec"])]
                currently_burst = True
                while not stop_ev.wait(self.bouncer_poll_ms / 1000.0):
                    now = time.monotonic()
                    st = self.cg.read_cpu_stat(sid)
                    samples.append((now, st["usage_usec"], st["throttled_usec"]))
                    elapsed_ms = (now - t0) * 1000.0
                    if elapsed_ms >= self.bouncer_grace_ms and len(samples) >= 3:
                        t_prev, u_prev, th_prev = samples[-3]
                        dt = now - t_prev
                        du = st["usage_usec"] - u_prev
                        dth = st["throttled_usec"] - th_prev
                        active_cores = (du / (dt * 1e6)) if dt > 0 else 0.0
                        thr_ratio = dth / max(1, du + dth)
                        if currently_burst and active_cores < self.bouncer_revoke_threshold:
                            self.cg.set_cores(sid, self.baseline_cores)
                            currently_burst = False
                            bouncer_state["revoked"] = True
                            if bouncer_state["revoked_at_ms"] is None:
                                bouncer_state["revoked_at_ms"] = round(elapsed_ms, 1)
                                bouncer_state["observed_cores"] = round(active_cores, 2)
                            bouncer_state["effective_end_cores"] = self.baseline_cores
                        elif (not currently_burst) and thr_ratio > 0.20:
                            # Serial startup finished and parallel phase is throttling baseline -> re-grant burst
                            self.cg.set_cores(sid, granted_cores)
                            currently_burst = True
                            bouncer_state["effective_end_cores"] = granted_cores

            watchdog_thread = threading.Thread(target=_bouncer, daemon=True)
            watchdog_thread.start()

        zygote_used = False
        exec_overhead_s = 0.0
        entry_s = None
        rc = 0
        stdout_s = ""
        stderr_s = ""

        try:
            with entry.lock:
                z_payload = parse_cmd_for_zygote(cmd, py_code) if want_zygote else None
                can_use_zygote = (
                    z_payload is not None
                    and entry.zygote_proc is not None
                    and entry.zygote_proc.poll() is None
                    and entry.zygote_sock is not None
                    and (not hint_libs or hint_libs.issubset(entry.zygote_libs))
                )

                if can_use_zygote:
                    zygote_used = True
                    z_payload["cwd"] = cwd
                    t_ipc = time.monotonic()
                    exec_overhead_s = t_ipc - t0
                    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c.settimeout(timeout_s)
                    c.connect(entry.zygote_sock)
                    send_msg(c, z_payload)
                    resp = recv_msg(c) or {}
                    c.close()
                    rc = int(resp.get("returncode", 1))
                    stdout_s = resp.get("stdout", "")
                    stderr_s = resp.get("stderr", "")
                    entry_s = float(resp.get("entry_s", 0.0))
                else:
                    if py_code is not None:
                        py_exe = entry.zygote_python or sys.executable
                        run_cmd = [py_exe, "-c", py_code]
                    elif cmd is not None:
                        run_cmd = cmd
                    else:
                        raise ValueError("exec requires cmd or py_code")

                    def _preexec():
                        os.setsid()
                        if self.cg.active:
                            try:
                                (self.cg.root / sid / "cgroup.procs").write_text(f"{os.getpid()}\n", encoding="utf-8")
                            except OSError:
                                pass

                    t_pre = time.monotonic()
                    exec_overhead_s = t_pre - t0
                    proc = subprocess.Popen(
                        run_cmd,
                        cwd=cwd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        preexec_fn=_preexec,
                    )
                    try:
                        stdout_s, stderr_s = proc.communicate(timeout=timeout_s)
                        rc = proc.returncode
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except OSError:
                            proc.kill()
                        stdout_s, stderr_s = proc.communicate()
                        rc = 124
        finally:
            stop_ev.set()
            if watchdog_thread is not None:
                watchdog_thread.join(timeout=1.0)
            stat_after = self.cg.read_cpu_stat(sid)
            self.cg.set_cores(sid, self.baseline_cores)

        elapsed_s = time.monotonic() - t0
        du_us = max(0, stat_after["usage_usec"] - stat_before["usage_usec"])
        dthr_us = max(0, stat_after["throttled_usec"] - stat_before["throttled_usec"])
        cpu_sec = du_us / 1e6
        avg_active_cores = (cpu_sec / elapsed_s) if elapsed_s > 0 else 0.0
        throttled_ratio = (dthr_us / max(1, du_us + dthr_us)) if self.cg.active else 0.0

        return {
            "returncode": rc,
            "stdout": stdout_s,
            "stderr": stderr_s,
            "elapsed_s": round(elapsed_s, 6),
            "exec_overhead_s": round(exec_overhead_s, 6),
            "entry_s": round(entry_s, 6) if entry_s is not None else None,
            "granted_cores": granted_cores,
            "effective_end_cores": bouncer_state["effective_end_cores"],
            "bouncer_revoked": bouncer_state["revoked"],
            "revoked_at_ms": bouncer_state["revoked_at_ms"],
            "bouncer_observed_cores": bouncer_state["observed_cores"],
            "avg_active_cores": round(avg_active_cores, 3),
            "cpu_sec": round(cpu_sec, 4),
            "throttled_ratio": round(throttled_ratio, 4),
            "zygote_used": zygote_used,
            "cgroup_active": self.cg.active,
            "numa_node": 0,
            "cpuset": self.cg.numa0_cpulist if self.cg.cpuset_active else "host-default",
        }

    def cleanup(self, sid: str) -> dict:
        with self.global_lock:
            entry = self.sandboxes.pop(sid, None)
        if entry is not None:
            with entry.lock:
                self._stop_zygote(entry)
        self.cg.remove_sandbox(sid)
        return {"status": "cleaned", "sandbox_id": sid}

    def shutdown_all(self) -> None:
        for sid in list(self.sandboxes.keys()):
            self.cleanup(sid)

    def health(self) -> dict:
        return {
            "status": "ok",
            "protocol_version": "2026-12-23",
            "cgroup_active": self.cg.active,
            "cpuset_active": self.cg.cpuset_active,
            "numa0_cpulist": self.cg.numa0_cpulist,
            "baseline_cores": self.baseline_cores,
            "max_burst_cores": self.max_burst_cores,
            "bouncer_grace_ms": self.bouncer_grace_ms,
            "bouncer_revoke_threshold": self.bouncer_revoke_threshold,
            "active_sandboxes": list(self.sandboxes.keys()),
        }


def make_handler(controller: BoostController):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            if self.path == "/health":
                self._send_json(200, controller.health())
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            try:
                body = self._read_json()
                if self.path == "/prewarm":
                    res = controller.prewarm(
                        sid=str(body.get("sandbox_id", "default")),
                        libs=list(body.get("libs", [])),
                        python_bin=body.get("python_bin"),
                        wait=bool(body.get("wait", False)),
                    )
                    self._send_json(200, res)
                elif self.path == "/exec":
                    res = controller.exec_task(
                        sid=str(body.get("sandbox_id", "default")),
                        cmd=body.get("cmd"),
                        py_code=body.get("py_code"),
                        cwd=str(body.get("cwd", "/tmp")),
                        compute_hint=body.get("compute_hint"),
                        timeout_s=float(body.get("timeout_s", 120.0)),
                    )
                    self._send_json(200, res)
                elif self.path == "/cleanup":
                    res = controller.cleanup(str(body.get("sandbox_id", "default")))
                    self._send_json(200, res)
                else:
                    self._send_json(404, {"error": "not_found"})
            except Exception as exc:
                self._send_json(500, {"error": str(exc), "trace": traceback.format_exc()})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="AgentBoost Host/Runtime Control Daemon")
    ap.add_argument("--zygote-worker", default=None, help="Internal mode: run CoW Zygote worker on Unix socket")
    ap.add_argument("--libs", default="", help="Comma-separated modules to pre-import in Zygote worker")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18721)
    ap.add_argument("--baseline-cores", type=float, default=2.0)
    ap.add_argument("--max-burst-cores", type=float, default=8.0)
    ap.add_argument("--bouncer-grace-ms", type=float, default=300.0)
    ap.add_argument("--bouncer-revoke-threshold", type=float, default=1.5)
    args = ap.parse_args()

    if args.zygote_worker:
        libs = [x.strip() for x in args.libs.split(",") if x.strip()]
        return run_zygote_worker(args.zygote_worker, libs)

    ctrl = BoostController(
        baseline_cores=args.baseline_cores,
        max_burst_cores=args.max_burst_cores,
        bouncer_grace_ms=args.bouncer_grace_ms,
        bouncer_revoke_threshold=args.bouncer_revoke_threshold,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(ctrl))

    def _stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"[agentboost-daemon] listening on http://{args.host}:{args.port} | {json.dumps(ctrl.health())}", flush=True)
    try:
        server.serve_forever()
    finally:
        ctrl.shutdown_all()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
