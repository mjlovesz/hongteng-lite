# MoE Join、Cast 与 Pointwise 小核

## 1. 优化原理

### MoE combine `foreach_add → torch.add`

Decode 的 routed/shared 结果合并原先使用 `ForeachAddListV2`，在小 batch 下
固定开销高；改用 `torch.add`/aclnn Add 快路径，减少 foreach list 组织和 kernel
开销。该项来自 1118 的 `dbba6faf6`，与 F4 的 HC combine sum2 是不同方法。

### F4：Join-Add 吸收

把 `routed + shared` 的 fp32 相加从独立 `Add`/旁路搬到 HC combine sum2
kernel 内，减少一次 launch 和一次中间张量，同时控制舍入位置。

### F5：去除无效 Cast

只有 router 权重为 fp32 时才需要 `hidden_states.float()`；无 fp32 权重时将
cast 移入条件分支，消除死 Cast。

### MoE pointwise

用 Triton `moe_add`、`moe_gate_mul` 合并常见的 Add、Sigmoid/Mul 等小算子，
针对 Decode 小 `T` 的 launch 受限场景。

## 2. 适用条件

- F4：两侧 join 输入、transform、`routed_scaling_factor` 满足 identity/rows
  约束；
- F5：没有 fp32 router weight；
- pointwise：形状小、调用频繁、融合后的 dtype/舍入可接受；
- 必须验证 shared+routed 结果和下游 HC 输入布局。

## 3. 实现位置

- `fused_moe.py`、`hc_new.py`、`hyperconnection.py`、`model.py`；
- `ops/triton/activation/moe_pointwise.py`；
- 开关：`VLLM_ASCEND_QWEN4EXP_HC_JOIN_FUSE`、
  `VLLM_MOE_POINTWISE_FAST`。

相关 commit：`dbba6faf6`、`8b55b11f8`、`0162f7fe0`。

## 4. 关键代码

```python
if routed_scaling_factor == 1.0 and transforms_are_identity:
    pending = PendingJoinPair(routed, shared)
    # HC combine sum2 内完成 fp32 add + normalize
else:
    output = routed + shared
```

```python
if hasattr(gate, "weight_fp32"):
    hidden_states = hidden_states.float()
```

## 5. 性能证据

1125：

- 1118：`ForeachAddListV2` 从 51 次/step、约 0.94 ms 消失，`Add` 从 18
  增至 63 次/step、约 0.22 ms；Worklog 记录 `[40,2560]` BF16 下
  `torch.add` 约 7.9 µs、foreach 约 51.4 µs，净减少约 0.79 ms/step；
- `_hc_combine_norm_sum2_kernel` 只有 3 次/step，说明 F4 命中条件很窄；
- `Cast` 从 51 增至 128，F5 未生效，不能计入收益；
- `_qsa_gate_sigmoid_mul_elementwise_kernel` 是相邻 QSA gate 融合，不应把
  其 0.74 ms/fw 归为 MoE 收益；
- `ForeachAddListV2→Add` 的 1118 变化属于独立的 shared/routed add 快路径，
  不应与 F4 混为一项。

## 6. 回退和验证

F4 不满足条件时走原 join；F5 仅在无 fp32 权重时生效；pointwise 不支持时
走 PyTorch 原算子。必须比较 fp32/bf16 中间结果、ULP、shared+routed 输出和
端到端精度。Worklog 已证明开关“存在”不等于 profile 命中。
