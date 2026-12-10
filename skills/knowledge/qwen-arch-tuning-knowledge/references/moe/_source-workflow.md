---
name: qwen-moe-optimization
description: >
  Qwen3.8-Flash-Next 类 MoE 模型在 Ascend NPU 上的性能优化流程。
  覆盖模型分析、Prefill/Decode 基线、MoE 通信/路由/专家/融合瓶颈定位、
  单一主优化方法选择、算子开发、精度验证和性能对比。
---

# qwen-moe-optimization

> 面向 Qwen3.8-Flash-Next 类 MoE 模型的 Ascend NPU 性能优化 Skill。  
> 依据 `qwen38_optimization_worklog.md` 提炼，默认参考平台为 Ascend 910C，适配
> vLLM/vllm-ascend、TP/EP/DP、Prefill/Decode 和 BF16/W8A8 场景。

## 1. 技能目标

本 Skill 用于把一次 MoE 性能问题转化为可复现、可验证、可回退的单项优化闭环：

```text
模型与运行形态分析
  → 固定基线
  → MoE 瓶颈定位
  → 按优先级选择一个主优化方法
  → 设计与实现
  → 精度/功能验证
  → 同口径性能对比
  → 记录结论、风险与下一轮候选
```

**强制约束：**

1. 瓶颈定位前不修改代码。
2. 每轮只选择一个 `PRIMARY_METHOD`，不得同时叠加多个主优化。
3. 没有源码、profile 或 A/B 证据的结论必须标记为“待验证”。
4. 优先优化暴露在墙钟关键路径上的工作；仅降低 kernel 累计而不降低墙钟的改动不能直接判定为收益。
5. 所有优化必须保留适用条件、回退路径和精度风险。

## 2. 输入要求

### 2.1 最小输入

| 输入 | 必须内容 |
|---|---|
| 模型 | 模型目录、模型实现分支、Qwen 版本 |
| 软件 | vLLM/vllm-ascend、PyTorch、TorchNPU、CANN 版本 |
| 硬件 | SoC、卡数、TP/EP/DP、P/D 部署形态 |
| 数据类型 | 激活、权重、量化类型、scale 类型 |
| 工作负载 | Prefill/Decode、输入/输出 token、batch、并发、MTP K |
| 运行配置 | 所有 `VLLM_*`、MoE 通信、shared expert、graph 和 quant 开关 |
| 证据 | baseline、kernel_details、op_statistic、step_trace、日志 |
| 目标 | TTFT、TPOT、吞吐、显存或单算子时延目标 |

缺失项不得猜测。应输出 `UNKNOWN`，并在进入实现前补齐。

### 2.2 推荐目录

```text
qwen-moe-optimization/
├── SKILL.md
└── references/
    ├── 00-moe-optimization-catalog.md
    ├── 01-moe-communication.md
    ├── 02-shared-expert-overlap.md
    ├── 03-sharded-router-topk.md
    ├── 04-moe-edge-fusion.md
    ├── 05-cloud-moe-fusion.md
    ├── 06-moe-gating-fastpath.md
    ├── 07-moe-join-and-pointwise.md
    ├── 08-redknot-sparse-ffn.md
    ├── 09-moe-gemm-roofline.md
    ├── 10-build-and-reproducibility.md
    ├── 11-moe-validation-and-comparison.md
    └── 12-hc-mix-small-token.md
```

## 3. 阶段一：MoE 模型分析

### 3.1 建立调用链

至少定位以下链路和每个节点的输入输出：

```text
hidden states
  → TP/SP 边界
  → router / top-k
  → dispatch（MC2 / All2All / AG）
  → init routing / token permutation
  → routed expert GEMM（gate_up → SwiGLU → down）
  → token unpermute / combine
  → shared expert
  → routed + shared join
  → 下游 HC/GDN/attention
```

Prefill 和 Decode 必须分开画图。Decode 的 `T` 可能只有 1～4，不能直接复用
Prefill 的大矩阵或大 token 融合策略。

### 3.2 必查的实现信息

```bash
rg -n "MoECommType|fused_experts|MoeGatingTopK|TokenDispatcher|shared_expert" .
rg -n "CloudMoeFusion|MoeDistributeDispatchV2|MoeDistributeCombineV2" .
rg -n "ALLGATHERREDUCESCATTER|HC_SP|ROUTER_AGMM|multistream_overlap" .
rg -n "W8A8|weight_nz_mode|GroupedMatmul|MoeInitRouting|token_unpermute" .
```

输出一张 MoE 结构表：

