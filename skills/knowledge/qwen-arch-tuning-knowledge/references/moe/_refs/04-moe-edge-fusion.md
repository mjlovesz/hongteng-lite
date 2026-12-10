# TP 边界 MMRS/AGMM

## 1. 优化原理

减少 TP 边界上“通信 → GEMM → 通信”的独立启动和中间张量物化：

- 行并行：`MatMul + ReduceScatter`，用 `npu_mm_reduce_scatter_base`；
- 列/路由边界：`AllGather + MatMul`，用 `npu_all_gather_base_mm`；
- HC-SP → MoE：让 router AG 与 router GEMM 在边界处协同。

该方法是通信/GEMM 边界融合，不等于把 MoE expert GEMM 融合成 CloudMoeFusion。

## 2. 适用条件

- dtype、shape、bias、量化类型满足 MC2 API；
- 进程启动阶段 probe 成功；
- 所有 rank 对 probe 结果一致；
- 输出 shard 行数、padding 和下游 layout 已确认；
- 量化层默认不融合，除非已有精度契约。

## 3. 实现位置

- `hc_sp.py`：`HC_SP_TP_EDGE_FUSION`、`HC_SP_ROUTER_AGMM`；
- `gdn.py`：out_proj MMRS；
- `fused_moe.py` / `model.py`：router AGMM；
- `torch_npu.npu_mm_reduce_scatter_base`、
  `torch_npu.npu_all_gather_base_mm`。

相关 commit：`fcea74b4a`。

## 4. 关键代码

```python
def _can_fuse_out_proj_mm_reduce_scatter(self):
    if not ENABLE_FC1_MC2_MMRS:
        return False
    if self.out_proj.bias is not None:
        return False
    if not is_unquantized_bf16(self.out_proj):
        return False
    return callable(getattr(torch_npu, "npu_mm_reduce_scatter_base", None))
```

启动时用小规模输入 probe；失败时通过 all-reduce 同步，确保全体 rank 降级。

## 5. 性能证据

Worklog 说明该优化在 1112/1114 profile 中没有独立 kernel 名，不能仅凭历史
trace 归因；必须做开关 A/B。它的理论收益是减少边界通信启动、partial output
写回和再次读取，而不是保证某个单独 kernel 变快。

## 6. 回退和验证

验证输出 shape、TP shard、router logits dtype、量化层回退和 rank 一致性。probe
失败、bias 存在、非 BF16/非未量化或 shape 不满足时走普通 AG/GEMM/RS。
