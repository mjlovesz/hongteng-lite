# Prefill MoE AllGather + ReduceScatter

## 优化原理

对长 Prefill，当 token 数超过 MC2 容量且 `top_k >= EP` 时，用 EP AllGather + 本地专家计算 + EP ReduceScatter 替代 All-to-All 路径：

- dispatch：AllGather 后执行 `npu_moe_init_routing`；
- combine：`npu_moe_token_unpermute` 后 ReduceScatter；
- 输出直接是 SP shard，避免再次 gather/scatter；
- 用 AG/RS pacing event 将共享专家放入通信窗口。

这不是把 All-to-All 简单拆成 AG+RS，而是另一种通信分解。AG 复制全量 token，RS 只返回本 rank token shard；相比 AllReduce，RS 少返回一份完整 token。

## 适用条件

- Prefill token 数大于 MC2 容量；
- `top_k >= EP`，Worklog 示例为 top_k=10、EP=8；
- P 侧 DP=1；
- 共享专家已复制并能消费 pre-gather 的 SP shard；
- 需要稳定负载而不是按 token 精确 All-to-All。

选择顺序应为：FUSED_MC2 → MC2 → AGRS；因此该方法主要覆盖 Prefill，不应盲目用于 Decode。

## 实现位置

- `ascend_forward_context.py`；
- `ops/fused_moe/moe_comm_method.py`；
- `prepare_finalize.py`、`token_dispatcher.py`；
- `model.py` 的 shared expert 和 pacing event。

相关 commit：`344d131b8`、`770c83c5c`。

## 关键代码

```python
ALLGATHERREDUCESCATTER = 4

if os.environ.get("MOE_COMM_TYPE", "") == "ALLGATHERREDUCESCATTER":
    if data_parallel_size != 1:
        raise ValueError("AGRS requires DP=1")
    if num_tokens <= mc2_tokens_capacity:
        return MoECommType.MC2
    return MoECommType.ALLGATHERREDUCESCATTER
```

实现语义：

```text
dispatch = EP all_gather + npu_moe_init_routing
combine  = npu_moe_token_unpermute + EP reduce_scatter
events   = _AGRS_AG_EVENT / _AGRS_RS_EVENT
```

注意代码实际使用 `npu_moe_token_unpermute` + 独立 RS；不能误写成一个“加权+RS 单算子”。

## 性能证据

1114 P：

- `allgatherAicpuKernel` 19.3 ms；
- `reduce_scatterAicpuKernel` 12.6 ms；
- MoE 总计 69.1 ms；
- 价值主要是减少 AllReduce 的重复返回、输出直接对齐 SP，而不是让通信本身消失。

## 验证与回退

- 对比 MC2、All-to-All、AGRS 三条路径；
- 检查 EP group、DP=1、token threshold；
- 检查 shared expert 是否 replicated；
- 对非固定 shape、DP>1 或 MC2 容量以内输入回退通用路径；
- 比较通信 bytes、calls、exposed time 和 MoE 输出误差。
