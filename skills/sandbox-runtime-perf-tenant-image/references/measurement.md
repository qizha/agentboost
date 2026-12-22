# 沙箱镜像性能测量协议（原始与回放镜像，reference-only）

> 协议版本：**2026-12-22**。以下口径是本 Skill 的测量定义源；
> 基线、cache_drop、A/B 模式、固定项、生效验证五类以此为准。
>
> 本文件是 reference-only；可加载入口是本 Skill 的 `../SKILL.md`。
> 本文件同时覆盖 **原始镜像** 与 **回放镜像**；两类基线、数字、报告必须分开。

目标：让“优化收益”可复现、可配对、可解释，而不是拿不同批次的两个绝对值相减。

## 0. 原始镜像 vs 回放镜像

| | Agent 原始镜像 | 回放/用例镜像 |
|---|---|---|
| 内容 | Agent 运行时 + 基础软件包 | 原始镜像 + 回放业务代码/脚本/缓存/产物 |
| 生产交付 | 是 | 否 |
| 作为 A/B 基线 | 可以（生产基线） | 可以（用例基线，标 `image_kind=replay`） |
| 作为优化对象 | 是 | 可以（用例层；标 `image_kind=replay`） |
| 写进生产原始镜像 | — | **禁止** |

- 统一用 `image_kind=original|replay` 标记；两类基线、数字、报告不能混算。
- **original**：基线是原始 Agent 镜像（`as-shipped` 或 `all-off`）；业务代码由 Agent
  运行时生成；不要把回放镜像/回放产物作为 arm 或基线。
- **replay**：基线是对应回放镜像；可以包含业务代码/脚本/缓存；用于用例热点/业务
  代码优化；不能冒充生产基线。
- 回放 harness 是**外部负载**：它提供 prompt/输入/mock，Agent 在运行时生成代码；
  original 镜像不要写回放产物。
- PGO：original 用 Agent 启动/工具调用等代表性负载或默认 PGO；replay 可用用例负载，
  但训练/验证分离并标 `image_kind=replay`。

## 1. 指标与场景

- **主指标**：`command_total_s`（wrapper 定义的所有工具命令 wall time 之和）。
  默认按**顺序执行之和**；agent 并行发工具调用时，另报 `makespan_s`，不能把 sum
  当成实际耗时。
- **启动/import**：拆成两段，不要混成一个 total。
  - `exec_overhead_s = t1 - t0`：t0=首条工具命令派发前，t1=该命令 `exec` 前；
  - `entry_s = t2 - t1`：t2=用户代码首行（含 sitecustomize/解释器 preamble）；
  - 只拿到 t0/t1 时只报 `exec_overhead_s`，`entry_s` 标 `N/A`；不要把
    `exec_overhead_s` 叫 `entry_s`，也不要把二者加到 command 时间上。
  - 每 pass 各记一次，报告 `sum(exec_overhead_s)`/`sum(entry_s)`。
  - **不要**用 `python3 -X importtime` 代替（cumulative 会重复计数，且不覆盖
    Node/Java/Go/进程启动/编排）。
- **`command_total_s` 不含**：verification、文件 staging、模型/transport、
  boot/restore。
- **多 pass workload**：p1/p2 分开；每个 pass 各自清缓存；每轮都跑。
- **端到端 `e2e_s`**：请求开始 → `chat.final`，含 LLM + 工具 + framework。
  **容器创建 `create_s`**：容器/挂载创建，单独记录；若在请求前创建则不计入
  `e2e_s`，若在测量窗口内创建则注明是否计入 `sandbox_total_s`。两臂口径必须一致。
  **沙箱总时间 `sandbox_total_s`**：`create_s + restore + align + inject + setup +
  drop + run + collect + verify`（复用容器时 `create_s=0`），不含 LLM；不含初始
  cleanup/port prep（单独记 `prep_s`）和最终 cleanup；另给
  `sandbox_total_ex_create_s = sandbox_total_s - create_s`。
  串行工具：`framework_overhead_s = e2e_s - llm_s - command_total_s`；
  并行工具：`framework_plus_overlap_s = e2e_s - llm_s - makespan_s`，并必报 `makespan_s`。
  `end_to_end_mean` 只聚合 `status=passed` 且 `verified != false` 的样本，作为
  次指标单独报告；同时必须给 failure/timeout rate，不能只报通过样本。
