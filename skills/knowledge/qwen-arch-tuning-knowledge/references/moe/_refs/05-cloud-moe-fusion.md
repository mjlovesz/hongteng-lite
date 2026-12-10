# CloudMoeFusion：Decode MoE 单算子融合

## 1. 优化原理

将 Decode 的 routed MoE 链：

```text
dispatch → init routing → expert gate_up/SwiGLU → expert down → combine
```

压成一个 vendor kernel，在一次调用中完成 EP 收发、INT8 专家 GEMM、SwiGLU、
量化和加权合并。重点不是减少理论 FLOPs，而是消除 1 token/小 batch 下多个
kernel 的 launch、同步和通信暴露。

## 2. 适用条件

必须同时满足：

- Decode-only；
- `MoECommType.MC2`；
- W8A8 专家权重；
- BF16 激活；
- `dynamic_eplb` 关闭；
- 无 LoRA context；
- `swiglu_limit == 0`；
- 不启用 `apply_router_weight_on_input`；
- vendor cloud op 可导入。

shared expert **不在**该融合算子中，仍由外层 `AscendSharedExperts` 执行。

## 3. 实现位置

- `ops/fused_moe/cloud_moe.py`；
- `ops/fused_moe/moe_comm_method.py` 的 `fused_experts` 最前端；
- `envs.py`：`VLLM_ASCEND_CLOUD_MOE_FUSION`；
- `fused_moe.py`：W8A8 权重和 scale 准备。

相关 commit：`33a9c7229`。

## 4. 关键代码

```python
if (envs.VLLM_ASCEND_CLOUD_MOE_FUSION
        and _EXTRA_CTX.is_decode_only_node
        and _EXTRA_CTX.moe_comm_type == MoECommType.MC2
        and fused_experts_input.quant.quant_type == QuantType.W8A8):
    out, counts = run_cloud_moe(self, fused_experts_input, quant_method)
    return FusedExpertsResult(
        routed_out=out, expert_tokens=counts, group_list_type=1)
```

需要缓存一次性的 `w2` 通道 scale，避免每 step 重建；同时确认权重热更新时
缓存失效策略。

## 5. 性能证据

1125 profile：

| 项 | 1118 | 1125 |
|---|---:|---:|
| `MoeDistributeDispatchV2` | 51/step | 3/step |
| `MoeDistributeCombineV2` | 51/step | 3/step |
| `GroupedMatmulSwigluQuant` | 48/step | 0 |
| `GroupedMatmul` | 48/step | 3 |
| 新 `CloudMoeFusion` | — | 48/step、6.26 ms/step |

相关旧链合计约 `8.48→0.52 ms/step`，融合 kernel 约 6.26 ms/step；但步墙钟
从 `28.6→22.05 ms`，说明主要收益来自跨 kernel 同步暴露消失和通信/计算流水。
CloudMoeFusion 自身 MTE2 约 23%，当前更像通信/延迟受限。

## 6. 回退和验证

不满足任一条件时回退原 dispatch/GEMM/combine。验证 routed output、expert
counts、quant scale、EP rank、shared expert join 和端到端 Decode。先隔离
`T_comm/T_compute`，再决定是否继续优化融合 kernel。
