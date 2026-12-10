---
name: ascend_operator_validation
description: >
  面向 Ascend NPU 上 Qwen3.8-Flash-Next 及相近大模型的工程稳定性与算子验证流程。
  覆盖模型/部署分析、可复现基线、稳定性瓶颈定位、单一主优化选择、算子开发与接入、
  精度/功能验证、性能对比、收益归因和回退交付。
---

# ascend_operator_validation

## 1. 技能目标

本 Skill 将一次“模型工程稳定性或算子性能问题”转化为可复现、可验证、可回退的闭环：

```text
版本/环境/模型分析
  → 固定实验合同与稳定性基线
  → 构建模型与算子调用图
  → 定位稳定性/性能瓶颈
  → 按优先级只选择一个 PRIMARY_METHOD
  → 设计、开发、构建和接入算子
  → 精度、功能、图捕获和故障回退验证
  → 同口径性能对比与收益归因
  → 交付报告、风险和下一轮候选
```

本技能中的“工程稳定性”包括：

- 构建产物与代码版本一致，不复用陈旧 `op_kernel`；
- 启动脚本、环境变量、实际 profile 和代码门控一致；
- P/D、TP/EP、KV cache、MTP、state、layout 和 collective 契约一致；
- graph capture/replay 不嵌套、不读脏 padding、不因首 token 或 metadata 变化回退 eager；
- 融合算子在不满足 shape/dtype/量化/运行形态时可解释地回退；
- 通信失败、sidecar 不可用、动态 shape 超限和算子加载失败时不崩溃、不死锁；
- 性能数字可复现、口径一致、收益可归因。

**强制约束：**

1. 瓶颈定位前不修改生产代码。
2. 每一轮只选择一个 `PRIMARY_METHOD`；其它修改只能是必要的修复、埋点或回退保护。
3. commit message 不能单独作为证据；至少完成 ancestry、符号、机制三项核对。
4. 未经同口径 A/B 的数据只写“方向/待归因”，不能写成确定收益。
5. 正确性、协议或稳定性不通过时，禁止进入性能结论。
6. 所有新路径必须有前置条件、命中观测、失败行为和原路径回退。

## 2. 适用范围与边界

### 2.1 适用范围

- Ascend 910C/相近平台上的 Qwen3.8-Flash-Next、Qwen4-Exp 或结构相近模型；
- vLLM/vllm-ascend 的 Prefill/Decode 分离（PD）、TP/EP/SP、MTP/speculative decode；
- QSA、GDN、HC、MoE、PLE、QKV/prolog、metadata 和自定义 Ascend C/Triton 算子；
- graph/cudagraph、异步调度、多流、HCCL/AICPU 壳、KV transfer 和多模态 sidecar；
- 单算子、子图、模型和服务层的功能/精度/性能验证。

### 2.2 非目标

- 没有源码、profile 或可重复输入时凭经验“猜”出优化；
- 只看 kernel 累计时间、不看 step 墙钟或客户端指标；
- 同时打开多个实验开关后把总收益归给某一项；
- 用放宽精度阈值掩盖布局、state、通信或脏 buffer 问题；
- 将 Worklog 中未在目标分支验证的 commit 当作当前分支能力。

## 3. Worklog 稳定性措施提取

