# HC Mix 小 Token 边界优化

> 本方法是 MoE 前后 HC/GR 边界相关项，不是 routed expert 本体。只有 profile
> 证明它位于 MoE 关键路径并且 T 很小，才允许作为本轮单一主优化。

## 1. 优化原理

Decode 每步通常只有 1 个 target token 加少量 draft token。Worklog 中
`_CLOUD_MIN_T=4` 的基类分解路径会把 HC mix 拆成：

```text
up GEMV → down GEMV → _hc_combine_norm → _hc_gate_mix → _hc_silu
```

小矩阵下这些 kernel 不是算力瓶颈，而是 launch、DMA 粒度和固定同步延迟。
目标是把 `T≥1` 的小形状也送入专用融合路径，或增加 GEMV 形态的专用融合，
而不是把 Prefill 大 T 的 `CloudCombineMix` 直接复用到 Decode。

Worklog 同时记录 `_packed_mix_weights`：大于阈值时缓存 down/up 权重打包，
小 T 也纳入缓存，但当前 1125 的 T=4 仍走分解路径。

## 2. 适用条件

- Decode `T=1～4`；
- profile 中 HC mix 与 `_hc_*` 累计时间显著且暴露在步墙钟；
- `CloudCombineMix` 的大 T kernel 不适合当前 shape；
- 能设计并验证小 M/GEMV 专用融合；
- 权重布局、padding、rank shard 和 HC state 契约已冻结。

如果 HC mix 已被 shared expert/CloudMoeFusion 重叠隐藏，则不应选择本方法。

## 3. 实现位置

- `models/qwen4_exp/hyperconnection.py`；
- `hc_new.py`；
- `_hc_combine_norm`、`_hc_gate_mix`、`_hc_silu` Triton 路径；
- 常量 `_CLOUD_MIN_T`、`_packed_mix_weights`；
- HC-SP 边界：`hc_sp.py`。

相关 Worklog 项：#21、#25、#63；1125 重点分析见 §1.4.2、§1.4.3。

## 4. 关键代码

```python
# 当前 Worklog 记录的分流逻辑
if num_tokens > _CLOUD_MIN_T:
    packed = _packed_mix_weights(...)
    return cloud_combine_mix(...)

# T=1..4 当前仍可能进入基类分解
up = matmul(input, input_mix_weight_up)
down = matmul(up, input_mix_weight_down_block_inject)
out = _hc_combine_norm(down)
out = _hc_gate_mix(out)
out = _hc_silu(out)
```

候选实现应新增明确的 `T>=1` GEMV/fused 分支，并保留原分解回退；不能仅把
`_CLOUD_MIN_T` 改小而不验证 cloud kernel 的 tile、padding 和结果布局。

## 5. 性能证据

1125 D：

- HC mix 的 up/down GEMV 合计约 2.42 ms/step；
- `_hc_combine_norm`、`_hc_gate_mix`、`_hc_silu` 合计约 0.85 ms/step；
- 各次 kernel 约 3.3～3.6 µs，pipe 利用率低，属于 launch/延迟受限；
- 1125 当前 `T=4` 仍未命中 `CloudCombineMix`，因此不能声称该优化已经生效。

这些数字是候选优先级证据，不是已实现收益。

## 6. 回退和验证

验证 T=1、2、4、8、Prefill 大 T，重点检查 HC state、权重打包、stride、TP/EP
布局和 graph capture。若融合 kernel 的固定成本大于分解路径、精度不一致或
不满足 shape，回退 `_hc_*` 三件套。
