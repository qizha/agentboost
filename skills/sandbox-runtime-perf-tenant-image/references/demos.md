# 沙箱镜像优化 demo 脚本（原始/回放，可复制）

> 配套 `../SKILL.md` §5。所有 demo 都是**做法示例**，路径/版本/CPU 型号按目标
> 镜像替换。每个 demo 必须：记录基线 → 一次只改一个变量 → 同批次 A/B →
> 输出/ABI/安全/回滚验证。收益数字只是历史示例，不是承诺。
> 先标 `image_kind=original|replay`：
> - **original**：只优化镜像里已有的运行时/基础库/基础工具/Agent 自身代码/配置/布局；
>   不要预编译或写入回放业务代码。
> - **replay**：可以优化业务代码/脚本（§7），但标 `image_kind=replay`，不要写进
>   生产原始镜像，也不要与 original A/B 混算。
> 代码块是片段，`path`/`params` 等需由调用方定义。

## 0. 基线证据模板

```sh
PYBIN=${PYBIN:-python3}
{
  date -u +%FT%TZ
  uname -m
  lscpu | sed -n '1,25p'
  cat /etc/os-release
  "$PYBIN" -VV 2>&1
  "$PYBIN" -c 'import sys,sysconfig;print(sys.executable);print(sysconfig.get_config_var("CONFIG_ARGS"))'
  ldd "$(command -v "$PYBIN")"
  if command -v dpkg >/dev/null; then dpkg -l | wc -l; else rpm -qa | wc -l; fi
  command -v rg fd jq zstd xz git curl bash dash 2>/dev/null
  find / -xdev -type f 2>/dev/null | wc -l
} | tee /tmp/image-baseline.txt
```

镜像 A/B 前同时冻结：`image_kind`、Agent 版本/commit、模型/prompt/toolset/输入/
`AGENTS.md`、replay/mock/harness、cache_drop 策略、固定等待。
`image_kind=original` 的基线是原始 Agent 镜像；`image_kind=replay` 的基线是对应
回放镜像；两者不能混算。

## 1. 运行时构建

### 1.1 CPython：显式目标 + PGO/LTO + 共享库布局

```sh
set -e
SRC=/opt/src/cpython
PREFIX=/opt/python
CPU_FLAGS="${CPU_FLAGS:--O3 -mcpu=native -mtune=native}"   # 跨型号显式指定

cd "$SRC"
./configure --prefix="$PREFIX" \
  --enable-optimizations --with-lto --enable-shared \
  CFLAGS="$CPU_FLAGS -fno-semantic-interposition" \
  LDFLAGS="-Wl,-O1,--as-needed"
make -j"$(nproc)"
make altinstall
```

- `--enable-shared` 只用于 ABI/打包对比；静态/动态/打包方式先固定，再比较编译器。
  静态构建去掉 `--enable-shared`，验证对象改回 `bin/python3`；两臂必须同一构建模式。
- `-fvisibility=hidden` 只用于自己的共享库，不要全局加到解释器构建。
- `--enable-optimizations` 的默认 PGO 是基线；Agent 负载要与业务 PGO 对比后再采纳。
- 记录源码 commit/版本、GCC/binutils 版本、configure 命令与 sha；基线模板必须可复现。
- 构建机与目标机型号不同时不要 `-mcpu=native`。

### 1.2 自定义 PGO（训练数据来自 Agent 代表性负载）

```sh
SRC=/opt/src/cpython
CPU_FLAGS="${CPU_FLAGS:--O3 -mcpu=native -mtune=native}"

cd "$SRC"
make distclean || true
CFLAGS="$CPU_FLAGS -fprofile-generate=/tmp/pgo" \
  ./configure --prefix=/opt/python-pgo --with-lto
rm -rf /tmp/pgo                 # 丢弃 configure 探测程序生成的 profile
make -j"$(nproc)"

# 用 Agent 启动 + 常见工具调用训练（多次、多输入；不要只用回放业务脚本）
# agent_pkg/--self-check 是占位符，替换为目标 Agent 的实际入口/自检命令
for i in 1 2 3; do ./python -m agent_pkg --self-check --input "train-$i"; done

make distclean
# 第二遍：configure 测试程序也会带 profile-use，缺 profile 时用 -Wno-missing-profile
CFLAGS="$CPU_FLAGS -fprofile-use=/tmp/pgo -fprofile-correction -Wno-missing-profile" \
  ./configure --prefix=/opt/python-pgo --with-lto
make -j"$(nproc)"
make altinstall
```

