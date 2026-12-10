# QSA Output Gate Fusion

## 优化原理

把 `Sigmoid(gate)` 和 `attn_output * sigmoid(gate)` 合为一个 Triton kernel，
在同一 program 中完成 sigmoid、乘法并直接写 BF16，减少一次 launch 和一次中间
tensor 往返。

## 适用条件

- gate 与 attention output shape 一致；
- 输出允许 BF16 写回，累加/比较口径已冻结；
- gate 没有额外广播、别名或 side effect。

## 实现位置

- `ops/triton/qwen4_exp/qsa.py`
- `models/qwen4_exp/qsa.py`
- commit `71c71898f`
- 门控：`VLLM_ASCEND_QSA_GATE_FUSED`

## 关键代码

```python
@triton.jit
def _qsa_gate_sigmoid_mul_elementwise_kernel(x, gate, out, n, BLOCK: tl.constexpr):
    pid = tl.program_id(0)
    offs = pid * BLOCK + tl.arange(0, BLOCK)
    mask = offs < n
    y = x + 0.0
    g = tl.sigmoid(tl.load(gate + offs, mask=mask, other=0.0))
    tl.store(out + offs, (y * g).to(tl.bfloat16), mask=mask)
```

## 性能证据

1125：P 侧 12 次/fw、0.74 ms/fw；D 侧 12 次/step、约 0.03 ms/step。
它适合消除固定 launch 开销，不应被描述为 QSA attention 主体加速。

## 风险与验证

检查 sigmoid 数值、BF16 舍入、NaN/Inf、非 contiguous 输入和 fallback 结果。
