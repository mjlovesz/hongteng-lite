# GDN out_proj MatMul + ReduceScatter

## 优化原理

GDN 的 row-parallel `out_proj` 先产生全 token partial，再显式 ReduceScatter/AllReduce，会把 partial 物化到 HBM。`torch_npu.npu_mm_reduce_scatter_base` 在 GEMM 结束时直接完成 RS，避免一次 HBM 往返和独立通信启动。

对应 commit：`fcea74b4a`。

## 适用条件

必须同时满足：

- `ENABLE_FC1_MC2_MMRS` 开启；
- `out_proj` 无 bias；
- 未量化 linear；
- 权重为二维 BF16；
- `torch_npu.npu_mm_reduce_scatter_base` 可用；
- SP/TP 布局与输出行切分契约一致。

量化层暂不融合，避免 scale 处理和精度风险。

## 实现位置

```text
vllm_ascend/ops/gdn.py
vllm_ascend/hc_sp.py
```

基础路径是 `gdn.py::_fused_out_proj_mm_reduce_scatter`；HC-SP 路径是 `hc_sp.py::gdn_mm_reduce_scatter`。两者属于同一 MC2 primitive。

## 关键代码

```python
def _can_fuse_out_proj_mm_reduce_scatter(self):
    if not envs_ascend.ENABLE_FC1_MC2_MMRS:
        return False
    out_proj = getattr(self, "out_proj", None)
    if out_proj is None or out_proj.bias is not None:
        return False
    if not isinstance(out_proj.quant_method, UnquantizedLinearMethod):
        return False
    weight = out_proj.weight
    return (weight.ndim == 2 and weight.dtype == torch.bfloat16
            and callable(getattr(torch_npu, "npu_mm_reduce_scatter_base", None)))
```

输出应直接是 `ceil(rows / TP)` 的 local shard；不能在融合后再重复 all-reduce。

## 性能证据

Worklog 将其归为 GDN/HC-SP TP 边界优化，1114 中 MC2 相关 kernel 名与通用路径重叠，不能仅凭 profile 直接归因。必须做开关 A/B，比较：

- partial output 是否消失；
- `MatmulReduceScatter`/HCCL 次数与时延；
- GDN out_proj 墙钟；
- 下游 HC/MoE 是否收到正确 SP shard。
