# Decode CloudMoeFusion 通信-专家计算融合

## 优化原理

Decode 每步只有 1 个 target token 加少量 draft token，MoE 的 dispatch、专家 GEMM、SwiGLU、combine 各自 launch 和同步，固定开销大于计算。`CloudMoeFusion` 在一个 kernel 内完成：

```text
EP 收发 + INT8 专家 GEMM + SwiGLU/量化 + 加权合并
```

收益重点不是减少 FLOPs，而是消除跨 kernel 的通信/同步暴露点。

## 适用条件

必须同时满足：

- decode-only；
- `MoECommType.MC2`；
- `QuantType.W8A8`；
- BF16 activation；
- 非 dynamic EPLB、无 LoRA、`swiglu_limit==0`；
- 不使用 `apply_router_weight_on_input`；
- 共享专家不在该融合算子内，仍由外层处理。

## 实现位置

- `ops/fused_moe/cloud_moe.py`；
- `ops/fused_moe/moe_comm_method.py`；
- `envs.py`。

相关 commit：`33a9c7229`。

## 关键代码

```python
if (envs.VLLM_ASCEND_CLOUD_MOE_FUSION
        and _EXTRA_CTX.is_decode_only_node
        and _EXTRA_CTX.moe_comm_type == MoECommType.MC2
        and fused_experts_input.quant.quant_type == QuantType.W8A8):
    out, counts = run_cloud_moe(self, fused_experts_input, quant_method)
    return FusedExpertsResult(
        routed_out=out, expert_tokens=counts, group_list_type=1)
```

输入包含 `w1/w2`、scale、top-k ids/weights、EP group 和 MC2 mask；不要误把 shared expert 也传入。

## 性能证据

1118→1125 D：

- dispatch 51→3 次/step；
- combine 51→3 次/step；
- GroupedMatmulSwigluQuant 48→0；
- GroupedMatmul 48→3；
- 原链串行 8.48 → 0.52 ms/step；
- 新 `CloudMoeFusion` 6.26 ms/step；
- 步墙钟 28.6 → 22.05 ms/step，端到端 TPOT 约下降 23–25%。

融合算子自身 MTE2 约 23%，说明它更像通信/延迟受限，不应直接继续做带宽 tiling；先隔离 `T_comm/T_compute`。

## 风险与回退

- Prefill 不应无条件启用；
- 不满足量化和布局约束时走原始 dispatch/GEMM/combine；
- 权重 scale 缓存需要在权重热更新时失效；
- 只比较 kernel 累计会低估因重叠产生的墙钟收益。
