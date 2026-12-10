---
name: qwen_mtp_optimization
description: >
  Qwen3.8-Flash-Next 在 Ascend NPU 上针对 MTP/Speculative Decode
  提前预测后续 Token 的分析、优化、算子开发、精度验证与性能验收流程。
---

# qwen_mtp_optimization

本 Skill 根据 `qwen38_optimization_worklog.md` 提炼，面向 Qwen3.8-Flash-Next
及结构相近的 MTP/Speculative Decode 模型。目标是减少预测路径的计算、通信、
Host 同步和 kernel launch 暴露，同时保持 draft KV、接受率、输出分布和 P/D
契约正确。

## 1. 工作边界

### 1.1 优化对象

```text
Prefill:
  target hidden
    → MTP cache-only / one-step
    → draft KV 写入
    → P→D KV 传输

Decode:
  target forward
    → draft proposal (K steps)
    → draft metadata
    → local argmax / sampling
    → target verification
    → accepted tokens / bookkeeping
```

### 1.2 强制原则

1. 瓶颈定位前只读分析，不修改代码。
2. 每一轮只选择一个 `PRIMARY_METHOD`；其它方法列入
   `DEFERRED_METHODS`，不得混合归因。
3. 优先使用步墙钟、TPOT、TTFT 和接受率判断收益；kernel 累计下降而墙钟
   不变时，不判定为端到端收益。
4. profile 中未出现的 kernel 或未确认的开关只能记为“未验证”。
5. 所有方法必须声明适用条件、回退路径、精度风险和 P/D 配置契约。
6. MTP 的 P 侧 cache-only 与 D 侧 proposal 是一条跨节点链路，不能只验证单端。

## 2. 输入与交付

### 2.1 最小输入

| 类别 | 必须确认 |
|---|---|
| 模型 | Qwen 版本、MTP 层数、draft K、draft 权重 |
| 软件 | vLLM/vllm-ascend、PyTorch、TorchNPU、CANN、镜像 |
| 硬件 | SoC、P/D 卡数、TP/EP/DP、通信后端 |
| 形状 | prompt token、batch、并发、max model len、capture bucket |
| 精度 | 激活/权重 dtype、量化、sampling 模式 |
| 配置 | `VLLM_*`、`speculative_config`、graph/eager、MTP 开关 |
| 证据 | client、step trace、kernel_details、op_statistic、日志、输出样本 |

缺失内容写 `UNKNOWN`，不得用默认值补齐。

### 2.2 推荐交付结构

```text
qwen_mtp_optimization/
├── SKILL.md
└── references/
    ├── 00-mtp-optimization-catalog.md
    ├── 01-prefill-cache-only-and-async.md
    ├── 02-prefill-skip-spec-tokens.md
    ├── 03-mtp-full-graph-and-padding.md
    ├── 04-draft-metadata-multistream.md
    ├── 05-local-argmax-reduction.md
    ├── 06-drafter-small-kernel-fusion.md
    ├── 07-zero-bubble-and-accepted-d2h.md
    ├── 08-mtp-specialized-kernels.md
    ├── 09-sampling-and-acceptance.md
    ├── 10-analysis-baseline-and-profiling.md
    └── 11-validation-and-performance-comparison.md
```

## 3. 阶段一：模型与调用链分析

### 3.1 只读检查

```bash
rg -n "speculative|drafter|MTP|prefill_cache_only|compute_draft_token_ids" .
rg -n "ACLGraphWrapper|BreakableACLGraphWrapper|cudagraph|capture_bucket" .
rg -n "draft_metadata|local_argmax|accepted_tokens|sampling_done_event" .
rg -n "mtp_qkv_prolog|next_round_prep|argmax_top1|hc_cube_vector" .
```

确认这些调用点：

