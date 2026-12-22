# 沙箱镜像优化案例库（原始/回放，历史示例，非规则）

> 这些是**历史案例**，用于说明“什么改动可能有效、怎么验证”，不是通用百分比。
> 镜像/宿主/批次/基线不同，必须重新做同批次 A/B；不要把数字直接写进新报告。
> 统一口径：主指标 `command_total_s`；启动/import 敏感优化分别看
> `exec_overhead_s`（派发→exec）与 `entry_s`（exec→用户代码首行），不与 command
> 相加；同批次、同 n、臂序反转；固定成本单列。
> `Δ% = (arm - baseline) / baseline × 100`，**负数=更快**；先算每个 rep 的总时间再求均值。
> 只有同时给出 `baseline → arm`、n、批次、镜像/工具链的条目才可引用；仅百分比或
> 经验的标“历史经验，不可引用为收益”，报告模板禁止直接复制这些数字。

## 0. 适用范围

- 本文件同时列 **Agent 原始镜像**（Agent 运行时 + 基础软件包）和
  **回放/用例镜像**（含业务代码/脚本）的案例。
- 回放镜像里的业务代码/脚本优化（xlsx 引擎、LibreOffice、PDF 渲染、常驻 Office
  工具等）属于**用例层**，标 `image_kind=replay`，见 §5；它们**不是**原始镜像
  的收益，也不能写进生产原始镜像。
- 所有案例都必须回到本 Skill 的验证清单：ABI/输出/启动/大小/安全/回滚；
  以及同批次 A/B（`image_kind`、n、sd、Δ%、固定成本、基线类型、
  `exec_overhead_s`/`entry_s`）。

## 1. 解释器/运行时（两类镜像适用）

| 案例 | 改动 | 历史实测 | 适用/风险 | 可引用? |
|---|---|---|---|---|
| 解释器重建 | vendor Clang 3.11 → GCC 3.15（完整 LTO/PGO） | 某 9-case Python 负载 2039.9→1617.3 s（−20.7%） | 包 ABI 可迁移；短任务启动成本；PGO 需匹配 Agent 负载 | 否（历史经验） |
| 工具链-only | 只换 GCC 3.15 解释器，Agent 代码不变 | −9.9% | 只替换解释器；模型/工具链固定 | 否（历史经验） |
| 原生扩展重建 | GCC 全 LTO 重建 CPython + 站点包 | openpyxl −9.6%、某 claw 用例 −7.6% | 需要源码/工具链；包版本一致 | 否（历史经验） |
| PGO 反例 | 用 pyperf 微基准 PGO 训练 | 微基准 +5%，claw −1.45% | PGO 训练分布不匹配会退化；必须用 Agent 代表性负载 | 否（历史经验） |
| pyc | 站点 `unchecked-hash`/有效 pyc；flatten 后 mtime=0 会使 timestamp pyc 失效 | 短命令启动/import 收益 | 需删除旧 pyc；只读镜像要 hash-based | 否（历史经验） |
| 静态/动态/打包 | 原生扩展 shared vs static/bundled；SI | 打包方式约 18% 量级；SI 在 shared 约 6%、static <1% | 先定打包方式，再比编译器；`ldd` 验证 | 否（历史经验） |

> 这些案例的负载是外部回放/基准，但**变量是镜像里的解释器/包**；可以在原始镜像上复测。
> 不要把回放镜像作为基线；基线必须是原始 Agent 镜像。

## 2. 基础库/基础工具（原始镜像适用）

| 案例 | 改动 | 历史实测/经验 | 适用/风险 | 可引用? |
|---|---|---|---|---|
| jemalloc/tcmalloc | 多线程 malloc/free 热点 | 经验：jemalloc 适合多线程；tcmalloc 适合短生命周期小对象 | 已链接则不重复注入；符号/ABI/输出验证 | 否（历史经验） |
| bisheng-stringlib/libmem | memcpy/memset/memcmp/strlen 热点 | 经验：aarch64 热点路径 3–8% | 输出一致；不要重复链接 | 否（历史经验） |
| ISA-L/isa-l_crypto | 压缩/CRC/AES/SHA 批量 | 经验：批量/多 buffer 场景收益明显 | 协议/输出/安全属性不可变 | 否（历史经验） |
| OpenBLAS/vectorBLAS | 稠密 BLAS（Agent 若用 numpy） | OpenBLAS 通用；vectorBLAS 面向 SVE/SVE2（7270Z/950） | v110 无 SVE；线程绑定；数值差异 | 否（历史经验） |
| zstd/xz | 基础压缩工具/库 | 经验：按 CPU/IO 选择级别与格式 | 对外格式/协议一致 | 否（历史经验） |
| rg/fd/jq | 基础搜索/JSON 工具 | 经验：比逐文件/纯 Python 快，但需确认 Agent 工具集 | 命令语义/输出/退出码一致 | 否（历史经验） |
| xxhash | 内部哈希/哈希表热点 | 经验：哈希表/校验密集 | 对外协议（MD5/SHA）不能换 | 否（历史经验） |

