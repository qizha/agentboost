---
name: sandbox-runtime-perf-tenant-image
description: 沙箱镜像性能优化（制作阶段）：适用于 Agent 原始镜像（Agent 运行时 + 基础软件包）和回放/用例镜像（含业务代码/脚本）；区分两类基线（原始镜像=生产，回放镜像=用例分析），优化解释器/运行时、基础库与工具、Agent 自身代码与启动、业务代码/脚本（仅回放镜像）、配置、镜像格式与布局；同批次 A/B，禁止把回放产物写进生产原始镜像。触发词：沙箱镜像优化、Agent 原始镜像、回放镜像、基础镜像优化、运行时构建、PGO/LTO、pyc、NODE_COMPILE_CACHE、CDS、基础库替换、镜像瘦身、erofs、镜像 A/B。
---

# 沙箱镜像性能优化（原始镜像与回放镜像）

> 协议版本：**2026-12-22**；测量口径见 `references/measurement.md`。
> 本 Skill 同时适用于：
> - **Agent 原始镜像**：Agent 运行时 + 基础软件包；业务代码由 Agent 运行时生成。
> - **回放/用例镜像**：原始镜像 + 回放生成的业务代码/脚本/缓存/产物；用于用例分析/优化。
> 两类镜像都可以优化，但基线、优化范围和报告必须分开：
> - 原始镜像 A/B 用于**生产交付**；
> - 回放镜像 A/B 用于**用例热点/业务代码优化**，不能冒充生产基线。
> 加载方式：按目录/路径读取本 `SKILL.md`；`references/` 相对本文件解析。
> 如需 marketplace/`skill_search` 发现，需另配 plugin manifest；本目录当前按路径加载。
> 语言覆盖：以 Python/shell 为主；Node/Java/Go 覆盖构建/启动/缓存，深度语言优化
> 需对应语言 skill。
> 运行时业务代码的写法由沙箱内 `AGENTS.md` 规范引导（若提供）；本 Skill 自带
> demo，不依赖外部文件，负责镜像层。

## 1. 两类镜像与基线（最重要）

| | Agent 原始镜像 | 回放/用例镜像 |
|---|---|---|
| 内容 | Agent 运行时、Agent 自身代码、基础 OS/工具/库 | 原始镜像 + 回放生成的业务脚本/数据/缓存/产物 |
| 用途 | 生产交付 | 用例分析/优化 |
| 作为 A/B 基线 | 可以（**生产基线**） | 可以（**用例基线**，须标 `image_kind=replay`） |
| 与另一类混算 | **禁止** | **禁止** |
| 写进生产原始镜像 | — | **禁止** |

- 原始镜像里**没有**为某个 benchmark 写好的 xlsx/PDF/LibreOffice 脚本；这些是 Agent 运行时生成的。
- 回放镜像里**可以有**业务代码/脚本/缓存；优化它们属于用例层，必须单独标注，不能当作生产原始镜像的内容。
- 两类镜像都可以优化；关键是**不要混基线**，也不要把回放产物写进生产原始镜像。
- 报告和 `config_hash` 统一带 `image_kind=original|replay`。

## 2. 目标与边界

**目标**：把镜像中已有的运行时/基础库/基础工具/Agent 自身代码/配置/基础数据（回放镜像还包括业务代码/脚本）替换或调整为高性能版，产出**可复现、可验证、可回滚**的镜像，并给出镜像清单与 A/B 证据。

**边界**：

- 只改镜像内容（包、库、解释器、Agent 自身代码、配置、基础数据、镜像格式；回放镜像可含业务代码/脚本）；
- 不改宿主/虚拟化层/guest 内核参数（THP/mTHP、HZ、NUMA、宿主内核 A/B 不在本套范围）；
- 不优化 create/restore/boot/热模板等生命周期成本；当前仓库没有对应的 host/runtime
  skill，需要单独提供（本套只测量）；
