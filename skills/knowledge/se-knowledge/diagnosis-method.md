---
doc_id: hongteng-diagnosis-method
doc_type: method
version: 0.3
updated: 2026-12-10
scope:
  applicability: generic
  backend: [ascend]
  stage: [prefill, decode]
applies_to: [diagnosis]
outputs: [Signature, Diagnosis]
not_for: [evidence, plan_selection]
retrieval_keys:
  - forward_count
  - chunked_prefill
  - npu_free
  - compute_comm_overlap
  - operator_roofline
  - signature
  - diagnosis
related_sources: []   # 可选，只写已登记的 source_id，不写本地路径
---

# RSI 诊断方法：从 profiling 到 Signature

> `doc_type: method`：这是诊断方法，不是案例卡，也不是某个模型/版本的结论。
> 输入：场景事实 + profile 产物。
> 输出：`Signature` + `Diagnosis`（瓶颈、备选解释、排除理由、置信度、证据引用）。

## 1. 诊断的边界

诊断只做三件事：

1. 确认这次采集的口径和场景；
2. 判断瓶颈属于哪一类；
3. 产出可执行的 `Signature` 和带证据的 `Diagnosis`。

诊断**不做**：

- 不检索具体优化卡并选改动（那是 `retrieve` + `plan`）；
- 不预测收益、不写实验卡（那是 `plan`）；
- 不决定融合、换算子、改调度（那是候选机制，属于 `plan`）。

一句话：**诊断回答“哪里慢、为什么慢、有多确定”，不回答“改什么”。** 诊断结束只交 `Signature` 和 `Diagnosis`；`retrieve`/`plan` 才检索案例卡、选候选。

## 2. 场景确认

先确认以下事实，否则数字不可比：

| 类别 | 必填 |
|---|---|
| 模型 | 结构、attention 类型、MoE 专家/top-k、hidden、量化、权重版本 |
| 部署 | P/D 拆分、TP/EP/DP、卡数、HCCL 通信域、PD 配比 |
| 请求 | input/output 长度分布、并发、prefix cache 命中、batch、投机解码/草稿数（如有） |
| 启动 | 引擎 commit、CANN/driver、graph 模式、序列并行/切分（如有）、调度参数 |
| 口径 | P 的 forward 窗口、D 的 step marker、rank、采集时间 |
| SLO | TTFT、TPOT、吞吐、错误率、精度门槛 |

缺 P/D 口径或引擎 commit，诊断置信度直接 `low`；缺请求分布，最多 `medium`。

### 2.1 先做计数对账

在分析任何算子之前，先核对“应该有多少次 forward/step”和“实际有多少次”：

```text
expected_forward = warmup 次数 + 按 batch 语义切分的 prefill 次数
observed_forward = 每层固定调用的 prefill 分段 kernel 次数 / 该 kernel 每层调用数
observed_decode  = 每层固定调用的 decode 单步 kernel 按时间间隔聚类的簇数
```

对账规则：

1. **单请求 `input_len < max_batched_tokens` 不代表 batch 总 token 不超**；多请求一起批时看总 token。
2. 若实际 forward 多于预期，先查：warmup/capture 的 dummy run、chunked prefill、`max_num_batched_tokens` 被 decode/投机解码占预算、prefill/decode 混批拆分、PP/EP 重复窗口。
3. 计数没解释清楚前，不要进入算子 roofline；错误窗口会把 warmup/chunk 混进均值，后续结论全部失真。
4. 典型例子：配置 2 次 warmup + 4 个请求，预期 6 次 forward，实际 8 次；单请求输入长度小于 `max_batched_tokens`，仍多出 2 次 → 先定位 chunk/调度，不要先怀疑算子。

### 2.2 窗口单位与 raw 字段

`op_statistic.csv` 没有现成的 `ms/fw`，只有窗口累计值。先算 `units`（窗口内 forward 或 step 数），再归一化：

```text
units          = 窗口内 forward 数（P）或 decode step 数（D）
ms_per_unit    = Total Time(us) / units / 1000
calls_per_unit = Count / units
us_per_call    = Avg Time(us)          # 已经是单次
```

`units` 的来源优先用采集摘要的 `units` 字段，没有摘要就用“每层固定调用”的算子次数反推。**不要拿原始 `Count` 跨窗口比较**；同一个算子在 4 个 forward 和 47 个 step 里的 `Count` 不可直接比。

`step_trace_time.csv` 的列、`Stage`/`Overlapped` 关系见 §3；注意 `Overlapped` 已含在 `Computing` 里，不能重复加。

## 3. 全局：NPU 利用与重叠

看 `step_trace_time.csv` 的实际列：

```text
Computing
Communication(Not Overlapped)
Overlapped
Communication
Free
Stage
Bubble
Preparing
```

派生：

