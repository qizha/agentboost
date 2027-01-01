# AgentBoost 可插拔套件

把仓库根目录加入调用方的 Python 模块搜索路径，使用 Python 3.9 及以上版本。工具执行、环境管理、输入校验和结果判分留在原 Harness。每次任务独立选择模块，不安装全局钩子，不修改环境变量。

```python
import agentboost

baseline = agentboost.load()
commands = agentboost.load(modules=["parallel"])
writer = agentboost.load(modules=["skill", "guidance"])
offline = agentboost.load(modules=["image", "triage"])
```

| 模块 | 调用入口 | 使用时机 |
|---|---|---|
| `first_run` | `suite.inspect_inputs(**manifest)` | 接收任务时按文件类型、数量、大小与顺序要求给出建议 |
| `adaptive` | `suite.run_batches(items, run_one, ...)` | 根据本次已完成的工作调整下一批独立调用的并行度 |
| `parallel` | `commands.dispatch(argv, run, ...)` | 工具下发前为核准的单线程命令添加原生并发参数 |
| `skill` | `writer.prompt()` | 真实录制时按需加入系统提示，提供鲲鹏多核执行规则 |
| `guidance` | `writer.prompt()` | 选取仓库 AGENTS.md 的文件处理和语义约束，两套同时启用时省去重复的并发指导 |
| `image` | `offline.references()` | 按相对路径取得构建指南、示例、平台调优、案例、运行和测量协议 |
| `triage` | `offline.triage(csv_path, top=3)` | 离线调用原版分析脚本，返回每例命令热点文本 |

`references()` 只列出本次启用模块的文件。可对各文件内容、加载入口和实际系统提示分别取 SHA-256 摘要，写入调用方的版本记录。调用 `prompt()` 只产生文本，调用方决定何时加入模型请求。固定命令实验只开关 `parallel`，保留原始 Tape、指令与评分。

## 让执行器处理并行

新任务优先只开 `parallel` 和 `adaptive`。这两项不追加模型提示。结构化进程由执行器核对清单、程序摘要、工作量和并发许可，再从运行沙箱读取 CPU 配额、亲和性和可用内存。未获准、已有并发或不匹配的调用保留原样。启用 `skill` 并已绑定插件时，调用 `suite.prompt(managed=True)` 只取开头一段。单独启用的 `guidance` 仍追加仓库规则。输入特征可以由调用方记录，不必发给模型。

对于只读输入已固定的独立对照，调度器可以一次交付原命令列表。

```python
suite = agentboost.load(["parallel", "adaptive"])
results, events = suite.execute_plan(
    commands, invoke, immutable_snapshot=True, tools=reviewed_tools,
    max_workers=worker_limit, worker_bytes=per_read_bytes, reserve_bytes=reserve_bytes,
)
```

`invoke(ordinal, text)` 负责在原工作目录以原身份启动命令、分别收集输出、检查超时及退出码。列表中的 `None` 标记必须按原序执行的步骤。分组只覆盖相邻、独立、读取固定输入的检查。只有已核准的 Python 字面量脚本才尝试改写，支持 ZIP 图像按帧转换后按序写入和分文件词频统计后按序合并。保留父命令、派生摘要与各批并发记录。普通 Shell、实时模型轮次、精确回放分别走原路径。

## 从新任务开始

以按门店分别汇总 CSV，再按原清单顺序交付为例。调用方提供原始文件清单和输出约束，文件项含 `path` 和可选的 `bytes`。元数据只产生建议，调用方核实每份数据可以独立计算、没有共享写入，才启用分批执行。

```python
suite = agentboost.load(["first_run", "image", "parallel", "adaptive"])
manifest = dict(files=files, ordered=True, outputs=["monthly.csv"])
facts = suite.inspect_inputs(**manifest)
hints = suite.prompt(inputs=manifest)
image, reason = suite.select_image(base, candidates, packages=required_packages)
rows, waves = suite.run_batches(
    files, run_one, max_workers=4, worker_bytes=96 << 20,
    reserve_bytes=384 << 20, units=lambda f: f["bytes"],
)
```

样例的内存和并发预算由调用方提供。镜像根据所需包、父镜像摘要、解释器、架构与源码等选择已验证的预编译版本。没有匹配项时保留基线。镜像构建在任务外进行。