- **原始镜像**：不把回放业务代码、benchmark 脚本、mock 数据、宿主路径、密钥写进镜像；
- **回放镜像**：可以优化业务代码/脚本，但必须标 `image_kind=replay`，并与原始镜像 A/B 分开；
- 不为了微基准收益牺牲 ABI/语义/可观测性；

**三层区分**：

| 层 | 例子 | 是否本 Skill 范围 |
|---|---|---|
| 基础能力 | libc、OpenSSL、zlib/zstd、jemalloc、Python/Node/JDK/Go、rg/jq | 是（两类镜像） |
| Agent 自身代码 | Agent scaffold、SDK、工具封装、入口/启动路径 | 是（两类镜像；只做启动/打包/预编译） |
| 运行时生成的业务代码（原始）/回放脚本（回放） | 原始镜像：xlsx/PDF/LO 脚本、业务缓存、产物；回放镜像：回放写出的脚本/数据/产物 | 原始：**否**（AGENTS.md / Agent 代码层）；回放：**可选**（用例层，标 `image_kind=replay`） |

> `AGENTS.md` 是 Agent 工作目录下的运行时规范，由 agent 框架自动加载；镜像构建时
> 应把它放在 Agent 的 `WORKDIR`（或 agent 配置的指令文件位置），**不要**放进
> `skills/` 目录，也不要期望 Agent 主动加载 Skill。

## 3. 镜像盘点

先盘点，再改；每项都要留证据。**先判定 `image_kind`**。

```sh
# OS / 架构 / 文件系统
uname -m; cat /etc/os-release; lscpu | sed -n '1,25p'
df -T /; mount | head

# 运行时
command -v python3 node java go 2>/dev/null
python3 -VV 2>&1
readlink -f "$(command -v python3)"
python3 -c 'import sys,sysconfig;print(sys.executable);print(sysconfig.get_config_var("CONFIG_ARGS"))'
node -v 2>/dev/null; java -version 2>&1 | head -3; go version 2>/dev/null

# 基础包/库/工具
ldd --version 2>&1 | head -1
openssl version 2>/dev/null; zstd --version 2>/dev/null; xz --version 2>/dev/null
command -v rg fd jq git curl bash dash 2>/dev/null
ldd "$(command -v python3)" 2>/dev/null | head

# Agent 自身代码（替换为实际包名/入口）
python3 -c 'import agent_pkg; print(agent_pkg.__file__)' 2>/dev/null || true
python3 -X importtime -c 'import agent_pkg' 2>&1 | tail -15 || true

# 镜像体积/文件数
du -xhd1 / | sort -h | tail -15
find / -xdev -type f 2>/dev/null | wc -l
du -sh /usr/share/doc /usr/share/locale /usr/share/man /usr/lib/python3*/test 2>/dev/null

# 环境/配置
env | grep -E 'OPENBLAS|OMP|MKL|PYTHON|NODE|JAVA|LC_|TZ|HOME|TMPDIR|LD_PRELOAD' || true
```

- **原始镜像**：确认没有回放业务代码/脚本/缓存/benchmark 数据；发现则报告并剔除，不要把它当成基线的一部分。
- **回放镜像**：标记业务代码/脚本/缓存/产物，记录它们属于哪个用例；优化时单独报告，不要与原始镜像混算。
- 发现 Agent 依赖的工具/库缺失：按“基础能力”评估是否加入镜像；不要靠运行时安装。
- 记录 `image_kind`、Agent 版本/commit、依赖清单、入口命令、基础包版本；后续 A/B 必须固定这些。

## 4. 优化类别

