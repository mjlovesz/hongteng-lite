---
name: qwen-qsa_prefill-optimization
description: >
  Qwen3.8-Flash-Next 在 Ascend 910C 上的 QSA Prefill 优化流程。
  覆盖模型与算子结构分析、性能基线、Prefill 瓶颈定位、单一主优化方法选择、
  Ascend C/原生算子开发、精度验证、性能对比和交付报告。
  适用于 FIA、GBSA、LightningIndexerV2 及其 QSA Prefill 调用链。
---

# Qwen QSA Prefill Optimization

## 1. 技能目标

本 Skill 用于在固定模型、输入和并行配置下，系统优化 Qwen3.8-Flash-Next
的 QSA Prefill 路径。目标不是盲目修改多个算子，而是：

1. 找到真实的 QSA Prefill 调用链和实际生效的 kernel；
2. 用统一口径建立 Prefill、TTFT、吞吐和算子级基线；
3. 按计算、稀疏访存、带宽、通信、launch、调度六类瓶颈定位；
4. 瓶颈确认后只选择一个优先级最高的主优化方法；
5. 完成实现、接入、精度、性能和回退验证；
6. 输出可复现的证据链，而不是只报告单个 kernel 的时延变化。

本 Skill 的经验来源和证据边界见：

- `references/qsa-prefill-worklog-mapping.md`
- `references/qsa-prefill-operator-inventory.md`
- `references/qsa-prefill-method-selection.md`

## 2. 适用范围与边界

### 2.1 适用对象

- QSA Prefill 的 FIA；
- QSA Prefill 的 GBSA / Generic Block Sparse Attention；
- `LightningIndexerV2`；
- QSA Prefill 前处理：Prolog、压缩、Norm、RoPE、metadata 构建；
- QSA Prefill 的 TP/SP、AG/RS、MMRS/AGMM 和调度路径；
- QSA Prefill 的 page layout、KV cache、tiling 和 kernel 选择。

### 2.2 必须区分的路径

- Prefill 和 Decode 必须分开统计，不能用 Decode 的 `step wall-clock`
  替代 Prefill 的 forward 或 TTFT；
- `QsaCubeAttention`、`CloudQsaProlog`、`CloudQsaCompressGemmaNormMrope`
  和 `CloudLightningIndexerV2` 是 Worklog 中明确出现的 Prefill 相关名称；
- 用户称呼的 FIA、GBSA 与仓库实际 kernel 名称必须通过调用链和 profile
  映射，Worklog 没有显式给出二者与具体 kernel 的一一对应关系时，不得猜测；
- `CloudQsaSparseAttention`、`_store_qsa_rows_multi_kernel`、
  QSA decode paged GQA 等仅在 Decode 章节出现的优化，不作为本 Skill 的
  Prefill 主优化方法，除非新的 profile 证明它们被 Prefill 调用；
- Worklog 中仅属于 DeepSeek V4.1、qwen3.5 或其他分支的 commit 不得作为
  Qwen3.8 当前分支的已实现能力。

## 3. 输入要求

### 3.1 必需输入

1. 模型名称、模型路径和 commit / 镜像版本；
2. vllm-ascend、PyTorch、torch_npu、CANN 版本；
3. 目标硬件和 `SocVersion`，本 Skill 的历史证据为 Ascend 910C；
4. TP、batch、输入长度、输出长度、dtype、max model len；
5. 服务启动命令、环境变量和实际启用的 QSA 开关；
6. QSA 相关源码或可访问的安装包源码；
7. 可读取的 profiling 产物。

### 3.2 推荐固定配置

若用户没有另行指定，使用：

```text
input tokens = 2048
output tokens = 128
batch = 1
concurrency = 1
dtype = BF16（先确认权重格式）
TP = 8
max model len = 8192
warmup = 2
正式请求 = 20
seed = 2026
```

参考服务：