`run_one` 执行一个独立工作单元并处理超时与校验，结果按输入顺序返回。首批最多两路，每批刷新资源余量。相近工作量在同一并行度下累计满 50 毫秒后可尝试翻倍，吞吐提升不足 5% 时退回试探前的并行度。观察到内存压力达到 1%、I/O 压力达到 10% 或 CPU 限流时间达到 20% 时，下批减半，暂缓两批扩容。阈值属于当前调度策略，用于控制并行度。压力计数器可缺省。出错时等待已启动的同批工作结束并向调用方抛出异常。

单条命令可用 `suite.dispatch_process(argv, run, tools=inventory, guest=query_guest)`。清单以绝对路径为键，包含 `kind`、`version`、`sha256`、`default_parallelism`、`max_workers`、`worker_bytes` 和 `reserve_bytes`。目前支持有限语法的 sysbench 1.0.x 定量 CPU 作业、xz 5.2.x / 5.4.x 及 zstd 1.5.x 压缩。压缩还需调用方明确设置 `allow_equivalent_output=True`，并按解压后内容验收。可用 `unit_bytes` 设置估算每路工作量的字节数。不得把任务或模型填写的内容直接作为授权清单。

## 只执行一次

以下片段演示如何接入已审核的任务。调用方独立验证沙箱镜像、可执行文件路径和版本、输入及工作目录。参数批准清单来自审定的实验配置。不可用模型生成的参数自行批准同一次请求。

```python
def send_tool(argv, run, approved, query_guest):
    policy = {
        "tool": approved["argv"][0],
        "option": approved["option"],
        "shared_total": approved["shared_total"],
        "default_parallelism": approved["default_parallelism"],
        "max_workers": approved["max_workers"],
        "work_units": approved["work_units"],
        "worker_bytes": approved["worker_bytes"],
        "reserve_bytes": approved["reserve_bytes"],
    }
    return commands.dispatch(
        argv, run, approved_argv=approved["argv"], insert_at=approved["insert_at"],
        policy=policy, guest=query_guest, allow_parallel=approved["allow_parallel"],
    )
```

- `run` 是现有执行函数，对结构化参数接收元组。返回值为 `(原执行结果, 回执)`。原命令执行出现错误时由调用方处理，不会再次执行。
- 参数中已有指定并发数、默认多线程、自动选核、总工作量不固定、未获准或整段 shell 时，命令原样交给调用方，跳过资源探测。禁止把 shell 文本切词后强行改写。
- 仅对默认 `single` 且总量由线程共享的程序启用。支持 `--threads=N`、`--workers=N`、`-jN`、`-TN`、`-PN`。位置索引从 0 起，1 表示紧随可执行文件。
- `query_guest` 在实际沙箱中执行 `python3 agentboost/probe.py --self`，将标准输出解析成字典。工作进程有独立限制时传入其 PID 和启动时钟刻度。调用方负责为探测设置超时。探针只读，返回 CPU 亲和性、可见 cgroup 各级 CPU 配额和剩余内存。
- 核数取亲和性、CPU 配额整核数、工具上限、独立单元数和内存可容纳线程数的最小值。内存上限按剩余字节减去 `reserve_bytes` 后除以同类任务实测的 `worker_bytes` 向下取整。证据缺失或上限低于两线程时不调整。
- 回执含命令调整前后的摘要、原因、目标线程数、各项上限和决策纳秒数。并行是否真正生效还需核对运行时线程、CPU 核秒、耗时和正确性。

## 云端检查与回退

在测试环境的仓库根目录执行下列两条命令。第一条验证模块，第二条验证上游测量协议并运行原版分析自检。

```sh
python3 -B -m unittest discover -s tests -v
sh skills/sandbox-runtime-perf-tenant-image/references/check-sync.sh
```

移除相应模块名即可在下一次调用停用。若需完全消除分发耗时，使用原执行器直接调用。镜像调整独立构建，回退时切回记录的基线镜像摘要。离线分析只输入脱敏计时表，保留失败与重试记录。上游分组按命令累计时间，跨命令重叠、间隙与独立判分应由测评方单独计算。

## 构建阶段

通过 `offline.references()["agentboost/image.py"]` 取得独立构建脚本。镜像构建服务使用目标解释器显式运行它，传入已审核包名和 `base` 或 `pyc`。前者盘点已加载模块，后者只补编译缺失或失效的字节码。该操作写入镜像的 `/etc/sandbox-runtime/perf.json`。导入套件、开启 `image` 或调用 `references()` 都不会自动执行构建。

`tests/test_parallel_command.py` 使用固定 257 项和实际独立进程核验单路与双路结果完全一致，也检查了下发次数、顺序和进程数。该测试的资源限制是测试夹具，不能用于判断目标机器性能。

## 陌生程序的并行参数发现和等量验证

