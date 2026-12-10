# GDN Norm 后动态量化与 MatMul NZ

## 优化原理

GDN norm 后直接做动态量化，避免中间 BF16/FP32 往返；权重采用 NZ layout，提高 Ascend MatMul 的访存和执行适配。该方法属于把已有 NZ 基础设施扩展到 GDN，而不是新的 GDN 数学算法。

对应 commit：`4a2586fea` / `678e7d9bc` / `f89419818`；目标分支中可确认的实现位于 `ascend_config.weight_nz_mode` 和 `rms_norm_dynamic_quant`。

## 适用条件

- GDN norm 输出接量化 MatMul；
- 量化 dtype、scale、权重布局和 kernel 支持矩阵匹配；
- 量化误差有独立基线；
- 不要把量化层强行接入 MMRS，除非 scale/通信契约已验证。

## 实现位置

```text
ascend_config.py
gdn.py
rms_norm_dynamic_quant 相关实现
linear/MatMul NZ 配置
```

## 关键代码

```python
normed, scale = rms_norm_dynamic_quant(hidden, norm_weight)
weight = convert_weight_to_nz(weight)
out = ascend_matmul(normed, weight, scale=scale)
```

实际代码应根据 quant method 和 hardware capability 做门控，并保留 BF16/reference fallback。

## 性能证据

Worklog 将 GDN 量化/NZ 列为已合入适配项，但 1118/1125 的大幅 P 侧未归因收益不能归到该方法；AICPU 壳和多个算子变快需要单独 micro-benchmark。交付时应报告 MatMul 单算子时延、MTE2/带宽、输出误差和端到端 GDN 墙钟。
