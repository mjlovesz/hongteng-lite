# TP 边界 AGMM/MMRS 通信-计算融合

## 优化原理

HC-SP、GDN/attention projection 和 MoE 入口相邻时，先通信、再 GEMM、再通信会产生多次启动、HBM 中间物化和同步。将通信与相邻 GEMM 合并：

- 列并行：AllGather + MatMul（AGMM）；
- 行并行：MatMul + ReduceScatter（MMRS）；
- GDN out_proj 直接在 GEMM 结束时 RS，不物化 full-token partial；
- 通过 probe 确认 shape/dtype/算子能力，失败时全 rank 回退。

## 适用条件

- HC-SP 或 TP 边界确有相邻 AG/RS 和 GEMM；
- 未量化 BF16、无 bias 的 out_proj 更容易满足 MMRS 契约；
- 输出行数、TP、padding 可预测；
- 所有 rank 必须对 fusion 开关作出相同决定。

AGMM 与分片 router 是互斥策略：分片 router 先在 SP shard 上算小 GEMM，再 gather；AGMM 将 gather 与 router GEMM 合并并计算全量行，需单独 A/B。

## 实现位置

- `hc_sp.py`；
- `gdn.py`；
- `fused_moe.py`；
- `torch_npu.npu_mm_reduce_scatter_base` 及 MC2 linear primitives。

相关 commit：`fcea74b4a`。

## 关键代码

```python
m = 512
x = torch.zeros(m, 768, dtype=torch.bfloat16, device=device)
w = torch.zeros(768, 2560, dtype=torch.bfloat16, device=device)
out = torch_npu.npu_mm_reduce_scatter_base(
    x, w, self.gather_mm_comm, self.tp_size, comm_mode="aiv")
assert out.shape == (m // self.tp_size, 2560)
```

MMRS 的基本检查：

```python
if not enabled:
    return False
if out_proj is None or out_proj.bias is not None:
    return False
if not isinstance(out_proj.quant_method, UnquantizedLinearMethod):
    return False
if weight.dtype != torch.bfloat16:
    return False
return callable(torch_npu.npu_mm_reduce_scatter_base)
```

## 性能证据

1114 的 `AllGatherMatmulV2`/`MatmulReduceScatterV2` 名称不足以独立归因 MMRS/AGMM；Worklog 明确要求用开关 A/B 验证。因此应把 1112→1114 的变化标记为“不可单独归因”，而不能直接写成该方法收益。

## 风险与回退

- 量化、bias、shape 不满足时走普通 MatMul + collective；
- probe 不能在运行期首次触发集合通信，应该在 model build 阶段完成并 barrier；
- 检查 ceil 行数、padding、SP shard 和下游 layout；
- 验证 BF16/FP32 混合精度和全 rank 一致性。