```text
span           = Stage
               = Computing + CommNotOverlapped + Free
Communication  = CommNotOverlapped + CommOverlapped
busy_ratio     = (Computing + CommNotOverlapped) / span
free_ratio     = Free / span
comm_exposure  = CommNotOverlapped / Communication
comm_overlap   = CommOverlapped / Communication
overlap_ratio  = kernel_cumulative / wall
               # kernel_details 累计时长 / 同一窗口 wall（P 用 Stage，D 用 step 墙钟）
               # 只是"流上总活跃"的量级参考，>1 属正常（多流重叠），不能当延迟或利用率
```

判读规则：

1. **`Overlapped` 不是额外时间**：它已经在 `Computing` 里；把它再加进 span 会重复计数。
2. **`Free` 先看分布，不看总量**。若 Free 集中在少数几个大段，且落在 forward/step 之间，那是请求节奏，不是内部气泡；此时不要提“填 Free”。
3. **P 与 D 口径不能混**。P 按 `/fw`，D 按 `/step`；D 的 `kernel_cumulative` 可能大于 step wall（多流重叠），不能用累计值当延迟，也不能拿 `overlap_ratio > 1` 当"利用率超 100%"的证据。
4. **`PYTORCH_API` 不是 host 开销**，它是含设备等待的壁钟；不能用它得出“host-bound”。
5. **通信融合不等于重叠**。GEMM 与 RS 融合只省中间 HBM 往返；跨层数据依赖链仍会暴露通信，需看 `comm_exposure` 与依赖顺序。
6. **`comm_exposure` 是窗口聚合值**，不能直接推某个 collective 是否暴露；要按算子/阶段拆开看。

## 4. 算子：roofline 与达成率

对 P 侧按 `op_statistic.csv` 的 `Total Time(us)/units` 排序取 Top-N；对每个算子用 `kernel_details.csv` 的 shape+dtype 反推 bytes/FLOPs：

```text
limit        = max(bytes / peak_bw, FLOPs / peak_flops)
achievement  = actual_time / limit
MBU          = achieved_bytes / (time * peak_bw)
pipe         = aic_mac / aic_mte2 / aic_scalar / aiv_vec / aiv_mte2 比例
```

字段：

- `op_statistic.csv`：`OP Type / Count / Total Time(us) / Avg Time(us) / Ratio(%)`；`Ratio` 是窗口占比，不是单 step 占比；
- `kernel_details.csv`：`Duration(us) / Input Shapes / Input Data Types / Accelerator Core / aic_mac_ratio / aic_mte2_ratio / aic_scalar_ratio / aiv_vec_ratio / aiv_mte2_ratio / cube_utilization(%)`。

判读规则：

| 现象 | 诊断 | 不应得出 |
|---|---|---|
| `achievement ≥ 90%` | 已到 roofline | “再优化这个算子” |
| 单一 pipe > 70% | 该 pipe 饱和 | “加带宽就能解决” |
| `achievement < 20%` 且无 pipe 占优 | 延迟/稀疏/launch 受限 | “带宽不足” |
| `MBU > 100%` | 视图/全专家 shape 高估 bytes | 用该 MBU 下结论 |
| D 侧小 M | roofline bytes 常被视图放大 | 用达成率判 D |

补充：

- 先看 `calls × µs/call`：低达成率 + 高 call 数，通常是 launch/调度/小 M，不是带宽；
- **GroupedMatmul / MoE / 多专家算子**的 `MBU` 常 >100%，因为 `Input Shapes` 按全专家/视图算 bytes；这类只认 token 实际字节或直接标不可用；
- `Accelerator Core=AI_VECTOR_CORE` 且各 pipe 都接近 0 的，是延迟/launch 型，不要按 roofline 算；
- 同一个算子在 P/D 的瓶颈类型可能不同，不要跨阶段套结论；P 的 Top-N 不能直接当 D 的候选。

## 5. 发现模式：优化点从哪来

诊断不是只看“NPU 利用率 + 算子 roofline”。优化台账里的点，通常从下面八类异常被发现；每类模式只产出“候选类别”，具体机制仍去卡里查。