- 第二遍必须重新 `./configure`；用 `make distclean`（而非 `clean`）清掉缓存。
- 第一遍 configure 后会生成探测程序的 profile；在 `make` 前 `rm -rf /tmp/pgo`，
  只保留训练负载生成的 profile，避免分布被 configure 测试污染。
- 第二遍 configure 探测程序缺 profile 时 GCC 发 `-Wmissing-profile` 警告，用
  `-Wno-missing-profile` 抑制并记录，不要把“无警告”当成硬门槛。
- 验证：第二遍编译命令行只含 `-fprofile-use`，不含 `-fprofile-generate`；
  构建日志无 `corrupted` 等错误；端到端 A/B 使用未参与训练的输入。
- 训练数据**不能**来自本次 benchmark 的回放业务脚本；用 Agent 启动/工具调用/
  SDK 路径，验证用未参与训练的任务。

### 1.3 生效验证

```sh
PREFIX=/opt/python
PYBIN="$PREFIX/bin/python3"
"$PYBIN" -VV
"$PYBIN" -c 'import sysconfig;print(sysconfig.get_config_var("CONFIG_ARGS"))'

for tool in ldd readelf objdump; do
  command -v "$tool" >/dev/null || { echo "$tool missing" >&2; exit 1; }
done
LIBPY=$(ldd "$PYBIN" | awk '/libpython/{print $3; exit}')
case "$LIBPY" in
  /*) [ -e "$LIBPY" ] || LIBPY= ;;
  *)  LIBPY= ;;
esac
if [ -z "$LIBPY" ] && readelf -d "$PYBIN" | grep -q 'NEEDED.*libpython'; then
  echo "libpython dependency found but path not resolved" >&2; exit 1
fi
TARGET="${LIBPY:-$PYBIN}"
objdump -d "$TARGET" | grep -E 'ldadd|ldclr|ldeor|ldset|swp|cas|fmla|prfm' | head || true
readelf -A "$TARGET" | head -20
ldd "$PYBIN"
```

- `objdump | grep` 无匹配是正常情况（静态构建/不同架构）；加 `|| true`，不要
  在 `set -e` 下把它当成失败。

- LSE 原子是 `ldadd/ldclr/ldeor/ldset/swp/cas`；`ldaxr/stlxr` 是 LL/SC fallback。
- 静态构建没有 `libpython*.so` 时再对 `bin/python3` 检查。
- 验证块按脚本执行，不要 `source`；source 场景封装成函数并用 `return 1`。

### 1.4 Node

```sh
# Node 22.1+：预编译 Agent 自身模块，不编译业务代码
export NODE_COMPILE_CACHE=/var/cache/node
node /opt/agent/entry.js --self-check

# 构建期离线安装（若 Agent 依赖固定）
npm ci --offline
```

- `NODE_COMPILE_CACHE` 只缓存 V8 编译结果；业务代码仍由 Agent 运行时生成。
- `--max-old-space-size` 按容器内存设；`worker_threads` 有界。
- `npm ci --offline` 需要镜像预置 npm cache；不要在运行时联网安装。

### 1.5 Java / Go

```sh
# Java：CDS/AppCDS 只针对 Agent 自身类
[ -d /opt/agent/lib ] || { echo "missing /opt/agent/lib" >&2; exit 1; }
# 必须加引号：让 Java 自己展开 *，不要让 shell 展开成多个参数
JARS="/opt/agent/lib/*"
java -Xshare:dump
java -XX:ArchiveClassesAtExit=/opt/agent/app.jsa -cp "$JARS" AgentMain --self-check
java -XX:SharedArchiveFile=/opt/agent/app.jsa -cp "$JARS" AgentMain --self-check

# Go：构建缓存与有界并行
export GOCACHE=/var/cache/go
go build -trimpath -ldflags "-s -w" -o /opt/agent/agent ./cmd/agent
```

