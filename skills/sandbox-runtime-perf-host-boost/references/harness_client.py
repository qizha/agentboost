#!/usr/bin/env python3
"""AgentBoost Harness Interceptor Client (Generic, Zero Hardcoded Packages).

Protocol version: 2026-12-23.
Bridges an Agent harness (or MCP tool wrapper) to boost_daemon.py:
  1. on_workspace_open(): scans requirements.txt / pyproject.toml / setup.cfg and
     resolves ANY installed package -> top-level import via the sandbox Python's
     own importlib.metadata.packages_distributions() (works for SWE-bench,
     R2E-bench, or any custom venv/conda repo with zero hardcoded allowlist).
  2. exec_cmd() / exec_python(): transparently dispatches pytest, python script.py,
     python -m <mod>, and python -c via CoW Zygote, injects t=0 burst hints for
     parallelizable commands, and falls back locally when daemon is unavailable.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# Packages that should not be blindly pre-imported (tooling/linters/side-effect CLIs)
SKIP_PREWARM_DISTS = {
    "pip", "setuptools", "wheel", "build", "twine", "virtualenv", "poetry",
    "black", "flake8", "ruff", "isort", "mypy", "pre-commit", "tox",
}


def _norm_dist(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def _build_dist_to_modules_map(python_bin: str | None = None) -> dict[str, list[str]]:
    """Query target Python interpreter for installed dist -> top-level import modules."""
    py_exe = str(Path(python_bin).resolve()) if python_bin else sys.executable
    if Path(py_exe).resolve() == Path(sys.executable).resolve():
        pkg_dists = importlib.metadata.packages_distributions()
    else:
        probe = "import importlib.metadata as m, json; print(json.dumps(m.packages_distributions()))"
        try:
            p = subprocess.run([py_exe, "-c", probe], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
            pkg_dists = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else {}
        except Exception:
            pkg_dists = {}

    dist_to_mods: dict[str, list[str]] = {}
    for top_mod, dists in pkg_dists.items():
        if not top_mod or top_mod.startswith("_"):
            continue
        for d in dists:
            if not d:
                continue
            nd = _norm_dist(str(d))
            dist_to_mods.setdefault(nd, [])
            if top_mod not in dist_to_mods[nd]:
                dist_to_mods[nd].append(top_mod)
    return dist_to_mods


def _extract_manifest_dists(workspace: str | Path) -> list[str]:
    """Extract raw distribution names from requirements.txt, pyproject.toml, setup.cfg."""
    ws = Path(workspace)
    dists: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        tok = re.split(r"[=<>!~\[;@\s]", raw.strip())[0]
        if not tok or tok.startswith("-"):
            return
        nd = _norm_dist(tok)
        if nd and nd not in SKIP_PREWARM_DISTS and nd not in seen:
            seen.add(nd)
            dists.append(nd)

    for req_name in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt"):
        req = ws / req_name
        if req.is_file():
            for ln in req.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = ln.split("#", 1)[0].strip()
                if ln:
                    _add(ln)

    pyproj = ws / "pyproject.toml"
    if pyproj.is_file():
        txt = pyproj.read_text(encoding="utf-8", errors="ignore")
        # Extract quoted dependency specs in dependencies / optional-dependencies arrays
        for block in re.findall(r"dependencies\s*=\s*\[(.*?)\]", txt, flags=re.S):
            for m in re.findall(r'["\']([^"\']+)["\']', block):
                _add(m)

    setup_cfg = ws / "setup.cfg"
    if setup_cfg.is_file():
        txt = setup_cfg.read_text(encoding="utf-8", errors="ignore")
        in_req = False
        for ln in txt.splitlines():
            if re.match(r"^\s*install_requires\s*=", ln):
                in_req = True
                continue
            if in_req:
                if ln and not ln[0].isspace():
                    in_req = False
                else:
                    _add(ln)

    return dists


def _can_import_in(mod_name: str, python_bin: str | None = None) -> bool:
    py_exe = str(Path(python_bin).resolve()) if python_bin else sys.executable
    if Path(py_exe).resolve() == Path(sys.executable).resolve():
        try:
            return importlib.util.find_spec(mod_name) is not None
        except Exception:
            return False
    probe = f"import importlib.util as u, sys; sys.exit(0 if u.find_spec({mod_name!r}) else 1)"
    try:
        return subprocess.run([py_exe, "-c", probe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
    except Exception:
        return False


def detect_workspace_libs(workspace: str | Path, python_bin: str | None = None, max_libs: int = 24) -> list[str]:
    """Dynamically resolve ANY workspace dependency to importable modules in python_bin."""
    wanted_dists = _extract_manifest_dists(workspace)
    dist_map = _build_dist_to_modules_map(python_bin)

    mods: list[str] = []
    seen: set[str] = set()
    for d in wanted_dists:
        candidates = list(dist_map.get(d, []))
        if not candidates:
            # Fallback for apt/editable packages lacking top_level.txt in metadata
            guess = d.replace("-", "_")
            if _can_import_in(guess, python_bin):
                candidates = [guess]
        for mod in candidates:
            if mod not in seen:
                seen.add(mod)
                mods.append(mod)
                if len(mods) >= max_libs:
                    return mods

    # Always include pytest if installed in this environment (common SWE/R2E test runner)
    if ("pytest" in dist_map or _can_import_in("pytest", python_bin)) and "pytest" not in seen and len(mods) < max_libs:
        mods.append("pytest")

    return mods


def infer_cmd_hint(cmd: list[str], burst_cores: int = 8, allow_rewrite: bool = True) -> tuple[list[str], dict]:
    """Deterministically infer burst & Zygote hints from command AST (zero LLM tokens)."""
    if not cmd:
        return cmd, {"cores": 2, "use_zygote": False}

    exe = Path(cmd[0]).name
    new_cmd = list(cmd)
    hint: dict = {"cores": 2, "use_zygote": False}

    if exe == "make":
        hint["cores"] = burst_cores
        has_j = any(tok == "-j" or tok.startswith("-j") for tok in new_cmd[1:])
        if allow_rewrite and not has_j:
            new_cmd.insert(1, f"-j{burst_cores}")
    elif exe in ("cargo", "ninja", "cmake", "ffmpeg"):
        hint["cores"] = burst_cores
    elif exe in ("pytest", "py.test"):
        hint["use_zygote"] = True
        has_n = any(tok == "-n" or tok.startswith("-n") for tok in new_cmd[1:])
        hint["cores"] = burst_cores if has_n else 2
    elif exe in ("python", "python3") or exe.startswith("python3."):
        hint["use_zygote"] = True
        if "-m" in new_cmd[1:3] and "pytest" in new_cmd[1:4]:
            has_n = any(tok == "-n" or tok.startswith("-n") for tok in new_cmd[1:])
            hint["cores"] = burst_cores if has_n else 2

    return new_cmd, hint


class HarnessBoostClient:
    def __init__(
        self,
        sandbox_id: str = "default",
        host_url: str | None = None,
        burst_cores: int = 8,
        python_bin: str | None = None,
    ):
        self.sandbox_id = sandbox_id
        self.host_url = (host_url if host_url is not None else os.environ.get("AGENTBOOST_HOST_URL", "")).rstrip("/")
        self.burst_cores = burst_cores
        self.python_bin = python_bin

    def _post(self, path: str, payload: dict, timeout_s: float = 120.0) -> dict | None:
        if not self.host_url:
            return None
        req = urllib.request.Request(
            f"{self.host_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError):
            return None

    def health(self) -> dict | None:
        if not self.host_url:
            return None
        try:
            with urllib.request.urlopen(f"{self.host_url}/health", timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError):
            return None

    def on_workspace_open(self, workspace: str | Path, extra_libs: list[str] | None = None, wait: bool = False) -> dict:
        """Async hook invoked while LLM is thinking to pre-warm ANY repo's installed libs."""
        libs = detect_workspace_libs(workspace, python_bin=self.python_bin)
        for lib in (extra_libs or []):
            if lib not in libs:
                libs.append(lib)
        if not libs:
            return {"status": "noop", "libs": []}
        res = self._post(
            "/prewarm",
            {
                "sandbox_id": self.sandbox_id,
                "libs": libs,
                "python_bin": self.python_bin,
                "wait": wait,
            },
            timeout_s=30.0,
        )
        if res is None:
            return {"status": "fallback_local", "libs": libs}
        return res

    def exec_cmd(
        self,
        cmd: list[str],
        cwd: str = "/tmp",
        compute_hint: dict | None = None,
        auto_parallel: bool = True,
        timeout_s: float = 120.0,
    ) -> dict:
        eff_cmd = list(cmd)
        if compute_hint is None:
            eff_cmd, eff_hint = infer_cmd_hint(cmd, burst_cores=self.burst_cores, allow_rewrite=auto_parallel)
        else:
            eff_hint = dict(compute_hint)

        res = self._post(
            "/exec",
            {
                "sandbox_id": self.sandbox_id,
                "cmd": eff_cmd,
                "cwd": cwd,
                "compute_hint": eff_hint,
                "timeout_s": timeout_s,
            },
            timeout_s=timeout_s + 5.0,
        )
        if res is not None:
            res["effective_cmd"] = eff_cmd
            return res

        t0 = time.monotonic()
        p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_s)
        elapsed = time.monotonic() - t0
        return {
            "returncode": p.returncode,
            "stdout": p.stdout,
            "stderr": p.stderr,
            "elapsed_s": round(elapsed, 6),
            "exec_overhead_s": 0.0,
            "entry_s": None,
            "granted_cores": 0,
            "effective_end_cores": 0,
            "bouncer_revoked": False,
            "revoked_at_ms": None,
            "avg_active_cores": 0.0,
            "cpu_sec": 0.0,
            "throttled_ratio": 0.0,
            "zygote_used": False,
            "cgroup_active": False,
            "fallback": True,
            "effective_cmd": cmd,
        }

    def exec_python(
        self,
        py_code: str,
        cwd: str = "/tmp",
        libs: list[str] | None = None,
        cores: int = 2,
        use_zygote: bool = True,
        bouncer: bool = True,
        timeout_s: float = 120.0,
    ) -> dict:
        eff_hint = {
            "cores": cores,
            "use_zygote": use_zygote,
            "libs": list(libs or []),
            "bouncer": bouncer,
        }
        res = self._post(
            "/exec",
            {
                "sandbox_id": self.sandbox_id,
                "py_code": py_code,
                "cwd": cwd,
                "compute_hint": eff_hint,
                "timeout_s": timeout_s,
            },
            timeout_s=timeout_s + 5.0,
        )
        if res is not None:
            return res

        t0 = time.monotonic()
        py_exe = self.python_bin or sys.executable
        p = subprocess.run(
            [py_exe, "-c", py_code],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_s,
        )
        elapsed = time.monotonic() - t0
        return {
            "returncode": p.returncode,
            "stdout": p.stdout,
            "stderr": p.stderr,
            "elapsed_s": round(elapsed, 6),
            "exec_overhead_s": 0.0,
            "entry_s": None,
            "granted_cores": 0,
            "effective_end_cores": 0,
            "bouncer_revoked": False,
            "revoked_at_ms": None,
            "avg_active_cores": 0.0,
            "cpu_sec": 0.0,
            "throttled_ratio": 0.0,
            "zygote_used": False,
            "cgroup_active": False,
            "fallback": True,
        }

    def cleanup(self) -> dict:
        res = self._post("/cleanup", {"sandbox_id": self.sandbox_id}, timeout_s=10.0)
        return res or {"status": "fallback_noop"}
