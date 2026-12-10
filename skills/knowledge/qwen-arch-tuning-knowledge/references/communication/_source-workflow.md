# qwen_communication_optimization

## 技能目标

面向 Qwen3.8-Flash-Next 及结构相近的分离式 Prefill/Decode（PD）推理系统，系统分析并优化不同 NPU 之间、不同并行 rank 之间的数据传输。覆盖：

1. 模型与部署拓扑分析；
2. 通信基线测量；
3. 通信瓶颈定位；
4. **按优先级选择一个主优化方法**；
5. 通信相关算子或调度代码开发；
6. 精度、协议和跨 rank 正确性验证；
7. 性能对比、收益归因和回退建议。

本技能基于 `qwen38_optimization_worklog.md` 提炼。Worklog 中未提供完整源码时，只引用已确认的文件、符号、commit 和 profiling 证据，不把推测写成已验证结论。

## 范围

### 重点范围

- P NPU → D NPU 的 KV / MTP KV 传输；
- PD 异构 TP 下的 block、cache layout 和传输配对；
- TP/EP 之间的 AllGather、ReduceScatter、AllReduce、All-to-All；
- 通信与 MatMul、MoE、共享专家的融合或重叠；
- 将全量 logits 传输改为局部归约；
- 避免通信前后的 Host 同步、D2H/H2D 阻塞；
- PLE 等 Host pinned memory/UVA 传输作为“相邻传输场景”单独标注。

### 非重点范围

纯计算优化（例如 QSA tiling、GDN kernel、普通 elementwise 融合）只有在其直接改变传输量、传输次数或通信暴露时间时才纳入。图片预处理 sidecar、OPF 等进程间/Host 侧优化不作为跨 NPU 主方法，但可作为外围系统因素记录。

## Worklog 提取清单

下表是从输入 Worklog 中筛出的传输、通信、同步和传输契约相关条目；同一条目可能同时属于多个优化层。

| Worklog 条目 | 提取内容 | Reference |
|---|---|---|
| #1 | PD TP 异构、QSA/Mamba block 配对 | `pd-kv-transfer-and-heterogeneous-layout.md` |
| #2 | 首 token KV injection、prefix-cache offset/truncate | `first-token-kv-reuse.md` |
| #3、#8 | Prefill MTP cache-only、skip spec tokens、异步建 draft KV | `async-prefill-mtp-kv.md` |
| #5、#17、#20 | MoE AG/RS、dispatcher 内聚、MC2/集合通信选择 | `moe-agrs-communication.md` |
| #10 | vocab-shard local argmax 后再归约 | `local-argmax-reduction.md` |
| #6、#14 | zero-bubble、采样后 D2H 与 bookkeeping 重叠 | `zero-bubble-and-d2h-overlap.md` |
| #15、#16、#17 | shared expert 多流、分片 router/top-k、AG/RS pacing | `shared-expert-overlap-dispatcher.md` |
| #18、#19 | TP edge AGMM/MMRS，GDN out_proj MatMul+RS | `tp-edge-mmrs-agmm.md` |
| #44、#45、#46 | PLE offload、UVA prefetch、lookup out 直写 | `ple-uva-prefetch.md` |
| #47、#48 | 细粒度 APC、KV page/block 粒度和独立 region | `kv-cache-granularity-and-transfer-contract.md` |
| #54 | Decode MoE dispatch/GEMM/combine 单算子融合 | `cloud-moe-fusion.md` |
| #55 | 共享专家填充 EP dispatch 窗口 | `shared-expert-overlap-dispatcher.md` |
| #71 | Decode SP on MC2，减少 TP/EP 往返 | `decode-sp-on-mc2.md` |
| §2.6/附录 bug 修复 | 传输重试、全量重传、空值守卫、KV connector 保护 | `kv-transfer-reliability-and-fallback.md` |

