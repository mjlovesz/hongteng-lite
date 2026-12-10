---
name: qwen-qsa_decode-optimization
description: >
  Qwen3.8-Flash-Next 在 Ascend 910C 上的 QSA Decode 优化流程。
  覆盖 QSA Decode 调用链、基线测量、瓶颈定位、单一主优化方法选择、
  QSA/LightningIndexer/metadata 算子开发、精度验证和性能对比。
---

# Qwen QSA Decode Optimization

## 1. 技能目标

本 Skill 用于优化 Qwen3.8-Flash-Next 的 Decode QSA 路径，重点解决
batch 很小、每步 token 数少、kernel launch 和 paged gather 延迟占主导的问题。
必须建立从模型调用链到 profile、源码、精度和服务指标的证据链。

核心规则：

1. Decode 与 Prefill 分开统计；Decode 主指标是 `step wall-clock`，不是 kernel 串行累计。
2. 只把 profile 中实际出现的 kernel/调用路径视为已生效。
3. 瓶颈定位后只选择一个“主优化方法”，其余方法仅列为备选。
4. 所有融合必须保留 eligibility 检查和可复现的 fallback。
5. 单算子精度、模型生成结果和服务性能均通过后，才能宣称收益。

优化方法的完整证据见：

- `references/00-qsa-decode-worklog-mapping.md`
- `references/01-qsa-dhead-sparse-attention.md`
- `references/02-qsa-store-r2-fusion.md`
- `references/03-qsa-gate-fusion.md`
- `references/04-qsa-metadata-per-request.md`
- `references/05-qsa-metadata-tile.md`
- `references/06-li-qsa-direct-metadata.md`
- `references/07-qsa-prolog-and-kv-layout.md`
- `references/08-decode-zero-bubble-and-draft-meta.md`
- `references/09-qsa-decode-validation-and-comparison.md`

## 2. 适用范围

适用于：

- Qwen3.8 QSA Decode 的 paged GQA / sparse attention；
- D-head compact、QSA rows store、QSA gate；
- QSA metadata、LightningIndexer 到 D-head 的 metadata 传递；
- QSA Prolog、QSA KV page layout、TP4/TP8 PD 异构适配；
- Decode graph、zero-bubble、MTP draft metadata 多流；
- QSA Decode 相关的 kernel launch、stream/event 和 fallback 问题。

不把 Prefill-only 的 `QsaCubeAttention` 内核重写当作 Decode 优化。它在 Worklog
中是 Prefill 路径，除非新的 profile 证明 Decode 调用了该路径，否则只能参考
`references/07` 的边界说明。

## 3. 输入与实验合同

### 3.1 必需输入

- 模型、权重格式、vllm-ascend commit、镜像和 CANN/torch/torch_npu 版本；
- Ascend 型号、`SocVersion`、P/D 卡数、TP/EP/DP；
- Decode batch、MTP speculative token 数、上下文长度、dtype；
- 启动命令及所有 QSA、MTP、graph、SP 环境变量；
- QSA、LightningIndexer、KV cache 和 graph 相关源码；
- bench、msprof、kernel_details、op_statistic、step_trace 结果。

### 3.2 固定默认配置

若用户未指定，先使用与 Worklog 同类的 Decode 口径：

```text
hardware = Ascend 910C
dtype = BF16（先确认权重和 cache dtype）
decode TP = 4
batch = 1
MTP = 3（若模型启用）
warmup >= 2
decode steps >= 30
seed = 2026
```

服务配置、镜像、CPU 绑核、graph 模式和环境变量必须冻结。任何不一致只能标记
为方向性比较。

## 4. 强制工作流

### Phase 0：冻结版本与开关

记录：

- commit、镜像、依赖版本、NPU 型号；
- TP/EP/DP、batch、上下文、MTP K、dtype；
- `VLLM_ASCEND_QSA_*`、`VLLM_ASCEND_ZERO_BUBBLE`、
  `VLLM_ASCEND_DRAFT_META_MULTISTREAM`、`VLLM_ASCEND_DECODE_SP`；
