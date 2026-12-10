---
doc_id: hongteng-plan-skill-library
doc_type: plan_skill_library
version: 0.1
updated: 2026-12-09
applies_to: [plan]
inputs: [Signature, Diagnosis, Contract, Scope]
outputs: ["PlanCandidate[]"]
retrieval_keys:
  - topology_capacity
  - prefix_cache
  - scheduling_pipeline
  - link_prefetch
  - prefill_path
  - vector_fusion
  - branch_coverage
  - graph_metadata
  - sampling
  - generation_policy
  - operator_fusion
  - kernel_implementation
  - communication_scheme
  - spec_decode
  - quantization_layout
not_for: [diagnosis, final_verdict]
related_sources: []
---

# RSI Plan Skill Library：从 Signature 到可行 Plan

> `doc_type: plan_skill_library`：plan 步骤使用的技能库，不是流程说明，也不是诊断方法。
> 输入：诊断步骤产出的 `Signature` / `Diagnosis`。
> 输出：`PlanCandidate[]`（候选 Plan，不是决定）。

## 1. Skill 字段

```text
id, title, layer
when:
  signals[]        # 诊断信号
  signature[]      # 可执行条件（算子/计数/比率/结构）
  scope            # 模型/引擎/硬件/阶段
plan:
  surface          # engine/operator/quant/spec_decode/launch/env
  change           # 最小改动
  guards[]         # 触发守卫
  fallback         # 回退方式
expect:
  metric, direction, range
  evidence         # verified / hypothesis / measured
invariants[]       # 不应变化的东西
boundary[]         # 失效条件
equivalence        # bit_exact/math_equiv/controlled_loss/distribution_change
conflicts[]        # 不能同轮叠加的 skill
status             # verified/hypothesis/refuted
```

## 2. 技能卡

### OPT-01 拓扑与容量定标（L1）

**when**

- signals：`COMPUTE_SATURATED`、`THROUGHPUT_CAP`、`MEM_PRESSURE`；
- signature：P/D 算力或排队失衡；长请求被 batch/通信上限切段；显存余量不足导致 OOM/抢占；max-model-len 明显高于业务长度。

**plan**

- surface：`env`（部署/启动配置）；
- change：按 P/D 实际画像重配非对称拓扑；batch token 按 block 对齐；预留驱动显存裕量；按角色模板化启动参数；关闭有硬限制的融合通信开关或换通信组合；
- guards：容量/显存/拓扑合法性；单变量只改拓扑或只改 batch 预算；
- fallback：切回原启动脚本。

**expect**：吞吐上升，P/D 排队下降；容量数字是上限，不是保证。

**boundary**：零拆块是批次概念，不是单请求；max-model-len 只需覆盖业务最长输入；不同 PD 配比不可直接比。

**equivalence**：配置变更，无输出语义变化（`bit_exact`）。

**conflicts**：同轮不要同时改 TP/EP、batch、通信开关；否则无法归因。

---

### OPT-02 前缀稳定与前缀缓存（L2）

**when**

- signals：`PREFIX_MISS`、`TTFT_HIGH`；
- signature：多轮/共享前缀占比高；续轮命中率骤降；模板布尔开关在 system 头部改变字节；首轮未按 block 对齐。

**plan**

- surface：`engine` / `launch`；
- change：让 system 头部跨布尔开关字节稳定，差异只放末尾；首轮公共前缀按 block 对齐；协调器补丁修正尾块丢弃/状态保存；开启前缀缓存；
- guards：模板差异位置、block 对齐、会话是否回同一 P 节点；
- fallback：移除自定义模板/恢复上游协调器。

**expect**：续轮 Prefill/TTFT 下降，命中率上升；必须用 `/metrics` 实测命中率，不按理论推断。

**boundary**：`reasoning_effort` 等参数也可能改写前缀，需单独核对；跨轮命中还取决于缓存驻留和路由。

**equivalence**：模板只改提示组织，不改生成语义；需验证输出一致性。

**conflicts**：与 scheduling/路由改动同轮会混淆命中率归因。

---

### OPT-03 会话粘性与流水调度（L3）

**when**

- signals：`HOST_BOUND`、`SCHED_QUEUE`、`LONG_TAIL`；
- signature：多轮会话溢出到其他节点导致冷重算；工具续轮与首轮同优先级；请求间有 200–400ms CPU 空泡。

**plan**

