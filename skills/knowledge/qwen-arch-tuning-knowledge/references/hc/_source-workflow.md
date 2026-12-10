# qwen-HC-optimization

## 技能目标

面向 Qwen3.8-Flash-Next 及相近 Qwen/Qwen-Exp 模型，分析并优化 **HC（HyperConnection）特征混合与信息传递路径**。覆盖 HC/HC-SP、GDN、MoE 边界、共享专家以及 decode 小 token 场景中的：

1. 模型结构、并行拓扑和特征流分析；
2. Prefill/Decode 基线测量；
3. 计算、通信、物化、同步和 launch 瓶颈定位；
4. 按优先级选择**单一主优化方法**；
5. Python 调度、Triton 或 Ascend C 融合算子开发与接入；
6. 数值、布局、跨 rank、图捕获和回退验证；
7. profile、步墙钟、TTFT/TPOT 和吞吐对比及收益归因。

本技能基于 `qwen38_optimization_worklog.md` 提炼。Worklog 只有 profiling、commit、文件和局部代码证据的内容才可写为“已验证”；未归因、未开启或只在其它分支存在的内容必须保留原状态。

## 范围

### 核心范围

- HC 的 `mix`、`combine`、norm、gate、SiLU 及 down/up 权重访问；
- HC-SP 的行分片、SP shard、TP/EP 边界和 AGRS（AllGather + ReduceScatter）；
- HC 与 GDN out projection、MoE router/dispatch/combine、shared expert 的边界；
- Prefill 大 token 与 Decode/MTP 小 token 的不同融合策略；
- 通过 kernel 合并、通信内聚、流重叠、局部计算和减少中间物化降低特征传递成本。

### 邻接范围

- GDN recurrent v2、fused norm+out_proj、chunk metadata；
- QSA/LI 仅在它们改变 HC 输入输出布局、调用次数或通信边界时纳入；
- PLE/UVA、PD KV 和多模态 sidecar 不是 HC 主方法，仅作为外围数据路径或干扰因素记录。

## 证据和约束

### Worklog 映射

| Worklog 条目 | 优化主题 | Reference |
|---|---|---|
| #15、#16、#17 | 共享专家多流、分片 router/top-k、AG/RS 内聚 | [hc-sp-agrs-and-router.md](references/hc-sp-agrs-and-router.md) |
| #18、#19 | TP 边界 AGMM/MMRS、GDN out_proj MatMul+RS | [tp-edge-mmrs-agmm.md](references/tp-edge-mmrs-agmm.md) |
| #21–#25 | HC cloud 算子、HC-SP、cube/vector、token packing | [hc-prefill-fusion-and-packing.md](references/hc-prefill-fusion-and-packing.md) |
| #33、#34、#36、#37、#39、#56–#58、#77、#78 | GDN 特征状态、metadata、融合和布局 | [gdn-feature-path-fusion.md](references/gdn-feature-path-fusion.md) |
| #54、#55 | Decode MoE 融合与 shared expert 填充通信窗口 | [decode-moe-and-shared-expert-overlap.md](references/decode-moe-and-shared-expert-overlap.md) |
| #63–#66 | 小 T HC mix、join/fp32 cast、pointwise 小核 | [hc-decode-small-token.md](references/hc-decode-small-token.md) |
| #71 | Decode SP on MC2，HC 后置唯一 AG | [decode-sp-mc2.md](references/decode-sp-mc2.md) |
| §1.4.4–§1.4.6、#80 | 口径、开关、未归因和构建可靠性 | [evidence-and-reproducibility.md](references/evidence-and-reproducibility.md) |

### 已知基线证据

- 1118→1125：D 步墙钟 `28.6→22.05 ms`，下降 `22.9%`；D kernel 累计 `31.9→28.59 ms`。
- 1125 D：计算 `26.10 ms/step`，通信+壳 `2.48 ms/step`，重叠度 `1.30×`。
- 1125 P：计算 `276.5 ms/fw`，其中 `CloudCombineMix 23.11 ms/fw`、`QsaCubeAttention 43.28 ms/fw`；HC 特征混合与通信项需按同一口径单独 A/B。
- 1114：HC-SP 共享专家、分片 router、AG/RS 内聚后，`MoeGatingTopK 15.95→3.02 ms`，共享专家 busy time `21.1→9.5 ms`；这些数字不能替代端到端墙钟。

## 输入要求

开始前收集以下信息；缺失项写“未知”，不自行补全：

