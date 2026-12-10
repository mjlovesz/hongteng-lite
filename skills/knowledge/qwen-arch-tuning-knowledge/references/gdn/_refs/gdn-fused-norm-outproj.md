# GDN gated RMSNorm + out_proj 融合

## 优化原理

Decode 每层的 gated RMSNorm 与 BF16 `out_proj` 都是小 M 操作。将 per-head gated RMSNorm、权重读取和 projection 合并为一个 `gdn_strided_norm_outproj`，减少中间 tensor、kernel launch 和一次小矩阵访存。

对应 commit：`938aff426`。

## 适用条件

Worklog 中的硬契约：

- heads=12，head_dim=128，K=1536，N=2560；
- `4 <= M <= 64` 且 `M % 4 == 0`；
- BF16；
- `z.stride() == (4096, 128, 1)`；
- sigmoid、`norm_before_gate=True`；
- out_proj 无 bias、无 custom op；
- 量化方法为 `Unquantized` 或 `AscendUnquantized`；
- capture/`torch.is_compiling()` 中不做权重打包。

## 实现位置

```text
vllm_ascend/ops/gdn_fused_outproj.py
vllm_ascend/ops/gdn.py
```

门控：`VLLM_ASCEND_ENABLE_GDN_FUSED_NORMOUT`。

## 关键代码

```python
packed = pack_out_proj_weight_once(
    weight, shape=(20, 196608 + 256)
)
layer._gdn_fused_wpack = packed

out = gdn_strided_norm_outproj(
    x, z, norm_w, packed,
    0, 128, z.stride(0), 2, 17
)
# TP all-reduce remains after the fused output.
```

首次异常应设置 layer-local disable flag 并回到 `CloudRmsnormSilu + MatMul`，避免整个进程反复触发失败。

## 性能证据

1125 D：新增 `GdnStridedNormOutproj` 36 次、0.48 ms/step；`CloudRmsnormSilu` 消失。该项与 recurrent v2 共同贡献 GDN 小算子链收敛，但应通过独立开关 A/B 分离收益。
