"""Lower two closed Python map/reduce patterns to standalone guest code.

The caller owns authorization, interpreter identity and the worker budget.
Only immutable inputs are eligible. Never execute the submitted source while
planning or infer independence from the name of a file or a benchmark.
"""
import ast
import re
import textwrap


def _name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id, *reversed(parts)])


def _call(node, name, n):
    return (isinstance(node, ast.Call) and _name(node.func) == name
            and len(node.args) == n and not node.keywords)


def _target(stmt):
    if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)):
        return stmt.targets[0].id
    return ""


_PROTECTED = {"sorted", "open", "print", "len", "range", "min", "list", "dict", "zip",
              "any", "RuntimeError", "OSError", "BaseException",
              "os", "zipfile", "Image", "io", "collections", "re"}


def _inputs(prefix):
    """Track the origin of every shared binding before a top-level loop."""
    modules, kinds = set(), {}
    for stmt in prefix:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname or alias.name not in {"os", "zipfile", "io", "collections", "re"}:
                    return None
                modules.add(alias.name)
            continue
        if (isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module == "PIL"
                and len(stmt.names) == 1 and stmt.names[0].name == "Image"
                and not stmt.names[0].asname):
            modules.add("Image")
            continue
        if isinstance(stmt, ast.Assert) and all(
                isinstance(x, (ast.Assert, ast.Compare, ast.Eq, ast.Constant, ast.Load, ast.Name))
                or _call(x, "len", 1) for x in ast.walk(stmt)):
            continue
        target = _target(stmt)
        if not target or target in _PROTECTED or target in kinds:
            return None
        value = stmt.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            kinds[target] = ("path", "")
        elif isinstance(value, ast.Dict) and not value.keys:
            kinds[target] = ("dict", "")
        elif _call(value, "collections.Counter", 0):
            kinds[target] = ("counter", "")
        elif _call(value, "zipfile.ZipFile", 1) and kinds.get(_name(value.args[0])) == ("path", ""):
            kinds[target] = ("zip", "")
        else:
            if _call(value, "sorted", 1):
                value = value.args[0]
            if _call(value, "os.listdir", 1) and kinds.get(_name(value.args[0])) == ("path", ""):
                kinds[target] = ("files", _name(value.args[0]))
            elif isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
                handle = _name(value.func.value)
                if not (_call(value, handle + ".namelist", 0) and kinds.get(handle) == ("zip", "")):
                    return None
                kinds[target] = ("members", handle)
            else:
                return None
    return modules, kinds


def _read_words(loop, folder, kinds):
    """One read-only file per iteration, reduced by integer token counts."""
    if len(loop.body) != 4:
        return None
    join, read, split, update = loop.body
    if not (_target(join) and _call(join.value, "os.path.join", 2)
            and list(map(_name, join.value.args)) == [folder, loop.target.id]
            and isinstance(read, ast.With) and len(read.items) == len(read.body) == 1):
        return None
    opened = read.items[0]
    op = opened.context_expr
    if not (isinstance(opened.optional_vars, ast.Name) and isinstance(op, ast.Call)
            and _name(op.func) == "open" and len(op.args) in (1, 2)
            and _name(op.args[0]) == _target(join)
            and (len(op.args) == 1 or getattr(op.args[1], "value", None) == "r")
            and len({kw.arg for kw in op.keywords}) == len(op.keywords)
            and all(isinstance(kw.value, ast.Constant) and (
                (kw.arg == "encoding" and kw.value.value in {"utf-8", "utf8"})
                or (kw.arg == "errors" and kw.value.value == "strict")) for kw in op.keywords)):
        return None
    text = read.body[0]
    if not (_target(text) and _call(text.value, opened.optional_vars.id + ".read", 0)
            and _target(split) and _call(split.value, _target(text) + ".split", 0)
            and isinstance(update, ast.Expr) and isinstance(update.value, ast.Call)
            and isinstance(update.value.func, ast.Attribute)):
        return None
    counter = _name(update.value.func.value)
    if (kinds.get(counter) == ("counter", "") and _call(update.value, counter + ".update", 1)
            and _name(update.value.args[0]) == _target(split)):
        return counter, _target(split)
    return None


def _encode_frames(loop, archive, kinds):
    """A private Pillow image and buffer per member, one ordered dict writer."""
    if len(loop.body) < 4:
        return None
    first, *edits, buf, save, put = loop.body
    image, stream = _target(first), _target(buf)
    if not (image and stream and len({image, stream, loop.target.id}) == 3
            and _call(first.value, "Image.open", 1)
            and _call(first.value.args[0], "io.BytesIO", 1)):
        return None
    source = first.value.args[0].args[0]
    if not (_call(source, archive + ".read", 1) and _name(source.args[0]) == loop.target.id):
        return None
    for edit in edits:
        if _target(edit) != image:
            return None
        expr = edit.value
        if (_call(expr, image + ".convert", 1) and isinstance(expr.args[0], ast.Constant)
                and expr.args[0].value in ("RGB", "RGBA", "L")):
            continue
        if (_call(expr, image + ".transpose", 1)
                and _name(expr.args[0]).removeprefix("Image.").removeprefix("Transpose.")
                in {"FLIP_LEFT_RIGHT", "FLIP_TOP_BOTTOM", "ROTATE_90", "ROTATE_180",
                    "ROTATE_270", "TRANSPOSE", "TRANSVERSE"}
                and _name(expr.args[0]).startswith("Image.")):
            continue
        return None
    if not (_call(buf.value, "io.BytesIO", 0) and isinstance(save, ast.Expr)
            and isinstance(save.value, ast.Call) and _name(save.value.func) == image + ".save"
            and len(save.value.args) == 1 and _name(save.value.args[0]) == stream
            and len(save.value.keywords) == 1 and save.value.keywords[0].arg == "format"
            and getattr(save.value.keywords[0].value, "value", None) == "PNG"
            and isinstance(put, ast.Assign) and len(put.targets) == 1
            and isinstance(put.targets[0], ast.Subscript) and _call(put.value, stream + ".getvalue", 0)):
        return None
    dest = put.targets[0]
    if _name(dest.slice) == loop.target.id and kinds.get(_name(dest.value)) == ("dict", ""):
        return _name(dest.value), ast.unparse(put.value)
    return None