在无外部副作用、可重复的独立实验副本中调用 `agentboost.discovery.qualify`。在线 Bash 工作进程只应用已有规则。选择 `parallel` 即可，关闭 Skill 时无需给模型发送新提示。程序未登记或命令不一致时保留原命令。

```python
from agentboost.discovery import qualify, inventory

# 以下值由可信评测器提供。executor 与 scorer 属于调用方。
rule, audit = qualify(
    argv, cwd=workdir, sha256=executable_digest, scope_sha256=snapshot_digest,
    items=expected_ids, budget=budget, guest=sample_guest,
    help_reader=executor.read_help, evaluate=scorer.evaluate_in_clean_copy,
    isolated=True, cache=private_cache,
)
tools = inventory(argv, rule, scope_sha256=current_snapshot_digest)
# 新录制时把 tools 和 verified_scope=current_snapshot_digest 交给 ARIES bridge.prepare_task。
```

- `argv` 使用程序绝对路径和字面参数。程序帮助来自程序自身或隔离的解释器入口。帮助读取器只运行可信程序，设置时间、输出和环境边界。解析器只接受常见的并发计数参数，不执行帮助文本。显式并发、复杂 Shell、含义不明的选项保留原样。
- `budget` 包含 max_workers、worker_bytes、reserve_bytes。只允许已验证的并行度。实际执行前重新探测可调度 CPU、配额和内存。可见核数与持续额度不同的环境仍按较低值处理。
- 评测器每次恢复相同输入，等待整个进程组退出，返回 `Trial`。完成清单保留重复项。验收器独立校验输出与原评分，按原交付约定产生结果摘要。每个程序分别比较原版、候选、候选、原版，检查结果一致、实际多核及两组至少 5% 的耗时收益。该阈值仅用于本次筛选。
- 快照摘要应覆盖输入、依赖、镜像、启动脚本背后的可执行文件、环境和判分器。由可信启动器独立生成并校验。在线不接受模型提供的授权或摘要，工作目录内不放授权信息。缓存使用调用方私有映射，`cache_only=True` 在未命中时也不会触发帮助或试跑。可序列化已通过的规则，按同一摘要重新绑定。工作进程不承担跨任务持久化。
- 只对可证明等量的副本执行多轮验证。真实业务首次未命中不重试，不阻塞等待实验。原版与新命令分别留档，精确回放不重做优化。未测过的并行度不直接用于正式任务。

### 减少 Agent 重复检查

新录制可在 `parallel` 之外单独启用 `verified_setup`。把同一次校验的程序清单、当前输入快照摘要、原命令参数列表和用户原题传给启动器。

```python
selected, env, trace = bridge.prepare_task(
    root, modules=["parallel", "verified_setup"], inputs=inputs, baseline=image,
    destination=bundle_dir, tools=tools, verified_scope=current_snapshot_digest,
    verified_argv=argv, public_task=instruction,
)
```

命中时，模型在第一次决策前收到简短提示，直接使用题目已提供、验证通过的程序，保留必要的准备和验收。题目明确要求查帮助或执行出错时仍可检查。提示由插件在本地生成，不触发额外模型请求。可从 `trace["setup_hint_bytes"]` 核对实际增加的字节数，并对照录制中的首个系统消息和后续工具调用。

程序路径未在题目中公开、快照或命令不匹配时，提示为空。关闭 `verified_setup` 即可恢复原有行为。插件仍独立判断多核参数能否生效。

### 按已确认的步骤提供工具

对已经说明执行方式的任务，调用方可在 ARIES 外置录制时额外选择 `step_flow`。使用原始指令、同一份工具清单和输入摘要。调用方须在启动前核实指令中的步骤和顺序。无需开启 Skill 或增加模型请求。

```python
plan = suite.approved_steps(
    approved={"archive": "/job/input/archive.tgz", "output_dir": "/job/output",
              "task_sha256": input_instruction_sha256},
    task=original_task, tools=tools, scope=verified_scope,
    argv=verified_argv, script="/job/run.sh",
)
```

`archive` 和 `output_dir` 分别声明解包和统计文件数。原题没有要求的步骤应省略。省去 `script` 时，执行步骤使用原题直接给出的已验证程序和参数。上面的函数只生成计划，不运行命令。ARIES 入口为 `bridge.prepare_task` 的 `approved_steps` 参数。工具参数列表根据当前阶段缩小，原生调用成功且历史记录匹配后才进入下一步。执行失败后恢复完整工具，不自动重试。缺少适用证据的任务沿用原流程。

### R01-B 在脚本内部按名称启动程序