- **run_s fallback**：外层 wall clock 含 exec/shell/输出捕获；用空命令校准
  `exec_overhead_s`，短命令比较前先扣除，不能与 `command_total_s` 混算。
- **场景**：冷启动/热模板/仅恢复/多轮重复要分组；不同场景不可混。

### 1.1 阶段映射与最小必填

`restore/align/inject/setup/drop/run/collect/verify` 是具体 harness 的阶段名；换
harness 时按下表映射，不存在的阶段标 `N/A` 并写原因，不要静默省略。

| 通用阶段 | 含义 | 缺失时 |
|---|---|---|
| create | 容器/挂载创建（`create_s`） | 复用容器 N/A；`fresh_container` 必记 |
| restore | 恢复模板/快照 | 冷启动场景 N/A |
| align | 对齐/预热 | 无对齐 N/A |
| inject/setup | 注入输入/初始化 | 无输入 N/A |
| drop | 清缓存 | `cache_drop=none`/`fresh_container` 时 N/A |
| run/collect/verify | 执行/收集/校验 | 必填 |

最小必填字段：逐命令 `timings.csv`（`schema_version`、`case`、`rep`、`pass`、
`cmd_id`、`ordinal`、`start`、`end`、`elapsed`；`tool`/`command` 用于聚合；逐行
`status` 可选，缺失时用 case 级 `summary.status`）、`config_hash`、`batch`/`ts`、
`status`、`verified`；`fresh_container` 另需 `create_s` 与创建口径；
`mode=implementation` 另需每 rep 的 `generated_code_sha`（或 code manifest 路径）。
`start`/`end` 默认秒；也识别 `start_ms`/`end_ms`；若 harness 把 ms 写进
`start`/`end`，用 `triage.py --start-end-unit ms`。
逐行与 case 级 status 都缺的样本不进入均值（`triage.py` warn 并跳过；全部缺失则
`no ok rows`）。顺序执行 `command_total_s = sum(elapsed)`；并行另报
`makespan_s = max(end) - min(start)`。
`group%` 分母是每个 rep 总时间的均值（先按 rep 求和再平均），不是逐命令均值之和；
某命令在部分 rep 缺失时单列 partial，百分比可能不求和为 100%。

### 1.2 外部 harness 字段映射（通用模板）

不同 harness 的字段名不同；按下表映射，字段名按实际 harness 替换，不存在的
字段标 `N/A` 并写原因。示例（claw 风格）只用于说明关系：

| harness 字段 | Skill 字段 | 说明 |
|---|---|---|
| `tool_ms_total` | `command_total_s` | 逐工具 `duration` 求和 |
| `e2e_ms` | `e2e_s` | 含 LLM + 工具 + framework |
| `llm_ms` | `llm_s` | 单独报告，不计入工具时间 |
| 沙箱阶段总和 | `sandbox_total_s` | restore+...+verify，不含 LLM |
| `e2e - llm - tool` | `framework_overhead_s` | 串行工具的框架/编排开销 |
| `e2e - llm - makespan` | `framework_plus_overlap_s` | 并行工具含重叠 |
| 无 wrapper 打点 | `entry_s = N/A` | 不要用 importtime 代替 |
| `tool_ok/tool_fail` | 成功/失败集合 | 见 §3.1 快速失败防护 |

- `command_total_s` 与 `tool_ms_total` 应能逐事件复算一致；误差 >0.1% 要查口径。
- `e2e_s`/`llm_s`/`command_total_s`/`framework_overhead_s` 是分解关系；
  framework 是 residual，需另做独立 residual/对账检查。
- `exec_overhead_s` 与 `entry_s` 分开映射；不要合成一个 `tool_total_s`。
- 并行工具时 `command_total_s` 是 sum，`makespan_s` 才是实际墙钟；framework 用后者。

## 2. 基线（按 `image_kind`）

### 2.0 `image_kind=original`（生产基线）

| 项 | `all-off` | `as-shipped` |
|---|---|---|
| 镜像 | **原始 Agent 镜像**（Agent 运行时 + 基础包），不叠加镜像优化 | **原始 Agent 镜像**原样 |
| 运行时 | release 版本，未打补丁 | 原运行时 |
| workload 存储 | 按 harness 固定并记录；如平台有 pmem/DAX，记录是否关闭；无此概念标 `N/A` | 原存储布局 |
| 解释器/包 | vendor stock 或明确关闭优化；删除**Agent 自身**站点 pyc（保留发行版 stdlib pyc） | 原解释器/包 |
| 外围包 | 无额外加速包/会话缓存/常驻工具 | 原状态 |
| 回放产物 | 不包含业务脚本/缓存/产物 | 不包含业务脚本/缓存/产物 |
| 证据 | `-VV`/`CONFIG_ARGS`/`sys.prefix`/站点 pyc 数/关键包版本/`ldd` | 记录原版本/路径 |