QSA cube tiling、GDN/GDN v2、QSA store 融合等只在其改变通信前后数据物化或调用次数时作为关联证据，不单独列为本技能的跨 NPU 主方法。

## 关键术语

| 术语 | 含义 |
|---|---|
| P/D | Prefill/Decode 节点或 NPU 集群 |
| TP/EP/DP | Tensor/Expert/Data Parallel |
| exposed communication | 未被计算重叠、直接进入关键路径的通信时间 |
| 通信壳 | `allgatherAicpuKernel`、`reduce_scatterAicpuKernel` 等 Host/AICPU 调度和通信封装时间 |
| transfer contract | 传输双方必须一致的 dtype、shape、block size、layer id、layout、offset 和版本 |
| 主优化方法 | 本轮唯一承担收益归因的优化策略；其它改动只允许是必要的修复、埋点或回退保护 |

## 输入要求

开始分析前收集以下信息；缺失项应标记为“未知”，不能自行补全：

### 1. 模型和运行环境

- 模型版本、权重 dtype、量化类型；
- vLLM/vllm-ascend、PyTorch、TorchNPU、CANN 版本；
- NPU 型号、每卡 HBM、NPU 数量和互联拓扑；
- P/D 的 TP、EP、DP、PP、DCP；
- Prefill/Decode 是否使用不同 TP；
- MTP/speculative decode 配置。

### 2. 传输契约

- KV cache 的 block size、page size、num KV heads、dtype；
- target/MTP cache 是否独立；
- P/D 的 layer id、block id、token range 配对规则；
- 通信 group（TP/EP/DP）和 collective 顺序；
- 开关和实际生效状态。不能只看 env 默认值，必须用 profile 中的 kernel 名、次数或日志确认。

### 3. 性能数据

至少提供：

- 客户端 TTFT、TPOT/ITL、吞吐；
- P 侧 prefill forward 数和平均耗时；
- D 侧 decode step 数和步墙钟；
- `hcom_*`、AICPU 通信壳、AivKernel 的耗时和调用次数；
- kernel stream、通信是否重叠；
- shape、dtype、block 数、rank 数；
- 精度 golden 和接受率（启用 MTP 时）。

## 标准流程

### Phase 0：建立安全边界和版本证据

1. 固定代码 HEAD、镜像、启动脚本和环境变量。
2. 对每个候选优化执行三项核对：
   - commit 是否在目标分支 ancestry 中；
   - 关键符号/文件是否存在；
   - 代码机制是否与描述一致。
3. 记录开关的默认值、脚本值和 profile 实际值。三者不一致时，以 profile 为实际生效证据，并报告风险。
4. 修改前保存 baseline 配置、profile 和精度结果。

### Phase 1：构建模型传输图

将每条数据流写成：

```text
producer rank/NPU
  -> buffer/layout/block contract
  -> transport primitive
  -> consumer rank/NPU
  -> next compute
```

至少画出：

- P→D target KV；
- P→D MTP KV；
- TP 边界的 AG/RS/AR；
- EP MoE dispatch/combine；
- logits 或 token metadata 的跨 rank 流；
- 传输前后的同步点、stream 和 event。

区分“真实传输量”和“调度壳耗时”：AICPU kernel 时间会被 Host 调度放大，不能直接当作网络字节量。

### Phase 2：统一口径测量基线

固定模型、输入 token、输出 token、batch、并发、dtype、TP/EP、warmup、正式次数和随机种子。推荐：

- P：至少 4 个 prefill forward，报告计算、AICPU 通信壳、HCCL、AivKernel；
- D：至少 33 个 decode step，报告计算、通信+壳、kernel 累计和步墙钟；
- 步墙钟：相邻 `sample_recovered_tokens_kernel` 间隔中位数；
- 同一算子跨版本比较必须使用相同的聚合规则、shape 变体和调用次数。

建议记录：