_THREADS = """
from concurrent.futures import ThreadPoolExecutor as _ab_pool
with _ab_pool(max_workers={workers}) as _ab_group:
    for {item}, _ab_value in zip({items}, _ab_group.map(_ab_map, {items})):
        {dest}[{item}] = _ab_value
"""

# Guest kernels need not provide shared semaphores. Each child writes only
# to its private pipe. Contiguous chunks preserve Counter insertion order.
_PROCESSES = """
def _ab_reduce(_items, _dest):
    import os, json, traceback
    children = []
    n = min({workers}, len(_items))
    try:
        for i in range(n):
            r, w = os.pipe()
            try:
                pid = os.fork()
            except OSError:
                os.close(r)
                os.close(w)
                raise
            if pid == 0:
                os.close(r)
                try:
                    counts = collections.Counter()
                    for item in _items[len(_items)*i//n:len(_items)*(i+1)//n]:
                        counts.update(_ab_map(item))
                    with os.fdopen(w, 'w', encoding='ascii') as output:
                        json.dump(counts, output)
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            os.close(w)
            children.append((pid, os.fdopen(r, encoding='ascii')))
        for pid, channel in children:
            data = channel.read()
            if not data:
                raise RuntimeError("file counting worker failed")
            _dest.update(json.loads(data))
    finally:
        for pid, channel in children:
            channel.close()
        statuses = [os.waitpid(pid, 0)[1] for pid, channel in children]
    if any(statuses):
        raise RuntimeError("file counting worker failed")
_ab_reduce({items}, {dest})
"""


def rewrite(source, workers):
    """Return (standalone Python source, mode); ambiguous programs pass through."""
    skip = source, "skip"
    if (type(workers) is not int or not 2 <= workers <= 64 or type(source) is not str
            or len(source) > 64000 or "_ab_" in source):
        return skip
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return skip
    for x in ast.walk(tree):
        if isinstance(x, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef, ast.Lambda,
                          ast.NamedExpr, ast.Try, ast.AsyncFor, ast.AsyncWith)):
            return skip
        if isinstance(x, ast.Call) and _name(x.func) in {
                "eval", "exec", "vars", "locals", "globals", "dir", "__import__"}:
            return skip
        if isinstance(x, ast.Name) and x.id.startswith("_ab_"):
            return skip
    pos = next((i for i, x in enumerate(tree.body) if isinstance(x, ast.For)), None)
    if pos is None:
        return skip
    loop = tree.body[pos]
    if not (isinstance(loop.target, ast.Name) and isinstance(loop.iter, ast.Name) and not loop.orelse):
        return skip
    scope = _inputs(tree.body[:pos])
    if not scope:
        return skip
    modules, kinds = scope
    local = {x.id for x in ast.walk(loop) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
    if local.intersection(kinds.keys() | _PROTECTED):
        return skip
    items, item = loop.iter.id, loop.target.id
    kind, origin = kinds.get(items, ("", ""))
    # The thread reducer also sets the loop item in the original scope.
    if kind == "members":
        local.discard(item)
    # Never drop a live-out binding such as the final image, filename or buffer.
    for stmt in tree.body[pos+1:]:
        if (isinstance(stmt, ast.With) and len(stmt.items) == 1
                and isinstance(stmt.items[0].optional_vars, ast.Name)
                and not any(isinstance(x, ast.Name) and x.id in local
                            for x in ast.walk(stmt.items[0].context_expr))):
            local.discard(stmt.items[0].optional_vars.id)
        if any(isinstance(x, ast.Name) and x.id in local for x in ast.walk(stmt)):
            return skip
    if kind == "members" and modules >= {"zipfile", "Image", "io"}:
        match = _encode_frames(loop, origin, kinds)
        mode, code = "threads", _THREADS
    elif kind == "files" and modules >= {"os", "collections"}:
        match = _read_words(loop, origin, kinds)
        mode, code = "processes", _PROCESSES
    else:
        return skip
    if not match:
        return skip
    dest, value = match
    body = "\n".join(ast.unparse(x) for x in loop.body[:-1])
    worker = f"def _ab_map({item}):\n" + textwrap.indent(body, "    ") + f"\n    return {value}\n"
    replacement = worker + code.format(items=items, item=item, workers=workers, dest=dest)
    # str.splitlines treats e.g. a Unicode separator inside a string as
    # a physical source line. Only the Python parser's newlines count.
    starts = [0] + [m.end() for m in re.finditer(r"\r\n?|\n", source)] + [len(source)]
    effective = source[:starts[loop.lineno-1]] + replacement + source[starts[loop.end_lineno]:]
    if len(effective.encode("utf-8")) > 120000:
        return skip
    return effective, mode