### 2.1 `image_kind=replay`（用例基线）

| 项 | replay 基线 |
|---|---|
| 镜像 | **对应回放镜像**原样（可含业务代码/脚本/缓存/产物） |
| Agent/输入 | 固定 Agent 版本/模型/prompt/toolset/输入/`AGENTS.md` |
| 业务代码 | 记录来源/版本/生成方式；优化时单独报告 |
| 证据 | `-VV`/`CONFIG_ARGS`/`ldd`/包版本/业务脚本哈希/缓存状态 |

- **original 基线必须是原始 Agent 镜像**；回放镜像、回放产物、benchmark 专用镜像
  不能作为 original 的 `all-off`/`as-shipped` 基线。
- **replay 基线必须是对应回放镜像**；不能拿 original 基线冒充 replay 收益，也不能
  反过来。`image_kind` 不同不可混算；报告必须写清 `image_kind` + `baseline_mode`。
- `all-off` 的“关闭”必须有回读证据；不能只改配置标签。
- **host/guest 参数不随镜像 arm 变化**：THP/mTHP、HZ、NUMA、pmem/DAX、宿主内核
  在镜像 A/B 中固定并记录，只作背景；只有 host/kernel skill 才把它们作为 arm。
  具体判据见 §2.3（仅适用于 kuasar/Cube 类平台）；不适用标 `N/A`，不要写进镜像清单。

### 2.2 逐轮对齐命令

```sh
# 解释器/包（若基线涉及）；先把占位路径赋给变量
PYBIN=/path/to/venv/bin/python
SITE=$("$PYBIN" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
readlink -f "$PYBIN"
"$PYBIN" -B -VV
"$PYBIN" -B -c \
 'import sys,sysconfig;print(sys.prefix);print(sys.executable);print(sysconfig.get_config_var("CONFIG_ARGS"))'
find "$SITE" -name '*.pyc' | wc -l
# 环境
env | grep -E 'OPENBLAS|OFFICECLI|PYTHONOPTIMIZE|LD_PRELOAD' || true
```

判据：

- 无 tuned env、无 `LD_PRELOAD`、无站点 pyc；
- 解释器/包路径实际生效（`sys.prefix`/`CONFIG_ARGS`/`ldd`）。

### 2.3 附录：host/guest 参数（仅 kuasar/Cube 类平台）

以下命令只在平台有 pmem/DAX、THP、guest sysctl 概念时执行；其他平台标 `N/A`。
这些参数在镜像 A/B 中**固定并记录**，不作为 arm 变量。

```sh
lsblk -b | grep -E 'pmem|vda|vdb' || true
cat /proc/cmdline
cat /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null || true
cat /sys/kernel/mm/transparent_hugepage/hugepages-64kB/enabled 2>/dev/null || true
cat /proc/sys/vm/swappiness /proc/sys/vm/dirty_ratio \
    /proc/sys/vm/dirty_background_ratio /proc/sys/vm/overcommit_memory 2>/dev/null || true
```

判据（仅适用平台）：workload pmem1/DAX 状态与基线定义一致；THP/64K 与定义一致；
sysctl 与定义一致。`pmem0` 通常只是 runtime bundle，不要把它当成 workload pmem。

## 3. 缓存 drop

| 策略 | 做法 | 适用 |
|---|---|---|
| `guest`（复用沙箱默认） | 每个样本（=一个 pass）测量命令前 guest `sync; echo 3 > /proc/sys/vm/drop_caches` | 复用沙箱、需要显式清 page cache |
| `fresh_container` | 每个样本新建容器/挂载，无预热 HOME/缓存 | 固定回放、每例新容器的 agent benchmark |
| `guest+host` | guest + host 对称 drop | 存储/内核或明确标注的 page-cache 敏感微基准 |
| `none` | 不显式丢缓存 | 复用热沙箱时**禁止**；新建容器用 `fresh_container`；只有明确不丢缓存的应用层 A/B 才可用，并在报告写明理由 |

