# 鲲鹏指令亲和与优化参考（通用，reference-only）

> 协议版本：**2026-12-22**（与 `../SKILL.md`/`measurement.md` 同步）。本文件是
> 参考，不是可调用 Skill；执行入口见本 Skill 的 `../SKILL.md`。
>
> 目标：在**镜像制作**和**Agent 运行时**两个阶段，按目标鲲鹏 CPU 的指令集/微架构/
> NUMA/缓存/库能力选择实现，而不是只写“通用 ARM”代码。
> **同步提示**：修改后与 `../SKILL.md`/`measurement.md` 做一致性检查（版本号、
> `image_kind`、`exec_overhead_s`/`entry_s`、`CACHE_VERSION`、`LD_PRELOAD` 口径）。

## 1. 先确认目标 CPU

```sh
lscpu                       # 型号、SMT、NUMA、缓存
cat /proc/cpuinfo | head -40
numactl -H                  # NUMA 节点/CPU/内存
getconf LEVEL1_DCACHE_LINESIZE
gcc -mcpu=native -dM -E - </dev/null | grep -E '__ARM_FEATURE_' | head -40
# 交叉编译时显式指定型号，并用编译器/objdump 验证
```

- **先看 CPU part + 特性宏，再看型号名**：同一“920”可能有不同 part/特性，不能
  用型号名二分。`lscpu` 的 Flags、`/proc/cpuinfo` 的 CPU part、以及
  `gcc -mcpu=native -dM` 才是编译/并行参数的依据。
- **Kunpeng 920 / TaiShan v110（part 0xd01 一类）**：ARMv8.2-A；NEON 128-bit；
  该 v110 配置**不支持 SVE**；L1D 64 KB/4-way、L2 512 KB/core（厂商资料/实测，
  引用前用 `lscpu` 核对）。
- **Kunpeng 920 7270Z（part 0xd02，implementer 0x48）**：实测 SMT2；`lscpu` Flags
  含 SVE/SVEI8MM 等；L2 约 1.25 MB/core、L3 约 56 MB/instance、4 NUMA（以实际
  `lscpu` 为准）。**不要按“920→tsv110、无 SVE”处理**，同机优先 `-mcpu=native`。
- **Kunpeng 950 / uarch_b（part 0xd03）**：SMT2；SVE 128/256；L3 约 23 MB/组；
  4 NUMA。`0xd03` 必须结合 implementer `0x48` 判断，不要与 ARM Cortex-A53 的
  `0xd03` 混淆。
- 不要假设“ARMv8 就是 NEON 128”或“有/无 SVE”；以 `lscpu`/特性宏/探针为准。

## 2. 编译器/构建（镜像制作阶段）

| 目标 | 建议 | 说明 |
|---|---|---|
| 920 v110（part 0xd01 一类） | `-O3 -mcpu=tsv110 -mtune=tsv110`（编译器支持时） | v110 调度/特性；交叉编译必须显式型号 |
| 920 7270Z（part 0xd02） | 目标机 `-mcpu=native`/厂商推荐型号 | 有 SVE/SMT2，**不要**套 tsv110 的“无 SVE”假设 |
| 950/uarch_b（part 0xd03） | 目标机 `-mcpu=native`/厂商推荐型号 | 不要拿 920 的 `-mcpu` 给 950 用 |
| LSE 原子 | `+lse`（或 `-mcpu=tsv110` 已包含） | 用 `__atomic`/`std::atomic`；不要手写 `ldxr/stxr` 自旋 |
| LL/SC fallback | `-moutline-atomics` | 仅兼容旧核/跨型号；它不是 LSE，需运行时分发 |
| LTO/PGO | `-flto -fuse-linker-plugin`；`-fprofile-generate/use` | PGO 训练数据必须匹配 workload；profile 不匹配可能退化 |
| 代码布局 | `-fno-semantic-interposition -fomit-frame-pointer`；`-fvisibility=hidden` 仅自有共享库 | 减少 PLT/符号开销；全局 hidden 会改变未标注符号可见性，需扩展 import/ABI 验证 |
| 数学 | `-fno-math-errno`；`-ffast-math` 仅在业务批准 | 改变 NaN/异常语义；必须输出比对 |
| 向量化 | 920 v110：NEON/自动向量化；7270Z/950：SVE/SVE2 | 920 v110 不要生成 SVE-only 二进制 |
| 多版本 | 运行时分发/多版本函数 | 同一镜像跨 920/950 时避免非法指令 |

验证：

```sh
BIN=/path/to/binary   # 共享构建时换成 ldd 找到的 libpython*.so
gcc ${CPU_FLAGS:--mcpu=native} -dM -E - </dev/null | grep -E '__ARM_FEATURE_(ATOMICS|FP16|SHA2|SVE)'
# LSE 原子是 ldadd/ldclr/ldeor/ldset/swp/cas；ldaxr/stlxr 是 LL/SC fallback
objdump -d "$BIN" | grep -E 'ldadd|ldclr|ldeor|ldset|swp|cas|fmla|prfm' | head
objdump -d "$BIN" | grep -E 'ldaxr|stlxr' | head   # 仅用于确认是否回退 LL/SC
readelf -A "$BIN" | head -40
```

`BIN` 是占位变量；直接复制时先赋实际路径，不要保留 `<binary>` 这类尖括号
（shell 会当输入重定向）。

共享构建（`--enable-shared`）时解释器主体在 `libpython*.so`，`objdump` 要对
`ldd` 找到的 `libpython` 做，而不是只看薄启动器 `bin/python3`。

