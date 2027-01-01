"""One-shot image inventory and optional bytecode warm-up, run by the image builder."""
import hashlib
import importlib
import json
import os
import platform
import py_compile
import re
import sys
from pathlib import Path


def inventory(package, precompile=False):
    # Target only Python sources actually loaded by this package and its imports.
    sys.dont_write_bytecode = True
    lib = importlib.import_module(package)
    modules = {}
    for obj in list(sys.modules.values()):
        src = getattr(obj, "__file__", None)
        cache = getattr(obj, "__cached__", None)
        if src and cache and src.endswith(".py") and Path(src).is_file():
            modules[Path(src)] = Path(cache)
    if not modules:
        raise RuntimeError("no Python module sources")
    def current(path, cache):
        if not cache.is_file():
            return False
        import importlib.util
        with cache.open("rb") as f:
            header = f.read(16)
        if len(header) != 16 or header[:4] != importlib.util.MAGIC_NUMBER:
            return False
        flags = int.from_bytes(header[4:8], "little")
        if flags & 1:
            return header[8:] == importlib.util.source_hash(path.read_bytes())
        st = path.stat()
        return header[8:] == (int(st.st_mtime) & 0xffffffff).to_bytes(4, "little") + (st.st_size & 0xffffffff).to_bytes(4, "little")
    missing = [(s, c) for s,c in modules.items() if not current(s,c)]
    if precompile:
        if not missing:
            raise RuntimeError("cache current, no treatment")
        for src, cache in missing:
            py_compile.compile(str(src), cfile=str(cache), doraise=True)
        if not all(current(s,c) for s,c in modules.items()):
            raise RuntimeError("bytecode validation failed")
    signature = hashlib.sha256()
    for src in sorted(modules):
        signature.update(str(src).encode() + b"\x00" + hashlib.sha256(src.read_bytes()).digest())
    return dict(schema=1, arch=platform.machine(), executable=sys.executable, python=platform.python_version(),
                package=package, version=lib.__version__, sources_sha256=signature.hexdigest(),
                modules=len(modules), missing_before=len(missing), compiled=len(missing) if precompile else 0,
                mode="pyc" if precompile else "base", parallel_tools=[])


def _valid_inventory(record):
    if not isinstance(record, dict) or type(record.get("schema")) is not int or record["schema"] != 1:
        return False
    for name in ("arch", "executable", "python", "package", "version"):
        if not isinstance(record.get(name), str) or not record[name].strip():
            return False
    for name in ("image_digest", "parent_digest", "sources_sha256"):
        value = record.get(name)
        if not isinstance(value, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", value):
            return False
    return (all(type(record.get(k)) is int for k in ("compiled", "missing_before", "modules"))
            and record["modules"] > 0
            and 0 <= record["compiled"] <= record["missing_before"] <= record["modules"])


def select_image(baseline, candidates, *, packages):
    """Return an existing verified bytecode sibling in caller preference order.

    Use trusted inventory records and explicit package names. No package import,
    image inspection, build or deployment is performed by this selector.
    """
    if (not _valid_inventory(baseline) or baseline.get("mode") != "base"
            or baseline["compiled"] != 0):
        return baseline, "invalid_baseline"
    if (not isinstance(packages, (list, tuple)) or baseline["package"] not in packages
            or not all(isinstance(p, str) and p.strip() for p in packages)):
        return baseline, "package_not_requested"
    if not baseline["missing_before"]:
        return baseline, "cache_current"
    same = ("parent_digest", "arch", "executable", "python", "package", "version",
            "sources_sha256", "modules", "missing_before", "parallel_tools")
    for candidate in candidates or ():
        if (not _valid_inventory(candidate) or candidate.get("mode") != "pyc"
                or candidate.get("ready") is not True or candidate.get("verified") is not True
                or candidate["compiled"] != baseline["missing_before"]
                or candidate["image_digest"].split(":")[-1] == baseline["image_digest"].split(":")[-1]):
            continue
        if all(candidate.get(key) == baseline.get(key) for key in same):
            return candidate, "verified_pyc"
    return baseline, "no_compatible_image"


if __name__ == "__main__":
    package, mode = sys.argv[1:]
    if mode not in ("base", "pyc"):
        raise ValueError("unknown recipe")
    data = inventory(package, mode == "pyc")
    dest = Path("/etc/sandbox-runtime/perf.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, sort_keys=True) + "\n")
    print(json.dumps(data, sort_keys=True))
