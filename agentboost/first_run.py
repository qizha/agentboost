"""Low-cost hints from a new task's input inventory, before selecting tools."""
from collections import Counter
from pathlib import PurePosixPath


def inspect_inputs(files, *, outputs=(), ordered=False):
    """Use only supplied metadata. No case IDs, network I/O or recursive scans."""
    types = Counter()
    size = 0
    unknown = 0
    for item in files:
        path = item["path"]
        if not isinstance(path, str) or not path:
            raise ValueError("expected a file name")
        ext = PurePosixPath(path).suffix.lower()
        types[ext if ext in {".csv", ".tsv", ".xlsx", ".jsonl", ".txt",
                             ".json", ".png", ".jpeg", ".jpg", ".py"} else "other"] += 1
        n = item.get("bytes")
        if n is None:
            unknown += 1
        elif type(n) is int and n >= 0:
            size += n
        else:
            raise ValueError("invalid input size")
    if type(ordered) is not bool:
        raise ValueError("expected an ordering constraint")
    hints = []
    if types[".csv"] + types[".tsv"] + types[".jsonl"]:
        hints.append("逐行读取，尽量在单次扫描完成统计和核对，保留原精度与异常处理。")
    if types[".xlsx"] or any(PurePosixPath(p).suffix.lower() == ".xlsx" for p in outputs):
        hints.append("保留工作表、公式和输出要求。写同一工作簿时安排一个有序写入者。")
    if sum(types.values()) > 1:
        hints.append("先检查文件间依赖，仅把可独立完成且无共享写入的操作交给分批执行器。")
    if ordered:
        hints.append("按原始输入顺序归并结果。")
    return dict(count=sum(types.values()), known_bytes=size, unknown_sizes=unknown,
                file_types=dict(sorted(types.items())), ordered=ordered, hints=hints)