| 稳定性主题 | Worklog 证据 | 复用 reference |
|---|---|---|
| commit/符号/机制三重核对 | §5、§6、§E，37/53 项完成三项核对 | [01-build-reproducibility.md](references/01-build-reproducibility.md) |
| 增量构建不复用陈旧 kernel | #80、`0162f7fe0`、§1.4.4 | [01-build-reproducibility.md](references/01-build-reproducibility.md) |
| 脚本、env、profile 漂移 | §1.4.5、`VLLM_*` 未登记、profile 反推 | [02-config-profile-consistency.md](references/02-config-profile-consistency.md) |
| 算子 eligibility、动态回退 | #54、#57、#59、#60、#73、§3.6 | [03-operator-eligibility-fallback.md](references/03-operator-eligibility-fallback.md) |
| P/D 异构 TP、KV/state/layout 契约 | #1、#2、#47/#48、§3.1、附录 bug 表 | [04-pd-kv-layout-contract.md](references/04-pd-kv-layout-contract.md) |
| KV 传输失败、重试、全量重传 | `98a246753`、`9ebed298f` | [05-kv-transfer-reliability.md](references/05-kv-transfer-reliability.md) |
| MTP cache-only、P/D 配置和异步时序 | #3、#8、#13、§3.1.3、§3.2.3 | [06-mtp-and-first-token-safety.md](references/06-mtp-and-first-token-safety.md) |
| graph capture、padding 清零、首 token graph 命中 | #7、`419a76db7`、§3.2.2 | [07-graph-capture-stability.md](references/07-graph-capture-stability.md) |
| zero-bubble、D2H、metadata 多流和 probe barrier | #6、#9、#14、`0e206f391` | [08-async-stream-and-probe-safety.md](references/08-async-stream-and-probe-safety.md) |
| 多模态 OPF/sidecar 与健康回退 | #49/#52/#53、`8e228559a`、附录 | [09-mm-sidecar-and-service-health.md](references/09-mm-sidecar-and-service-health.md) |
| 稳定性验证和收益归因 | §1.4、§1.4.4、§5 | [10-validation-and-attribution.md](references/10-validation-and-attribution.md) |

纯性能方法（QSA tiling、MoE fast path、QSA store 融合等）只有在其实现了明确的
eligibility、回退或 graph-safe buffer 契约时，才作为本 Skill 的稳定性候选；具体算子
算法细节应继续放在对应算子 Skill 的 references 中。

## 4. 输入要求

### 4.1 最小输入

| 输入 | 必填内容 |
|---|---|
| 代码 | 仓库、分支、HEAD、未提交改动、目标 commit |
| 镜像/软件 | 镜像 ID、CANN、驱动、固件、Python、PyTorch、TorchNPU、vLLM |
| 硬件 | SoC、卡数、HBM、互联、P/D、TP/EP/DP/PP/DCP |
| 模型 | 权重版本、模型实现文件、量化、激活/权重 dtype、MTP 配置 |
| 运行配置 | 启动脚本、所有 env、graph、通信、sidecar、cache 开关 |
| 负载 | prompt/output token、batch、并发、图片尺寸、warmup、正式次数、seed |
| 证据 | benchmark、profile、日志、kernel_details、op_statistic、step_trace |
| 目标 | crash/乱码/acceptance、TTFT、TPOT、吞吐、显存或单算子目标 |

缺失值写成 `UNKNOWN`。不得以代码默认值替代运行时值。

### 4.2 实验合同

```yaml
baseline:
  repo: "<repo>"
  branch: "<branch>"
  commit: "<sha>"
  image: "<image>"
  soc: "<soc>"
  p_d: "P<tp>/D<tp>"
  dtype: "<activation/weight>"
  workload: "<prompt/output/batch/concurrency>"
  warmup: <n>
  iterations: <n>
  seed: <n>
  env_snapshot: "<path>"
  build_mode: "clean|incremental"
primary_method: "<one method only>"
fallback: "<original path>"
```

## 5. 标准流程

### Phase 0：安全边界、版本和运行时快照

1. 记录代码 HEAD、镜像、设备、软件版本、启动命令和完整环境变量。
2. 保存 baseline profile、日志、模型输出、acceptance 和构建产物清单。
3. 对每个候选 commit 执行：

```bash
git merge-base --is-ancestor <commit> HEAD
git grep -l "<关键符号>" -- vllm_ascend csrc
git show <commit> -- <关键文件>
```

4. 记录 `source/default/script/profile` 四列的开关状态。
5. 若已有 crash、乱码、shape 错误、hang、OOM 或跨 rank 不一致，先进入稳定性修复，
   不做性能调优。

### Phase 1：模型、部署和算子调用图分析

至少建立两张图：Prefill 和 Decode。每个节点记录：

```text
输入 shape/dtype/layout
  → Python 调度/门控
  → 自定义算子或原生算子
  → stream/event/collective
  → 输出 shape/layout
  → 下游消费者与 fallback
```

必须查清：