1. 模型 commit、镜像、权重 dtype/量化、vLLM/PyTorch/TorchNPU/CANN 版本；
2. NPU 型号、卡数、TP/EP/DP、P/D 是否异构、HC-SP/MC2/MTP 配置；
3. HC 维度、`hc_lowrank`、`hc_count`、token 数、GDN 层数和状态布局；
4. 所有 `VLLM_ASCEND_*` 开关的默认值、启动脚本值和 profile 实际生效状态；
5. P/D forward 或 decode step 数、warmup、输入输出 token、batch、并发、随机种子；
6. kernel details、op statistic、step trace、stream/event、HCCL/AICPU 壳、MTE/Cube/Vector 指标；
7. 精度 golden、输出 token、MTP acceptance、state/cache 对比结果。

## 标准流程

### Phase 0：冻结版本、开关和安全边界

1. 记录 commit、镜像、启动脚本、环境变量和构建产物。
2. 检查候选 commit 是否在目标分支 ancestry 中，关键文件/符号是否存在。
3. 区分“代码已合入”和“profile 已生效”。以 profile 的算子名、调用次数和 shape 作为实际生效证据。
4. 先保存 baseline profile、精度结果和配置；只在隔离环境修改。
5. 先修 correctness、布局、构建陈旧副本和回退问题，再做性能归因。

### Phase 1：构建 HC 特征流和信息传递图

将每条路径写成：

```text
HC/GDN producer
  -> row ownership / SP shard / layout
  -> mix or projection
  -> TP/EP collective or local combine
  -> shared/routed feature
  -> HC combine / next layer
```

至少标出：

- HC `mix → GDN → router → MoE dispatch → expert → combine → HC`；
- P 的大 token 路径、D 的 `T=1+MTP draft` 小 token 路径；
- 每个 AG/RS/AR 的 group、rank、shape、stream 和 event；
- partial GEMM 是否写回 HBM，join 是否发生在 HC combine 前后；
- state、row-pitch、`cacheIndices`、padding 和 tail 行的所有权。

### Phase 2：统一基线

固定模型、输入、输出、batch、并发、dtype、并行度、warmup、正式次数和 seed。

- P：至少 4 个 prefill forward，分开报告计算、AICPU 通信壳、HCCL、AivKernel、Communication(Not Overlapped)、Overlapped 和 Free。
- D：至少 33 个 decode step，报告计算、通信+壳、kernel 累计和 `sample_recovered_tokens_kernel` 相邻间隔中位数。
- 相同算子必须统一 shape 变体、调用次数、聚合规则；不可把“最大变体”与“全变体合计”直接相减。
- 同时采集 HC kernel 次数、单次耗时、stream、block、MTE2/MTE3/Cube/Vector 利用率和中间 tensor 字节。

### Phase 3：瓶颈定位

按以下顺序排查：

1. **协议/布局**：SP row 归属、padding、state 排布、stride、cacheIndices；
2. **物化过多**：partial GEMM、fp32 cast、`contiguous`、chunk/cat、重复 gather；
3. **通信量过大**：重复 AG/AR、全量 router/logits、HC 与 MoE 两次 gather；
4. **调用次数过多**：decode 小 T 下每层多次 GEMV、norm、gate、SiLU；
5. **没有重叠**：shared expert 未填入 AG/RS 窗口，通信和 HBM/Vector 互相等待；
6. **算子形态不匹配**：prefill 大 M 融合 kernel 被错误用于 decode M=4；
7. **Host/构建假象**：AICPU 壳被调度放大、增量包使用陈旧 `op_kernel`；
8. **伪瓶颈**：kernel 累计下降但步墙钟不变，或通信下降但 overlap 变差。

### Phase 4：选择唯一主优化方法

每一轮只选一个方法承担收益归因。其它变更只能是必要的修复、探针、日志或回退保护。