- Java `-Xmx` 按容器内存设；G1/ZGC 先 A/B；类路径/版本变化要重建 CDS。
- Go `GOMAXPROCS` 不超过 CPU 配额；`go build -p` 有界；非必要不用 cgo。

## 2. 基础库

### 2.1 热点定位

```sh
perf record -g -p "$PID" -- sleep 10          # 长驻进程
perf record -g -- ./app arg1                  # 短命令：直接包住命令
perf report --stdio -i perf.data --no-children --sort=dso,symbol | head -30
perf stat -e cycles,instructions,cache-misses,branch-misses -- ./app arg1
```

`perf -p` 只能 attach 长驻进程；短命令用 `perf record/stat -- ./app ...`。
`perf` 不可用时用 `strace -c`、`ltrace` 或应用自带 profile；不要凭猜测换库。

### 2.2 构建期链接（优先）

```sh
gcc app.c -O3 -mcpu=native -o app -Wl,--as-needed \
  -ljemalloc -lisal -lxxhash
ldd ./app | grep -E 'jemalloc|isal|xxhash'
```

- 只替换实际使用的库；已链接优化分配器时不要重复注入。
- 换库必须比对键/类型/数值/异常/输出；对外协议不能换实现。

### 2.3 `LD_PRELOAD` 兜底（最后手段）

```sh
JEMALLOC=$(command -v ldconfig >/dev/null && ldconfig -p | awk '/libjemalloc\.so/{print $NF; exit}')
if [ -z "$JEMALLOC" ]; then
  echo "jemalloc not found; skip LD_PRELOAD" >&2
else
  LD_PRELOAD="$JEMALLOC" MALLOC_CONF='background_thread:true,dirty_decay_ms:1000' ./app &
  PID=$!
  for i in 1 2 3 4 5; do
    grep -qE 'jemalloc|tcmalloc' /proc/"$PID"/maps && break
    kill -0 "$PID" 2>/dev/null || break
    sleep 0.05
  done
  grep -E 'jemalloc|tcmalloc' /proc/"$PID"/maps || true
fi
```

回滚：去掉 `LD_PRELOAD` 或恢复构建期链接；回滚后 smoke + 输出比对。

- `MALLOC_CONF` 只对 jemalloc 生效；tcmalloc 用其对应环境变量/参数，不要混用。
  脚本里只按 `libjemalloc.so` 选择注入；要支持 tcmalloc 时按 basename 分支设置。

## 3. Agent 自身代码/启动

```sh
# 找 import 热点（累计值，只作定位）
python3 -X importtime -c 'import agent_pkg' 2>&1 | tail -20

# 用镜像交付的解释器预编译 Agent 自身模块与基础 site-packages
PYBIN=/opt/python/bin/python3
PY_STDLIB=$("$PYBIN" -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')
readarray -t PY_SITE < <("$PYBIN" -c 'import site; print("\n".join(site.getsitepackages()))')
"$PYBIN" -m compileall -q -f -o 0 --invalidation-mode unchecked-hash "$PY_STDLIB" "${PY_SITE[@]}"
"$PYBIN" - <<'PY'
import importlib.util, struct, sys
import json
pyc = json.__cached__
head = open(pyc, "rb").read(8)
assert head[:4] == importlib.util.MAGIC_NUMBER, (pyc, head[:4])
flags = struct.unpack("<I", head[4:8])[0]
assert flags == 1, (pyc, "not unchecked-hash", flags)   # unchecked-hash flags=1
print(sys.executable, pyc, "flags", flags)
PY
```

