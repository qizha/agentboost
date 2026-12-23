# AgentBoost Host/Runtime Control-Plane Protocol

> Protocol version: **2026-12-23**. Reference spec for `../SKILL.md`.

## 1. Transport & Security Boundary

- **Control channel:** Local HTTP over Unix Domain Socket or loopback (`127.0.0.1`), exposed strictly to the **Agent Harness** (outside the untrusted guest sandbox), never directly to untrusted guest code.
- **Environment variable:** `AGENTBOOST_HOST_URL` (e.g. `http://127.0.0.1:18721`).
- **Graceful fallback:** If `AGENTBOOST_HOST_URL` is unset or unreachable, the harness executes commands locally/normally with zero error and identical semantics.

## 2. Endpoints

### `GET /health`
Returns daemon status, host NUMA topology, baseline/max burst quota, and active Zygote pools.

### `POST /prewarm`
Triggers asynchronous (or synchronous when `wait=true`) CoW Python Zygote pre-warming inside a sandbox cgroup during LLM think time using that sandbox's own Python interpreter (`python_bin`, e.g. repo `venv`/`conda`).

Request JSON:
```json
{
  "sandbox_id": "sbx-001",
  "python_bin": "/opt/conda/envs/testbed/bin/python",
  "libs": ["django", "numpy", "pytest"],
  "wait": false
}
```

Response JSON:
```json
{
  "status": "ready",
  "sandbox_id": "sbx-001",
  "python_bin": "/opt/conda/envs/testbed/bin/python",
  "libs": ["django", "numpy", "pytest"],
  "prewarm_ms": 142.3,
  "zygote_pid": 41234
}
```

### `POST /exec`
Executes either a shell command (`cmd`) or a Python payload (`py_code`) inside the sandbox cgroup with optional piggybacked `compute_hint`.

Request JSON:
```json
{
  "sandbox_id": "sbx-001",
  "cmd": ["make", "-j8"],
  "cwd": "/tmp/work",
  "compute_hint": {
    "cores": 8,
    "use_zygote": false,
    "libs": []
  },
  "timeout_s": 60
}
```

Response JSON:
```json
{
  "returncode": 0,
  "stdout": "...",
  "stderr": "",
  "elapsed_s": 0.412,
  "exec_overhead_s": 0.004,
  "entry_s": 0.011,
  "granted_cores": 8,
  "effective_end_cores": 8,
  "bouncer_revoked": false,
  "revoked_at_ms": null,
  "avg_active_cores": 6.84,
  "cpu_sec": 2.82,
  "throttled_ratio": 0.02,
  "zygote_used": false,
  "numa_node": 0,
  "cpuset": "0-15"
}
```

### `POST /cleanup`
Terminates the sandbox's Zygote worker and removes ephemeral cgroup v2 directories.

## 3. Bouncer Reclamation Policy (2-Way Hysteresis)

1. Grant `min(requested_cores, max_burst_cores)` at `t = 0 ms` before `exec`.
2. Poll cgroup v2 `cpu.stat` (`usage_usec`, `throttled_usec`) every `poll_interval_ms` (default `100 ms`).
3. Once `elapsed >= grace_window_ms` (default `300 ms`), compute instantaneous active cores `delta_usage_usec / delta_wall_usec` and `throttled_ratio = delta_throttled / (delta_usage + delta_throttled)`.
4. If currently bursted and `active_cores < revoke_threshold_cores` (default `1.5`), immediately write baseline `cpu.max` (`baseline_cores * 100000 100000`), set `bouncer_revoked = true`, and record `revoked_at_ms`.
5. If clamped to baseline and `throttled_ratio > 0.20` (e.g., compiler finished serial startup and launched parallel workers), automatically re-grant `requested_cores` up to `max_burst_cores`.
6. On command exit, always restore `cpu.max` to baseline (`2c`) immediately.

## 4. Telemetry & `triage.py` Compatibility

All A/B benchmarks MUST write `timings.csv` with columns:
`schema_version,case,rep,pass,cmd_id,ordinal,start,end,elapsed,tool,command,status`

This ensures direct ingestion by `../../sandbox-runtime-perf-tenant-image/references/triage.py`.
