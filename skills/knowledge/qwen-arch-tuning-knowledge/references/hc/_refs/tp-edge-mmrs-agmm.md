# HC-SP TP 边界 MMRS/AGMM

## 优化原理

HC-SP 层边界常见串行链为 `all-reduce → out_proj/router GEMM → all-gather`。MMRS 将 row-parallel GEMM 与 ReduceScatter 合并，使 partial 结果不落 HBM；AGMM 将 AllGather 与 router MatMul 合并，一次返回全量 token 和 router logits，从而减少通信启动、等待和中间物化。

## 适用条件

- out_proj 无 bias、BF16、未量化且 `torch_npu.npu_mm_reduce_scatter_base` 可用；
- AGMM 的 shape/dtype/comm group 被 probe 证明支持；
- 所有 rank 得到相同 probe 结果；
- 下游接受 `ceil(rows/TP)` 的 shard 输出。

AGMM 与“分片 router/top-k”是互斥策略：前者先 gather 后算全量 router，后者先在 shard 上算再 gather。

## 实现位置与关键代码

- `hc_sp.py`：`gdn_mm_reduce_scatter`、`HC_SP_GATHER_MM`、`HC_SP_TP_EDGE_FUSION`、`HC_SP_ROUTER_AGMM`；
- `gdn.py`：`_fused_out_proj_mm_reduce_scatter`；
- `fused_moe.py`：router AGMM；
- commit：`fcea74b4a`。

```python
out = torch_npu.npu_mm_reduce_scatter_base(
    x, weight, comm_group, tp_size, comm_mode="aiv")
assert out.shape == (ceil(rows / tp_size), hidden)
```

启动时用小规模 BF16 probe，并用 all-reduce 同步成功/失败；probe 不应在运行期首次触发。

## 性能证据

Worklog 给出 1114 的结构证据：HC-SP 的边界存在相邻集合通信和 GEMM；但 1112/1114 的 trace 没有独特 kernel 名，不能把 `AllGatherMatmulV2`/`MatmulReduceScatterV2` 的变化直接归因于本方法。必须单独开关 A/B。

## 验证与回退

覆盖 bias、量化层、非 BF16、非整除 rows、不同 TP/EP 和 graph capture。任一检查失败时回退 plain matmul + collective；probe 失败必须全 rank 降级。