```bash
vllm serve "$MODEL" \
  --served-model-name Qwen3.8-Flash-Next \
  --host 0.0.0.0 \
  --port 8000 \
  --tensor-parallel-size 8 \
  --trust-remote-code \
  --max-model-len 8192
```

参考产物目录：

```text
/mnt/sfs_turbo/zlj/profiling/qwen38_flash_next/<run_id>/bench
/mnt/sfs_turbo/zlj/profiling/qwen38_flash_next/<run_id>/msprof
```

## 4. 强制工作流

### Phase 0：冻结实验合同

记录以下内容后才允许比较数据：

- 模型权重、模型 commit、镜像和容器；
- vllm / torch / torch_npu / CANN 版本；
- NPU 型号、卡数、TP、CPU 绑核；
- input/output tokens、batch、并发、dtype、seed；
- 服务启动参数；
- 所有 `VLLM_ASCEND_*` 和 QSA 相关环境变量；
- warmup、正式请求数和 profile 采集范围。

若以上任一项不同，结果只能标记为“方向性参考”，不能直接计算收益百分比。

### Phase 1：模型与 QSA 算子结构分析（只读）

先读取：

1. Qwen3.8 模型 Python 实现；
2. QSA 主模块、attention、indexer、KV cache 和 page layout；
3. vllm-ascend 的算子封装、注册和 dispatch；
4. CANN 原生算子、TorchNPU 算子和自定义 Ascend C 算子；
5. `qsa.py`、`qsa_patch.py`、`csrc/attention/qsa_cube_attention/`、
   `lightning_indexer.py` 和相关 tiling 文件。

输出调用链：

```text
model forward
  -> QSA module
  -> QSA prefill branch
  -> FIA / GBSA / LightningIndexerV2
  -> prolog / compress / norm / RoPE / metadata
  -> QSA cube/indexer kernel
  -> TP/SP communication and output projection
```

每个节点至少记录：

| 字段 | 内容 |
|---|---|
| 逻辑名称 | FIA、GBSA、LightningIndexerV2 或实际名称 |
| 实际 kernel 名 | profile 中的精确名称 |
| 源码路径 | 文件和函数 |
| 算子类别 | 自定义 Ascend C、CANN 原生、TorchNPU、Triton、通信 |
| 输入/输出 | shape、dtype、layout |
| 调用次数 | 每个 Prefill forward |
| 开关 | 环境变量或 eligibility 条件 |
| 回退路径 | 不满足条件时的实现 |

禁止仅凭函数名认定某个算子已经生效，必须以调用链和 profile 双重确认。

### Phase 2：性能基线

先执行功能 smoke test，再测基线：

1. `vllm bench serve` 采集 Prefill 延迟、TTFT、吞吐；
2. 固定 warmup 和正式请求数；
3. 使用 msprof 采集 kernel、step trace、通信和资源利用率；
4. 保存原始 profile、环境快照和命令行；
5. 至少重复两轮，报告中使用中位数并记录抖动。

QSA Prefill 必须记录：

- Prefill forward 平均 / P50 / P99；
- TTFT P50 / 平均；
- token/s、请求/s；
- FIA、GBSA、`QsaCubeAttention`、`LightningIndexerV2` 的时延和调用次数；
- `CloudQsaProlog`、`CloudQsaCompressGemmaNormMrope` 的时延；
- Cube/MAC、Vector、MTE2 利用率；
- HBM 带宽、L2、block 数、DMA 粒度；
- AICPU 壳、HCCL、AG/RS 的次数和耗时；
- forward 之间的 Free / Communication(Not Overlapped)；
- 是否发生 eager / graph fallback。

### Phase 3：瓶颈定位

按以下顺序判断，不得直接从单个低利用率数字推出结论：

1. **结构性暴露**：通信是否未重叠、调用次数是否过多、是否有 host
   同步或 graph fallback；