**agent benchmark 默认 `fresh_container`**（每例新容器）；`guest` 只用于复用沙箱。
同一实验所有臂必须一致；host drop 必须对称。`fresh_container` 可以作为 runtime
基线，但必须记录 `container_recreated=true`、镜像 digest、挂载类型和 HOME 策略；
它与 `guest`/`guest+host` 的数字不能混算。`none` 只用于明确不丢的应用层 A/B，
不能把“复用热沙箱”伪装成 `none`。
`echo 3 > /proc/sys/vm/drop_caches` 需要 root/CAP_SYS_ADMIN；非 root 沙箱应改用
宿主侧 drop 或明确标注“未 drop”，不能静默失败。

### 3.1 快速失败防护（硬门槛）

缺依赖/路径/权限会让命令**更快失败**，不能当成提速。按模式分治：

**mode=image**（固定回放）：任一不满足即 `invalid`，不进入均值：

1. 比较两臂 `tool_ok`/`tool_fail` 计数；失败集合不能变多。
2. 扫描结果/日志，新增以下任一为**候选信号**，需结合 status/exit code/产物确认：
   `ModuleNotFoundError`、`ImportError`、`No such file or directory`、
   `command not found`、`Permission denied`、`Killed`、`OOM`。
3. 最终产物必须存在，内容/哈希/行数/单元格与基线一致。
4. 新增 `2>/dev/null`、`|| true`、`try/except` 等静默降级要单独列出。
5. 失败/超时 case 不能进入均值，也不能用“耗时下降”作为收益证据。

结构化 `status`/exit code + 产物校验是主判据；日志子串扫描只作二级信号，必须
“相对基线新增”且带 command/path 上下文，并维护 allowlist（探测可选路径、测试
负例等不应误判）。

**mode=implementation / prompt / toolset**：生成代码或 prompt/toolset 导致的
`ModuleNotFoundError`/`ImportError`/`command not found`/超时等计入**任务失败率**，
不判环境无效；只有两臂共有的基础设施失败（镜像缺依赖、API 429、宿主超时）才
`invalid`。时间统计必须注明“全尝试”或“仅成功”，并同时给成功率，避免幸存者偏差。

报告要列 `ok/fail/timeout` 数量和被排除的 case；只比工具名 multiset 抓不到
“少干活所以更快”。

### 3.2 缓存键

解析缓存/索引的键必须含：路径 + 大小 + mtime(+inode) + 参数 + `CACHE_VERSION`；
只读输入、原子写、可失效。`mtime=0`（flatten/导出）时用内容哈希兜底；大文件
不要整读缓存，用流式/分块或构建期 hash sidecar。换 parser/代码要递增
`CACHE_VERSION`，否则会读到旧结果。

## 4. 固定成本

- 显式 sleep/超时、固定次数失败转换、环境网络/索引等待，按臂记录并单列。
- 报告同时给三种口径：
  1. 原始合计；
  2. 排除固定成本用例；
  3. 扣除固定项后的真实工作：`sum(mean_case) - sum(fixed_case_arm)`。
- 固定项要能追溯到 `timings.csv` 的 `cmd_id`/`ordinal`/source；不能凭感觉扣。

## 5. 同批次 A/B

- **配对模式（唯一可报精确 Δ%/配对 t）**：同批次、同 host、两侧同 n；
  推荐 10 轮丢首轮 n=9；臂顺序逐轮反转；同轮号配对差值。
- **历史基线模式（n=2/3）**：只作方向性；不报配对 t，统计用 Welch 非配对；
  Δ% 标“跨批次，仅供参考”。
- **全局参数 A/B**：宿主/模板/对齐等矩阵全局变更只能两批/两阶段；
  不能在同一矩阵按 arm 交错；跨批只作方向性。
- **batch/日期**：记录 `batch`/`ts`；不同 batch 或日期不重叠的配对拒绝 t/p。
- **partial/子集**：不进入均值；summary 计数必须自洽。
- **Δ% 定义**：`Δ% = (arm_mean - baseline_mean) / baseline_mean × 100`，
  **负数=更快**；先算每个 rep 的总时间，再对 rep 求均值，不要混用 per-case 均值之和。
  重尾延迟给 P50/P90/P99/max（至少 P90），不能只给 mean/sd。
- **变量隔离**：镜像 A/B **只改镜像**；Agent 代码/模型/prompt/toolset/输入/`AGENTS.md`
  固定。`AGENTS.md` 的写法引导是另一个变量，必须单独评估，不能与镜像 A/B 混在同一矩阵。
