---
name: qwen-PLE-optimization
description: >
  Qwen3.8-Flash-Next 在 Ascend 910C 上的额外特征检索与增强优化流程。
  覆盖 PLE 检索链路、显存 offload、UVA 多流预取、gather 直写、PLE
  short-conv/gate 融合，以及视觉特征预处理下沉、稀疏化、OnePass Patch
  Fusion、sidecar 和 ViT 融合。覆盖模型分析、基线测量、瓶颈定位、单一
  主优化方法选择、算子开发、精度验证和性能对比。
---

# Qwen PLE Optimization

## 1. 目标

本 Skill 用于优化 Qwen3.8-Flash-Next 的额外特征检索与增强路径。这里的“特征”
包括：

- PLE（Prompt/extra feature lookup embedding）表查找、短卷积和 gate 增强；
- 图片特征预处理、image token 稀疏化、idar 压缩和 ViT 前后处理；
- 这些路径与 Prefill、KV cache、CPU 请求处理和 NPU 主计算之间的重叠。

目标是建立可追溯的证据链：

```text
模型/特征链路分析
  -> 固定实验合同
  -> baseline 与 profile
  -> 定位唯一主瓶颈
  -> 选择一个主优化方法
  -> 实现/接入/回退
  -> 精度验证
  -> 性能对比与交付
```

不能把“kernel 变快”“显存下降”“客户端 TTFT 下降”混为同一指标，也不能
在未确认开关和实际 kernel 的情况下认定优化已生效。

## 2. 适用范围与边界

### 2.1 适用范围

- PLE 大表的 device 显存压力和 lookup 延迟；
- PLE lookup 与 embedding、all-reduce、decoder 的流级重叠；
- PLE lookup 的 cloud out-mode / 直写；
- PLE short-conv、gate 以及 dispatch 前准备的小算子融合；
- 多模态图片预处理、image token 数量和视觉特征输入侧瓶颈；
- ViT 小算子融合、OnePass Patch Fusion 和 sidecar 解耦。

### 2.2 不自动纳入本 Skill 的内容

- QSA 主 attention、LightningIndexer、MoE、HC、通用通信优化；
- 仅在 Decode 出现、且没有证据被 PLE 或特征增强路径调用的算子；
- Worklog 明确属于其他模型/分支的改动；
- 没有 profile、代码位置或 commit 证据支持的收益归因。

QSA、MoE 或通信是特征增强路径的下游瓶颈时，应记录为边界依赖，并转交
对应专项 Skill；本 Skill 只负责确认额外特征优化是否把瓶颈传递给下游。

## 3. 输入与实验合同

开始前必须记录：

| 类别 | 必填内容 |
|---|---|
| 版本 | 模型权重、代码 commit、镜像、vLLM、PyTorch、torch_npu、CANN |
| 硬件 | Ascend 型号、SocVersion、卡数、TP/EP/ETP、CPU 绑核 |
| 请求 | prompt/image 数量、输入输出 token、图像尺寸、batch、并发 |
| 精度 | dtype、量化方式、seed、视觉预处理配置 |
| 开关 | 所有 PLE、MM、QSA 相关环境变量及默认值 |
| 测量 | warmup、正式次数、profile 范围、是否 graph/eager |
| 产物 | 原始 profile、命令、环境快照、golden 和 A/B 结果 |

若合同任一项不同，结果只能标为方向性参考，不能直接合并收益百分比。

## 4. 强制工作流

### Phase 0：冻结基线

先做功能 smoke test，再做两轮以上 baseline。至少保存：

- 纯文本和多模态的 TTFT P50/平均、TPOT、吞吐；
- Prefill forward 平均/P50/P99；
- PLE 相关 kernel 的次数、stream、时延；
- lookup、short-conv、gate、hash、ETP all-reduce 的分项；
- CPU 预处理耗时、请求排队耗时和图像 token 数；
- HBM、pinned host 内存、H2D/UVA、HCCL/AICPU、Free/未重叠时间；
- 是否命中 cloud kernel、是否进入 Triton/HF/进程内回退。

### Phase 1：只读分析调用链

建立实际调用链，不凭函数名猜测：

```text
request/image input
  -> image preprocess / tokenize（如多模态）
  -> PLE ids / image features
  -> ETP shard ownership
  -> pinned-host/UVA lookup
  -> short-conv
  -> gate
  -> embedding / all-reduce / decoder
  -> PLE-enhanced hidden states
```

每个节点记录逻辑名、精确 kernel 名、源码函数、shape/dtype/layout、调用次数、
所在 stream、环境变量、eligibility 和回退路径。Worklog 的历史证据显示：
1114 中 `CloudLookupPleEmbedding` 在独立 stream 39，`_ple_hash`、
`CloudPleShortConv`、`CloudPleGate` 在主流 stream 47；这一区分必须在新 profile
中重新确认。

### Phase 2：瓶颈定位

按以下顺序判断：