2. **稀疏访存 / gather 延迟**：QSA 的稀疏索引、KV page gather、L0 bank
   冲突和 DMA 粒度；
3. **计算瓶颈**：Cube/MAC 利用率、FLOPs 和 tile 形状；
4. **带宽瓶颈**：HBM/L2/MTE2、输入输出字节量和重复搬运；
5. **launch 瓶颈**：小 kernel 数量、串行 kernel 链和单次工作量；
6. **调度瓶颈**：多流、事件、依赖和 Prefill MTP 是否暴露在墙钟中。

Worklog 的 QSA Prefill 判断：

- 1118：`QsaCubeAttention` 约 `49.30 ms/fw`，MBU 约 5%，
  pipe 为 `mte2/mac/vec = 39/18/38`，属于稀疏 gather 延迟主导；
- 1125：`QsaCubeAttention` `43.28 ms/fw`，相对约 `−6.02 ms/fw`
  （约 `−12.2%`），MBU 约 6%，pipe 为 `46/21/42`，仍是最大 QSA
  Prefill 单项；
- `CloudQsaProlog` 约 `2.58 ms/fw`，`CloudQsaCompressGemmaNormMrope`
  约 `2.80 ms/fw`，通常只有在 profile 证明其占比或 launch 成为主因时
  才优先优化；
- `CloudLightningIndexerV2` 约 `2.16 ms/fw`，Vector 主导时优先检查
  indexer/query 分片、page layout 和 metadata，而不是盲目改 Cube tiling。

### Phase 4：选择单一主优化方法

瓶颈定位完成后，只选择一个主方法，优先级如下：

1. QSA Cube / GBSA 是最大 Prefill 热点且为稀疏 gather 延迟：
   选择 **QSA Cube kernel 重写与 tiling 优化**；
2. FIA / GBSA 的 Norm、RoPE、压缩和 QKV 前处理占主导：
   选择 **QSA Prolog 或 compress+norm+RoPE 融合**；
3. LightningIndexerV2 占主导且 Vector / metadata / page gather 明显：
   选择 **LightningIndexerV2 分片、page layout 或 metadata 优化**；
4. kernel 本身不重，但 AG/RS、AICPU 或 HCCL 暴露率最高：
   选择 **Prefill 通信内聚 / MMRS-AGMM / SP 路径优化**；
5. 单次 kernel 很短但调用链串行、Free 或 launch 占主导：
   选择 **Prefill 调度 / MTP / 多流 / graph 命中优化**；
6. 仅当 profile 明确显示线性层访存和格式转换为瓶颈时，才选择
   **NZ / 权重布局优化**。

不要同时把多个候选方法称为“本轮主优化”。其他方法只能列为备选，
并说明为什么本轮不做。

### Phase 5：优化设计与算子开发

设计文档必须包含：

- 当前瓶颈证据和收益上限；
- 选定主方法及不选其他方法的原因；
- 输入输出、layout、dtype、page、head、TP/SP 契约；
- tilingKey / kernel 分支；
- UB、L0A、L0B、L0C、workspace、event 和多流资源；
- 不满足条件时的回退；
- 与原生算子、TorchNPU 或 Triton 的接入边界；
- 可编译、可复现的 A/B 开关。

允许的开发路径：

1. 先复用 CANN 原生 FIA / GBSA / LightningIndexerV2 做基线；
2. 确认授权后，在独立实验环境替换为自定义 Ascend C；
3. 通过 host wrapper、tiling、kernel 注册和 Python dispatch 接入；
4. 保留原实现和环境开关，确保一键回退；
5. 先单算子验证，再接回模型。

关键限制：

- 不得修改正在提供服务的生产容器；
- 不得在未冻结输入输出契约时改 kernel；
- 不得通过放宽 eligibility 掩盖错误 layout；
- 不得把不支持的 page size、head 数或 shared-KV 情况静默套入同一
  tiling 分支。

### Phase 6：精度验证