- 只编译镜像内已有代码；**不要**预编译回放业务脚本/模块。
- `readarray` 需要 bash；`sh` 下改用 `while IFS= read -r p; do ...; done`。
- `unchecked-hash` 不校验源码变化：源码一变必须重建。
- `-o 0` 通常足够；需要 `-O`/`-OO` 再加 `-o 1 -o 2`，但 pyc 体积成倍增加。
- 延迟导入重依赖到实际分支；裁剪未使用依赖；错误分支仍可导入。

## 4. 基础数据/配置

```sh
locale -a | grep -qi '^C\.utf-\?8$' || echo "missing C.UTF-8"
export LC_ALL=C.UTF-8 LANG=C.UTF-8 TZ=UTC
export HOME=$(mktemp -d /tmp/agent-home.XXXXXX)   # 每样本 fresh HOME
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
# 不默认 PYTHONDONTWRITEBYTECODE=1；多命令 replay 需 A/B
# 不默认 PYTHONHASHSEED=0；安全 trade-off，改变 dict/set 顺序
```

```sh
command -v fc-cache >/dev/null && fc-cache -f /usr/share/fonts || echo "fontconfig missing"
command -v fc-match >/dev/null && fc-match 'Noto Sans CJK SC' || true
```

```python
# 放到 python3 -c 'import site; print(site.getsitepackages())' 返回的目录之一
# 仅对 Agent 自身 Python 生效；构建时验证 import sitecustomize
import gc
gc.set_threshold(50000, 500, 500)
gc.freeze()
```

- 线程数/GC 都必须 A/B；真多线程 BLAS、CPU 密集负载可能回退。
- locale 影响排序/数字格式，TZ 影响时间，HOME 影响缓存位置；输出比对要覆盖。
- 固定 `HOME=/var/cache/agent` 会制造热状态、掩盖冷启动并可能跨沙箱泄漏；只作为
  独立预热臂，必须与 fresh HOME 基线对比并单列预热成本。

## 5. 镜像瘦身/布局

```sh
du -xhd1 / | sort -h | tail -15
find / -xdev -type f 2>/dev/null | wc -l
du -sh /usr/share/doc /usr/share/locale /usr/share/man /usr/lib/python3*/test 2>/dev/null
```

删除前先查依赖（`rpm -qf "$FILE"` / `dpkg -S "$FILE"`），删除后做输出比对和 smoke：

```sh
FILE=/usr/share/locale/zh_CN/LC_MESSAGES/your.mo   # 换成实际文件
command -v rpm >/dev/null && rpm -qf "$FILE" 2>/dev/null | sort -u | head || true
command -v dpkg >/dev/null && dpkg -S "$FILE" 2>/dev/null | head || true
```

```sh
# 同一 rootfs：erofs（可选压缩）vs ext4/未压缩
mkfs.erofs -zlz4hc rootfs.erofs rootfs/    # 参数按 erofs-utils 版本
sync; echo 3 > /proc/sys/vm/drop_caches
# 目标机同批次 A/B，记录 CPU 与 IO；压缩镜像多用 CPU 换 IO
```

- 删除文档/locale/man/测试/构建缓存；`strip --strip-unneeded` 只对确认不需要调试
  符号的二进制使用，仍需 smoke 和输出验证。
- 不要删掉 Agent 依赖的 Python stdlib 模块、工具、字体、CA、时区数据。
- erofs/压缩镜像用 CPU 换 IO；CPU 受限时压缩镜像可能更慢，不要默认开启压缩。
- `drop_caches` 需要 root/CAP_SYS_ADMIN；非 root 时改用宿主侧 drop 并标注“未 drop”。

## 6. 回放镜像业务代码（可选，仅 `image_kind=replay`）

> 只用于回放/用例镜像；标 `image_kind=replay`；不要写进生产原始镜像。
> 业务代码的运行时写法可参考 `AGENTS.md`（若提供）；以下 demo 自包含，不依赖外部文件。

### 6.1 表格/CSV（只读 xlsx）