| 类别 | 低性能信号 | 高性能方向 | 风险/验证 |
|---|---|---|---|
| 解释器/运行时 | 启动/import 慢、无 PGO、调试构建、动态链接开销 | 官方优化构建、PGO/LTO、静态/动态按场景、有效 pyc | ABI/包兼容；`-VV`/`CONFIG_ARGS`/`ldd`；短任务启动成本 |
| 基础库 | 热点在压缩/哈希/序列化/数学/字符串/分配器 | 同功能加速库/绑定；按 ABI 选择 | 语义/版本/ABI；输出一致；不要重复链接 |
| 基础工具 | rg/fd/jq/zstd/xz/git/curl 版本旧、动态链接多 | 更快版本/静态构建；保留原命令语义 | 命令输出/选项/退出码一致；不要删掉 Agent 会用的工具 |
| Agent 自身代码/启动 | 重依赖顶层 import、重复初始化、模块图过大 | 延迟导入、裁剪依赖、frozen modules、pyc、Node compile cache、CDS | 首次成本/可观测性；原始镜像不预编译业务代码 |
| 基础数据/字体/证书/时区 | 字体扫描/加载慢、CA/时区缺失 | 预置字体/字体缓存/CA/时区；减少重复扫描 | 字体回退/证书校验/时间语义；可复现 |
| 配置 | 线程池/GC/locale/TMPDIR/HOME 不合理 | 固定环境、限制线程、合理超时/临时目录 | 改变语义；需 A/B 和回滚 |
| 镜像格式/布局 | 文件数/inode 多、压缩/解压开销 | 瘦身、去重、erofs/ext4 按 CPU/IO 选择 | 不能删 Agent 依赖；`drop_caches` 后 A/B |
| 安全/可复现 | 密钥、未 pin 版本、未验证 `LD_PRELOAD` | 固定版本/哈希、审计、最小化 | 安全属性不可降；回滚 smoke |
| **回放业务代码/脚本**（仅 `image_kind=replay`） | 业务解析/转换/IO 热点、重复解析、逐文件进程 | 换引擎、批处理、缓存、有界并行、复用引擎进程 | 输出一致；生命周期/并发；不与 original A/B 混算 |

> 表中是方向，不是实测收益。每次只改一个变量，并做同批次 A/B。
> **原始镜像**：回放业务代码不适用（由 Agent 运行时生成）；**回放镜像**：可选，
> 标 `image_kind=replay`，基线是对应回放镜像。

## 5. 逐项做法

### 5.1 运行时/解释器

```sh
# 基线证据
{ python3 -VV; python3 -c 'import sysconfig;print(sysconfig.get_config_var("CONFIG_ARGS"))'
  ldd "$(command -v python3)"; } | tee /tmp/runtime-baseline.txt
```

- 优先**官方优化构建**或镜像已有优化解释器；只有确认 ABI/包兼容时才重建。
- 同机编译优先 `-O3 -mcpu=native -mtune=native`；跨型号按 `lscpu` CPU part/特性显式指定。
- 共享/静态/打包方式**先固定再比编译器**；`-fno-semantic-interposition` 只在共享库有明确收益（约 6% 量级，static <1%），用 `ldd` 验证。
- 构建后验证：`-VV`、`sys.prefix`、`CONFIG_ARGS`、`ldd`、关键包 import；共享构建看 `libpython*.so`，不要只看 `bin/python3`。
- 记录源码 commit/tag、GCC/binutils 版本、完整 configure 命令；镜像清单必须能复现。

**PGO（重要）**：

- `--enable-optimizations` 的默认 PGO 是基线；**不要**用回放 benchmark 的业务脚本训练原始镜像。
- 原始镜像自定义 PGO 用**代表性 Agent 负载**：Agent 启动、常见工具调用（shell/Python）、SDK/序列化路径；训练/验证数据分离。
- 回放镜像可以用该用例的业务负载训练，但必须训练/验证分离，并标注 `image_kind=replay`；不要把用例 PGO 直接当成原始镜像收益。
- 只做微基准 PGO 可能退化；profile 不匹配会回退。
- 第一遍 configure 后会生成探测程序的 profile；在 `make` 前清理 `/tmp/pgo`，
  只保留训练负载生成的 profile，避免分布被 configure 测试污染。
