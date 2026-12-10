# PLE Short-Conv and Gate Fusion

## 优化原理

PLE 只有一层，但 short-conv 和 gate 由多个 reshape/slice/conv/mul 小算子
组成，launch 和中间张量往返会暴露固定开销。把：

- dilated depthwise conv + SiLU 合为 `cloud_ple_short_conv`；
- norm + gate + sigmoid 合为 `cloud_ple_gate`；
- dispatch 前准备的 reshape/切片/拼 batch 做 slim。

## 适用条件

- profile 显示 PLE 前后小 kernel/launch 占主导；
- BF16 和固定 kernel-size 契约满足；
- 可提供 cloud op，且原 Triton/上游路径可回退；
- 不把 lookup 或 ETP 通信误当成 conv/gate 瓶颈。

## 实现位置

- `models/qwen4_exp/ple.py`
- `ple_offload.py`
- commits：`b80db398e`、`ac5936d94`、`906634e0f`、`2cd77ab99`
- 开关：`VLLM_ASCEND_ENABLE_CLOUD_PLE_CONV`、
  `VLLM_ASCEND_ENABLE_CLOUD_PLE_GATE`，Worklog 记载默认均为 1。

## 关键代码

```python
# models/qwen4_exp/ple.py
def run_cloud_short_conv_dilated_dispatch(...):
    # cloud_ple_short_conv: dilated depthwise conv + SiLU
    ...

# ple_offload.py
if envs.VLLM_ASCEND_ENABLE_CLOUD_PLE_GATE:
    gated_value, normalized = cloud_ops_turbo.cloud_ple_gate(...)
```

## 性能证据

1114 P：

| kernel | 次数/fw | 时延 |
|---|---:|---:|
| `_ple_hash_kernel` | 1 | 0.92 ms |
| `CloudPleShortConv` | 1 | 1.07 ms |
| `CloudPleGate` | 1 | 1.02 ms |
| `CloudLookupPleEmbedding` | 1 | 0.35 ms |
| 合计 | 4 | 3.35 ms |

Worklog 还记录 slim 前 dispatch 准备曾有 2235 μs 小算子开销；该数字需用
同一 commit 和输入重新复核。

## 风险与回退

cloud op 不覆盖的 dtype/kernel-size 走原 Triton/上游路径。必须验证输出、
stride、空 token、短序列和 graph replay；不能因为 cloud kernel 名出现就假定
原路径完全消失。
