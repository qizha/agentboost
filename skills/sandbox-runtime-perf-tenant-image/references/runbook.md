# 新 Agent 用例接入 Runbook（原始/回放镜像）

1. **判定 `image_kind`**：生产原始镜像 = `original`；含回放业务代码/脚本/缓存 =
   `replay`。两类基线、数字、报告不能混算。
2. **固定变量**：`image_kind`、镜像 digest、Agent 版本/commit、模型、prompt、
   toolset、输入/mock、`AGENTS.md`、宿主/容器参数；只把镜像作为处理变量。
3. **确认镜像类型**：
   - `original`：只应有 Agent 运行时 + 基础软件包；发现回放业务代码/脚本/缓存/
     benchmark 数据先报告并剔除，不要把它们当成基线。
   - `replay`：可以包含业务代码/脚本/缓存；记录来源/版本/生成方式，并标 `replay`。
4. **跑基线**：`original` 用原始 Agent 镜像；`replay` 用对应回放镜像。用
   `references/timings-export.md` 从 harness 导出 `timings.csv`；记录
   `command_total_s`、`e2e_s`/`llm_s`（若有）、`exec_overhead_s`/`entry_s`、
   ok/fail/timeout。`start`/`end` 默认秒；ms 用 `start_ms`/`end_ms` 或
   `--start-end-unit ms`。
5. **分诊**：用 `references/triage.py` 按 command/阶段求和算占比；工具时间占
   `e2e_s` <10% 不优先做镜像优化；单命令 <5% 跳过；固定 sleep/staging/LLM 单列。
   看 top 是启动/import、库热点、基础工具、还是业务代码。多 case 默认按 case
   输出，`--global` 加全局汇总，`--timings PATH` 指定文件，`--e2e CASE=SECONDS`
   给 per-case e2e；`--start-end-unit ms` 处理 ms 的 start/end。
6. **选层**：
   - 解释器/基础库/基础工具/Agent 自身代码/配置/布局 → 本 Skill（两类镜像）；
   - 原始镜像里运行时生成的业务代码 → 沙箱内 `AGENTS.md`（Agent 代码层）；
   - 回放镜像的业务代码/脚本 → 本 Skill §5.8（可选，标 `replay`）+ `AGENTS.md`；
   - 宿主/guest 内核/THP/HZ/create/restore/boot → **不在本套范围**；当前仓库
     没有对应 host/runtime skill，需要单独提供。
7. **单变量改动**：一次只改一个包/库/flag/配置；记录基线证据（`-VV`/`CONFIG_ARGS`/
   `ldd`/包版本/文件数）。
8. **A/B**：重建基线臂；`original` 用原始 Agent 镜像、`replay` 用对应回放镜像；
   冻结 harness/mock/输入/`AGENTS.md`；筛查 n=2/3，确认 n≥5–9；per-case Δ%
   （负数=更快）+ 回归清单；不要把 original/replay 混算，也不要拿历史回放数字直接比。
9. **多用例组合**（多个用例合并进一个镜像；清单以 `SKILL.md` §8.1 为准）：
   - 全局项（解释器/基础库/pyc/镜像布局/locale/线程/GC）必须**所有用例**都过回归门禁；
   - 用例层（业务脚本/缓存/mock/参考产物）只留在 replay，不晋升到 original；
   - PGO 只能选一个训练集时，做代表性采样；库/函数级可多版本运行时分发，
     **CPython 解释器本体**通常多构建/多镜像；库版本冲突回退到 `as-shipped`；
   - 每用例一行 per-case Δ%，任何用例回归超阈值就拒绝合并；suite total 只作参考；
   - 组合后记录镜像清单、`config_hash`、每用例回归证据、回滚方式。
10. **replay→original 晋升**：
    - 从 replay 提取可复用优化（基础能力/Agent 自身代码/配置/布局）；业务脚本/
      缓存/mock/参考产物不晋升；
    - 在 original 重建基线臂 → 同批次 A/B → 通过后才写生产镜像；
    - 记录 `image_kind=original` 的证据，不能直接引用 replay 数字。
11. **验证/回滚/报告**：ABI/输出/启动/大小/安全/回滚；`replay` 另加业务代码/脚本
    输出、生命周期/并发/失败回退；报告写清 `image_kind`、基线类型、n、`cache_mode`、
    固定成本、`exec_overhead_s`/`entry_s`、镜像内是否含回放产物。
12. **Golden 回归套件**：`original`/`replay` 各一套；固定输入 → 记录文件名/内容哈希/
    单元格/像素/返回码；每次改镜像后重跑；只有预期变更才更新 golden。归一化/容差/
    存储根见 `SKILL.md` §7.1。