- QSA/GDN/HC/MoE/PLE/MTP 的实际源码调用点；
- `QSA_CUBE_*`、`CLOUD_*`、`MTP_*`、`HC_*`、`DECODE_SP` 等门控；
- P/D 的 block/page、KV layer id、state pool、dtype、head 映射；
- graph capture 的 bucket、padding buffer、FULL/PIECEWISE 模式；
- operator 是否命中：以 profile 中的 kernel 名、调用次数、shape、stream 为准。

建议检索：

```bash
rg -n "VLLM_|CLOUD_|QSA_|MTP_|HC_|DECODE_SP|enforce_eager" .
rg -n "fused_experts|_can_.*fuse|fallback|try:|except ImportError" .
rg -n "ACLGraph|captur|padding|fill_\(0\)|wait_stream|record\(" .
rg -n "Mooncake|KV.*transfer|block_size|page_table|state" .
```

### Phase 2：稳定性与性能基线

先做功能基线，再做性能基线：

1. 冷启动、warmup、固定 seed，确认没有 crash/hang/乱码；
2. P/D 各至少 4 个 prefill forward / 33 个 decode step；
3. Decode 主指标使用相邻 `sample_recovered_tokens_kernel` 间隔中位数；
4. P 拆分计算、AICPU 壳、HCCL、AIV，不能跨口径直接相减；
5. 记录 kernel 集合、调用次数、shape 变体、stream、重叠度；
6. 记录 TTFT、TPOT/ITL、吞吐、MTP acceptance、显存峰值和故障次数。

建议基线表：

| 层级 | 必测指标 |
|---|---|
| 算子 | 平均/中位数、P99、调用次数、shape、dtype、stream |
| P | compute、AICPU 壳、HCCL、AIV、Communication(Not Overlapped)、Free |
| D | step wall-clock、kernel 累计、通信+壳、overlap ratio |
| 服务 | TTFT p50/avg、TPOT/ITL、吞吐、错误率、重试率 |
| 正确性 | max abs、MAE、相对误差、token、acceptance、cache hit |
| 稳定性 | 多次运行方差、graph hit/eager fallback、OOM、hang、sidecar 状态 |

### Phase 3：瓶颈定位

按以下顺序排查：

1. **版本/构建错误**：profile 与源码不一致，clean build 后消失；
2. **配置漂移**：profile 出现脚本未导出的 kernel，或门控未登记；
3. **协议/布局错误**：shape、stride、block、layer id、state 排布不一致；
4. **运行形态不满足**：融合算子输入不满足条件却没有回退；
5. **graph 稳定性**：padding 脏数据、nested capture、首 token eager 回退；
6. **同步/流**：D2H、event wait、probe 在首次运行触发集合通信；
7. **传输/服务**：失败不重试、sidecar 协议不匹配、健康状态未上报；
8. **计算/访存/launch**：只有在前面稳定后再定位纯性能瓶颈。

必要计算：

```text
overlap_ratio = kernel_accumulated / step_wall_clock
exposure = communication_not_overlapped / step_wall_clock
fallback_rate = fallback_calls / total_calls
graph_hit_rate = full_graph_replays / total_decode_steps
```

典型排除规则：

- kernel 累计下降但步墙钟不变：不是端到端收益；
- AICPU 壳下降但没有报文 shape 或源码证据：标记未归因；
- 不同聚合规则（如 1118 `rows3` 与 1125 `op_statistic`）只能判断方向；
- profile 中新增/消失 kernel 可能来自镜像或脚本，而非代码。

### Phase 4：按优先级选择单一主优化方法

先处理正确性和稳定性，再处理性能。候选评分：

```text
priority_score =
  failure_impact × exposed_time × evidence_strength × applicability × rollback_quality
```

决策表：