- surface：`engine`（前端代理/路由）；
- change：会话粘性 + 预算化溢出；工具续轮最高优先级；按完成时间估计提前放行隐藏 CPU 空泡；
- guards：剩余耗时 ≤ lead 上限；大请求收紧；保证不改 logits；
- fallback：切回直连引擎/旧代理。

**expect**：溢出与空泡下降，Agent TTFT P90 改善；lead 是上限不是保证。

**boundary**：调度不改变模型输出；图片/工具策略要分开分析；过早早放行会 chunk 交错。

**equivalence**：`bit_exact`（不改生成）。

**conflicts**：与 prefix cache 改动同轮会混淆 TTFT。

---

### OPT-04 目标节点预取与多级缓存（L4）

**when**

- signals：`TTFT_HIGH`、`HOST_BOUND`；
- signature：请求抵达后串行拉取图片/文件 150–400ms；预取向所有 Pod 广播导致 N 倍流量。

**plan**

- surface：`engine`；
- change：请求到达即异步单播到已选/预测节点；去重、原子写、多级缓存；改派时二次预取；
- guards：目标节点、缓存未命中、失败降级同步拉取；
- fallback：停用 prefetch。

**expect**：隐藏 I/O 等待，带宽放大下降；视觉处理参数变化不算纯缓存收益。

**boundary**：处理缓存容量 ≠ 特征命中量；后台下载可能失败。

**equivalence**：`bit_exact`（输入不变）。

**conflicts**：与图像预处理改动同轮需分开。

---

### OPT-05 Prefill 路径调优（L5）

**when**

- signals：`PREFILL_SLOW`、`TTFT_HIGH`、`SLOW_PATH`；
- signature：长上下文/跨 KV 边界回落慢路径；TP 多 rank 重复索引筛选；慢路径阈值不适配当前长度分布。

**plan**

- surface：`operator` / `engine`；
- change：慢路径阈值重新定标；跨边界块拆分（前段快路径/后缀慢路径）；TP 按查询行分片索引；快路径守卫；
- guards：长度、行数、dtype、TP 形态、压缩比、特殊层；
- fallback：还原 dispatch/qsa 文件。

**expect**：长序列 Prefill 下降；分片索引减少重复计算。

**boundary**：分片维度/稀疏预算若改变，注意力输出可能变；不能声称 bit-exact；短后缀/特殊层回退。

**equivalence**：默认 `math_equiv` 或 `controlled_loss`，必须给反例测试/窗口；预算参数单独点名。

**conflicts**：与采样/量化数值改动同轮不可归因。

---

### OPT-06 向量算子多行融合（L6）

**when**

- signals：`FRAG_KERNELS`、`TPOT_HIGH`；
- signature：一组逐行 launch 的小 kernel 占设备时间 10%+；每步大量 ZerosLike/中间 tensor。

**plan**

- surface：`operator`；
- change：多行/平铺融合；分块 gate/norm 融合；消除 ZerosLike；守卫条件外回退原实现；
- guards：dtype、维度、行数范围、连续性、stream；
- fallback：环境变量关闭融合。

**expect**：单步 kernel 时间下降，launch 次数下降；必须核到最终绑定处（打包 ≠ 接线）。

**boundary**：融合只省 launch/中间访存；已被重叠隐藏时墙钟收益可能≈0；守卫不满足必须回退。

**equivalence**：`bit_exact` 或 `math_equiv`（需输出比对）。

**conflicts**：与 graph/metadata 改动同轮可能改变 capture 行为。

---

### OPT-07 Mode 分支覆盖与布局优化（L7）

**when**

- signals：`SLOW_PATH`；
- signature：算子入口只特判 prefill/decode，spec/其他 mode 落入上游慢路径；非连续权重 gather 每步固定耗时。

**plan**

- surface：`operator`；
- change：补齐 mode 分支；权重预排布为通道连续；短卷积状态/输入 tap 合并；
- guards：mode 枚举、布局、dtype、shape、层类型；
- fallback：回退上游实现。

**expect**：该 mode 的单步耗时下降；分支覆盖表要列全。

**boundary**：mode 枚举 >2 时最容易漏测；布局变换必须 bit-exact 验证。

**equivalence**：`bit_exact`（需 torch.equal/逐比特）。

**conflicts**：与其它算子融合同轮不可归因。

---

### OPT-08 元数据复用与静态图（L8）

