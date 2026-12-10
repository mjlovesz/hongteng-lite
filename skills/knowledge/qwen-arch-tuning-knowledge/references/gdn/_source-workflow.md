# qwen-gdn-optimization

面向 Ascend 910C、Qwen3.8-Flash-Next 及同类 Mamba/Gated Delta Network（GDN）模型的性能分析与优化 Skill。该 Skill 将优化工作流固定为“模型分析 → 基线测量 → 瓶颈定位 → 单一主方案选择 → 实现 → 精度验证 → 性能对比”，并把已验证的 GDN 方法拆分到 `references/`。

## 适用范围

- Qwen3.8-Flash-Next 的 GDN/Mamba 层，及继承 `MambaBase` 的相近模型。
- Ascend 910C，PyTorch/vLLM-Ascend，prefill、decode、PD 分离和 MTP 场景。
- GDN 的 chunk/recurrent、gating、RMSNorm、out projection、量化/NZ、metadata、KV/SSM cache、通信边界和小算子发射开销。
- 需要从 profiling 结果决定“改 kernel、改融合、改通信、改调度还是改缓存布局”的任务。

不把纯 QSA、MoE、PLE 或多模态优化作为本 Skill 的主线；只有它们直接改变 GDN 的输入、输出、通信边界或 GDN 层调度时，才作为相邻影响项纳入分析。

## 强制工作规则

1. **先统一口径再比较**：P 使用每个 prefill forward，D 使用每个 decode step；D 的主指标是 `sample_recovered_tokens_kernel` 相邻间隔中位数（步墙钟），不能用 kernel 累计替代。
2. **先证明实际生效**：env 门控、算子名、调用次数和 shape 必须同时核对。代码已合入不等于 profile 已启用。
3. **瓶颈定位后只选一个主优化方法**：按优先级表选择一个最高优先级方案，完成 A/B 和回归后再进入下一轮；禁止同时改多个互相影响的 GDN 路径。
4. **禁止把不可归因收益记账**：不同 profiling 聚合口径、HCCL/AICPU 壳、陈旧 kernel、未登记环境变量造成的变化必须单列为“未归因”。
5. **安全回退优先**：所有融合都保留 shape/dtype/graph/capture/量化不满足时的原路径；GDN recurrent v2 的 P/D state layout 必须一致。
6. **先测精度再测性能**：GDN state、prefix cache、MTP draft KV 和 PD 传输错误可能静默降低 acceptance 或产生跨请求污染，不能只看时延。

## 标准流程

### 1. 模型与运行形态分析

建立 `model_contract.md` 或等价记录，至少填写：

| 项目 | 必须确认 |
|---|---|
| 模型路径 | Qwen3.8-Flash-Next / MambaBase 子类 / GDN 层数（Worklog 基线为 36） |
| 阶段 | prefill、decode、MTP/draft、PD producer/consumer |
| 并行 | P/D TP、SP/HC-SP、EP/DP、是否 MC2 |
| GDN 结构 | `in_proj`、causal conv、gating、recurrent、norm、out_proj、TP reduce |
| 状态 | SSM/KV cache dtype、page/block、state layout、prefix-cache/APC |
| 形状 | token 数、decode M（通常 4 = 1 target + 3 draft）、heads/head_dim、stride |
| 门控 | 所有 `VLLM_ASCEND_*`、`HC_SP_LIBRARY`、MTP/DFlash 开关及脚本是否导出 |
| 构建 | clean build/incremental build，kernel 是否可能为陈旧副本 |

关键代码位置通常为：

```text
gdn.py
ops/chunk.py
ops/gdn_chunk_meta.py
ops/gdn_fused_outproj.py
ops/triton/mamba/gdn_metadata.py
hc_sp.py
ascend_config.py / envs.py
csrc/...
```

### 2. 建立基线

固定设备、镜像、commit、TP/EP/DP、prompt、batch、MTP K、warmup 和采样次数。建议记录：

- P：4 个 forward 平均，拆分计算、AICPU 通信壳、HCCL、AivKernel。
- D：至少 33 个 step，记录计算、通信+壳、kernel 累计、步墙钟、重叠度。
- GDN：每层算子名、次数、shape/dtype、stream、duration、block 数、MTE2/Vector/Cube 比例。
- 客户端：TTFT、TPOT，并注明是否与 profile 采集条件一致。

Worklog 的可复现脚本口径：

```bash
python _analysis/q38_1125/agg.py
python _analysis/q38_1125/cmp.py
python _analysis/q38_1125/comm.py
python _analysis/q38_1125/modules.py
python _analysis/q38_1125/shapes.py <root> <units> "GDN|GatedDelta|Rmsnorm|Gdn"
```

### 3. 瓶颈分类

按以下顺序归因：

1. **发射受限**：decode 每层重复出现 `in_proj → conv → gating → recurrent → norm → out_proj → all-reduce`，小 M、低 pipe 利用率、多 kernel。
2. **通信/边界受限**：GDN out_proj 后显式 all-reduce/RS，或 HC-SP 与 MoE/TP 通信相邻。
3. **访存/布局受限**：norm 后量化、权重布局、NZ、state transpose、非连续 view、`zeros/contiguous/cat`。
4. **metadata/Host 受限**：逐组 metadata 小 kernel、padding/clamp、D2H 或 graph replay 前的重复构建。
5. **算力/流水受限**：只有在 MBU、MAC 或 Vector pipe 明确偏低且不是 launch/通信主导时，才考虑 tiling/kernel 重写。

不要继续优化已接近上限的项：Worklog 中 `GroupedMatmulSwigluQuant` 约 96%、`CloudQsaProlog` 的 MTE2/MAC 已较高；类似地，GDN 若融合后已接近带宽底，应转向减少字节或减少 launch。