| 优先级 | 证据 | 主方法 |
|---:|---|---|
| 0 | 输出错误、state/layout 错、跨 rank 不一致、偶发挂起 | [evidence-and-reproducibility.md](references/evidence-and-reproducibility.md) 中的协议/构建修复 |
| 1 | HC-SP 边界有 partial 物化或重复 AG/RS | [tp-edge-mmrs-agmm.md](references/tp-edge-mmrs-agmm.md) |
| 2 | HC 与 MoE AG/RS 相邻，router 在全量行重复计算 | [hc-sp-agrs-and-router.md](references/hc-sp-agrs-and-router.md) |
| 3 | Prefill HC 大 M 为多段 kernel，调用/访存占主导 | [hc-prefill-fusion-and-packing.md](references/hc-prefill-fusion-and-packing.md) |
| 4 | Decode `T≤4`，HC mix/GDN pointwise 由 launch 延迟主导 | [hc-decode-small-token.md](references/hc-decode-small-token.md) |
| 5 | shared expert 与 EP 通信有稳定可重叠窗口 | [decode-moe-and-shared-expert-overlap.md](references/decode-moe-and-shared-expert-overlap.md) |
| 6 | GDN state/metadata/Norm+projection 是边界热点 | [gdn-feature-path-fusion.md](references/gdn-feature-path-fusion.md) |
| 7 | Decode TP/EP 往返仍是主要暴露时间且约束满足 | [decode-sp-mc2.md](references/decode-sp-mc2.md) |

选择评分：`可消除字节 > 可消除调用数 > exposed ms > 端到端墙钟上限 > 改动风险`。若分数接近，选择回退边界最清晰且能做单开关 A/B 的方法。

### Phase 5：实现和接入

1. 冻结输入输出、dtype、shape、row ownership、layout、collective group 和 fallback。
2. 优先改 Python 调度/调用层；需要改变计算链时再实现 Triton/Ascend C。
3. 每个融合方法必须有 eligibility 检查、能力 probe、全 rank 一致开关和原路径回退。
4. 首次 collective probe 放在 model build 阶段并 barrier，避免运行期首次建链导致 hang。
5. 记录实际命中的算子名、次数、shape、stream 和门控状态；不能只依据 commit message。
6. 改动后 clean build；构建依赖变化时确认 `CONFIGURE_DEPENDS` 和 `DEPENDS` 生效，避免陈旧 kernel。

### Phase 6：精度和正确性验证

依次验证：

1. 单算子：HC mix/combine、GDN fused out_proj、AG/RS/AGMM、MoE join；
2. 布局：SP 行切分、非整除 token、padding/tail、不同 TP/EP、row-pitch 和 2-D cacheIndices；
3. 状态：GDN recurrent v1/v2、prefill/decode、MTP、冷启动和连续 step；
4. 模型：短/长 prompt、batch、并发、量化/非量化、所有开关组合；
5. 服务：TTFT、TPOT、输出 token、重试/回退、长时间稳定性。

至少记录 max abs、MAE、相对误差、NaN/Inf、token 一致率、MTP acceptance、state checksum 和 rank 间一致性。任何不满足 eligibility 的 case 必须验证原路径仍可运行。

### Phase 7：性能对比和归因

输出：

| 指标 | Baseline | Candidate | Delta | 归因 |
|---|---:|---:|---:|---|
| HC/邻接计算 ms/fw 或 ms/step | | | | |
| 通信+壳 ms | | | | |
| HC kernel 调用数 | | | | |
| 中间物化字节 | | | | |
| D 步墙钟中位数 | | | | |
| P forward、TTFT、TPOT、吞吐 | | | | |
| MTE/Cube/Vector/overlap | | | | |
| 精度、state、acceptance | | | | |

只有同一口径、同一 workload、单开关 A/B 和 profile 命中证据齐全时，才标记“强归因”。AICPU 壳下降但无报文 shape/源码证据时标记“未归因”；kernel 累计下降而步墙钟不变时不能写成端到端收益。

## 交付物

每次执行至少产出：

1. `hc_feature_flow.md`：模型、并行、row/layout 和通信图；
2. `baseline.json`、`bottleneck.md`；
3. `selected_method.md`：唯一主方法、证据和未选方案；
4. `precision_report.md`；
5. `performance_comparison.md`；
6. 代码 diff、环境开关、实际命中 profile、回退路径和风险；
7. 若收益未归因，单独列出复采或 micro-benchmark 计划。

## Reference 索引

- [hc-prefill-fusion-and-packing.md](references/hc-prefill-fusion-and-packing.md)
- [hc-sp-agrs-and-router.md](references/hc-sp-agrs-and-router.md)
- [tp-edge-mmrs-agmm.md](references/tp-edge-mmrs-agmm.md)
- [decode-moe-and-shared-expert-overlap.md](references/decode-moe-and-shared-expert-overlap.md)
- [hc-decode-small-token.md](references/hc-decode-small-token.md)
- [gdn-feature-path-fusion.md](references/gdn-feature-path-fusion.md)
- [decode-sp-mc2.md](references/decode-sp-mc2.md)
- [evidence-and-reproducibility.md](references/evidence-and-reproducibility.md)