```python
import importlib.util, os, re, zipfile

def iter_rows_large(path, sheet=0):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    def gen():
        try:
            for row in wb.worksheets[sheet].iter_rows(values_only=True):
                yield list(row)
        finally:
            wb.close()
    return gen()

def _sheet_xml(z, sheet=0):
    try:
        wb = z.read("xl/workbook.xml")
        rels = z.read("xl/_rels/workbook.xml.rels")
        ids = re.findall(rb'<sheet[^>]*r:id="([^"]+)"', wb)
        rid = ids[sheet].decode()
        m = re.search(rb'<Relationship[^>]*Id="' + rid.encode() +
                      rb'"[^>]*Target="([^"]+)"', rels)
        target = m.group(1).decode().lstrip("/")
        return target if target.startswith("xl/") else "xl/" + target
    except (KeyError, IndexError, AttributeError, UnicodeDecodeError):
        return f"xl/worksheets/sheet{sheet + 1}.xml"

def _xlsx_rows(path, sheet=0):
    try:
        with zipfile.ZipFile(path) as z:
            name = _sheet_xml(z, sheet)
            with z.open(name) as f:
                head = f.read(4096)
            m = re.search(rb'<dimension[^>]*ref="([^"]+)"', head)
            if not m:
                return None
            last = m.group(1).decode("ascii", "ignore").rsplit(":", 1)[-1]
            n = re.search(r"(\d+)$", last)
            return int(n.group(1)) if n else None
    except (OSError, KeyError, ValueError):
        return None

def _too_large(path, sheet=0, limit=50000):
    mr = _xlsx_rows(path, sheet)          # 先读 XML dimension，避免开慢引擎探测
    if mr is not None:
        return mr > limit
    if importlib.util.find_spec("openpyxl") is None:
        # calamine-only：没有 dimension 时按文件大小兜底；超过阈值拒绝
        return os.path.getsize(path) > (8 << 20)
    wb = None
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        mr = wb.worksheets[sheet].max_row
        if mr is None:
            return os.path.getsize(path) > (2 << 20)
        return mr > limit
    except (ImportError, OSError, IndexError, TypeError):
        return os.path.getsize(path) > (2 << 20)
    finally:
        if wb is not None:
            wb.close()

def read_rows(path, sheet=0):
    if _too_large(path, sheet):
        if importlib.util.find_spec("openpyxl") is None:
            raise ValueError("table too large for calamine; install openpyxl or stream manually")
        return iter_rows_large(path, sheet)          # 生成器
    if importlib.util.find_spec("python_calamine"):
        from python_calamine import CalamineWorkbook
        wb = CalamineWorkbook.from_path(path)
        try:
            return iter(wb.get_sheet_by_index(sheet).to_python())
        finally:
            close = getattr(wb, "close", None)
            if close:
                close()
    return iter_rows_large(path, sheet)
```

- 只读所需列/工作表；大表（如 >5 万行）走 `iter_rows_large`，中小表可用 calamine。
- `calamine.to_python()` 会整表物化；只有 calamine、没有 openpyxl 时，`_too_large`
  用文件大小兜底，超过 8 MiB 直接拒绝（`read_rows` 抛 `ValueError`），避免 OOM。
- 公式/样式/写回不要换引擎；公式/缓存值做单元格级对拍（`data_only=True/False`）。
- 行数/单元格/排序与原文一致；大表记录峰值 RSS。

### 6.2 PDF/文档（并行 + 复用引擎）

```python
import os, signal, subprocess
from concurrent.futures import ThreadPoolExecutor

def _run(cmd, timeout=600):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="backslashreplace",
                         start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        if p.returncode != 0:
            raise subprocess.CalledProcessError(p.returncode, cmd, out)
        return out
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)   # 清掉 pdftoppm 的进程组
        except ProcessLookupError:
            pass
        try:
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise

def _chunks(seq, n):
    k, m = divmod(len(seq), n)
    out, start = [], 0
    for i in range(n):
        end = start + k + (1 if i < m else 0)
        if start < end:
            out.append((seq[start], seq[end - 1]))
        start = end
    return out

def pdf_to_png_parallel(pdf, outdir, pages, workers=None, dpi=150):
    workers = workers or max(1, min(len(os.sched_getaffinity(0)), 8))
    os.makedirs(outdir, exist_ok=True)
    def one(rng):
        first, last = rng
        _run(
            ["pdftoppm", "-r", str(dpi), "-png", "-f", str(first), "-l", str(last),
             pdf, os.path.join(outdir, f"page-{first:04d}")],
            timeout=600,
        )
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, _chunks(pages, workers)))
```