| 字段 | 示例 |
|---|---|
| 阶段 | Prefill / Decode |
| token 数 `T` | 11640 / 1+3 |
| TP/EP/DP | TP8/EP8/DP1 |
| top-k / expert 数 | 10 / 512 |
| 通信方案 | MC2、All2All、AG+RS |
| router 行数 | 全量 / SP shard |
| 专家 dtype | BF16、W8A8 |
| shared expert | 复制 / TP 切分 |
| 关键 kernel | 名称、次数、耗时、stream |
| 开关与门控 | 实际环境值及源码默认值 |

### 3.3 先确认实际生效状态

代码中存在不代表 profile 中生效。必须同时检查：

1. 环境变量实际值；
2. kernel 名称和调用次数；
3. shape、dtype、stream；
4. 是否命中 fallback；
5. P/D 两端是否要求同开同关。

Worklog 已发现仓库脚本与 profile 的开关可能不一致。应从 profile 反推生效开关，
并记录“配置文件值”和“运行时值”两列。

## 4. 阶段二：建立性能基线

### 4.1 固定实验合同

每次 A/B 必须固定：

```text
模型权重、代码 commit、镜像、SoC、卡数、TP/EP/DP、
P/D 形态、输入长度、输出长度、batch、并发、dtype、量化、
MTP K、随机种子、warmup、正式次数、环境变量、编译方式。
```

推荐沿用 Worklog 的口径：

| 阶段 | 主指标 | 推荐统计 |
|---|---|---|
| Prefill | 计算、AICPU 壳、HCCL、AIV、TTFT | 4 个 forward，按 `/fw` |
| Decode | 步墙钟 | 至少 33 个 step；相邻 `sample_recovered_tokens_kernel` 间隔中位数 |
| 单算子 | kernel wall time | 调用次数、shape 变体、stream |
| 客户端 | TTFT、TPOT、吞吐 | p50、平均值、必要时 TP99 |

### 4.2 必采指标

- `op_statistic.csv`、`kernel_details.csv`、`step_trace`；
- kernel 名称、调用次数、平均耗时、stream；
- HCCL/AICPU 通信及暴露时间；
- AIC/MTE2/Vector 利用率、MBU/MFU、Block Num；
- 路由 token 数、expert count、top-k；
- shared expert 与 routed expert 的时间窗口；
- MTP acceptance（如果启用 speculative decode）。

**口径警告：** Worklog 中 1118 的 `rows3` 是每个 kernel 只保留最大变体，
1125 的 `op_statistic` 是全变体合计。两者不能直接做精确 delta，只能判断方向；
精确比较必须用同一聚合脚本重跑两侧。

## 5. 阶段三：MoE 瓶颈定位

### 5.1 分类规则

| 现象 | 证据 | 瓶颈类别 |
|---|---|---|
| 通信时间暴露、重叠率低 | HCCL/AICPU 大、`Communication(Not Overlapped)` 大 | 通信/调度 |
| router 在全量 token 上执行 | router 行数远大于 SP shard | 路由计算 |
| Decode 许多 1-token 小 kernel | block 小、pipe 低、kernel 数多 | launch/延迟 |
| shared expert 落在关键路径 | 独立 stream 但没有填入通信窗口 | 跨流重叠 |
| Grouped GEMM 达成率高 | MBU/MFU 接近上限 | 已饱和，不应继续调 tiling |
| M=1 GEMV 带宽极低 | 小 DMA、多 block、单核有效带宽低 | 小传输延迟 |
| route/unpermute 大量物化 | 大量 Slice、contiguous、copy | 数据搬运 |

### 5.2 关键计算

```text
overlap_ratio = kernel_accumulated / step_wall_clock
exposure = communication_not_overlapped / step_wall_clock
```

不要把 `kernel_accumulated` 当作 Decode 端到端耗时；Worklog 的 CloudMoeFusion
案例中，串行 kernel 只少约 1.7 ms，但步墙钟少了 6.5 ms，原因是跨 kernel
同步暴露点消失、通信与专家计算在融合内流水。

### 5.3 停止错误方向

- GroupedMatmulSwigluQuant 达到约 96～98% 时，不再做普通 tiling 优化；
- GroupedMatmul down 已接近带宽底时，不再用 MBU 数字寻找虚假收益；
- `Qsa`、GDN、PLE 的问题不属于本 Skill 的 MoE 主优化，除非证据显示它们是
  MoE 边界的直接暴露项；
- 只看到 kernel 变快但墙钟不变时，先检查 overlap，而不是继续改 kernel。

## 6. 阶段四：按优先级选择单一主优化方法

### 6.1 选择原则

按以下顺序评分：

