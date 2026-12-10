# MoE 通信方案：MC2、All2All、AllGather+ReduceScatter 与 Decode SP

## 1. 优化原理

### 1.1 Prefill AGRS

当 `T` 超过 MC2 容量、`top_k >= EP` 且 `DP=1` 时，使用 EP AllGather +
本地专家计算 + EP ReduceScatter：

```text
dispatch:  EP AllGather → npu_moe_init_routing → local experts
combine:   npu_moe_token_unpermute → EP ReduceScatter
```

相对 All2All，AllGather 的通信量约为 `T×H×(EP-1)/EP`；当 `top_k/EP`
较大时更有利。ReduceScatter 只返回本 rank 的 token shard，通信量约为
AllReduce 的一半，并直接对接 SP。

### 1.2 Dispatcher 内聚

把 AG 放入 `token_dispatch`，把 RS 放入 `token_combine`，不是把两个通信
算子融合成一个算子，而是让 dispatcher 可以发布 pacing event，使 shared
expert 计算填入通信窗口。

### 1.3 Decode SP on MC2

Decode SP 把 attention 输出、MoE MC2 和 HC combine 的 TP 边界重新排列，
目标是减少 decode 中的 all-reduce/all-gather 暴露。Worklog 1125 采集中该开关
未开启，因此不能把它的收益写入 1125 结论。

## 2. 适用条件

| 方法 | 条件 |
|---|---|
| AGRS | Prefill、`T > mc2_capacity`、`top_k >= EP`、`DP=1` |
| MC2/All2All | token 较少、decode、硬件和量化路径支持 |
| Dispatcher 内聚 | 使用 TokenDispatcher，且需要 shared expert pacing |
| Decode SP | TP/EP/DP、HC-SP library 和 padding 契约全部满足 |

AGRS 与原生通用 `ALLGATHER` 同族，但 AGRS 是显式策略覆盖，要求 DP=1，
并将通信放进 dispatcher；二者不能仅凭 kernel 名称区分，必须看调用点和通信组。

## 3. 实现位置

- `ascend_forward_context.py`：`MoECommType.ALLGATHERREDUCESCATTER` 和选择逻辑；
- `ops/fused_moe/moe_comm_method.py`：`AllGatherReduceScatterCommImpl`；
- `token_dispatcher.py`：dispatch/combine 内的 AG/RS；
- `prepare_finalize.py`：通用 AG/RS 方案；
- `hc_sp.py`、`model.py`：shared expert pacing、Decode SP；
- `envs.py`：通信开关和门控。

相关 commit：`344d131b8`、`770c83c5c`、`9ad52992c`、`3f76500c0`。

## 4. 关键代码

```python
# ascend_forward_context.py
if os.environ.get("MOE_COMM_TYPE", "") == "ALLGATHERREDUCESCATTER" \
        and data_parallel_size == 1:
    if num_tokens is None or num_tokens <= mc2_tokens_capacity:
        return MoECommType.MC2
    return MoECommType.ALLGATHERREDUCESCATTER
```

```python
# token_dispatcher.py：实际 combine 是两个 op
weighted = npu_moe_token_unpermute(...)
output = get_ep_group().reduce_scatter(weighted, ...)
```

不要把 Worklog 中旧文档的“加权 + ReduceScatter 单颗算子”复制到新实现；
Qwen3.8 代码实际是 `unpermute + RS` 两步。

## 5. 性能证据

- 1114：`allgatherAicpuKernel` 约 19.3 ms/fw，`reduce_scatterAicpuKernel`
  约 12.6 ms/fw；MoE 合计约 69.1 ms，通信本身约 32 ms。
- 1112→1114 的核心收益不是单纯减少通信，而是和 SP 输出布局、shared
  expert 多流及 router 分片配合。
- 1125 的 Decode SP 未开启，不得声称其降低了 `22.05 ms/step`。

## 6. 回退和验证

验证通信 group、输出 shape、rank 间数值及 SP layout。`DP != 1`、token 未超过
MC2 容量、通信 API probe 失败或 shape 非固定时回退原通信选择。