- 第二遍 `-fprofile-use` 时，configure 探测程序可能触发 `-Wmissing-profile`；
  用 `-Wno-missing-profile` 抑制并在验证口径中说明，不要把“无警告”当硬门槛。
- 验证第二遍编译命令行只含 `-fprofile-use`，不含 `-fprofile-generate`。

### 5.2 基础库

- 先定位热点（`perf record/stat`，不可用时 `strace -c` 或应用自带 profile），不要凭猜测换库。
- 只替换 Agent/基础包**实际使用**的库；构建期集成优先，`LD_PRELOAD` 仅最后手段。
- 常见方向：jemalloc/tcmalloc（malloc）、ISA-L（压缩/CRC）、OpenSSL/GMSSL（TLS/摘要）、zstd（压缩）、OpenBLAS（GEMM，若用到 numpy）、xxhash（内部哈希）。
- 换库必须比对键/类型/数值/异常/输出；对外协议（MD5/SHA/归档格式）不能换实现。
- 已链接优化分配器时不要重复注入；验证 `/proc/PID/maps`、符号、ABI、输出、回滚。

### 5.3 基础工具

- 盘点 Agent 工具集会调用的命令（`rg`/`fd`/`jq`/`zstd`/`xz`/`git`/`curl`/`bash`/`dash` 等）。
- 可升级到更快版本/静态构建，但**必须保留命令语义**（选项、输出格式、退出码、管道行为）。
- 不要为了瘦身删掉 Agent 可能调用的工具；删除前查工具集/allowlist，并做 smoke 与输出比对。
- shell 选择会影响 `time` 内建、glob、`readarray` 等；换 shell 要 A/B 并覆盖依赖脚本。

### 5.4 Agent 自身代码与启动

- 只优化**镜像内已有的 Agent 代码**（scaffold/SDK/工具封装）；原始镜像不碰运行时生成的业务代码。
- 用 `python3 -X importtime -c 'import agent_pkg'` 找 import 热点；`importtime` 是累计值，只作定位，不作最终口径。
- 延迟导入重依赖到实际分支；裁剪未使用依赖；复用进程/连接；减少入口初始化。
- Python：用**镜像交付的解释器**给 Agent 自身模块与基础 site-packages 预编译 pyc：

```sh
PYBIN=/opt/python/bin/python3
PY_STDLIB=$("$PYBIN" -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')
readarray -t PY_SITE < <("$PYBIN" -c 'import site; print("\n".join(site.getsitepackages()))')
"$PYBIN" -m compileall -q -f -o 0 --invalidation-mode unchecked-hash "$PY_STDLIB" "${PY_SITE[@]}"
```

- `readarray` 需要 bash；`sh` 下改用 `while IFS= read -r p; do ...; done`。
- `-o 0` 通常足够；需要 `-O`/`-OO` 再加 `-o 1 -o 2`，但 pyc 体积会成倍增加。
- `unchecked-hash` 不校验源码变化：源码一变必须重建；只读/flatten 镜像优先 hash-based。
- Node 22.1+：用 `NODE_COMPILE_CACHE` 预编译 Agent 自身模块；原始镜像不要预编译业务代码。
- Java：CDS/AppCDS 只针对 Agent 自身类；`-Xmx` 按容器内存设；G1/ZGC 先 A/B。
- Go：`GOCACHE` 可写；`GOMAXPROCS` 不超过 CPU 配额；`go build -p` 有界；非必要不用 cgo。
- **原始镜像不要**把回放脚本、业务模块、基准数据预编译进镜像；回放镜像可以，但标 `image_kind=replay`。

### 5.5 基础数据/配置

```sh
locale -a | grep -qi '^C\.utf-\?8$' || echo "missing C.UTF-8"
export LC_ALL=C.UTF-8 LANG=C.UTF-8 TZ=UTC
export HOME=$(mktemp -d /tmp/agent-home.XXXXXX)   # 每样本 fresh HOME，避免热状态
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
# 不默认 PYTHONDONTWRITEBYTECODE=1：一次性命令可临时设；多命令 replay 需 A/B
# 不默认 PYTHONHASHSEED=0：关闭哈希随机化是安全 trade-off，且改变 dict/set 顺序
```