| 类别 | 指标 |
|---|---|
| 客户端 | TTFT p50/avg、TPOT/ITL、吞吐、MTP acceptance |
| P | forward 平均、Communication(Not Overlapped)、Overlapped、Free |
| D | step 墙钟、kernel 累计、重叠度 |
| 通信 | primitive、group、bytes、calls、exposed ms |
| 资源 | MTE2/MTE3、Cube/Vector、block 数、stream/event |
| 正确性 | max abs、MAE、相对误差、输出 token、cache 命中 |

### Phase 3：瓶颈分类

按以下顺序判定，不要看到通信 kernel 名就直接做通信优化：

1. **协议/布局错误**：shape、stride、block 配对、layer id 或 prefix-cache offset 错误；
2. **传输量过大**：全量 logits、重复 KV、重复 AG/AR、AllReduce 返回不必要的数据；
3. **通信次数过多**：小 token 场景下大量 launch、dispatch/combine 分裂；
4. **通信未重叠**：通信与独立 GEMM/共享专家在同一关键路径；
5. **通信-计算边界物化**：GEMM partial 结果写回 HBM 后再 RS；
6. **Host 同步/调度壳**：D2H、`.tolist()`、event 等待或 AICPU 调度暴露；
7. **伪瓶颈**：通信时间下降但墙钟不变，或 kernel 累计下降但 overlap 变差。

### Phase 4：按优先级选择一个主优化方法

本轮只选择一个主方法；不得同时打开多个未验证开关并把总收益归因给其中任意一个。

优先级：

| 优先级 | 条件 | 首选方法 |
|---:|---|---|
| 0 | 传输结果错误、偶发乱码、cache 读错 | `pd-kv-transfer-and-heterogeneous-layout.md` |
| 1 | 能证明有冗余数据或重复返回 | `local-argmax-reduction.md`、`first-token-kv-reuse.md` |
| 2 | 传输与计算之间有可消除的物化/边界 | `tp-edge-mmrs-agmm.md`、`moe-agrs-communication.md` |
| 3 | 小 token、多次 dispatch/combine 或通信 launch 暴露 | `cloud-moe-fusion.md` |
| 4 | 通信和独立计算资源互斥且时间窗口稳定 | `shared-expert-overlap-dispatcher.md`、`async-prefill-mtp-kv.md` |
| 5 | Host 镜像或 D2H/H2D 阻塞关键路径 | `zero-bubble-and-d2h-overlap.md` |
| 6 | 显存受限导致 Host↔NPU 传输 | `ple-uva-prefetch.md`，并明确它不是 NPU↔NPU 方法 |

选择规则：

```text
若 correctness risk > 0：先修协议，禁止性能归因
否则按“可消除字节数 > 可消除调用数 > exposed time > 实施风险”排序
若两项得分接近：选择回退路径更明确、改动边界更小的一项
```

### Phase 5：实现和接入

1. 冻结输入输出、shape、dtype、layout、通信 group 和 fallback contract。
2. 优先在 Python 调度/调用层做最小改动；必须改变 kernel 时再进入 Ascend C/Triton 开发。
3. 所有跨 rank 方案都要有：
   - 运行前 probe 或能力检查；
   - 全 rank 一致的启用/禁用决定；
   - 不满足条件时的原路径回退；
   - timeout、重试或降级策略；
   - 关键 shape 和计数日志。
4. 融合算子不能只通过 commit message 验证。确认实际 profile 出现目标算子和预期次数。
5. 仅为验证而增加的开关、日志和 probe 不得改变 baseline 口径。

### Phase 6：精度与传输正确性验证

分四层执行：

1. **primitive 层**：固定 rank 数、shape、dtype，比较 AG/RS/AR/融合算子的输出；
2. **cache 层**：冷请求、prefix-cache 命中、部分命中、尾 block、不同 page/block size；
3. **模型层**：随机输入、多 batch、长短 prompt、P/D 异构 TP、MTP 开关组合；
4. **服务层**：真实请求、并发、重试、节点延迟、首 token、后续 token、接受率。

