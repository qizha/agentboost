"""Find adjacent inspections of the same immutable input snapshot.

For a fixed, already authorized plan only. The caller owns tool and import
provenance, cwd=/workspace, a read-only input tree of regular files, no
untrusted startup hooks, separate process/stdio per call and ordered results.
Replace conditional steps or other ordering barriers with None before use.
This is a scheduling hint, never an execution permission or a shell rewriter.
"""
import ast
import re


# Accept only literal invocations. A quoted here-document has no expansion.
_PYTHON = r"(?:(?:/opt/claw-tools|/usr|/usr/local)/bin/)?python3?"
_HERE = re.compile(_PYTHON + r" (?:- )?<< *'([A-Za-z_][A-Za-z_0-9]*)'")
_INLINE = re.compile(_PYTHON + r""" -c (?:"([^"$\\\x60]*)"|'([^']*)')""")
_INPUT = re.compile(r"(?:/workspace/)?input/(?:[\w.-]+/)*[\w.-]+")
_SHOW = re.compile(r"(?:ls(?: -[al]+)?|head -[0-9]+|tail -[0-9]+|wc -[cl]|cat) "
                   r"((?:/workspace/)?input(?:/[\w.-]+)*/?)")

_MODULES = {"openpyxl", "collections", "zipfile", "zlib", "datetime", "io"}
_FROM = {"collections": {"Counter", "defaultdict"}, "PIL": {"Image"}}
_DIRECT = {
    "openpyxl.load_workbook", "openpyxl.utils.get_column_letter", "zipfile.ZipFile",
    "io.BytesIO", "Image.open", "zlib.compress", "collections.Counter",
    "Counter", "defaultdict", "print", "repr", "str", "int", "dict", "list", "set",
    "len", "range", "min", "max", "enumerate", "sorted", "type", "isinstance",
}
_METHODS = {
    "iter_rows", "cell", "append", "join", "items", "values", "get", "setdefault",
    "add", "isdigit", "infolist", "namelist", "is_dir", "read", "split", "lower",
    "endswith", "most_common", "getcolors",
}
_ATTRIBUTES = _METHODS | {
    "sheetnames", "worksheets", "title", "max_row", "max_column", "dimensions",
    "value", "coordinate", "number_format", "row", "tables", "defined_names", "ref",
    "filename", "file_size", "compress_size", "compress_type", "date_time", "mode", "size",
    "utils", "get_column_letter", "load_workbook", "ZipFile", "BytesIO", "open",
    "Counter", "compress",
}
_NODES = (
    ast.Module, ast.Import, ast.ImportFrom, ast.alias, ast.Expr, ast.Assign, ast.AugAssign,
    ast.For, ast.If, ast.IfExp, ast.Break, ast.Continue, ast.ListComp, ast.GeneratorExp,
    ast.comprehension, ast.Constant, ast.Name, ast.Load, ast.Store, ast.Attribute,
    ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Slice, ast.Call, ast.keyword,
    ast.JoinedStr, ast.FormattedValue, ast.Compare, ast.cmpop, ast.UnaryOp, ast.Not,
    ast.USub, ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.BitAnd, ast.BoolOp, ast.And, ast.Or,
)


def _literal_input(value):
    return (isinstance(value, str) and _INPUT.fullmatch(value)
            and not {".", ".."}.intersection(value.split("/")))