当入口是构建脚本、真正的命令由脚本按名称启动时，实验执行器可以单独加载 `path_wrapper`。下例只给已确认各目标独立的 `make all` 开启并行，工作量和验收由调用方固定。程序路径、版本、摘要、工作目录和资源预算均由启动器预先登记。

```python
suite = agentboost.load(["path_wrapper"])
rule = dict(kind="path_parallel", tool="make", version=make_version,
            sha256=make_digest, cwd=str(workdir), scope_sha256=approved_scope,
            immutable_inputs=True, approved_argv=["make", "all"], insert_at=1,
            option="-j", default_parallelism="single", shared_total=True,
            work_units=6, max_workers=4, worker_bytes=96 << 20, reserve_bytes=256 << 20)
with suite.wrap_environment(env, tools={make_path: rule}, verified_scope=current_scope) as (child, read):
    result = subprocess.run(["/bin/sh", "build.sh"], cwd=workdir, env=child)
    events = read()
```

- 在同一 Linux Guest 的非特权前台任务内使用。只给该子进程设置临时 PATH，等所有子任务结束再退出作用域。脚本自行重设 PATH 时，在它实际准备子进程环境的位置接入。调用方应保证输入、工具和规则可信，运行期间保持不变。
- 包装器在真实启动点核对工作目录、程序摘要、整组参数和来宾系统的 CPU 与内存上限。只有登记过的等量工作才有资格并行。已有并发选项或继承了 make 调度参数时沿用原值。启动真实程序前恢复搜索路径，子 make 共享上级并发额度。
- 指定绝对路径或相对路径时，系统跳过按名称查找。Bash 优化可单独处理已确认的路径命令。精确回放、后台驻留任务、不可执行的临时目录和未受控的脚本不启用本模块。记录一次启动决策并不能证明真的跑满多核，需另核调度数据和输出。

#### 让脚本使用新程序已验证的并行选项

首次接触某个程序时，先由实验执行器在独立副本上运行前文的 `discovery.qualify`。该步骤读取帮助中的并发选项，交替对比两次原命令和两次候选命令，核对完成项、结果、实际用核与耗时。通过后，按任务授权将同一份证据用于脚本内部的按名称调用。调用者无需再填写线程选项或线程数。

```python
from agentboost.discovery import inventory

# qualified_argv 使用校验时的绝对路径，脚本仍按名称启动同一程序。
tools = inventory(qualified_argv, rule, scope_sha256=current_scope)
for entry in tools.values():
    entry.update(path_wrapper=True, version=verified_version)
suite = agentboost.load(["path_wrapper"])
with suite.wrap_environment(env, tools=tools, verified_scope=current_scope) as (child, read):
    result = subprocess.run(["/bin/sh", "build.sh"], cwd=workdir, env=child)
    events = read()
```

程序启动时，包装器把名称解析为原真实路径，复用已验证的完整参数、工作目录、程序摘要和并发数。只有经过验证的那组参数且资源充足才会应用改写。脚本指定其他输入、显式改变并发、目标程序变更或可用资源低于验证条件时继续执行原参数。没有有效证据时，任务照常运行。启动包装器本身不调用模型、不在线试跑。

启动器独占控制组限额读取权限时，可向 `wrap_environment` 传入 `capacity`，取值为本次启动前测得的 `affinity`、`quota_millis`、`memory_available_bytes` 字典或返回该字典的函数。包装器检查控制组是否相同，并按实际 CPU 亲和性收紧上限。不会把控制组文件描述符传给任务。

提供可信的 `capacity` 后，父进程按本次任务预先计算并发上限。普通字面参数命中时，子进程只加载轻量入口，核对规则文件、路径、参数、可执行文件摘要和当前资源限制，再启动原程序。验证过的并发数必须仍然可用。没有快照或轻量入口无法确认时，沿用完整判断流程。关闭 `path_wrapper` 可直接恢复原始启动方式。

比较启动开销时，`ready_ns - start_ns` 从隔离解释器开始执行入口脚本、加载包装器代码前计起，到生成启动收据前为止。`decision_ns` 是其中用于决策的时间。另测整个工具耗时，才能计入父进程准备、解释器启动、收据落盘和实际执行。

收据中的 `before_sha256` 和 `after_sha256` 按名称形式的完整参数列表计算，首项为程序名。结合 `pid`、`proof_sha256`、`scope_sha256` 和调度记录分别检查命令改写与真实并行。模型已显式加并发、Bash 直接改写绝对路径以及脚本通过 PATH 命中包装器，三者应分开统计。