### 4. 单一主方案选择

使用下表，选择第一个满足证据条件的方案；同一轮只落地一个：

| 优先级 | 证据 | 主方案 | 参考 |
|---:|---|---|---|
| P0 | D 侧每层多个 GDN 小 kernel，M≤64，launch/同步占主导 | recurrent v2 + norm/out_proj 融合 | `gdn-recurrent-v2.md`、`gdn-fused-norm-outproj.md` |
| P1 | GDN out_proj 后有显式 partial materialize + RS/AR，BF16、无 bias | MM+ReduceScatter | `gdn-outproj-mmrs.md` |
| P2 | `CloudFusedGdnGating` 变慢且 `Slice/contiguous/cat` 次数增加 | 打开并验证 fused BA layout | `gdn-gating-ba.md` |
| P3 | GDN prefill chunk 或 metadata 出现多组小 kernel | cloud chunk/core fusion 或 batched metadata | `gdn-prefill-and-metadata.md` |
| P4 | Norm 后存在 BF16→FP32/FP16 往返、MatMul 非 NZ 或 MTE2 低 | dynamic quant + NZ | `gdn-quant-nz.md` |
| P5 | `zeros`, `contiguous`, `cache_indices[:,0]`, seq-boundary clamp 出现在非必要路径 | decode 输入/准备路径消除 | `gdn-decode-prep.md` |
| P6 | prefix-cache 命中率低、block 粒度过粗或 SSM/KV region 别名风险 | GDN cache/APC 布局 | `gdn-cache-apc.md` |

如果 P0–P6 均无证据，先做 micro-benchmark 或构建一致性验证，不直接改代码。

### 5. 算子开发与接入

按“契约 → fallback → 实现 → 门控 → profile 证据”的顺序：

1. 写清输入输出、state layout、stride、dtype、M/token 范围和是否支持 graph capture。
2. 先实现或保留 reference path；不满足契约时返回原路径。
3. kernel 侧只修改一个主机制，避免同时改变 state layout、通信和量化。
4. host 侧做严格 eligibility 检查；多卡 probe 失败时全 rank 降级。
5. 将 env 加入 `envs.py` 和 `scripts/{p,d}.sh`，并用 profile 检查算子名/次数。
6. clean build 后再做增量 build 对照，防止 `op_kernel` 陈旧副本污染收益。

### 6. 精度验证

至少覆盖：

- 单层 GDN：随机输入、长序列、M=1/4/8/64、尾行未写入场景。
- recurrent v1/v2：state layout、P/D 两端、prefill→decode 边界。
- norm/out_proj：BF16 与 fallback，stride/非 contiguous 输入，TP all-reduce/RS。
- gating BA：`[b|a]` 与旧 `a/b` 路径、`in_proj_qkvz` 分支、`GATING_BA=0/1`。
- metadata：单组、多组、padding、draft/MTP、真实请求数小于最大请求数。
- cache/PD：prefix hit、异构 TP、Mamba state，不允许跨请求读取残留 state。
- 端到端：thinking/非-thinking、MTP acceptance、NaN/Inf、输出 token 一致性。

判定顺序：输出数值 → state/cache 内容 → acceptance/功能 → 再看性能。若 fused 版本只在 1 ulp 范围内不同，仍需按项目精度标准和下游累计误差确认，不能直接放宽。

### 7. 性能对比与交付

每轮只报告：

```text
baseline commit / optimized commit
shape、TP/EP/DP、env、build mode
P: compute / AICPU / hcom / wall
D: compute / comm+shell / kernel / step wall / overlap
GDN: per-op duration、calls、stream、shape
precision: max abs/rel、acceptance、功能结果
attribution: directly measured / inferred / unknown
```

Worklog 的已验证总账可作为参考：1125 相对 1118，D kernel/step 31.9→28.59 ms，步墙钟 28.6→22.05 ms（−22.9%）；其中 GDN 三处合并的直接证据为 recurrent 0.78→0.55 ms/step、`CloudRmsnormSilu` 消失、`GdnStridedNormOutproj` 0.48 ms/step、`ZerosLike` 36→20/step。该收益不能脱离相同门控、镜像和采集口径外推。

## 反模式与明确排除项

- **GDN in_proj 权重合并**：`patch_gdn_fused_in_proj.py`、`in_proj_qkvzba` 不在目标分支，不能写成已落地收益。
- **`_gdn_prep_kernel`**：`b79b8827d` 已被 `1514b1b3c` revert，HEAD 和 1125 profile 都不存在，不计入优化。
- **盲目复用 prefill 融合到 decode**：Worklog 明确指出 prefill 大 M 的 `CloudCombineMix` 不适合 decode M=4；decode 应做小 M vector 融合。
- **只看 kernel 累计**：1125 中 MatMulV2 次数增多但步墙钟下降，必须看 overlap 和 step wall。
- **只看 commit message**：必须过 ancestry、symbol、机制三道核对。

## References

- [GDN prefill 与 metadata](references/gdn-prefill-and-metadata.md)
- [GDN out_proj MM+RS](references/gdn-outproj-mmrs.md)
- [GDN recurrent v2](references/gdn-recurrent-v2.md)
- [GDN norm + out_proj 融合](references/gdn-fused-norm-outproj.md)
- [GDN fused BA gating 与布局](references/gdn-gating-ba.md)
- [GDN 量化与 NZ](references/gdn-quant-nz.md)
- [GDN decode 准备路径](references/gdn-decode-prep.md)
- [GDN cache/APC 与 PD](references/gdn-cache-apc.md)
- [GDN 边界通信与 overlap](references/gdn-boundary-overlap.md)