## 3. 指令亲和（代码/库）

| 主题 | 鲲鹏做法 | 避免 |
|---|---|---|
| 原子/锁 | LSE `ldadd/ldclr/ldeor/ldset/swp/cas`/`__atomic`；减少共享写 | 手写 `ldxr/stxr` LL/SC 自旋、伪共享 |
| 向量 | 920 v110 NEON 128-bit；7270Z/950 SVE 128/256，`svcntw()` 运行时长度 | 920 v110 用 SVE intrinsic；硬编码 SVE 256 |
| 访存对齐 | 16B 对齐块；热数据 64B cacheline 对齐 | 跨 16B store forwarding、false sharing |
| L3 | 920 v110 单核工作集 <~4 MB；7270Z/950 按实际 L3/NUMA 调；共享数据隔离 | 多核共享大工作集触发 Shared >90c |
| 大页 | 2 MB/1 GB 大页；THP/mTHP 按负载 | 未对齐/碎片化的大页 |
| NUMA | 本地 node 分配/绑核；跨 SCCL 显式处理 | 跨 NUMA 频繁访问 |
| 预取 | 规则/流式访问用 `__builtin_prefetch`/PRFM；950 可利用硬件预取 | 过度预取、随机访问乱预取 |
| 分支 | 热路径紧凑；分支间距 >16B；减少间接分支 >256 目标 | 代码膨胀、ICache miss、虚函数密集 |
| FP | 920 v110 FP32 优先；FMA；减少活 FP 变量；ADD/MUL 交错 | FP64 密集、单端口 ADD/MUL 扎堆 |
| SMT | 绑定物理核；避免超订；`OMP_PROC_BIND`/`numactl` | 线程数 > 物理核、跨 NUMA 调度 |

## 4. 鲲鹏高性能库（按热点选，不要全量替换）

> 平台/版本/来源需核对；标“待核对”的库先在目标 aarch64 上验证编译、ABI 和输出，
> 不要仅凭名称选型。`SVML`/MKL `VML` 是 x86 库，不适用于鲲鹏。

| 类别 | 候选 | 适用/注意 |
|---|---|---|
| 分配器 | jemalloc、tcmalloc | 多线程 malloc/free；CANN/Ascend host 侧优先 tcmalloc；已链接则不重复注入 |
| 内存/字符串 | bisheng-stringlib、libmem | aarch64 memcpy/memset/memcmp/strlen 热点；预期 3–8% 热点路径（经验，需实测） |
| 压缩/校验 | ISA-L | 压缩/解压/CRC/纠删码；按输出/协议验证 |
| 加密 | OpenSSL、GMSSL、isa-l_crypto | 通用 TLS/国密/批量 AES/SHA；安全属性不可降 |
| JSON | sonic-cpp、RapidJSON | 高吞吐/低延迟解析；C++ 负载；sonic-cpp aarch64 支持**待核对** |
| 正则 | Hyperscan | 大规模规则/DPI；aarch64 编译支持**待核对**，不可假定可用 |
| 线性代数 | OpenBLAS、vectorBLAS | 稠密 BLAS；vectorBLAS 面向 SVE/SVE2（7270Z/950），v110 用 OpenBLAS/NEON |
| 数学 | ArmPL（若可用）、厂商数学库、Interp_Spline、autoGEMM | 数组超越函数/插值/小矩阵；SVML/VML 为 x86，不适用；按 ABI/精度验证 |
| DNN | oneDNN | CPU 推理卷积/GEMM；线程数绑定 |
| FFT | FFTW | 频谱/滤波；plan 复用 |
| 哈希 | xxhash | 哈希表/校验；输出一致 |
| KV | RocksDB-Kunpeng | 嵌入式 KV；版本/格式兼容 |
| 网络 | KTLS | 内核 TLS 卸载；内核/协议支持 |

> 库替换优先**构建期集成**；`LD_PRELOAD` 只作最后手段，必须验证加载身份、
> 符号冲突、ABI、输出一致和回滚。

## 5. 测量与验证

- 同批次 A/B；镜像重建要重建基线臂；PGO 训练/验证数据分离。
- `perf stat -e cycles,instructions,cache-misses,branch-misses` 看指令/缓存/分支；
  `perf record -g` 看 DSO/symbol；`objdump` 确认目标指令真的生成。
- 输出一致：文件名/内容 multiset、哈希、单元格、像素、PDF 文本、返回码。
- 目标机验证：`lscpu`/`numactl -H`/`getconf`/`gcc -dM -E - </dev/null`；不同 CPU 型号
  不要复用“-mcpu=native”产物。
- 回滚：旧镜像/旧库/旧 flags；回滚后 smoke。

## 6. 常见反模式

1. 在 920 v110 上生成/运行 SVE-only 二进制；或在 7270Z/950 上硬编码 SVE 256。
2. 构建机 `-mcpu=native` 后部署到不同型号；非法指令或调度不匹配。
3. 手写 `ldxr/stxr` 自旋替代 LSE 原子；高竞争下更慢。
4. 热数据跨 16B/64B 边界、false sharing；L3 Shared 模式。
5. 只做微基准 PGO；业务 workload 退化。
6. 全量 `LD_PRELOAD` 替换库；符号冲突/难回滚。
7. 大页未对齐/未预热；NUMA 跨节点。
8. 关闭安全缓解/校验换性能；需明确批准。