- **按 `image_kind` 分基线**：
  - `original`：基线必须是原始 Agent 镜像；回放镜像/回放产物不能作为 arm；不要把
    历史回放数字当成本次基线；镜像里出现业务脚本/缓存/产物时，先判定为污染并剔除。
  - `replay`：基线是对应回放镜像；可以包含业务代码/脚本/缓存；不能冒充生产基线。
  - `original`/`replay` 的数字不能混算；报告必须带 `image_kind`。

### 5.1 两级统计（agent 用例）

全量 suite 的 n=9 可能数小时，且 suite total 被大用例主导；改为两级：

1. **筛查级（n=2/3）**：全量用例跑 2–3 轮，按 per-case `command_total_s` 比较；
   波动 >30% 或 top-share 用例进入确认级。n=2 只标方向性。
2. **确认级（n≥5–9）**：只对候选收益/回归用例补样本；用 per-case 配对差值 +
   median/P90/max。suite total 只作总体参考。

报告必须同时给：**per-case 配对 Δ%**（每 case 一行，标 n/median/P90）、
**suite 聚合**（注明被哪些 case 主导）、**回归清单**（任何 case 变慢都列出，
即使 suite total 下降）。suite Δ% 要能由 per-case 数据复算。

### 5.2 实现级 / prompt / toolset A/B

当要评估 `AGENTS.md` 的规范引导效果或 Agent 侧写法优化时，使用独立模式，
不能与镜像 A/B 混算：

- **mode=implementation**：固定镜像、模型、prompt、工具定义、输入数据；允许生成
  代码/命令/参数不同（workload 本来就变）。
- **mode=prompt / mode=toolset**：固定镜像、模型、输入；prompt/工具定义是处理变量；
  必须记录 `prompt_sha`/`toolset_sha` 与 `generated_code_sha`，比较成功率、命令数/
  失败数/重试数、median/P90。
- **mode=tool / mode=scaffold**：固定镜像/模型/prompt/输入；工具实现或 agent
  scaffold 是处理变量；记录 `tool_sha`/`scaffold_sha`/`generated_code_sha`，比较
  成功率、命令数/失败数/重试数。tool 代码进镜像时归 `mode=image`。
- **统计**：每臂独立跑 N 次（筛查 N=3，确认 N=5–9）；按任务配对或
  Welch/bootstrap，不要按“同一命令签名”配对；比较任务成功率、产物一致性、
  `e2e`/`command_total_s` 的 median/P90、命令数/失败数/重试数。
- 时间统计必须注明“全尝试”还是“仅成功”，并同时给成功率；不能只报成功样本。
- 报告标 `mode=implementation`/`prompt`/`toolset`/`tool`/`scaffold`；镜像 A/B 标
  `mode=image`；不同 mode 的数字不混算。

## 6. 配置指纹与复用

- `config_hash` 至少覆盖七组，并显式包含 `mode` + `image_kind=original|replay`：
  - **镜像**：`image_kind`、`image_digest`、基础镜像、解释器/包、站点 pyc、
    镜像内是否含回放产物；
  - **Agent**：`agent_sha`/`agent_version`、入口命令、Agent 依赖清单；
  - **用例**：命令/参数、`case_manifest_sha`、`replay_script_sha`、mock 版本；
  - **模型**：`model_id`/`model_version`、`temperature/seed`（prompt 单独处理）；
  - **容器**：CPU/内存 quota、cpuset、storage driver/runtime、bind mount 类型/路径；
  - **宿主**：`uname`/CPU/BIOS、NUMA、THP、`scaling_governor`/`no_turbo`；
  - **运行策略**：`cache_drop`、`container_recreated`、timeout/cooldown、
    `framework_sha`（agent 框架）、`guest_interp_sha`。
- `batch`/`ts` **单独记录**，不放进 `config_hash`；否则同一配置换批次会得到不同
  配置哈希，无法复用。
- **mode=image**：上述字段任一变化使旧样本失效（改 `batch` 或 `--force`）；
  `image_kind=original` 与 `image_kind=replay` 的样本不能互相复用。
- **mode=implementation**：`config_hash` 只覆盖固定因素（镜像/模型/prompt/工具/
  输入/宿主）；`generated_code_sha` 按 rep 记录为**处理变量**，不触发旧样本失效。
