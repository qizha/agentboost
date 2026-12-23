---
name: sandbox-runtime-perf-host-boost
description: Host/runtime acceleration companion skill for AgentBoost (execution phase). Bridges the Agent harness and sandbox control plane (kuasar-sandbox / Linux cgroup v2) to eliminate cold library import latency via think-time CoW Zygote pre-warming, apply t=0 single-NUMA elastic CPU bursting (2c -> 8c/16c) with shrink-on-exit, and enforce a 300 ms trust-but-verify Bouncer against LLM over-requesting. Companion to sandbox-runtime-perf-tenant-image; does not modify tenant images.
---

# Sandbox Host/Runtime Boost (Agent-Infra Co-Design)

> Protocol version: **2026-12-23**. Companion host/runtime skill for `skills/sandbox-runtime-perf-tenant-image` (which explicitly leaves host/virtualization/warm-template lifecycle acceleration out of scope).

## 1. Scope & Boundaries

| Layer | Owner | Scope |
|---|---|---|
| Build-time tenant image (PGO/LTO, aarch64 libs, `.pyc`, `erofs`) | `sandbox-runtime-perf-tenant-image` | Image contents only |
| In-sandbox coding guidance (`rg`, `orjson`, parallel flags) | `AGENTS.md` | Agent-generated code & commands |
| **Host/runtime elastic compute & warm lifecycle** | **This skill (`sandbox-runtime-perf-host-boost`)** | **Harness <-> Host control-plane signaling, think-time Zygote pre-warming, `t=0` single-NUMA cgroup v2 CPU bursting, and Bouncer reclamation** |

**Hard Boundaries:**
- **Never** require an extra LLM round-trip just to request cores (`1-3s` LLM latency wipes out CPU gains). Resource hints MUST be piggybacked onto existing tool invocations or emitted asynchronously by deterministic harness hooks during LLM think time.
- **Never** trust untrusted sandbox code or LLM hints blindly. All requests pass through a quota-enforced Harness -> Control-Plane API (`boost_daemon.py`), backed by a live cgroup v2 `cpu.stat` Bouncer that revokes unused burst cores within `300-500 ms`.
- **Always** keep strict fallback and output equivalence: turning off `AGENTBOOST_HOST_URL` (or running without boost) MUST execute the exact same workload with identical output hashes and exit codes.
- **Same-batch A/B hygiene:** Export per-command `timings.csv` compatible with `../sandbox-runtime-perf-tenant-image/references/triage.py`, separate `exec_overhead_s` / `entry_s` / `command_total_s`, and verify output SHA-256 parity on every arm.

## 2. Three Core Mechanisms

### 2.1 Think-Time Generic CoW Python Zygote Pre-Warming (`POST /prewarm`)
- Triggered asynchronously by the harness (`harness_client.py`) on workspace mount by scanning `requirements.txt`, `pyproject.toml`, and `setup.cfg` and dynamically resolving **any** installed package via `importlib.metadata.packages_distributions()` inside that sandbox's own `venv`/`conda` interpreter (`python_bin`) **while the LLM is generating tokens** (zero hardcoded package list — works identically across SWE-bench, R2E-bench, or any custom repo).
- Control plane spawns a persistent Python Zygote worker inside the sandbox cgroup with those libraries pre-imported in memory.
- Subsequent `pytest`, `python script.py`, `python -m <mod>`, or `python -c` tool invocations transparently fork via `os.fork()` (`~2-15 ms`) instead of paying `1-4s` cold Python + library import cost per turn.

### 2.2 `t = 0` Single-NUMA Elastic CPU Bursting (`POST /exec` + `compute_hint`)
- Baseline idle/default sandbox allocation stays compact (e.g., `2` vCPUs) to preserve high cluster density.
- When the harness detects a parallelizable command (`make`, `pytest`, `gcc`/`cargo`, batch Python/media) or receives a piggybacked `compute_hint={"cores": 8}` from the agent:
  1. Daemon raises sandbox cgroup v2 `cpu.max` (`2c -> 8c/16c`, clamped to quota) and pins `cpuset.cpus` to a **single physical NUMA domain** (eliminating cross-NUMA latency on many-core aarch64 hosts) **before** `exec`.
  2. When the command exits, daemon immediately shrinks `cpu.max` back to baseline (`2c`).

### 2.3 Trust-but-Verify 2-Way Bouncer Watchdog (`300 ms` Poll Loop)
- Protects multi-tenant clusters against LLM hallucination or contention-heavy commands (e.g., an LLM asking for `8c` on a serial script or `pip`/`git` lock-bound step).
- Polls cgroup v2 `cpu.stat` (`usage_usec` and `throttled_usec`) every `100 ms`.
- If `observed_active_cores < revoke_threshold` (default `1.5` cores) after `300 ms`, the daemon revokes `cpu.max` back to baseline (`2c`) mid-flight and logs `bouncer_revoked=true`.
- **2-way hysteresis:** If a compiler/test runner has a brief serial startup phase followed by parallel workers (`throttled_ratio > 0.20` while clamped), the Bouncer automatically re-grants burst cores so multi-phase parallel builds (e.g., `go test`) keep full speedup.

## 3. Verification & Files

- Protocol contract & fallback rules: `references/protocol.md`
- Host cgroup v2 + Zygote + Bouncer daemon: `references/boost_daemon.py`
- Deterministic harness interceptor & AST hint generator: `references/harness_client.py`
- Live same-batch A/B benchmark on host cgroup v2 (`triage.py`-compatible): `references/demo_ab.py`
- Live same-batch A/B benchmark inside stock `kuasar-sandbox` microVMs: `references/kuasar_ab_bench.py`
- Automated regression selftest: `references/boost-selftest.sh`
- Cross-file consistency check: `references/check-sync.sh`

## 4. Anti-Patterns

1. Adding a separate LLM tool call (`request_cores()`) that adds an extra model turn before running the command.
2. Letting untrusted code inside the guest directly write to host cgroups or pre-warm unbounded library memory without quotas.
3. Bursting across multiple NUMA nodes on many-core aarch64 hosts instead of pinning burst cores inside one local NUMA domain.
4. Blindly injecting `pytest -n 8` on short Python test suites (spawning 8 cold workers re-imports heavy libraries 8x and regresses latency; use CoW Zygote fork instead and reserve cold `-n` fan-out for long multi-second suites).
5. Using a 1-way Bouncer without re-burst hysteresis (can prematurely clamp compilers with brief serial startup phases before parallel workers launch).
6. Reporting boosted speedups without same-batch interleaved A/B runs, output SHA-256 equivalence checks, or `triage.py`-compatible `timings.csv`.
7. Forgetting to shrink burst cores back to baseline immediately on command completion.
