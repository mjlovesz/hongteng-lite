# GDN 特征状态与边界融合

## 优化原理

GDN 是 HC 特征流的重要状态传递节点。可从三处减少信息传递成本：用 recurrent v2 原生 VK state 避免配对转置/后处理；把 gated RMSNorm 与 out_proj 合为一个 kernel，避免中间结果；将多组 GDN spec metadata 批量构建，减少小 kernel launch。`torch.empty` 替代前置 `zeros` 仅在 v2 kernel 能安全补尾行时成立。

## 适用条件

- recurrent v2：prefill/decode state layout 可整体切换，且 prefill chunk 的 state transpose 同步切换；
- fused norm/out_proj：`M∈[4,64]`、`M%4==0`、BF16/权重 packed、无不支持的量化/bias；
- batched metadata：确有 multi-group，单组保持原路径；
- `row-pitch` 与二维 `cacheIndices` 已由下游 kernel 直接消费。

## 实现位置与关键代码

- `ops/gdn.py`、`ops/gdn_fused_outproj.py`；
- `ops/gdn_attn_builder.py`、`triton/mamba/gdn_metadata.py`；
- commit：`570e47fc5`、`938aff426`、`f80167b8b`、`7b6827834`、`c5490b48a`、`eedfd66a9`/`1f79e7b2b`。

关键融合接口：

```text
gdn_strided_norm_outproj(x, z, norm_w, wpack, ...)
```

out_proj 权重预先重排并缓存；TP all-reduce 仍保留在融合输出上。

## 性能证据

- 1125：`CloudRecurrentGatedDeltaRuleV2` 36 次/step、`0.55 ms`，v1 为 `0.78 ms`；
- `GdnStridedNormOutproj` 36 次/step、`0.48 ms`，`CloudRmsnormSilu` 消失；
- `ZerosLike` 36→20；
- batched metadata 的证据是 profile 中不再逐组出现独立 GDN metadata kernel，需在目标 workload 单独计时。

## 验证与回退

逐层比较 VK state、尾行、padding、prefill/decode/MTP 和 full/breakable graph。v2 ImportError、shape 或 state contract 不满足时回退 v1；fused out_proj 不满足条件时回退普通 norm + matmul + collective。