```text
P = 墙钟暴露度 × 可适用性 × 证据强度 × 可回退性
```

同一轮只能选一个 `PRIMARY_METHOD`。其它方法写入 `DEFERRED_METHODS`，不得一起
提交或一起解释收益。

### 6.2 决策树

```text
Decode?
 ├─ 是，满足 decode-only + MC2 + W8A8 + 可用 vendor op
 │    → PRIMARY = CloudMoeFusion
 ├─ 否，但 shared expert 已独立流且 EP 窗口有空闲
 │    → PRIMARY = SharedExpertDispatchOverlap
 ├─ 否，router/top-k 占比高且在全量 token 上计算
 │    → PRIMARY = ShardedRouterTopK
├─ 否，1-token 小算子数量多、融合约束满足
│    → PRIMARY = MoEJoinOrPointwiseFusion
├─ 否，HC mix 的 T=1～4 走分解路径且 launch 暴露
│    → PRIMARY = HCMixSmallToken
└─ 否，先做统一口径 profiling，不进入实现

Prefill?
 ├─ T > MC2 capacity 且 DP=1、top-k ≥ EP
 │    → PRIMARY = AllGatherReduceScatter
 ├─ router 在 SP shard 上仍是大项
 │    → PRIMARY = ShardedRouterTopK 或 MoeGatingFastPath（二选一）
 ├─ TP 边界通信暴露且 API probe 成功
 │    → PRIMARY = TPEdgeFusion
 └─ 否，保持当前方案，继续定位
```

### 6.3 方法选择表

| 方法 | 首选阶段 | 首要症状 | 硬前提 |
|---|---|---|---|
| `CloudMoeFusion` | Decode | dispatch/combine/GEMM 串行暴露 | decode-only、MC2、W8A8、BF16 激活 |
| `SharedExpertDispatchOverlap` | P/D | shared expert 没填入通信窗口 | shared expert 独立流 |
| `AllGatherReduceScatter` | Prefill | token 超 MC2、All2All 暴露 | DP=1、top-k≥EP |
| `ShardedRouterTopK` | Prefill | router 全量计算 | SP shard 语义正确 |
| `MoeGatingFastPath` | Prefill | softmax/sort/top-k 过重 | 无 bias、无 out、E=512/k≤16 等 |
| `TPEdgeFusion` | Prefill | TP 边界 AG/RS 与 GEMM 串行 | probe 成功、dtype/shape 满足 |
| `MoeJoinOrPointwiseFusion` | Decode | Add/Cast/Sigmoid/Mul 小核多 | join 语义和舍入可接受 |
| `RedKnotSparseFFN` | Prefill | 可证明 token 稀疏 | 稀疏配置、精度基线和模型策略 |

## 7. 阶段五：设计与实现

### 7.1 先写优化合同

```yaml
primary_method: CloudMoeFusion
stage: decode
baseline_commit: "<固定 commit>"
target_commit: "<待生成>"
enable_flags:
  - VLLM_ASCEND_CLOUD_MOE_FUSION=1
preconditions:
  - decode_only
  - moe_comm_type == MC2
  - quant_type == W8A8
fallback: original_dispatch_gemm_combine
precision_gate:
  - routed_output
  - shared_plus_routed_output
  - acceptance_rate
performance_gate:
  - step_wall_clock
  - kernel_calls
```

### 7.2 实现位置

- Python 调度/门控：`moe_comm_method.py`、`token_dispatcher.py`、
  `shared_experts.py`、`model.py`；
- MoE 算子封装：`ops/fused_moe/`；
- Triton 小核：`ops/triton/activation/`；
- Ascend C 自定义算子：`csrc/` 或对应 `ops/<op>/`；
- 环境变量集中登记：`envs.py`；
- 构建依赖：`csrc/cmake/func.cmake`。

### 7.3 实现要求

1. 所有硬约束在调用前检查，不能让不满足条件的 shape 进入 kernel。
2. 不满足条件时自动走原路径，不以静默错误结果换性能。
3. P/D 需要一致的布局或 state 时，启动阶段显式校验。
4. 首次 probe/编译失败时，全 rank 一致回退。
5. 优化开关、实际命中次数和 fallback 原因必须可观测。
6. 修改 kernel 后使用 clean build 或确认 `CONFIGURE_DEPENDS`/`DEPENDS`
   已覆盖，避免旧 `op_kernel` 被静默复用。

### 7.4 MoE 算子开发检查点