- 字体：`fc-cache -f /usr/share/fonts`；`fc-match` 验证；只预置 Agent 需要的字体。
- CA/时区：确保 `ca-certificates`/`tzdata` 完整；删除前确认 Agent 不依赖。
- 线程数按 CPU/负载定；真多线程 BLAS 被 `=1` 会变慢，必须 A/B。
- GC 阈值/freeze 只对 Agent 自身 Python 生效；改变行为，需记录采纳/回滚与输出一致证据。
- locale 影响排序/数字格式，TZ 影响时间，HOME 影响缓存位置；输出比对要覆盖这些。
- 固定 `HOME=/var/cache/agent` 会制造热状态、掩盖冷启动并可能跨沙箱泄漏；只作为独立预热臂，必须与 fresh HOME 基线对比并单列预热成本。

### 5.6 镜像格式/布局

```sh
du -xhd1 / | sort -h | tail -15
find / -xdev -type f 2>/dev/null | wc -l
du -sh /usr/share/doc /usr/share/locale /usr/share/man /usr/lib/python3*/test 2>/dev/null
```

- 删除文档/locale/man/测试/构建缓存，减少文件数与 inode 压力；删除前查依赖并做 smoke/输出比对。
- `strip --strip-unneeded` 只对确认不需要调试符号的二进制使用；动态符号会保留，仍需 smoke。
- 小文件多且总是整批读取时，构建期合并/打包（语义允许才做）；随机读保持原格式。
- erofs/压缩镜像用 CPU 换 IO：目标机 `drop_caches` 后同批次 A/B，不要默认压缩。
- `drop_caches` 需要 root/CAP_SYS_ADMIN；非 root 时改用宿主侧 drop 并标注“未 drop”。
- 不要删掉 Agent 依赖的 Python stdlib 模块、工具、字体、CA、时区数据。

### 5.7 鲲鹏指令亲和

- 先看 CPU part + 特性，再看型号名：`lscpu` Flags、`/proc/cpuinfo` CPU part、`gcc -mcpu=native -dM`。
- 920 v110（part 0xd01 一类）：NEON 128-bit，无 SVE；不要生成 SVE-only。
- 920 7270Z（part 0xd02）/950（part 0xd03，需结合 implementer 0x48）：SVE 128/256，用 `svcntw()` 运行时长度。
- 原子用 LSE/`__atomic`；访存 16B/64B 对齐；NUMA 本地；CPU 池按物理核。
- 完整参考：`references/kunpeng-tuning.md`。

### 5.8 回放镜像业务代码/脚本（可选，仅 `image_kind=replay`）

> 只有优化回放/用例镜像时使用；基线是对应回放镜像，报告标 `image_kind=replay`。
> 这些脚本/缓存/产物**不要**写进生产原始镜像。

- 业务代码的运行时写法可参考 `AGENTS.md`（若提供）：少扫描/批处理/流式/缓存/有界并行。
- 表格只读：calamine vs `openpyxl(read_only=True)`；大表按行数/`dimension` 分流；
  公式/缓存值做单元格级对拍（`data_only=False/True`）。
- 文档/PDF：只转需要的页/格式；复用引擎进程；并行 `pdftoppm` 有界；保留原参数/像素。
- 常驻工具：明确生命周期/并发/失败回退；不要把常驻进程当无状态函数。
- 解析缓存：键含路径+大小+mtime+inode+参数+`CACHE_VERSION`；只读/原子写/可失效。
- 输出一致：文件名/内容 multiset、哈希、单元格、像素、返回码；业务失败/超时单列。
- 完整业务 demo 见 `references/demos.md` §6（自包含）。

## 6. 构建规则