| 路径 | 必须回答的问题 |
|---|---|
| P cache-only | 是否只产生 MTP K/V，是否包含 attention/MLP/采样 |
| P→D 传输 | draft KV 是否独立于 target KV，layer id 和 block spec 是否一致 |
| D proposal | K 步如何执行，是否进入 FULL graph |
| draft metadata | 哪些步可提前，输入写入与 event 依赖是什么 |
| token 选择 | greedy 还是 probabilistic，是否 vocab-parallel |
| verification | `sample_recovered_tokens_kernel`、rejection 和 accepted token 如何统计 |
| P/D 配置 | `method`、权重、dtype、KV spec、PP/DCP 是否一致 |

### 3.2 MTP 结构表

```markdown
| stage | T/batch | K | MTP mode | graph/eager | KV cache | sampling |
|---|---:|---:|---|---|---|---|
| P | | | cache-only/one-step | | draft-only | none |
| D | | | proposal | FULL/eager | read draft KV | greedy/probabilistic |
```

## 4. 阶段二：基线测量

### 4.1 固定实验合同

固定模型权重、代码 commit、镜像、SoC、卡数、TP/DP、输入输出 token、
batch、并发、dtype、量化、MTP K、sampling mode、seed、warmup、正式次数和
全部环境变量。baseline 与 optimized 只允许改变 `PRIMARY_METHOD` 及其必要开关。

### 4.2 指标

| 层次 | 指标 |
|---|---|
| 客户端 | TTFT、TPOT、吞吐、p50/平均值、必要时 TP99 |
| Decode | `sample_recovered_tokens_kernel` 相邻间隔中位数作为步墙钟 |
| MTP | accepted tokens、acceptance、draft K、proposal/rejection 次数 |
| 调度 | D2H 等待、bookkeeping、stream/event、graph replay 时间 |
| 算子 | kernel wall time、调用次数、shape、stream、Block Num |
| 资源 | AIC/MAC、MTE2、Vector、HBM、通信暴露时间 |

建议至少采集 33 个 decode step；Prefill 按每个 forward 统计。任何跨批次比较
必须统一聚合规则，不能将“最大变体保留”的旧 rows 与全变体合计直接相减。

## 5. 阶段三：瓶颈定位

| 证据 | 判断 |
|---|---|
| P 侧 MTP attention/MLP/采样出现 | cache-only 未生效，优先 `PrefillCacheOnly` |
| P 首 token 等待 draft KV | 优先 `AsyncPrefillMTP`，但检查 RDMA 时序 |
| D proposal 有 Python/launch 串行 | 优先 `MTPFullGraph` 或 `DraftMetadataMultistream` |
| vocab 全量 all-gather 占时 | greedy + 连续 vocab shard 时优先 `LocalArgmax` |
| 小 kernel 数量多、pipe 利用率低 | 优先 `DrafterSmallKernelFusion` |
| accepted token D2H 阻塞下一步 | 优先 `AcceptedTokensD2HOverlap` |
| HC/GDN MTP step0 走 fallback | 优先 `MTPSpecializedKernels` |
| sampling 每步多次过滤/采样 | 评估 `FusedTopKTopPSampling` |
| acceptance 下降 | 先做精度/状态/输入 padding 排查，不得先做性能优化 |

## 6. 阶段四：按优先级选择单一主方法

评分：

```text
priority = wall_clock_exposure × applicability × evidence_strength × rollbackability
```

决策顺序：

1. P 侧做了无效的完整 draft forward：`PrefillCacheOnly`。
2. P 首 token 被 cache-only 写入阻塞：`AsyncPrefillMTP`。
3. D proposal 受图外 Python/launch 影响：`MTPFullGraph`。
4. draft metadata 暴露在主流关键路径：`DraftMetadataMultistream`。
5. greedy vocab-parallel logits 通信过大：`LocalArgmaxReduction`。
6. MTP 小 kernel 链占主要 step 时间：`DrafterSmallKernelFusion`。
7. accepted token D2H 造成下一步等待：`AcceptedTokensD2HOverlap`。
8. MTP 专用 step0 算子回退：`MTPSpecializedKernels`。
9. 上述证据不足：只补采 profiling，不进入实现。

`PRIMARY_METHOD` 必须写入实验记录，例如：