| 模式 | profile 信号 | 说明什么 | 生成的 signature | 候选类别（plan 再选卡） |
|---|---|---|---|---|
| **1 计数对账** | forward/step 数、每层算子调用数、`AG:RS`、每 step token 数 | 出现多余 chunk、warmup、重复调用、投机解码接受异常 | `observed_vs_expected_forward`、`calls_per_layer`、`tokens_per_step` | 调度/分块、重复计算、投机解码 |
| **2 耗时排序** | Top-N `ms/fw`、`µs/call`、长尾 | 大算子还是大量小算子 | `top_op_share`、`us_per_call` | 算子优化、融合、launch 合并 |
| **3 roofline** | MBU、achievement、mte2/mac/vec | 计算/带宽/pipe/延迟受限 | `mbu`、`achievement`、`pipe` | 算子实现、布局、算法 |
| **4 重叠与依赖** | `comm_exposure`、`overlap_ratio`、stream 覆盖 | 通信暴露还是已藏 | `comm_exposure`、`overlap_ratio` | 通信次数、流水、并行策略 |
| **5 回归差分** | 同 shape 逐算子 delta、同窗口对比 | 变化集中在哪个算子 | `delta_op`、`delta_concentration` | 回退、guard、分档 |
| **6 冗余结构** | 重复 AG/投影/转置/slice/cast、中间 tensor | 同一份数据被多次搬/算 | `calls_per_layer`、`bytes_per_call` | 融合、权重拼接、布局 |
| **7 尾部/算法** | 采样 Sort/Cumsum、小 M、launch 数、接受率 | 尾部链路或算法性开销 | `tail_ms`、`tokens_per_step`、`acceptance` | 采样实现、投机解码、小算子融合 |
| **8 规模/拓扑** | TP/EP/PD、每 call 带宽、通信域 | 拓扑导致的效率差 | `topology_efficiency`、`per_call_bw` | 并行方案、PD 配比、batch |

使用规则：

- 一个优化点通常要**多个模式共同确认**：例如“逐算子 delta 发现回归 + roofline 说明不是带宽 + 边界卡确认只在短上下文成立”；
- 模式只回答“哪里异常”，不回答“改哪行代码”；
- 具体机制、预期、边界、证据在已登记的案例知识源里，按 `scope` 检索；
- 计数对账（模式 1）必须先做，否则后面的窗口和均值都不可信。

## 6. 生成 Signature

`Signature` 不是一句“算子慢”，而是可执行条件。建议字段：

```text
scenario: backend, soc, model, stage, topology, engine, batch, input_len, concurrency
global:   compute_ms, comm_not_overlapped_ms, comm_overlapped_ms, free_ms,
          span_ms, busy_ratio, free_ratio, comm_exposure, overlap_ratio
operator: name, calls, ms, us_per_call, mbu, limit, achievement, mte2/mac/vec
decode:   step_wall_ms, tpot_ms, tokens_per_step, draft_acceptance?
```

每条 signature 必须能落到：

- 具体文件：`op_statistic.csv` / `kernel_details.csv` / `step_trace_time.csv`；
- 具体字段与阈值；
- 窗口与分母（`/fw`、`/step`、rank）。

置信度：

- `high`：场景完整、三件套齐全、全局与算子口径一致、重复采集在噪声带内；
- `medium`：缺请求分布或只有单次采集；
- `low`：缺 P/D 口径、只有汇总无原始文件、或算子 roofline 口径不可用。

## 7. 生成 Diagnosis

`Diagnosis` 至少包含：

```text
diagnosis_id
bottleneck          # 一句话，例如“P 侧通信暴露 + 稀疏 gather 延迟”
signature           # 第 5 节的向量
evidence            # 原始文件、窗口、指标
alternatives        # 至少两个备选解释
ruled_out           # 每个备选为什么排除
confidence          # high / medium / low
analysis_summary    # 看到了什么、为什么排除、为什么选这个
```

要求：

- 至少写两个 `alternatives`，例如“host-bound”“带宽不足”“重叠不足”；
- 每个 `ruled_out` 必须给证据，不能只写“感觉不是”；
- `confidence=low` 时，plan 前必须走 probe（microbench/ablation），不能直接改引擎。
- probe 要做成**判别性小实验**：一次只动一个变量、代价最小、判读标准动手前就写死（“落在哪一侧 = 哪条 `alternatives` 成立”）；“有哪些判别性小实验”要随诊断结论交到 `plan-round`，由它写进实验卡的「实验内容」，`develop-experiment` 先做判别再上完整改动。

## 8. 诊断反模式

1. 用 Free 总量除以段数当发射气泡；
2. 用 `PYTORCH_API` 当 host 开销；
3. 用 kernel 累计当 decode 延迟；
4. 把 `MBU > 100%` 当真实带宽；
5. 优化 `achievement ≥ 90%` 的算子；
6. 看到“融合”就认为通信被重叠；
7. 用单次采集的差异当归因；
8. 在噪声带内（例如 <1%）宣布收益；
9. 把带日期/版本的案例数字写进方法文档，让后续 campaign 误当当前事实；
10. 用原始 `Count` 跨窗口比较，不先除以 `units`；
11. 把 `Overlapped` 再加进 `Stage`/span，重复计数；
12. 把 `op_statistic.Ratio(%)` 当单 step 占比；
13. 把 GroupedMatmul/MoE 的 `MBU > 100%` 当带宽结论；
14. 把 P 的 Top-N 直接套到 D。