- **可复现**：pin 版本/构建参数/工具链；记录构建命令和哈希；避免 `latest`。
- **最小化**：多阶段构建；只保留运行所需文件；删除构建缓存/调试符号/包管理器缓存。
- **ABI 优先**：替换库/解释器前确认 ABI、包版本、原生扩展、Agent SDK 依赖；不兼容时改 `as-shipped` 基线，不要强行替换。
- **缓存正确**：pyc/字体/解析缓存必须带路径+大小+mtime/inode/参数+`CACHE_VERSION`；只读；可失效；文件名用哈希，不把宿主/时间相关状态写进镜像。
- **配置固定**：locale/TZ/HOME/线程池/GC/超时/临时目录显式设置；HOME 每样本 fresh 或作为独立预热臂。
- **安全**：不写密钥/凭据；不默认 `LD_PRELOAD`；不关闭安全缓解；不引入未验证的二进制。
- **可观测**：保留版本/构建参数/`ldd`/包清单；镜像可审计。
- **能力清单**：可选生成 `/etc/sandbox-runtime/perf.json`（解释器/venv、`fast_libs`、`cache_dir`、`index_dir`、`resident_tools`、版本）；构建时校验路径真实存在。
- **回滚**：旧镜像/旧包/旧配置可恢复；回滚后跑 smoke。
- **端到端构建/交付**：Dockerfile → rootfs → erofs → 平台模板/加载；示例见
  `references/demos.md` §8。本 Skill 不覆盖 create/restore/boot/热模板。
- **按镜像类型**：
  - `image_kind=original`：不得包含回放业务脚本/缓存/mock/benchmark 输入产物；
  - `image_kind=replay`：可以包含业务代码/脚本，但必须记录来源/版本并单独报告。

## 7. 验证（缺一不可）

- ABI/导入：解释器 `-VV`、`sys.prefix`、`CONFIG_ARGS`、`ldd`、关键包 import；
- 输出一致：文件名/内容 multiset、哈希、单元格、像素、PDF 文本、返回码；
  表格引擎替换要单元格级对拍值+公式+缓存值（`data_only=False/True` 各一次），不一致不换；
- 启动/大小：启动敏感优化分别记录 `exec_overhead_s`（派发→exec）与 `entry_s`
  （exec→用户代码首行；无打点标 N/A），同时给 `command_total_s`；不要合成一个
  total，也不要把它们加到 command 时间上；镜像大小/常驻内存/临时目录照常记录；
- 缓存：命中/失效测试（含改 parser/缓存版本）；只读边界；不读到旧结果；
- 接口：可选 `perf.json` 路径存在、版本匹配、字段可解析；缺失时 Agent 能探测回退；
- Agent workload：固定 model/prompt/agent/toolset/输入/`AGENTS.md`，比较工具调用名
  multiset、退出码/重试/最终答案；轨迹不一致的 case 单列 invalid/regression 并说明
  原因，不要静默从均值丢弃（可能是镜像导致 Agent 走错路）；
- 回放镜像：额外验证业务代码/脚本输出、生命周期/并发、失败回退；业务失败/超时
  单列；不要把 benchmark 专用 mock/输入写成镜像能力；
- 快速失败：以结构化 status/exit code + 产物为主；比较 ok/fail/timeout。日志中新增
  缺依赖/缺文件/权限/OOM 等是**候选信号**，需确认后才 `invalid`；子串扫描要求相对
  基线新增且带 command/path 上下文和 allowlist；
- 安全：无密钥、无未验证 `LD_PRELOAD`、安全缓解未被关闭；
- 回滚：旧镜像可启动、smoke 通过。

### 7.1 Golden 回归套件

固定输入 → 记录文件名/内容哈希/单元格/像素/返回码 → 每次改镜像后重跑：

- `original`/`replay` 各一套，不能混用；存储根相对 artifact 目录/仓库根，例如
  `artifacts/golden/<image_kind>/<case>/`，不要放临时目录。