| 优先级 | 证据症状 | `PRIMARY_METHOD` |
|---:|---|---|
| P0 | 乱码、shape 错、越界、P/D KV/state 不一致 | `PD_KV_LAYOUT_CONTRACT` |
| P0 | 失败楔死、通信失败、sidecar 失联 | `TRANSFER_RELIABILITY_FALLBACK` |
| P0 | clean build 与增量 build 产物不同 | `CLEAN_BUILD_REPRODUCIBILITY` |
| P1 | profile 与脚本/env/源码不一致 | `CONFIG_PROFILE_CONSISTENCY` |
| P1 | 融合条件不满足、图捕获异常、kernel 加载失败 | `ELIGIBILITY_AND_FALLBACK` |
| P1 | graph miss、padding 脏数据、nested capture、首 token 尖峰 | `GRAPH_CAPTURE_STABILITY` |
| P2 | D2H/host 同步、metadata 或独立计算暴露 | `ASYNC_STREAM_OVERLAP` |
| P2 | MTP P/D 配置、draft cache、首 token 时序问题 | `MTP_FIRST_TOKEN_SAFETY` |
| P3 | 多模态 CPU 抢占、sidecar 不健康、预处理回退 | `MM_SIDECAR_HEALTH` |
| P4 | 稳定性已通过但单算子仍慢 | 选择对应算子 Skill 的一个方法 |

选择规则：

```text
若 correctness/stability risk > 0：
    只选修复该风险的一个方法，性能方法全部延期
否则：
    选择 exposed wall-clock 最大且证据最强的方法
若收益接近：
    选改动边界最小、回退最明确、可观测性最好的方法
```

将选择写入 `selected_method.md`：

```yaml
primary_method: "<one method>"
evidence:
  - "<profile/log/source evidence>"
deferred_methods:
  - "<not selected>"
reason_not_selected:
  - "<reason>"
fallback: "<original path>"
```

### Phase 5：设计、算子开发和接入

先冻结优化合同：

- 输入输出 shape、dtype、layout、stride、state、量化 scale；
- 适用阶段（P/D）、TP/EP/DP、batch/token 范围；
- graph/capture、stream/event、collective 顺序；
- env 默认值、脚本导出、命中日志；
- fallback 和异常后永久禁用/单请求禁用策略；
- 性能和精度 gate。

实现顺序：

1. Python 调度、门控、配置和回退；
2. Triton/原生 ACLNN 小算子；
3. 只有确有必要时进入 Ascend C/CANNBot kernel；
4. 编译注册、clean build、最小单算子运行；
5. 子图接入，再做模型和服务验证。

实现检查：

- `CONFIGURE_DEPENDS`/`DEPENDS` 覆盖所有源文件；
- 自定义 kernel 的 tiling key 与 runtime shape 一致；
- graph bucket 的 padding 每次 replay 都清零或明确初始化；
- P/D 全 rank 对启用/禁用结论一致；
- probe 在 model build 阶段执行，不在运行期首次触发 collective；
- 所有不满足条件的输入可回退，不静默产生错误输出。

### Phase 6：精度、功能和稳定性验证

四层验证：

1. **单算子**：正常、边界、空/尾块、非整除、不同 dtype/shape；
2. **子图**：QSA/GDN/MoE/MTP/通信链，比较中间输出、layout、route、state；
3. **模型**：短长 prompt、batch、P/D 异构 TP、graph/eager、MTP 开关；
4. **服务**：冷请求、prefix cache、并发、重试、sidecar 失联、节点异常。

强制场景：

- P TP8 / D TP4、block/page 768/1536/384 等实际部署组合；
- MTP P cache-only、D proposal、P/D 同开同关、draft 权重一致；
- graph capture bucket 的 `batch_size < input_batch_size`；
- QSA page table 超限触发 Triton 回退；
- fusion 不满足 dtype、bias、quant、head、token 条件；
- KV transfer 失败、空值、部分 block、prefix cache 命中；
- sidecar .so 缺失、非 RGB、超尺寸、协议版本不一致；
- 3 次以上重复运行，检查 variance、graph hit、fallback rate。

精度标准使用项目已有的 `atol/rtol`；不得自行放宽。额外检查：

- route index、expert count、top-k tie-breaking；
- P/D cache token 对齐、layer id、state layout；
- fused join 的舍入位置；
- MTP 输出序列和 acceptance；
- fallback 前后结果一致；
- 不允许出现 NaN/Inf、AIVEC trap、死锁或 silent corruption。

### Phase 7：性能对比和归因

只改变 `PRIMARY_METHOD` 及其必要开关。baseline/candidate 必须：