## 3. Agent 自身代码/启动（原始镜像适用）

| 案例 | 改动 | 历史实测/经验 | 适用/风险 | 可引用? |
|---|---|---|---|---|
| 预编译 Agent 自身 pyc | 用镜像解释器编译 Agent/SDK 模块 | 短命令启动/import 收益 | 只编译镜像内代码；源码变更要重建 | 否（历史经验） |
| 延迟导入 | 重依赖延迟到实际分支 | 启动/import 降低 | 错误分支仍可导入；首次路径成本 | 否（历史经验） |
| Node compile cache | `NODE_COMPILE_CACHE` 预编译 Agent 自身模块 | 启动/require 收益（Node 22.1+） | 只编译 Agent 模块，不编译业务代码 | 否（历史经验） |
| Java CDS/AppCDS | Agent 自身类的 CDS 归档 | JVM 启动收益 | 类路径/版本变化要重建；A/B | 否（历史经验） |
| Go 构建 | `GOCACHE`、`GOMAXPROCS`、`-trimpath`/`-s -w` | 构建/启动收益 | 不超 CPU 配额；非必要不用 cgo | 否（历史经验） |

## 4. 镜像布局/配置（原始镜像适用）

| 案例 | 改动 | 历史实测/经验 | 适用/风险 | 可引用? |
|---|---|---|---|---|
| 瘦身 | 删除 doc/locale/man/test/构建缓存 | 文件数/inode/体积下降 | 不能删 Agent 依赖；smoke/输出比对 | 否（历史经验） |
| strip | `strip --strip-unneeded` | 体积下降 | 动态符号保留；仍需 smoke | 否（历史经验） |
| erofs/压缩 | erofs（可选压缩）vs ext4/未压缩 | 视 CPU/IO；压缩可能更慢 | `drop_caches` 后同批次 A/B；root/CAP_SYS_ADMIN | 否（历史经验） |
| 配置 | locale/TZ/HOME/线程池/GC | 经验：`OPENBLAS_NUM_THREADS=1` + GC 调整 −5.9%/−1.7% | 真多线程 BLAS 可能回退；必须 A/B | 否（历史经验） |
| 字体缓存 | `fc-cache -f` | 字体扫描/加载收益 | 只预置 Agent 需要的字体；可复现 | 否（历史经验） |

## 5. 回放镜像/用例层（可选，标 `image_kind=replay`）

以下案例适用于**回放镜像**或 **Agent 运行时生成的业务代码**。可以优化，但必须
标 `image_kind=replay`，不能写进生产原始镜像，也不能当成 original 的收益：

| 案例 | 为什么属于回放/用例层 | 位置/标记 |
|---|---|---|
| xlsx 读表换 calamine | 回放里才有的业务脚本；原始镜像不含该脚本 | replay 镜像/Agent 代码层 |
| LibreOffice 版本/构建 | 同上；除非 LO 本来就在基础镜像且 Agent 会调用 | replay 镜像/基础能力评估 |
| PDF 并行 pdftoppm | 同上 | replay 镜像/Agent 代码层 |
| 常驻 Office 工具 | 生命周期/并发属于 Agent 工具实现 | replay 镜像/Agent 工具层 |
| 业务解析缓存/参考产物 | 业务输入相关；写进生产原始镜像会污染/不可复现 | replay 镜像/运行时缓存 |
| 宿主/内核 THP/HZ/内核 A/B | 不是镜像内容 | 超出本 Skill；独立 host/kernel Skill |

> 如果某个工具/包**确实在原始镜像中**且 Agent 会调用，可以按“基础能力”优化它；
> 但不要把回放脚本/业务输入/缓存一起写进**生产原始镜像**。回放镜像可以包含它们，
> 但要记录来源/版本并单独报告。

## 6. 镜像 A/B 的混杂因素

| 现象 | 根因 | 处理 |
|---|---|---|
| 镜像重建-only 控制组也变了 7–8% | 布局/依赖/工具链/缓存变化 | 重建基线臂；冻结 replay/mock/harness；不要拿历史镜像数字直接比 |
| 解释器“更快”但端到端不变 | 解释器占比小/固定成本高 | 看 DSO/symbol 占比与逐命令 timings；单命令收益 × 占比 |
| PGO 微基准更快、业务更慢 | 训练分布不匹配 | 用 Agent 代表性负载训练；独立验证数据 |
| 预热 HOME/缓存后变快 | 热模板残留/状态 | 明确 fresh HOME/缓存策略；预热成本单列 |
| 静态/动态比较混淆 | 打包方式/链接方式不同 | 先固定打包方式，再比编译器/库 |
| 回放镜像比原始镜像“更快” | 业务代码/缓存已预置 | 不能作为生产基线；原始镜像重新测 |

> 来源：本机 2026-12 历史基准记录（仅示例）；鲲鹏微架构/库细节见
> `./kunpeng-tuning.md`。

