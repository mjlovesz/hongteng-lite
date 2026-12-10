# MoE 专家 GEMM、量化布局与 Roofline 判断

## 1. 优化原理

本 reference 主要用于判断“该不该继续优化专家 GEMM”，避免把已经饱和的
Grouped GEMM 当成主优化。

- W8A8 量化降低专家权重搬运，并为 `CloudMoeFusion` 提供前提；
- NZ 布局改变 MatMul 的权重访问方式；
- Roofline/pipe 数据用于区分计算、带宽、MTE2 和 launch；
- Decode 的 `M=1` GEMV 可能是小 DMA 延迟受限，不能从 NZ 与否直接推断根因。

## 2. 适用条件

仅在已有 `kernel_details.csv`、shape、dtype、pipe ratio、Block Num 时使用。
若 Grouped GEMM 已达约 96～98%，应停止普通 tiling；只有确认是小传输延迟、
通信暴露或算法重复计算时，才进入下一轮设计。

## 3. 实现位置

- `ascend_config.weight_nz_mode`；
- `rms_norm_dynamic_quant`；
- `GroupedMatmulSwigluQuant`、`GroupedMatmul`；
- `ops/fused_moe/cloud_moe.py`；
- 分析脚本：`ops-profiling/compute_efficiency.py`。

相关 Worklog 项：#36、#37、#54，以及 §1.4.3 的 roofline 分析。

## 4. 关键代码与分析规则

```text
MBU/MFU 不能单独决定优化方向：
高 MBU/MFU       → 可能已经接近带宽/算力底
低 pipe + 小 M  → 可能是 launch/DMA 延迟
通信占比高       → 先优化通信或重叠
```

1125 对 shared expert down 的观测：

```text
[1,640] × [640,2560]
约 4.4 ms/step 串行
等效带宽约 38～52 GB/s
```

Worklog 提出的候选是 gate_up/down kernel 合并、增大 DMA 粒度或扩展
CloudMoeFusion 接口；这些是**后续待开发候选**，不是已落地收益。

## 5. 性能证据

- Prefill：`GroupedMatmulSwigluQuant` 约 96～98%，应视为接近上限；
- Decode：`MatMulV2` 从 106 增至 505 次/step，但步墙钟下降，说明不能按
  调用次数或串行 kernel 累计单独判断；
- CloudMoeFusion 的 MTE2 约 23%，说明其主要限制是 EP 通信/延迟，不是 HBM
  带宽；
- `MoeInitRoutingV3` 的 expanded tensor 写入约 596 MB，是结构性访存成本，
  需要算法/布局方法而非盲调 tiling。

## 6. 回退和验证

不要仅凭理论 roofline 声称收益。任何 GEMM 变更都必须做 shape sweep、量化
精度、专家负载不均、Block Num 和实际墙钟 A/B。若只改善 kernel 累计而墙钟不变，
判为无效或被重叠隐藏。