- golden 带版本/生成时间/输入哈希；只有预期变更才更新，更新要在报告里说明。
- **归一化**：去掉时间戳/随机 ID/临时目录名；绝对路径转相对路径；忽略已知会变的
  字段（日志前缀、耗时、PID 等）。
- **容差**：像素/PDF 用像素差异比例或文本抽取后比对，不要对原始像素直接哈希。
- 镜像重建、库替换、hardening 修复后先跑 golden，再进入 A/B。
- 最小对拍片段见 `references/demos.md` §7。

## 8. 镜像 A/B

- 统一标 `mode=image`，并标 `image_kind=original|replay`；不要与
  `mode=implementation`/`prompt`/`toolset` 的数字混算。
- **主指标与用户感知**：`command_total_s` 用于镜像归因；报告同时给 `e2e_s` 和
  工具占比；工具占比低（如 <10%）时不要过度优化镜像。
- **`image_kind=original`**：基线是原始 Agent 镜像（`as-shipped` 或 `all-off`）；
  业务代码由 Agent 运行时生成；不得把回放镜像/回放产物作为 arm 或基线。
- **`image_kind=replay`**：基线是对应回放镜像；可以包含业务代码/脚本/缓存；
  用于用例热点/业务代码优化；不能冒充生产基线，也不能与 original 混算。
- 筛查级 n=2/3 全量、per-case 比较；波动 >30% 或 top-share 用例补到确认级 n≥5–9；
  n=2 只标方向性；确认级同轮号配对。
- 报告必须给 per-case Δ%（标 n/median/P90）、suite 聚合（注明主导 case）和
  回归清单；suite total 只作总体参考，不能掩盖小用例回归。
- **镜像重建本身会改变布局/依赖**：必须重建基线臂；冻结 replay/mock/harness；
  不要拿历史镜像的数字直接比。预期效应 <10% 时增加 rebuild-only 控制臂
  （同源码/同 flags 再构建一次）估计构建漂移，并报告漂移区间/CI。
- 宿主/模板/对齐/THP/mTHP/HZ 等全局参数不能在同一矩阵按 arm 交错；镜像内
  的包/库/配置才适合同矩阵换 arm。
- **运行时 A/B 只改镜像**：Agent 代码/模型/prompt/toolset/输入/`AGENTS.md` 必须固定；
  Agent 运行时生成的代码是行为的一部分，轨迹变化要单列。
- PGO：原始镜像用代表性 Agent 负载或默认 PGO；回放镜像可用用例负载，但训练/验证
  分离并标 `image_kind=replay`；不要把用例 PGO 直接当成原始镜像收益。
- 报告给：`image_kind`、镜像清单、基线类型、`cache_mode`、n、per-case Δ%（负数=更快）、
  suite 聚合、回归清单、ok/fail/timeout、成功率、固定成本、`exec_overhead_s`/`entry_s`
  （记录时给，否则 N/A）、`container_recreated`/`create_s`/`sandbox_total_ex_create_s`
  （fresh_container）、若有 LLM：`e2e_s`/`llm_s`/`sandbox_total_s` 与 framework
  对账、输出一致证据、回滚方式。

### 8.1 多用例组合

多个 Agent 用例合并进一个镜像时，先分“全局项”和“用例层项”：

| 类型 | 例子 | 组合规则 |
|---|---|---|
| 全局项 | 解释器、基础库、pyc、镜像布局、locale/线程/GC | 所有用例都要过回归门禁；任何用例回归超阈值就拒绝合并 |
| 用例层项 | 业务脚本、业务缓存、mock、参考产物 | 只留在 replay；不晋升到 original |

- **冲突处理**：PGO 只能选一个训练集时，做代表性采样；库/函数级可做多版本
  运行时分发，**CPython 解释器本体**通常做多构建/多镜像，不能在一个镜像里自动
  切换两套 PGO；库版本冲突回退 `as-shipped`。