- 只转需要的页/格式；复用引擎进程；并行度按 CPU/IO 配额（`workers=` 或 A/B 调）。
- 保留原参数/输出像素/字体；重复整本转换和每页重启引擎是常见浪费。
- 并行输出文件名会变（`page-<first>`），对拍用像素/文本，不要只比文件名。
- 用 `Popen(start_new_session=True)` + `killpg` 清理进程组；`subprocess.run(timeout=)`
  只杀直接子进程，超时可能残留孙进程。

### 6.3 常驻工具/解析缓存

- 常驻工具：明确生命周期/并发隔离/失败回退；不要把常驻进程当无状态函数。
  启动一次、按请求复用；失败/超时后重启；退出时 `terminate`/`wait`；临时文件按请求隔离。
- 解析缓存：键含 路径+大小+mtime+inode+参数+`CACHE_VERSION`；只读/原子写/可失效。

```python
import hashlib, json, os, tempfile

CACHE_VERSION = 1

def _sig(path):
    with open(path, "rb") as f:
        raw = f.read()
    return hashlib.sha256(raw).hexdigest(), raw

def cached_json(cache_dir, path, loader, **params):
    st = os.stat(path)
    if st.st_size > (64 << 20):
        raise ValueError("file too large for cache")
    sig, _ = _sig(path)
    key = json.dumps([CACHE_VERSION, os.path.abspath(path), st.st_size,
                      st.st_mtime_ns, st.st_ino, sig, params],
                     sort_keys=True, separators=(",", ":"))
    fn = os.path.join(cache_dir,
                      hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")
    try:
        with open(fn, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("key") == key and "value" in data:
            return data["value"]
    except (OSError, ValueError, TypeError):
        pass
    val = loader(path, **params)
    blob = json.dumps({"key": key, "value": val})
    os.makedirs(cache_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(blob)
        os.chmod(tmp, 0o644)
        os.replace(tmp, fn)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return val
```

- 业务失败/超时单列，不计入提速；缓存 value 必须 JSON 可序列化（bytes/Path 先转换）。
- 大文件不要整读缓存；用流式/分块，或构建期 hash sidecar。

## 7. 验证与 Golden

### 7.1 Golden 对拍片段

```python
import hashlib, os, re

_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?")
_HEX = re.compile(r"\b[0-9a-f]{16,}\b")
_TMP = re.compile(r"/tmp/[^\s/]+")

def normalize(text, root=None):
    text = _TIME.sub("<TIME>", text)
    text = _HEX.sub("<ID>", text)
    text = _TMP.sub("<TMP>", text)
    if root:
        text = text.replace(os.path.abspath(root), "<ROOT>")
    return text

def digest_text(text):
    return hashlib.sha256(normalize(text).encode("utf-8", "surrogateescape")).hexdigest()

def compare_text(a, b):
    return normalize(a) == normalize(b)

def byte_diff_ratio(a, b):
    # a/b：同长度字节；只是字节级代理，不等于像素差异
    if len(a) != len(b):
        return 1.0
    return sum(1 for x, y in zip(a, b) if x != y) / max(1, len(a))
```

- 文本/文件名/单元格先归一化再哈希；像素/PDF 用差异比例或抽取文本比对。
- `byte_diff_ratio` 只做字节级代理；PNG/JPEG 先解码成同尺寸像素数组（PIL/numpy）
  再按像素比较，或抽取文本比对。
- 已知随机字段显式加入归一化；不要为了通过 golden 放宽到“什么都忽略”。
- 存储根相对 artifact 目录/仓库根：`artifacts/golden/<image_kind>/<case>/`。