def _read_call(node):
    if any(k.arg is None or k.arg in {"file", "key"} for k in node.keywords):
        return False
    fn = node.func
    if isinstance(fn, ast.Name):
        name = fn.id
    elif isinstance(fn, ast.Attribute):
        if fn.attr in _METHODS:
            return True
        name = ast.unparse(fn)
    else:
        return False
    args = node.args
    if name in {"openpyxl.load_workbook", "zipfile.ZipFile"}:
        if not args or not isinstance(args[0], ast.Constant) or not _literal_input(args[0].value):
            return False
        if name == "zipfile.ZipFile":
            return (not node.keywords and (len(args) == 1 or
                    (len(args) == 2 and isinstance(args[1], ast.Constant) and args[1].value == "r")))
        return len(args) == 1 and all(
            k.arg in {"data_only", "read_only"} and isinstance(k.value, ast.Constant)
            and type(k.value.value) is bool for k in node.keywords)
    if name == "Image.open":
        return (len(args) == 1 and not node.keywords and isinstance(args[0], ast.Call)
                and ast.unparse(args[0].func) == "io.BytesIO")
    if name == "getattr":
        return (len(args) in (2, 3) and isinstance(args[1], ast.Constant)
                and args[1].value in _ATTRIBUTES)
    if name == "type":
        return len(args) == 1 and not node.keywords
    if name == "defaultdict":
        return (len(args) == 1 and isinstance(args[0], ast.Name)
                and args[0].id in {"int", "list", "set"} and not node.keywords)
    return name in _DIRECT


def _inspection(source):
    # Positive grammar only. In particular no callbacks, arbitrary imports,
    # dynamic calls, local functions, assignment to module names or attribute writes.
    try:
        # An encoding declaration can make a stdin program decode differently
        # from the source analyzed here.
        if any(re.search(r"coding[:=]", line) for line in source.split("\n", 2)[:2]):
            return False
        tree = ast.parse(source)
        known = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        known.update(n.name for n in ast.walk(tree) if isinstance(n, ast.alias))
        known.update(_DIRECT)
        known.add("getattr")
        prints = False
        for node in ast.walk(tree):
            if not isinstance(node, _NODES):
                return False
            if isinstance(node, ast.Import):
                if any(a.asname or a.name not in _MODULES for a in node.names):
                    return False
            elif isinstance(node, ast.ImportFrom):
                allowed = _FROM.get(node.module, ())
                if node.level or any(a.asname or a.name not in allowed for a in node.names):
                    return False
            elif isinstance(node, ast.Name):
                if node.id not in known or (node.id.startswith("_") and node.id != "_"):
                    return False
                if (isinstance(node.ctx, ast.Store)
                        and (node.id in _DIRECT or node.id in _MODULES or node.id in {"Image", "getattr"})):
                    return False
            elif isinstance(node, ast.Attribute):
                if not isinstance(node.ctx, ast.Load):
                    return False
                if node.attr not in _ATTRIBUTES:
                    if (node.attr == "__version__" and isinstance(node.value, ast.Name)
                            and node.value.id == "openpyxl"):
                        continue
                    if (node.attr == "__name__" and isinstance(node.value, ast.Call)
                            and isinstance(node.value.func, ast.Name) and node.value.func.id == "type"):
                        continue
                    return False
            elif isinstance(node, ast.Call):
                if not _read_call(node):
                    return False
                if isinstance(node.func, ast.Name) and node.func.id == "print":
                    prints = True
        return prints
    except (SyntaxError, ValueError, RecursionError):
        return False


def _readonly(command):
    if not isinstance(command, str) or len(command) > 16384 or "\0" in command or "\r" in command:
        return False
    text = command.removesuffix("\n").removeprefix("cd /workspace && ")
    first, sep, rest = text.partition(" && ")
    view = _SHOW.fullmatch(first)
    if view and not {".", ".."}.intersection(view[1].split("/")):
        if not sep:
            return True
        text = rest
    header, _, body = text.partition("\n")
    match = _HERE.fullmatch(header)
    if match:
        lines = body.split("\n")
        return (lines[-1] == match[1] and match[1] not in lines[:-1]
                and _inspection("\n".join(lines[:-1])))
    inline = _INLINE.fullmatch(text)
    return bool(inline and _inspection(inline[1] or inline[2] or ""))


def independent_groups(commands):
    """Return contiguous one-based ordinal groups, without running or editing commands."""
    if not isinstance(commands, (list, tuple)):
        raise TypeError("expected an ordered command list")
    groups = []
    current = []
    for ordinal, command in enumerate(commands, 1):
        if _readonly(command):
            current.append(ordinal)
        else:
            if len(current) >= 2:
                groups.append(current)
            current = []
    if len(current) >= 2:
        groups.append(current)
    return groups