- QSA/LightningIndexer 的实际 eligibility；
- warmup、正式 step 数、采样方式和输出目录。

profile 中出现的 kernel 名称优先于脚本中的默认开关；必须检查“profile 已生效但
脚本未导出”的配置漂移。

### Phase 1：模型与调用链分析

只读读取并画出：

```text
decode model forward
  -> QSA module
  -> QSA metadata / LightningIndexer
  -> compact D-head / paged sparse attention
  -> QSA row store / cache update
  -> sigmoid-gate + output
  -> GDN/HC/MoE / sampling
  -> graph replay and next-step metadata
```

至少检查：

| 节点 | 必须记录 |
|---|---|
| QSA 分支 | 实际 Python 函数、触发条件、fallback |
| attention | kernel 名、head、page、top-k、compress ratio |
| store | 每层调用数、目标 cache 数、rows/slot shape |
| metadata | token-grid 或 per-request、请求数和 query span |
| D-head | input/output layout、bounds、contiguous/copy |
| gate | sigmoid/mul 是否单核 |
| indexer | SP 切分、direct metadata 是否命中 |
| graph | FULL/PIECEWISE、是否发生 eager fallback |

不要依据函数名判断命中；必须以源码调用链和 profile 双重确认。

### Phase 2：基线与指标

先做功能 smoke test，再使用相同输入执行至少两轮 Decode profile。主指标：

- 客户端 TPOT、Decode step P50/P99；
- `sample_recovered_tokens_kernel` 相邻间隔的中位数作为 step wall-clock；
- kernel 串行累计、计算、通信+壳、HCCL/AICPU；
- QSA 相关 kernel 的时延、次数、shape 变体；
- MTE2、Vector、Cube、block 数、HBM/L2；
- stream overlap、Communication(Not Overlapped)、Free；
- MTP acceptance、graph 命中率、eager fallback 次数。

Worklog 口径示例：1118 为 37 steps，1125 为 33 steps；1125 的 Decode kernel
28.59 ms/step，step wall-clock 22.05 ms，重叠度 1.30×。因此不能用 kernel
次数或串行累计替代墙钟。

### Phase 3：瓶颈定位

按以下顺序判断：

1. **graph/host 同步**：是否 `.tolist()`、D2H、graph miss 或每步 metadata 阻塞；
2. **launch/固定延迟**：是否每层多个小 kernel、每步少量 token；
3. **paged gather / metadata**：QSA sparse attention、bounds、block-table 查找；
4. **store/copy**：多个目标 cache、`cat`、`contiguous`、重复写；
5. **通信/多流**：QSA 输入 AG、decode SP、通信是否暴露；
6. **带宽/计算**：仅在 MTE2、Cube 或 Vector 明确饱和时选择 tiling/布局。

判据：

- `CloudQsaSparseAttention` 约 0.51 ms/step、MTE2 21%、block 24：
  更像 paged gather/launch 延迟，不是带宽瓶颈；
- QSA store 75→30 的收益来自减少 launch；
- metadata 约 0.48 ms/step且每步多次 token-grid kernel：优先 per-request；
- QSA gate 是独立 `Sigmoid`+`Mul`：优先单核融合；
- QSA 侧出现 `GatherV3`+`cat`+两次 `contiguous`：检查 direct metadata；
- 若 step wall-clock 未随 kernel 累计下降，优先检查 overlap 和 graph 命中。

### Phase 4：按优先级选择单一主优化方法

同一轮只选一个：

1. **QSA store 多目标发射**：QSA 每步 store 次数高，且多个目标 rows/slot
   长度一致。选择 `references/02`。
2. **QSA D-head sparse attention 路径收敛**：旧 D-head 分支、约束不明确或
   paged attention 接入不统一。选择 `references/01`。
