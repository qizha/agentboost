"""Read-only Linux guest probe. Run inside the same guest and cgroup namespace."""
import json
import os
from pathlib import Path
import sys


def _controller(entries, root, kind):
    unified = None
    for line in entries.splitlines():
        group, controllers, suffix = line.split(":", 2)
        if kind in controllers.split(","):
            dirs = (kind, "cpu,cpuacct", "cpuacct,cpu") if kind == "cpu" else (kind,)
            base = next((root / d for d in dirs if (root / d).is_dir()), None)
            if base is None:
                return None
            v2 = False
            break
        if group == "0" and controllers == "":
            unified = suffix
    else:
        if unified is None:
            return None
        base, suffix, v2 = root, unified, True
    if not suffix.startswith("/") or ".." in Path(suffix).parts:
        return None
    return base, base / suffix.lstrip("/"), v2


def _v2_ceiling(base, path, filename, kind):
    """Read this limit, or prove that a direct child inherits the parent.

    A supervisor can create a private leaf solely to track process lifetime.
    Its unreadable contents alone say nothing about limits. Linux only exposes
    per-child controls for controllers enabled in the parent's subtree.
    """
    try:
        return (path / filename).read_text().strip()
    except FileNotFoundError:
        if path == base:
            (base / "cgroup.controllers").read_text()
            return None
    except PermissionError:
        if path == base:
            raise
    if (path.parent != base or path.is_symlink() or not path.is_dir()
            or path.stat().st_dev != base.stat().st_dev):
        raise OSError("unverified cgroup leaf")
    (base / "cgroup.controllers").read_text()
    children = (base / "cgroup.subtree_control").read_text().split()
    if any(name.lstrip("+-") == kind for name in children):
        raise OSError("delegated limit unavailable")
    return None


def cpu_quota(entries, root):
    group = _controller(entries, root, "cpu")
    if group is None:
        return 0
    base, path, v2 = group
    limit = -1
    while True:
        if v2:
            value = _v2_ceiling(base, path, "cpu.max", "cpu")
            if value is None:
                if path == base:
                    break
                path = path.parent
                continue
            quota, period = value.split()
        else:
            quota = (path / "cpu.cfs_quota_us").read_text().strip()
            period = (path / "cpu.cfs_period_us").read_text().strip()
        if quota != ("max" if v2 else "-1"):
            if int(quota) < 0 or int(period) <= 0:
                return 0
            millis = (1000 * int(quota)) // int(period)
            limit = millis if limit == -1 else min(limit, millis)
        if path == base:
            break
        path = path.parent
    return limit


def memory_available(entries, root, meminfo):
    """Conservative remaining bytes, bounded by both guest and all visible parents."""
    group = _controller(entries, root, "memory")
    if group is None:
        return 0
    base, path, v2 = group
    for line in meminfo.splitlines():
        if line.startswith("MemAvailable:"):
            _, amount, unit = line.split()
            if unit != "kB":
                return 0
            available = int(amount) * 1024
            break
    else:
        return 0
    limit, usage = (("memory.max", "memory.current") if v2 else
                    ("memory.limit_in_bytes", "memory.usage_in_bytes"))
    while True:
        ceiling = (_v2_ceiling(base, path, limit, "memory") if v2
                   else (path / limit).read_text().strip())
        if ceiling is None:
            if path == base:
                break
            path = path.parent
            continue
        if not (v2 and ceiling == "max"):
            current = int((path / usage).read_text())
            if current < 0:
                return 0
            available = min(available, int(ceiling) - current)
        if path == base:
            break
        path = path.parent
    return max(0, available)


def _private_limits(entries, root, fds):
    """Read only this worker's three cgroup v2 files passed by the supervisor."""
    import fcntl
    group = _controller(entries, root, "cpu")
    if (not group or not group[2] or group[1].parent != root
            or _controller(entries, root, "memory") != group or len(fds) != 3):
        raise ValueError("unexpected resource group")
    values = []
    for fd, name in zip(fds, ("cpu.max", "memory.max", "memory.current")):
        if (fd < 3 or os.get_inheritable(fd)
                or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY
                or os.readlink(f"/proc/self/fd/{fd}") != str(group[1] / name)):
            raise ValueError("unexpected resource handle")
        values.append(os.pread(fd, 128, 0).decode("ascii").strip())
    return values


def sample(pid, ticks, *, limit_fds=()):
    proc = Path("/proc") / str(pid)

    def identity():
        return (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]

    if identity() != str(ticks):
        raise RuntimeError("guest worker changed")
    affinity = len(os.sched_getaffinity(pid))
    root = Path("/sys/fs/cgroup")
    entries = (proc / "cgroup").read_text()
    parent = entries
    if limit_fds:
        if pid != os.getpid():
            raise ValueError("resource handles belong to the current worker")
        cpu, memory, used = _private_limits(entries, root, limit_fds)
        # The group above is a direct child of the visible root. Read the
        # root separately and intersect its constraints with live child data.
        parent = "0::/"
    try:
        quota = cpu_quota(parent, root)
        if limit_fds:
            count, period = cpu.split()
            if count != "max":
                if int(count) <= 0 or int(period) <= 0:
                    raise ValueError("invalid quota")
                child = 1000 * int(count) // int(period)
                quota = child if quota == -1 else min(quota, child)
    except (OSError, ValueError):
        quota = 0
    try:
        available = memory_available(parent, root, Path("/proc/meminfo").read_text())
        if limit_fds and memory != "max":
            if int(used) < 0:
                raise ValueError("invalid current memory")
            available = max(0, min(available, int(memory) - int(used)))
    except (OSError, ValueError):
        available = 0
    if identity() != str(ticks) or (proc / "cgroup").read_text() != entries:
        raise RuntimeError("guest worker changed")
    return dict(affinity=affinity, quota_millis=quota, memory_available_bytes=available)


if __name__ == "__main__":
    if sys.argv[1:] == ["--self"]:
        pid = os.getpid()
        ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    elif len(sys.argv) == 3:
        pid, ticks = int(sys.argv[1]), sys.argv[2]
    else:
        raise SystemExit("expected --self or PID START_TICKS")
    print(json.dumps(sample(pid, ticks)))