**when**

- signals：`HOST_BOUND`、`TPOT_HIGH`；
- signature：每步 AI_CPU 算子多；shape 守卫硬编码只适配某 TP；动态图重捕获。

**plan**

- surface：`engine`；
- change：放宽 shape 守卫为集合；跨层 metadata 模板复用 + clone 隔离；静态图档位；复用失败计数；
- guards：capture 状态、行数、dtype、索引宽、层、tensor 身份；
- fallback：关闭复用开关。

**expect**：AI_CPU 算子数/时间下降；必须统计 bypass，防止静默全绕过。

**boundary**：任何一条复用条件不满足走原生；clone 必须独立 data_ptr。

**equivalence**：`bit_exact`。

**conflicts**：与 graph capture/融合改动同轮会混淆。

---

### OPT-09 采样与分词（L9）

**when**

- signals：`AICPU_SAMPLER`、`TPOT_HIGH`；
- signature：全词表 softmax+sort+cumsum 单步 >1ms；k 参数从 NPU 张量读取造成同步；分词单进程。

**plan**

- surface：`operator` / `engine`；
- change：top-k 候选集内 softmax/cumsum；CPU 侧直读参数；分词并行；超限回退全词表；
- guards：`max_k` 上限、候选集、dtype、batch；
- fallback：还原采样文件。

**expect**：采样链时间下降；注意 top-p 语义可能改变。

**boundary**：候选集重归一化会改变 top-p；topk 并列截断不同；不能声称“整条采样无同步”。

**equivalence**：`controlled_loss` 或 `distribution_change`；必须给反例窗口 + 人审。

**conflicts**：与 generation policy 同轮会混淆输出分布。

---

### OPT-10 生成收尾策略（L10）

**when**

- signals：`LONG_TAIL`、`TTFT_HIGH`；
- signature：中间轮长文占 Agent TTFT P90 主要部分；输出长度分布拖尾。

**plan**

- surface：`engine`；
- change：有界窗口 logits 偏置；窗口外严格零偏置；环境变量控制阈值/斜率；
- guards：生成长度、偏置类型、工具调用/思考链；
- fallback：阈值设 0。

**expect**：长尾输出/Agent TTFT 下降；每个偏置条件与上限不同，逐个列。

**boundary**：分布改变；可能影响工具调用/格式；不能与采样集合改动混算。

**equivalence**：`distribution_change`，必须人审。

**conflicts**：与 OPT-09 同轮不可归因。

### OPT-11 算子融合/替换（L6/L5）

**when**

- signals：`FRAG_KERNELS`、`TPOT_HIGH`、`PREFILL_SLOW`；
- signature：两个及以上相邻算子共享输入/中间 tensor；单算子调用次数固定但每次只有几十 µs；中间 tensor 有 HBM 往返；同一语义已有融合算子/云算子可用。

**plan**

- surface：`operator`；
- change：把相邻小算子（norm+rope、norm+out_proj、gate+combine、conv+silu、embedding 掩码+查表、路由+专家 GEMM）合成一个算子，或替换为已有融合算子；
- guards：shape/dtype/stride/层类型/模式/精度合约；
- fallback：保留原两段实现，按开关回退。

**expect**：算子数/launch 数下降，中间 HBM 减少；如果链路已被重叠隐藏，墙钟收益可能≈0，必须看 wall。

**boundary**：融合改变数值累加顺序时需等价性验证；打包不等于接线，必须核到最终绑定；融合后可能把并行流串行化。

**equivalence**：优先 `bit_exact`；`controlled_loss` 必须给窗口。

**conflicts**：与 kernel 实现改动同轮会混淆。

---

### OPT-12 Kernel 实现优化（L5/L6/L7）

**when**

- signals：`PREFILL_SLOW`、`TPOT_HIGH`、`FRAG_KERNELS`；
- signature：单算子占总时间头部；MBU/achievement 低但无单一 pipe 占优（延迟/稀疏/流水问题）；或 tiling/launch 次数明显不合理；同一算子有页表/权重布局/指令组合可调。

**plan**

- surface：`operator`；
- change：重写 tiling/流水/bank ping-pong/预取/事件；调整页表宽度/块大小/页大小；权重/索引布局重排；减少重复 launch 或无效 store；
- guards：shape/dtype/页大小/稀疏预算/对齐/特殊层；长上下文/短上下文分档；
- fallback：保留原 kernel/宽页路径。