必须覆盖：

- P/D 同开同关的 MTP KV；
- `num_computed_tokens > 0` 的 prefix-cache 配对；
- vocab-parallel 分片边界和 argmax tie-breaking；
- padding、非整除 token 数和最后一个 block；
- 通信失败时全 rank 一致回退。

### Phase 7：性能对比和归因

输出 baseline、candidate、delta、统计口径和是否可归因。推荐表：

| 指标 | Baseline | Candidate | 变化 | 归因可信度 |
|---|---:|---:|---:|---|
| P exposed communication | | | | |
| D step wall time | | | | |
| communication calls | | | | |
| communication bytes | | | | |
| overlap ratio | | | | |
| TTFT/TPOT | | | | |
| precision/acceptance | | | | |

归因规则：

- 同一口径、同一 shape、开关 A/B 才能给出强归因；
- 1118/1125 这类聚合口径不同的历史数据只能判断方向；
- AICPU 通信壳下降但没有源码或报文 shape 证据时，标记“未归因”；
- kernel 累计下降而步墙钟不变，不能写成端到端收益；
- 客户端收益大于 profile 收益时，检查上下文、并发和测试窗口差异。

## 方法索引

| Reference | 适用问题 | 类型 |
|---|---|---|
| [communication-evidence-and-metrics.md](references/communication-evidence-and-metrics.md) | 建立通信基线、口径和证据等级 | 分析规范 |
| [pd-kv-transfer-and-heterogeneous-layout.md](references/pd-kv-transfer-and-heterogeneous-layout.md) | P/D 异构 TP、KV block/layout 错配 | P↔D NPU |
| [kv-cache-granularity-and-transfer-contract.md](references/kv-cache-granularity-and-transfer-contract.md) | KV page/block 粒度、region 别名和传输元数据 | P↔D NPU |
| [first-token-kv-reuse.md](references/first-token-kv-reuse.md) | 首 token 等待 KV 传完 | P↔D NPU |
| [async-prefill-mtp-kv.md](references/async-prefill-mtp-kv.md) | MTP draft KV 建立和传输阻塞 | P↔D NPU |
| [kv-transfer-reliability-and-fallback.md](references/kv-transfer-reliability-and-fallback.md) | 传输失败、重试、全量重传和降级 | P↔D NPU |
| [moe-agrs-communication.md](references/moe-agrs-communication.md) | Prefill MoE 的 AG+RS | EP collective |
| [tp-edge-mmrs-agmm.md](references/tp-edge-mmrs-agmm.md) | TP 边界 AG/RS 与 GEMM 物化 | TP collective |
| [shared-expert-overlap-dispatcher.md](references/shared-expert-overlap-dispatcher.md) | 通信窗口与共享专家重叠 | EP/stream |
| [cloud-moe-fusion.md](references/cloud-moe-fusion.md) | Decode 小 token 的 MoE 通信 launch | EP fused op |
| [decode-sp-on-mc2.md](references/decode-sp-on-mc2.md) | Decode SP 下减少 TP/EP 往返 | TP/EP collective |
| [local-argmax-reduction.md](references/local-argmax-reduction.md) | 避免全量 vocab logits 通信 | TP reduction |
| [zero-bubble-and-d2h-overlap.md](references/zero-bubble-and-d2h-overlap.md) | Host 同步/D2H 暴露 | Host↔NPU adjacent |
| [ple-uva-prefetch.md](references/ple-uva-prefetch.md) | Host pinned memory lookup | Host↔NPU adjacent |

## 交付物

每次执行至少产出：

1. `communication_topology.md`：拓扑、数据流、transfer contract；
2. `baseline.json` 和 `candidate.json`；
3. `bottleneck.md`：证据、分类、排除项；
4. `selected_method.md`：唯一主优化方法及未选择原因；
5. `precision_report.md`；
6. `performance_comparison.md`；
7. 代码变更、开关、回退路径和风险清单。
