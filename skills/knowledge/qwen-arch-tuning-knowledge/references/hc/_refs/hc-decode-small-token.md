# Decode 小 token HC mix/join/pointwise

## 优化原理

当 decode `T=4` 时，HC `mix` 的 up/down GEMV 和 `_hc_combine_norm`、`_hc_gate_mix`、`_hc_silu` 都成为 launch/延迟受限。Worklog 记录 `_CLOUD_MIN_T=4` 仍使 `T≤4` 走基类分解路径，产生约 `2.42 ms/step` 的 HC mix GEMV 和 `0.85 ms/step` 的 Triton 三件套。可选主方法是降低门槛到 `T≥1`、开发 GEMV 专用融合，或把 routed+shared join/fp32 cast 合并到 HC combine。

## 适用条件

- D/MTP 小 token，profile 显示 MTE2/Vector 利用率低、block 小、单次约 3–4 µs；
- 物理 pad、调用次数和 join 条件已确认；
- join fuse 需要 `rows≤4`、`routed_scaling_factor==1.0`、transform identity 等条件。

## 实现位置与关键代码

- `models/qwen4_exp/hyperconnection.py`：`_CLOUD_MIN_T`、`_packed_mix_weights`；
- `fused_moe.py`、`hc_new.py`、`model.py`：`PendingJoinPair`、`_hc_combine_norm_sum2_kernel`；
- `ops/triton/activation/moe_pointwise.py`：`moe_add`、`moe_gate_mul`；
- commit：`0162f7fe0`、`8b55b11f8`、`6435dcbce`。

F4 把 routed+shared 的 fp32 相加移入 HC combine，做一次舍入；F5 仅在 gate 权重确实为 fp32 时保留 cast。

## 性能证据

1125：HC mix up/down `2.42 ms/step`；`_hc_*` 三件套 `0.85 ms/step`。F4 目标约 48 次/step，但实测 `_hc_combine_norm_sum2_kernel` 仅 3 次/step，`Cast` 从 51 增至 128，说明基本未命中；这是“未生效”证据，不是收益。

## 验证与回退

先做 F4 eligibility 命中率和 F5 dtype 检查，再 A/B。验证一次舍入与原 fp32 reference、MTP join、非 identity transform、不同 `T`。不满足条件时回退原 join/cast；不得为强行命中而改变数值语义。
