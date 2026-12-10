# SP 分片 Router/Top-k

## 1. 优化原理

HC-SP 已经把 token 切成每 rank 的 shard。让 `MoeGatingTopK` 在本地 shard
上计算，而不是在全量 token 上重复计算，可将 router GEMM、softmax 和 top-k
的行数从 `T` 降到 `T/TP`，再根据通信方案汇总路由结果。

这是“先局部计算、后通信”的方法，与 `ROUTER_AGMM`（先把 AG 与 router
GEMM 融合、直接计算全量）是互斥策略，不能同时归因。

## 2. 适用条件

- 输入已经是 SP shard；
- router 权重和 top-k 的 global token 语义可恢复；
- expert map、token order、group list 能在 gather 后保持一致；
- P 侧通常更适合大 `T`；Decode 小 `T` 时收益有限；
- 与 replicated shared expert/AGRS 的输入布局契约已确认。

## 3. 实现位置

- `model.py`；
- `token_dispatcher.py`；
- `MoeGatingTopK` 调用路径；
- shared expert 的 SP 输入准备。

相关 commit：`344d131b8`。

## 4. 关键代码

```python
# 概念流程
local_hidden = hc_sp_workspace.local()       # 例如 1455 行
local_logits = router(local_hidden)
local_topk = moe_gating_top_k(local_logits)
dispatch_input = ep_all_gather(local_hidden, local_topk)
```

必须同时检查 local top-k 的 index、weight、expert count 以及 gather 后的 token
顺序，不能只比较 router logits。

## 5. 性能证据

1112→1114：

| 项 | 1112 | 1114 |
|---|---:|---:|
| Router `MoeGatingTopK` | 15.95 ms | 3.02 ms |
| 输入行数 | 11634 | 1455 |
| MoE 总体 | 92.3 ms | 69.1 ms |

代价是额外 AG/RS 或 token 汇总，需看通信暴露是否抵消 router 收益。

## 6. 回退和验证

当不是 SP shard、DP/EP 组织不匹配、需要完整 logits 的路径或 global ordering
无法证明时回退全量 router。验证 local/global 路由完全一致，以及 expert count
在每个 rank 上一致。