至少覆盖：

1. 单算子随机输入与固定输入；
2. FIA、GBSA、LightningIndexerV2 各自的最小可复现输入；
3. 真实模型的一组 Prefill；
4. 不同 batch、序列长度、page size、head 数和 TP/SP；
5. eligible 路径与 fallback 路径；
6. BF16 输入、FP32 累加或输出路径（如果实现使用）；
7. thinking / non-thinking（如果模型服务路径不同）。

检查内容：

- shape、dtype、stride、page table、block table；
- NaN / Inf；
- 最大绝对误差、最大相对误差、均方误差；
- top-k / argmax 一致性；
- 最终 logits、首 token 和生成结果；
- 多次运行的确定性；
- 长序列和边界 token 的误差。

只有单算子精度和模型端到端精度都通过，才能进入性能结论。

### Phase 7：性能对比与交付

A/B 必须保持以下条件一致：

- 同模型、同镜像、同 commit；
- 同硬件、TP、batch、输入输出长度、dtype；
- 同环境变量和服务参数；
- 同 warmup、请求数和 seed；
- 同 profile 采集口径。

报告至少包含：

| 层级 | 指标 |
|---|---|
| 服务 | TTFT P50/平均/P99、吞吐、请求/s |
| Prefill | forward 时延、QSA 子链时延 |
| 算子 | kernel 时延、调用次数、shape 变体 |
| 硬件 | Cube/Vector/MTE2、HBM/L2、block 数 |
| 通信 | AG/RS/HCCL/AICPU、overlap 和暴露率 |
| 正确性 | 误差、生成一致性、fallback 覆盖 |
| 风险 | 条件限制、回退、未归因项 |

Worklog 中不同版本的 profile 口径不同。`kernel 累计`、`计算`、
`AICPU 壳`、`HCCL` 不得跨口径直接相减；必须在同一聚合规则下重采，
或只报告方向性结论。

## 5. 方法索引

| 优先级 | 方法 | Reference |
|---:|---|---|
| P0 | QSA Cube / GBSA kernel 重写、tiling 和流水 | `qsa-cube-attention-kernel.md` |
| P1 | QSA Prolog 融合 | `qsa-prefill-qsa-prolog.md` |
| P1 | Compress + Norm + mRoPE 融合 | `qsa-compress-norm-rope.md` |
| P1 | LightningIndexerV2 分片和参数组合 | `lightning-indexer-v2-prefill.md` |
| P1 | QSA page / KV layout / tiling / metadata | `qsa-prefill-tiling-layout-cache.md` |
| P2 | Prefill AG/RS、MMRS/AGMM、SP 内聚 | `qsa-prefill-communication-fusion.md` |
| P2 | Zero-bubble、async Prefill MTP、首 token 路径 | `qsa-prefill-scheduling-mtp.md` |
| P3 | BF16 Matmul NZ / 权重布局 | `qsa-prefill-matmul-nz.md` |

通用分析和验收资料：

- `qsa-prefill-operator-inventory.md`
- `qsa-prefill-method-selection.md`
- `qsa-prefill-validation-profiling.md`
- `qsa-prefill-worklog-mapping.md`

## 6. 交付物清单

每轮优化必须产生：

```text
artifacts/
  experiment-contract.md
  qsa-operator-inventory.md
  baseline/
    bench-summary.json
    profile-summary.md
    environment.txt
  bottleneck-analysis.md
  optimization-design.md
  precision/
    operator-report.md
    end-to-end-report.md
  performance/
    ab-summary.md
    profile-diff.md
  final-report.md
```

`final-report.md` 必须明确：

1. 本轮唯一主优化方法；
2. 修改的文件、函数、commit 或 patch；
3. 精度结果；
4. Prefill、TTFT、吞吐和 kernel 收益；
5. 证据口径；
6. 回退方式；
7. 未归因项和下一轮候选，不把候选写成本轮收益。