```yaml
primary_method: DraftMetadataMultistream
deferred_methods:
  - LocalArgmaxReduction
baseline_commit: "<commit>"
enabled_flags:
  - VLLM_ASCEND_DRAFT_META_MULTISTREAM=1
fallback: "single-stream metadata path"
```

## 7. 阶段五：实现与算子开发

### 7.1 代码位置

- MTP 调度/状态：`llm_base_proposer.py`、`model_runner_v1.py`、
  `spec_decode_utils.py`；
- graph：`compilation/breakable_aclgraph.py`、`ACLGraphWrapper`；
- MTP 模型与 QKV：`models/qwen4_exp/mtp.py`、`qsa.py`；
- draft 小核：`ops/triton/...`、`mtp_qkv_prolog.py`、`next_round_prep.py`、
  `argmax_top1.py`；
- Ascend C：`csrc/` 或对应 `ops/<operator>/`；
- 环境开关：`envs.py`；
- 构建依赖：`csrc/cmake/func.cmake`。

### 7.2 实现要求

1. 入口先检查 dtype、shape、K、graph mode、sampling mode 和 P/D 角色。
2. 不满足条件时显式回退原路径，并记录 fallback reason。
3. graph capture 的 padding 区域每次 replay 都必须初始化，禁止复用脏数据。
4. stream 改动必须画出 producer/consumer/event 图，并验证无死锁。
5. MTP KV 不能与 target KV 误共享；P/D layer id、block size、dtype 必须校验。
6. kernel 修改后 clean build，或确认 `CONFIGURE_DEPENDS/DEPENDS` 生效。

## 8. 阶段六：精度与功能验证

验证顺序：

1. 单算子：QKV prolog、next-round prep、local argmax、metadata、sampling。
2. MTP 子链：draft KV 写入 → 传输 → proposal → verification。
3. graph bucket：真实 batch、小于 bucket、等于 bucket、padding 行。
4. P/D：冷请求、prefix cache、不同 prompt 长度、并发加入/退出。
5. 端到端：固定 prompt、thinking/非-thinking、greedy/probabilistic。

必须检查：

- token 序列与 target golden 一致；
- draft KV 与 reference 逐元素误差；
- accepted tokens、acceptance 和 rejection 分布；
- P/D KV spec、block 配对、layer id；
- graph replay 后 padding 区域无旧数据；
- local argmax 的 tie-breaking；
- 融合改变舍入顺序时记录 ULP、atol/rtol 和端到端影响。

## 9. 阶段七：性能对比

先通过正确性门禁，再比较：

| 指标 | baseline | optimized | 结论 |
|---|---:|---:|---|
| P cache-only/P forward | | | |
| D step wall-clock | | | |
| TPOT | | | |
| TTFT | | | |
| acceptance | | | |
| accepted tokens/step | | | |
| draft kernel calls | | | |
| draft communication | | | |
| HBM/stream/event | | | |

历史证据只能作为参考：

- 1118 MTP 小核融合：stream564 `3497→3182 µs/step`，−9.0%；kernel
  `384→254`，−34%；acceptance `2.15` 不变；ITL −0.15 ms/token。
- draft metadata 多流：overlap 时间减少约 `0.468 ms/step`，约 1.6%（以
  1114 D 29.5 ms/step 计）。
- 1118→1125 整体 Decode 步墙钟 `28.6→22.05 ms`，但这是多项 Decode
  融合/重叠的综合结果，不能归因给单一 MTP 方法。

## 10. 停止条件与报告

出现以下任一情况，停止实现，回到分析：

- profile 与源码/环境开关不一致；
- acceptance 或输出正确性下降且原因不明；
- 只有 kernel 累计下降，步墙钟/TPOT 无收益；
- P/D KV 契约未确认；
- 无可靠 fallback；
- 必须同时修改两个以上主方法才有收益。

最终报告必须包括：调用链、环境表、`PRIMARY_METHOD`、源码/commit、
baseline 与 A/B 原始数据路径、精度结果、性能结果、fallback、未归因项和
`DEFERRED_METHODS`。