1. **结构暴露**：lookup 是否串在主流，是否有显式 memcpy、同步或回退；
2. **显存/容量**：PLE 表是否挤占 KV cache，pinned buffer 是否不足；
3. **访存**：UVA gather、DMA 粒度、重复 copy、out buffer 是否直写；
4. **launch**：short-conv/gate 前后是否存在多次 reshape/slice/小 kernel；
5. **CPU 预处理**：decode/resize/normalize/patchify 是否阻塞请求进程；
6. **token 放大**：image token 是否放大 attention/MoE，稀疏化是否有质量余量；
7. **下游暴露**：优化后是否把瓶颈转移到 ETP all-reduce、decoder 或通信。

必须同时使用 profile 时间线和源码/开关证据。Worklog 的 1114 证据是：
PLE 相关从 4.19 ms 降至 0.35 ms；但 `dequant`、`key_proj`、`value_proj`
仍在主流，不能把它们宣称为已被 prefetch 隐藏。

### Phase 3：选择单一主优化方法

瓶颈确认后只选一个主方法，优先级如下：

1. PLE lookup 串行暴露且表占显存：**PLE offload + UVA 多流预取**；
2. lookup 已异步但仍有返回张量到 output 的 copy：**PLE gather 直写**；
3. PLE 前后多次小算子/launch 占主导：**PLE short-conv/gate 融合与 slim**；
4. 图片 CPU 预处理占 TTFT：**OnePass Patch Fusion 或 sidecar**；
5. image token 数造成 Prefill 放大：**图片 token 稀疏化/idar 压缩**；
6. ViT reshape/norm/transpose/slice launch 占主导：**ViT 融合算子**。

选择规则：

- 只能有一个“本轮主优化”；
- 其他候选记录为备选，并写明未选理由；
- 若 profile 证明主瓶颈属于 QSA/MoE/通信，应停止本 Skill 内的盲目调参并转交
  对应专项优化；
- 组合启用只有在 A/B 已分别证明且主方法仍唯一时才允许。PLE prefetch 与
  gather 直写是正交层，但报告中仍须标出主方法和配套方法。

### Phase 4：设计与实现

设计文档必须冻结：

- 输入输出、shape、dtype、layout、ETP owner 和 buffer 生命周期；
- stream/event 顺序及主流等待点；
- UVA/pinned 内存所有权、回收和容量；
- cloud kernel eligibility、编译/注册方式和回退；
- PLE gate/conv 的固定 kernel-size、BF16 限制；
- 多模态 .so/sidecar 的协议、版本和失败回退；
- A/B 环境开关、日志和 profile 识别信号。

允许的实现路径：

- Python/torch_npu 调度与环境门控；
- Triton 兜底或小 kernel；
- Ascend C/CANN cloud fused op；
- C++ host preprocess + ctypes；
- 独立 sidecar 服务。

### Phase 5：精度与安全验证

至少验证：

- PLE lookup：随机 id、边界 id、重复 id、跨 ETP owner；
- pinned/UVA：多 rank、多 stream、并发请求、buffer 复用；
- conv/gate：BF16、固定 kernel size、fallback dtype；
- 图像：RGB/非 RGB、尺寸边界、超尺寸、缺失 .so、错误码回退；
- 稀疏化/压缩：视觉输入覆盖、token 数变化和输出误差；
- sidecar：服务不可用、协议版本不一致、超时和重试；
- graph replay / eager 两种路径；
- 无 NaN/Inf、无越界、无死锁、无脏数据和无跨请求泄漏。

使用固定 golden 与原路径逐元素或混合容差比较。稀疏化属于有损方法，必须
单独报告视觉任务质量变化，不能只看 kernel 数值误差。

### Phase 6：性能对比与交付

使用同一合同、同一输入和同一 profile 口径，报告：

| 层级 | 指标 |
|---|---|
| 用户 | TTFT P50/平均/P99、TPOT、吞吐、请求完成时间 |
| PLE | lookup/conv/gate/hash/ETP 时延和调用次数 |
| 调度 | stream overlap、等待点、Free、未重叠通信 |
| 资源 | device HBM、pinned host、CPU、H2D/UVA、HCCL |
| 正确性 | golden、fallback、异常输入、视觉质量 |

每项收益标注“可归因/未归因/方向性”。不同 profile 聚合规则不能直接相减；
只有同一版本、同一调用次数、同一 `/fw` 或 `/request` 口径才计算百分比。

交付内容：

1. `DESIGN.md`：瓶颈证据、单一主方法和接口契约；
2. `PLAN.md`：实现、验证和回退计划；
3. 代码与开关；
4. 精度报告；
5. 性能对比表和原始 profile 路径；
6. 未验证假设、风险和后续候选。

## 5. References 导航

| 用途 | 文档 |
|---|---|
| Worklog 映射、范围和证据 | `references/ple-worklog-mapping.md` |
| 瓶颈到单一方法选择 | `references/ple-method-selection.md` |
| 基线、精度和性能验收 | `references/ple-validation-profiling.md` |
| PLE offload/UVA 预取 | `references/ple-offload-prefetch.md` |
| PLE gather 直写 | `references/ple-gather-direct-write.md` |
| PLE short-conv/gate/slim | `references/ple-conv-gate-fusion.md` |
| 图片特征增强链路 | `references/visual-feature-enhancement.md` |