| 检查项 | 要求 |
|---|---|
| 路由 | token-to-expert、expert count、top-k 权重一致 |
| 通信 | rank/EP group、AG/RS 顺序、event 和 stream 正确 |
| 量化 | W8A8 scale、权重布局、累加 dtype 一致 |
| 缓冲 | workspace、group list、padding、尾行清零 |
| 融合 | 输出布局与原 combine/下游 SP 布局一致 |
| 回退 | dtype、shape、LoRA、dynamic EPLB 等不支持场景可回退 |
| 图模式 | capture/replay 下 buffer 初始化和 shape 固定 |

## 8. 阶段六：精度与功能验证

### 8.1 验证层级

1. **单算子**：固定 route、随机 route、极端 expert count、空专家、满专家。
2. **MoE 子链**：router → dispatch → expert GEMM → unpermute/combine。
3. **模型层**：逐层输出、routed/shared 分支、不同 batch/token。
4. **端到端**：固定 prompt、固定 seed、thinking/非-thinking、P/D。
5. **投机解码**：acceptance、rejection、输出序列和 TPOT。

### 8.2 必测形状

```text
Prefill: T < MC2 capacity、T == capacity、T > capacity、非整除 TP/EP
Decode: T=1、T=4、不同 batch、padding bucket 边界
MoE: top-k=1/2/10、expert count=0/1/多、SP shard/全量
量化: BF16、W8A8、scale 边界和零值
```

### 8.3 精度标准

默认以原始实现为 golden；BF16/W8A8 使用项目规定的混合 `atol/rtol`，不得自行
放宽阈值。特别检查：

- route index 是否完全一致；
- expert count/group list 是否一致；
- routed 和 shared 相加的舍入位置；
- unpermute 后 token 顺序；
- quant scale 与累加 dtype；
- P/D KV 或状态布局；
- MTP acceptance 是否显著下降。

若融合改变舍入顺序（例如 F4 把 fp32 join 移入 HC combine），必须单独记录
ULP 差异和端到端影响。

## 9. 阶段七：性能对比与验收

### 9.1 A/B 规则

- 同一硬件、镜像、代码基线和 workload；
- 只改变 `PRIMARY_METHOD` 及其必要开关；
- clean build 后分别采集 baseline/optimized；
- 先看正确性，再看性能；
- 同时报告 kernel 累计和墙钟；
- 新增 kernel、消失 kernel、调用次数变化必须列出；
- 如果 A/B 口径不一致，只报告“不可精确比较”。

### 9.2 报告模板

```markdown
## MoE Optimization Result
- primary_method:
- baseline/optimized commit:
- hardware/software:
- P/D + TP/EP/DP:
- workload:
- enabled flags:

### Correctness
- routed output:
- shared+routed output:
- end-to-end output:
- acceptance:
- fallback cases:

### Performance
| metric | baseline | optimized | delta | evidence |
|---|---:|---:|---:|---|
| P compute /fw | | | | |
| P communication exposed /fw | | | | |
| D step wall-clock | | | | |
| MoE kernel calls/step | | | | |
| TTFT / TPOT | | | | |
| throughput | | | | |

### Decision
- accepted:
- risks:
- deferred_methods:
- next measurement:
```

### 9.3 Worklog 中可复用的历史证据

这些数字是参考基线，不是新环境的承诺：

- 1112→1114：分片 router `MoeGatingTopK` 约 `15.95→3.02 ms`；
  shared expert busy time 约 `21.1→9.5 ms`；MoE 合计约 `92.3→69.1 ms`。
- 1118→1125：Decode 步墙钟 `28.6→22.05 ms`，但计算量略升，主要来自
  融合和重叠，不应只看 kernel 累计。
- CloudMoeFusion：dispatch/combine/GEMM 相关项合计约
  `8.48→0.52 ms/step`，新增融合 kernel 约 `6.26 ms/step`；收益核心是消除
  跨 kernel 同步暴露。
- MoeGatingTopK 快路径：约 `3.02→1.94 ms/fw`，但必须满足 fast path 条件。
- RedKnot：1125 profile 中每个 forward 约 7 层生效，收益依赖稀疏配置和精度。

## 10. 交付和失败处理

交付必须包含：

1. `SKILL.md` 规定的输入、流程和决策记录；
2. 选中的 reference；
3. 模型调用链和环境开关表；
4. baseline/optimized 原始数据路径；
5. 精度报告；
6. 性能对比报告；
7. 未归因项、风险和后续候选。

以下情况停止实现并回到 profiling：

- 找不到实际调用点；
- profile 与源码的 kernel/开关对不上；
- 只有 kernel 累计收益、墙钟没有收益；
- 量化/布局/通信契约未确认；
- 精度差异无法归因；
- 不能可靠回退；
- 需要同时修改两个以上主优化才能获得收益。