### 7.2 验证清单

- [ ] 解释器/库版本、`CONFIG_ARGS`、`ldd`、架构属性与基线一致或符合预期
- [ ] 输出 multiset/哈希/单元格/像素/PDF 文本/返回码一致
- [ ] `exec_overhead_s`/`entry_s` 记录时给，否则标 N/A（启动敏感优化才需要）
- [ ] 镜像大小、RSS、临时目录符合预期
- [ ] pyc/字体/解析缓存命中与失效测试通过（含改 parser/缓存版本）
- [ ] 可选 `/etc/sandbox-runtime/perf.json` 路径/版本/字段可解析，缺失可回退
- [ ] Agent workload：model/prompt/agent/toolset/输入固定，工具调用轨迹一致
- [ ] 无密钥、无未验证 `LD_PRELOAD`、安全缓解未关闭
- [ ] 回滚镜像可启动，smoke 通过
- [ ] A/B：同批次、`image_kind`、n/sd/Δ%（负数=更快）、固定成本、基线类型、臂序/配对齐全
- [ ] `image_kind=original`：基线是原始 Agent 镜像；镜像内无回放业务代码/缓存/benchmark 数据
- [ ] `image_kind=replay`：基线是对应回放镜像；业务代码/脚本来源/版本/生命周期已记录
- [ ] Golden 回归：`original`/`replay` 各一套；固定输入→哈希/单元格/像素/返回码；只有预期变更才更新
- [ ] 多用例组合：全局项所有用例过回归门禁；replay→original 晋升有同批次 A/B 证据

## 8. 构建/交付流水线（示例）

> 从原始镜像到可加载镜像的最小链路；平台模板/create/restore/boot 不在本 Skill
> 范围，按实际 runtime 替换。`image_kind=original` 不要带入回放业务代码/缓存。

```sh
# 1) 构建（构建上下文 = 本 skill 目录；AGENTS.md 在 context 根）
docker build -t agent-base:opt -f Dockerfile.opt .

# 2) 导出 rootfs
mkdir -p rootfs
docker create --name agent-opt agent-base:opt
docker export agent-opt | tar -x -C rootfs/
docker rm agent-opt

# 3) 清理 docker export 带入的运行时文件（按平台决定是否保留/重建）
rm -f rootfs/etc/hosts rootfs/etc/resolv.conf rootfs/etc/hostname
rm -rf rootfs/tmp/* rootfs/var/tmp/* rootfs/run/*

# 4) 生成 erofs（可选压缩；CPU 受限时先不压缩）
mkfs.erofs -zlz4hc rootfs.erofs rootfs/

# 5) 平台导入/模板（按宿主 runtime；本 Skill 不覆盖 create/restore/boot）
# export 只含 rootfs；entrypoint/cmd/env/workdir 要按原镜像 OCI config 设置
# 例：把 rootfs.erofs 交给 kuasar/Cube 的镜像导入/模板命令
```

```dockerfile
# Dockerfile.opt（示例；FROM 替换为原始 Agent 镜像）
FROM <agent-original-image>
# 只加基础能力/Agent 自身代码；不要 COPY 回放业务脚本/缓存/mock/benchmark 数据
# 构建上下文 = 本 skill 目录（AGENTS.md 在 context 根）；否则改 COPY 来源
COPY AGENTS.md /workspace/AGENTS.md
# 例：基础库/工具（按实际包管理器替换）
# RUN dnf install -y jq zstd && dnf clean all
```

- **构建后验证**：`check-sync.sh`、golden、smoke；平台 create/restore 后跑一次
  启动/输出验证，再进入同批次 A/B。
- **OCI 配置**：`docker export` 只导出 rootfs，不含 entrypoint/cmd/env/workdir；
  导入平台时按原镜像 config 设置，避免 Agent 启动路径变化。
- **回滚**：保留旧镜像/旧模板/旧 digest；失败时切回旧版本并跑 smoke。
- `image_kind=replay` 的构建可以包含业务代码，但要记录来源/版本，不能写进生产 original。