- **per-case 配置落地**：镜像只提供默认值；harness 按用例注入 env，或每个用例
  一个入口 wrapper（启动 Agent 前 `set -a; . /opt/agent/cases/<case>/env; set +a`）。
  可 per-case：locale/TZ/HOME/TMPDIR/线程池/GC；必须全局：解释器/库/pyc/布局。
- **跨用例回归门禁**：每用例一行 per-case Δ%（标 n/median/P90）；任何用例变慢
  超过阈值就拒绝合并；suite total 只作参考。
- **组合产物**：镜像清单、`config_hash`、每用例回归证据、回滚方式。

### 8.2 replay→original 晋升

replay 镜像验证过的改动不能直接写进生产 original 镜像；按“提取通用部分 → 在
original 重建基线臂 → 同批次 A/B → 通过后才写生产镜像”：

1. 从 replay 提取可复用优化：基础能力、Agent 自身代码、配置、镜像布局；
2. 业务脚本/缓存/mock/参考产物**不晋升**；
3. 在 original 上重建基线臂，固定 Agent/模型/prompt/toolset/输入/`AGENTS.md`；
4. 同批次 A/B，per-case + 回归清单；通过后才写生产镜像；
5. 报告标 `image_kind=original`，不能直接引用 replay 数字。

## 9. 交付模板

```md
# 高性能沙箱镜像（image_kind=original|replay）
## 基线（original：原始 Agent 镜像 as-shipped/all-off；replay：对应回放镜像）与证据
## 镜像清单（OS/Agent 运行时/基础包/库/工具/Agent 自身代码/业务代码/配置/镜像格式）
## 替换项（采纳/条件/拒绝 + 理由）
## 验证（ABI/输出/启动/大小/安全/回滚；replay 另加业务代码/生命周期/并发）
## 同批次 A/B（n, mean, sd, Δ%, per-case, 固定成本, exec_overhead_s/entry_s）
## 能力清单（perf.json 路径/版本/校验）
## 已知限制
## 工件（镜像/清单/报告/回滚）
```

## 10. 常见坑

1. 把回放镜像当**生产基线**，或把 original/replay 混在同一矩阵：收益和启动成本都被污染。
2. 把回放业务代码/脚本/缓存/benchmark 数据写进**生产原始镜像**：不可复现、不安全。
3. PGO 训练用回放业务脚本却当作原始镜像收益：过拟合 benchmark，换任务可能退化。
4. 删除 Agent 需要的工具/库：Agent 走错路或快速失败，被误判为提速。
5. 只优化微基准：端到端占比小，收益被固定成本稀释。
6. 忽略 Agent 生成代码的行为变化：镜像变化可能导致 Agent 少干活/换路径。
7. 忽略基础镜像重建的布局漂移：必须重建基线臂，必要时加 rebuild-only 控制。
8. 默认 `LD_PRELOAD` 替换库：难审计/难回滚；优先构建期集成。
9. 把 `exec_overhead_s`/`entry_s` 加到 `command_total_s`：口径错误。
10. 关闭安全缓解/调试统计换性能：收益小、风险大，需明确批准。

## 11. References

> 规范源：测量口径以 `references/measurement.md` 为准；范围/流程以本 `SKILL.md`
> 为准；`demos.md`/`cases.md` 是示例，`kunpeng-tuning.md` 是参考。修改后跑
> `references/check-sync.sh` 检查版本号、关键字段和归档引用。

- 新用例接入流程：`references/runbook.md`
- 逐命令分诊脚本：`references/triage.py`
- timings.csv 导出适配器：`references/timings-export.md`
- triage 回归自检：`references/triage-selftest.sh`
- 测量协议/基线/固定成本：`references/measurement.md`
- 优化 demo 脚本/清单：`references/demos.md`
- 历史案例（原始/回放，示例非规则）：`references/cases.md`
- 鲲鹏指令亲和/库/反模式：`references/kunpeng-tuning.md`
- Agent 运行时高性能写法：沙箱内 `AGENTS.md`（本 Skill 不依赖）

