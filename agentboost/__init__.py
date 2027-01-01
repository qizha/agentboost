"""Opt-in AgentBoost modules. No hook installation, network access or startup probe."""
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_IMAGE = "skills/sandbox-runtime-perf-tenant-image/"
_REF = _IMAGE + "references/"
_MODULES = {
    "path_wrapper": ("agentboost/path_wrapper.py", "agentboost/bash.py", "agentboost/parallel.py",
                     "agentboost/batches.py", "agentboost/probe.py", "agentboost/tool_policy.py"),
    "verified_setup": ("agentboost/verified_setup.py", "agentboost/parallel.py"),
    "step_flow": ("agentboost/step_flow.py",),
    "first_run": ("agentboost/first_run.py",),
    "parallel": ("agentboost/parallel.py", "agentboost/probe.py", "agentboost/tool_policy.py",
                 "agentboost/py_map.py", "agentboost/plan.py", "agentboost/batches.py"),
    "adaptive": ("agentboost/batches.py", "agentboost/parallel.py", "agentboost/probe.py",
                 "agentboost/read_groups.py", "agentboost/plan.py"),
    "skill": ("skills/kunpeng-sandbox-optimization/SKILL.md",),
    "guidance": ("AGENTS.md",),
    "image": ("agentboost/image.py", _IMAGE + "SKILL.md", _REF + "kunpeng-tuning.md", _REF + "demos.md",
              _REF + "cases.md", _REF + "runbook.md", _REF + "measurement.md"),
    "triage": (_REF + "timings-export.md", _REF + "triage.py",
               _REF + "triage-selftest.sh", _REF + "check-sync.sh"),
}


def _asset(name):
    path = _ROOT / name
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("expected regular suite asset: " + name)
    return path


@dataclass(frozen=True)
class Suite:
    modules: frozenset

    def references(self):
        """Only resolve files of the explicitly selected modules."""
        return {name: _asset(name) for key, files in _MODULES.items()
                if key in self.modules for name in files}

    def dispatch(self, argv, run, **kwargs):
        """The caller owns tool identity, policy, environment, execution and scoring."""
        from .parallel import dispatch
        return dispatch(argv, run, enabled="parallel" in self.modules, **kwargs)

    def wrap_environment(self, env, *, tools, verified_scope, capacity=None):
        """Opt in only for a trusted job, never for an exact replay."""
        from .path_wrapper import environment
        return environment(env, tools=tools, verified_scope=verified_scope, capacity=capacity,
                           enabled="path_wrapper" in self.modules)

    def dispatch_process(self, argv, run, *, tools, guest):
        """The caller supplies a trusted tool inventory, never a case match."""
        from .tool_policy import dispatch_process
        return dispatch_process(argv, run, tools=tools, guest=guest,
                                enabled="parallel" in self.modules)

    def run_batches(self, items, run_one, **kwargs):
        """Only for a caller-declared set of independent operations."""
        from .batches import run_batches
        return run_batches(items, run_one, enabled="adaptive" in self.modules, **kwargs)

    def independent_groups(self, commands):
        """Trusted immutable snapshot only. Unknown or conditional steps are barriers."""
        if "adaptive" not in self.modules:
            return []
        from .read_groups import independent_groups
        return independent_groups(commands)

    def execute_plan(self, commands, invoke, **kwargs):
        """Optimize a separate experimental execution. Exact replay never calls this."""
        from .plan import execute
        return execute(self, commands, invoke, **kwargs)

    def select_image(self, baseline, candidates, *, packages):
        """Use only a caller-approved prebuilt image, never build on the hot path."""
        if "image" not in self.modules:
            return baseline, "disabled"
        from .image import select_image
        return select_image(baseline, candidates, packages=packages)

    def inspect_inputs(self, files, **kwargs):
        if "first_run" not in self.modules:
            return None
        from .first_run import inspect_inputs
        return inspect_inputs(files, **kwargs)

    def approved_steps(self, **kwargs):
        """Optional public execution plan. Independent of the model prompt."""
        if "step_flow" not in self.modules:
            return None
        from .step_flow import compile_steps
        return compile_steps(**kwargs)

    def setup_hint(self, *, tools, scope, argv, public_task):
        """Return guidance only for explicitly enabled, task-bound receipts."""
        if "verified_setup" not in self.modules:
            return ""
        from .verified_setup import hint
        return hint(tools=tools, scope=scope, argv=argv, public_task=public_task)

    def prompt(self, *, inputs=None, managed=False):
        """Return requested guidance. No provider calls and no implicit injection."""
        compact = managed and {"parallel", "skill"} <= self.modules
        parts = []
        if not compact and "first_run" in self.modules and inputs is not None:
            parts.extend(self.inspect_inputs(**inputs)["hints"])
        if "skill" in self.modules:
            source = _asset(_MODULES["skill"][0]).read_text(encoding="utf-8")
            body = source.split("---\n", 2)[-1].strip()
            # The executor handles sizing, code generation and probes locally.
            # Keep explicitly requested repository guidance separate.
            parts.append(body.split("## ", 1)[0].strip() if compact else body)
        if "guidance" in self.modules:
            source = _asset("AGENTS.md").read_text(encoding="utf-8")
            # Keep scope and file-selection rules together. The runtime skill
            # already covers capacity and native execution when both are enabled.
            keys = ["限定范围", "注意文件集合", "能批量就批量", "大文件流式",
                    "表格只取需要", "保持语义", "安全不让步"]
            if "skill" not in self.modules:
                keys.append("并发按沙箱规格")
            blocks = [b.strip() for b in source.split("\n- **")[1:]]
            for key in keys:
                matching = [b for b in blocks if b.startswith(key + "**")]
                if len(matching) != 1:
                    raise ValueError("review updated guidance section: " + key)
                parts.append("- **" + matching[0].split("\n\n", 1)[0])
        return "\n".join(parts)

    def triage(self, path, *, top=3, timeout=60):
        """Analyze a sanitized timings CSV using the existing offline triage tool."""
        if "triage" not in self.modules:
            raise RuntimeError("triage module disabled")
        if type(top) is not int or top < 1:
            raise ValueError("top must be a positive integer")
        import subprocess
        import sys
        script = _asset(_REF + "triage.py")
        return subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(script),
             "--timings", str(Path(path).resolve(strict=True)), "--top", str(top)],
            env={}, check=True, timeout=timeout, stdout=subprocess.PIPE,
            encoding="utf-8", stdin=subprocess.DEVNULL,
        ).stdout


def load(modules=()):
    """Create one suite per context. No module is enabled by default."""
    if isinstance(modules, str):
        raise TypeError("pass a sequence of module names")
    selected = frozenset(modules)
    if not selected.issubset(_MODULES):
        raise ValueError("unknown module, expected a subset of " + ", ".join(_MODULES))
    return Suite(selected)
