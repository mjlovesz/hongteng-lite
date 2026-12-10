# MTP 专用 HC/GDN kernel

## 优化原理

MTP prefill step0 的 shape 与主模型不同，通用 HC cube/vector tiling 可能
fallback。放开 TP8 tiling 约束，并在 `mtp.py` 为 step0 显式调用
`hc_cube_vector_kernel`，使 combine/norm/gate 继续走融合路径。

GDN metadata 则将多组 chunk/state/block-table 信息一次批量构建，减少
“组数 × 小 kernel”。

## 适用条件

- HC：TP8、MTP prefill step0 shape 满足 kernel contract；
- GDN：multi-group metadata；单组仍用原路径；
- 必须保留普通 prefill 和不满足 shape 时的 fallback。

## 实现位置与关键代码

- `csrc/attention/hc_cube_vector/`、`hc_sp.py`、`mtp.py`；
- `ops/gdn_attn_builder.py`；
- `ops/triton/mamba/gdn_metadata.py`；
- `worker/model_runner_v1.py`。

## 性能证据

1114 P 出现 `CloudCombineMix`，没有未融合的 `_hc_combine_norm`、
`_hc_gate_mix` 序列，说明 MTP/TP8 路径命中融合。GDN 侧不再逐组出现独立
metadata kernel。Worklog 未给出单独端到端 delta，需补采。

## 回退与风险

tiling key、TP、token 数和 state layout 任一不满足时回退。MTP step0 单独
分支必须与普通 prefill 分开验收，不能复用不兼容的 tile 假设。