- 同一镜像、设备、代码基线、输入、seed、warmup、正式次数；
- clean build 或两侧都明确为同一增量构建；
- 使用相同 profile 聚合规则；
- 先过精度/稳定性 gate，再比较性能。

报告：

| 指标 | Baseline | Candidate | Delta | 证据/归因 |
|---|---:|---:|---:|---|
| 算子 latency / calls | | | | kernel/shape |
| P compute /fw | | | | step trace |
| P exposed communication | | | | HCCL/AICPU |
| D step wall-clock | | | | `sample_recovered_tokens_kernel` |
| overlap ratio | | | | stream timeline |
| TTFT/TPOT/吞吐 | | | | client benchmark |
| graph hit/fallback rate | | | | runtime log |
| error/retry/OOM/hang | | | | service log |
| precision/acceptance | | | | golden |

归因等级：

- **强**：同一口径 A/B、源码改动和 profile kernel/次数三者吻合；
- **中**：方向一致但存在 shape/聚合差异；
- **弱**：只有客户端或单次采集变化；
- **未归因**：代码 diff 找不到机制，或构建/镜像/脚本同时变化。

## 6. References 方法索引

| [00-stability-method-catalog.md](references/00-stability-method-catalog.md) | 全量稳定性措施目录、commit 映射和回归资产 |
| 文件 | `PRIMARY_METHOD` | 主要问题 |
|---|---|---|
| [01-build-reproducibility.md](references/01-build-reproducibility.md) | `CLEAN_BUILD_REPRODUCIBILITY` | 陈旧 kernel、增量构建不可复现 |
| [02-config-profile-consistency.md](references/02-config-profile-consistency.md) | `CONFIG_PROFILE_CONSISTENCY` | 脚本、env、profile 漂移 |
| [03-operator-eligibility-fallback.md](references/03-operator-eligibility-fallback.md) | `ELIGIBILITY_AND_FALLBACK` | 不支持 shape/quant/graph 时错误或无回退 |
| [04-pd-kv-layout-contract.md](references/04-pd-kv-layout-contract.md) | `PD_KV_LAYOUT_CONTRACT` | 异构 TP、KV/state/page 错配 |
| [05-kv-transfer-reliability.md](references/05-kv-transfer-reliability.md) | `TRANSFER_RELIABILITY_FALLBACK` | 传输失败、重试、死锁 |
| [06-mtp-and-first-token-safety.md](references/06-mtp-and-first-token-safety.md) | `MTP_FIRST_TOKEN_SAFETY` | MTP cache、首 token、P/D 配置 |
| [07-graph-capture-stability.md](references/07-graph-capture-stability.md) | `GRAPH_CAPTURE_STABILITY` | nested capture、脏 padding、graph miss |
| [08-async-stream-and-probe-safety.md](references/08-async-stream-and-probe-safety.md) | `ASYNC_STREAM_OVERLAP` | D2H、stream/event、probe hang |
| [09-mm-sidecar-and-service-health.md](references/09-mm-sidecar-and-service-health.md) | `MM_SIDECAR_HEALTH` | 多模态 sidecar、OPF、健康回退 |
| [10-validation-and-attribution.md](references/10-validation-and-attribution.md) | `VALIDATION_AND_ATTRIBUTION` | 统一验证、性能口径和收益归因 |

## 7. 交付物与停止条件

每轮至少交付：

1. `environment_snapshot.md`：版本、镜像、硬件、env、启动命令；
2. `operator_graph.md`：P/D 调用链、shape、dtype、stream、fallback；
3. `baseline.json`、`candidate.json` 和原始 profile 路径；
4. `bottleneck.md` 与唯一 `selected_method.md`；
5. 算子代码、构建日志、注册/部署记录；
6. `precision_report.md`、`stability_report.md`；
7. `performance_comparison.md`、未归因项和下一轮候选。

遇到以下情况必须停止实现并回到分析：

- 找不到实际调用点或 profile 与源码对不上；
- P/D 或 operator contract 未冻结；
- clean build 与增量 build 产物不同且未解释；
- 只有 kernel 累计收益，墙钟没有收益；
- 发生精度、acceptance、graph hit、回退率或服务稳定性回归；
- 不能可靠回退，或需要同时修改两个以上主优化。
