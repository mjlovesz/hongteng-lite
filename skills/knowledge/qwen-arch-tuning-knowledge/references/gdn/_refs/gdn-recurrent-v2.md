# GDN recurrent v2 与原生 VK state

## 优化原理

v1 recurrent 路径需要配对转置和后处理。v2 接收变长契约（1..8），直接使用 `[N, Nv, Dv, Dk]` VK state，并在 kernel 内为不会写出的尾行补零，从而减少 state layout 转换和前置准备。

对应 commit：`570e47fc5`。

## 适用条件

- Decode 小 M，尤其 M=4（1 target + 3 draft）。
- cloud recurrent v2 kernel 可导入。
- P/D 使用同一种 state layout。
- prefill chunk 的 state transpose 已同步切换。
- v2 缺失时必须安全回落 v1。

## 实现位置

```text
vllm_ascend/ops/gdn.py
vllm_ascend/envs.py
prefill chunk/state layout 相关实现
```

门控：`VLLM_ASCEND_ENABLE_CLOUD_RECURRENT_GATED_DELTA_RULE_V2`。该门控不是可独立在线切换的普通性能开关，因为 pool layout 已经建立。

## 关键代码

```python
try:
    from ... import cloud_recurrent_gated_delta_rule_v2
    use_v2 = enabled and shape_in_supported_range
except ImportError:
    use_v2 = False

if use_v2:
    # kernel owns tail-row zero fill
    out = cloud_recurrent_gated_delta_rule_v2(...)
else:
    out = recurrent_v1(...)
```

P/D 必须同时启用；`[N,Nv,Dk,Dv]` 与 `[N,Nv,Dv,Dk]` 的转置方向必须在 prefill 和 decode 两端一致。

## 性能证据

1125 D：`CloudRecurrentGatedDeltaRule` 0.78 → `CloudRecurrentGatedDeltaRuleV2` 0.55 ms/step，36 次/step。它还为去除 decode 前置 `torch.zeros` 提供尾行零填充前提。

## 验证重点

- v1/v2 单层 state 对齐和长序列 recurrence。
- P→D state 传输及 prefix hit。
- 尾行未写入时输出为零，不依赖未初始化内存。
- P/D 不一致时应阻断或明确回退，不能静默继续。