- **mode=prompt/toolset**：`config_hash` 固定镜像/模型/输入/宿主；`prompt_sha`/
  `toolset_sha` 是处理变量，**不进 `config_hash`**，按 arm/rep 记录；同时按 rep
  记录 `generated_code_sha`。
- `mode=image`/`mode=implementation` 下，prompt/toolset 是固定因素，才把
  `prompt_sha`/`toolset_sha` 放进 `config_hash`。

### 6.1 运行前受控清单

镜像 A/B 中 host/guest 参数固定并记录，不随 arm 变化；只作为背景：

```sh
lscpu | grep -E 'Model name|CPU\(s\)|Thread|Core|Socket|NUMA'
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null
cat /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null
numactl -H
# 容器（Docker 示例；按实际 runtime 替换）
docker inspect --format '{{.HostConfig.NanoCpus}} {{.HostConfig.CpusetCpus}} {{.HostConfig.Memory}}' "$CID"
ps -eo pid,pcpu,comm --sort=-pcpu | head
```

要求：串行跑、记录 co-tenancy/邻居负载；必要时绑 NUMA0；记录外网/CDN/代理和
后台任务；同一实验所有臂的 governor/turbo/容器 quota 一致。

## 7. 工件与报告

- 每样本保留：`r<rep>.json`、`r<rep>.run.log`、`r<rep>.sandbox.log`（工件名按
  harness 替换）；`timings.csv` 保留 `schema_version/case/rep/pass/cmd_id/ordinal/
  tool/command/status/start/end/elapsed`（status 若有）。最小保留每样本
  config/status/verified + 逐命令 timings，缺失即不进入均值。
- 报告符号：`†`=未验证样本，`d`=丢弃首轮，`!`=INCOMPLETE/固定项不完整，
  `跨批(...)`=仅方向性，`混合批(...)`=某臂混多个 batch。
- 报告**始终**包含：`image_kind`（`original`/`replay`；非 image 模式标 N/A）、模式
  （`image`/`implementation`/`prompt`/`toolset`/`tool`/`scaffold`）、基线类型、`cache_mode`、n、
  per-case Δ%（负数=更快，标 n/median/P90）、suite 聚合（注明主导 case）、
  回归清单、ok/fail/timeout、`e2e_s`、`sandbox_total_s`、
  `sandbox_total_ex_create_s`、`command_total_s`、`makespan_s`（并行）、
  `create_s`/`container_recreated`（fresh_container）、
  `exec_overhead_s`/`entry_s`（或 N/A）、固定成本、对齐/生效证据、限制、工件路径。
- **若有 LLM**，另加 `llm_s` 与 `framework_overhead_s`（串行）或
  `framework_plus_overlap_s`（并行）。四者是分解关系，framework 为 residual：
  串行 `e2e_s = llm_s + command_total_s + framework_overhead_s`；
  并行 `e2e_s = llm_s + makespan_s + framework_plus_overlap_s`；另给独立 residual 检查。
  `sandbox_total_s` 单独列，不参与该等式。
- `mode=implementation` 另加成功率与 `generated_code_sha`（每 rep 或 code manifest）。
- **轨迹校验按模式**：
  - `mode=image`：比较工具调用名 multiset、逐命令退出码、重试、最终答案；
    轨迹不一致或命中 §3.1 环境失败的 case 单列 invalid/regression 并说明原因，
    不要静默从均值丢弃。`image_kind=replay` 另记录业务代码/脚本版本与生命周期。
  - `mode=implementation`：轨迹允许不同；比较任务成功率、产物一致性、命令数/
    失败数/重试数、`e2e`/`command_total_s` 的 median/P90；生成代码错误计入失败率。
  - `mode=prompt/toolset`：每臂记录 `prompt_sha`/`toolset_sha`/`generated_code_sha`；
    轨迹允许不同，比较成功率、命令数/失败数/重试数与 median/P90；不与 image 混算。
- **按 `image_kind` 专项**：
  - `original`：报告写明镜像内是否含回放业务代码/脚本/缓存/benchmark 数据；若有，
    先剔除或标注污染，不能把它当成生产基线或收益来源。
  - `replay`：报告业务代码/脚本/缓存的来源/版本/生成方式，以及生命周期/并发/失败
    回退；不能把它冒充成生产原始镜像的收益。
- 具体数字/路径只作为示例；新 workload 必须重新做同批次 A/B。