3. **QSA metadata per-request**：query span 小、token-grid 二分和 kernel
   次数占主导。选择 `references/04`。
4. **QSA gate sigmoid+mul 融合**：两算子固定串行且输出可直接写 BF16。选择
   `references/03`。
5. **Li→QSA direct metadata**：已确认 `GatherV3/cat/contiguous` 是瓶颈且
   decode-only 合同满足。选择 `references/06`。
6. **QSA Prolog/KV layout/TP 异构**：前处理或 cache layout/stride 导致耗时、
   精度或 TP4 失败。选择 `references/07`。
7. **zero-bubble / draft metadata 多流**：QSA 本体不重，但 host 同步或 draft
   metadata 暴露在墙钟中。选择 `references/08`。

选择时输出一张决策表：证据、主方法、预计收益、条件、fallback、未选方法及原因。
不得把“QSA store + gate + metadata”同时称为本轮主优化。

### Phase 5：设计、开发和接入

设计必须冻结：

- 输入/输出 shape、dtype、stride、page、head、top-k、compress ratio；
- QSA/LI metadata 契约、rows/slot 对齐和 padding 语义；
- kernel grid、constexpr 分支、block 数、DMA 和 workspace；
- stream/event 依赖、graph capture 行为；
- eligibility、错误输入处理和 fallback；
- Python dispatch、环境开关、注册和构建依赖。

推荐顺序：

1. 先复现原路径并保存 profile；
2. 单独实现/编译/注册 kernel；
3. 单算子固定输入验证；
4. 接入 QSA Decode，保留旧路径开关；
5. clean build 与增量 build 均验证，避免陈旧 `op_kernel`；
6. 再做模型端到端 A/B。

### Phase 6：精度与安全验证

覆盖：

- 固定输入、随机输入、边界 rows/slots、空/短请求；
- batch 1、多个请求、query span 1/16/边界；
- page size 128/384、head 1..6、compress ratio/top-k 合法与非法组合；
- TP4、PD TP8→TP4、MTP target/draft；
- eligible 和 fallback；
- FULL graph replay 多次、padding bucket、多请求动态变化；
- BF16 输出、FP32 gate/accumulation、NaN/Inf。

检查：

- 输出逐元素误差、max abs/max rel/MSE；
- QSA cache rows、bounds、block table 和 slot mapping；
- top-k/argmax、MTP acceptance、生成 token；
- 多次 replay 确定性和 graph 命中；
- 不满足条件时是否安全回退，不能静默使用错误 layout。

### Phase 7：性能对比与交付

A/B 只改变一个主优化方法，保持模型、输入、版本、设备、并行、开关、warmup、
step 数和 profile 口径一致。报告至少包含：

| 层级 | 指标 |
|---|---|
| 服务 | TPOT、吞吐、请求延迟 |
| Decode | step wall-clock P50/P99、kernel 累计、overlap |
| QSA | attention/store/metadata/gate 时延和次数 |
| 硬件 | MTE2/Vector/Cube、HBM/L2、block/DMA |
| 正确性 | 误差、生成、acceptance、fallback |
| 风险 | eligibility、开关、graph、未归因收益 |

只有 step wall-clock 和客户端 TPOT 同方向，才可把 kernel 收益归因到服务收益。

## 5. 交付检查清单

- [ ] 输入、版本、开关和 profile 口径已冻结
- [ ] QSA Decode 调用链与实际 kernel 已核实
- [ ] 已区分计算、通信、launch、gather、host 同步
- [ ] 已选择且只选择一个主优化方法
- [ ] 有源码位置、关键代码、门控和 fallback
- [ ] 单算子和模型端到端精度通过
- [ ] clean/incremental build 结果一致
- [ ] step wall-clock、TPOT、kernel 和资源指标已对比
- [ ] 未归因项和后续验证项已单独列出