**expect**：该算子 ms/fw 或 µs/call 下降；必须确认没有把成本转移到相邻算子。

**boundary**：低 MBU 不等于带宽可优化；稀疏 gather/小 M 可能是延迟受限；页表/预算改动可能改变数值；不能用“达成率”直接推收益。

**equivalence**：`bit_exact` 或 `math_equiv`（需边界反例）；稀疏预算变化必须点名。

**conflicts**：与融合/量化同轮不可归因。

---

### OPT-13 通信方案与并行结构（L1/L3）

**when**

- signals：`COMPUTE_SATURATED`、`TPOT_HIGH`、`HOST_BOUND`；
- signature：集合通信暴露率高；每层 AG/RS 次数与计算不匹配（例如 AG:RS 偏高）；融合通信只省 HBM 未省链路；并行组/通信域可重组。

**plan**

- surface：`engine` / `env`；
- change：减少 AG 次数（合并投影/融合权重）、AG/RS 与 GEMM 融合、MoE 通信方案切换（AllGather+RS vs All2All/MC2）、并行组/TP/EP 重配；
- guards：通信域、组大小、数据依赖、显存、拓扑合法性；
- fallback：切回原通信方案/并行配置。

**expect**：通信暴露时间或通信次数下降；跨层强依赖时融合不等于重叠。

**boundary**：合并 RS 不一定减少链路时间；micro-batch 流水有复杂度成本；TP/EP 变更会影响 GEMM 效率。

**equivalence**：通信方案切换通常不改数值；但 All2All/MC2 的累加顺序可能变化，需验证。

**conflicts**：与拓扑/容量改动同轮不可归因。

---

### OPT-14 投机解码/MTP（L9/L10）

**when**

- signals：`TPOT_HIGH`、`LONG_TAIL`；
- signature：每 step token 数低于满额；draft/target 之间有空泡；draft 小算子多、acceptance 未观测；spec mode 走慢路径。

**plan**

- surface：`operator` / `engine`；
- change：先加 accepted/rejected 观测；再融合 draft 小算子（qkv prolog、轮间准备、argmax）；本地 argmax 减少全量 logits 通信；spec 分支补接线；draft metadata 多流；
- guards：draft 数、布局、head 数、KV head、mRoPE 形状、采样参数；
- fallback：关闭投机解码/回退原实现。

**expect**：tokens/step 或 TPOT 改善；接受率提升不等于 TPOT 等比例，draft 计算也占时。

**boundary**：接受率随请求类型/长度变化，需分桶；draft 融合必须带布局断言；spec mode 是最容易漏测的分支。

**equivalence**：draft 融合通常 `bit_exact`；采样/接受策略改变属 `distribution_change`，需人审。

**conflicts**：与采样/生成策略同轮不可归因。

---

### OPT-15 量化与数据布局（L2/L6）

**when**

- signals：`MEM_PRESSURE`、`TPOT_HIGH`、`PREFILL_SLOW`；
- signature：权重/激活带宽受限；Matmul 未走 NZ/量化路径；量化/反量化算子成为独立往返；显存不足导致抢占。

**plan**

- surface：`quant` / `operator`；
- change：权重 NZ/通道连续预排布；Norm 后直接动态量化；W8A8/MXFP8 等量化路径；减少量化/反量化中间 tensor；
- guards：dtype、量化粒度、scale 布局、精度门槛、硬件支持；
- fallback：回退 BF16/原布局。

**expect**：带宽/显存下降，算子时间下降；精度必须过门禁。

**boundary**：量化改变数值分布，属 `controlled_loss`/`distribution_change`；NZ 布局对小 shape 可能无收益；量化收益不能抵消精度回退。
**换权重是合法的**：量化必然要改权重，契约 `allow_lossy = true` 就等于允许服务量化后的 checkpoint；`environment.weights` 只是基线的权重入口，不是锁。卡片正文写清产物 `path` 与 `sha256`，并按「这张卡要不要验精度」把 `may_affect_accuracy` 写成 true。代价在于可比性：量化产物属于 comparability fingerprint 的一部分，**不能拿它和原始权重基线直接比**，要么另开 baseline lineage，要么在同 lineage 内比。

**equivalence**：`controlled_loss` 或 `distribution_change`，必须人审。

**conflicts**：与采样/生成策略同轮会混淆精度归因。
