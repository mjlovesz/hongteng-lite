# HC-SP：AG/RS 内聚、分片 Router 与 shared expert

## 优化原理

HC-SP 已将特征按行切成 SP shard。若 HC 的 all-gather、MoE 的 all-gather、router/top-k 和 shared expert 仍按全量 token 串行执行，会重复计算和重复通信。方案是：把 MoE AG/RS 内聚到 `TokenDispatcher`，router/top-k 在本 rank shard 上计算，并用 AGRS event 让 shared expert 填充通信窗口。

## 适用条件

- HC-SP 已启用且每 rank 有稳定的 local row ownership；
- P 侧 shared expert 使用 replicated 权重，能消费 pre-gather SP shard；
- HCCL/EP collective 的顺序和 stream 已固定；
- 允许 router 先在 shard 上算、结果再 gather。若要采用 AGMM，必须改用 [tp-edge-mmrs-agmm.md](tp-edge-mmrs-agmm.md)，两者不可混用。

## 实现位置与关键代码

- `model.py`、`hc_sp.py`、`shared_experts.py`；
- `token_dispatcher.py`、`prepare_finalize.py`；
- commit：`344d131b8`、`770c83c5c`。

关键约束：

```python
assert self.replicate_shared_expert and self.shared_expert is not None
# HC-SP AGRS cannot consume a TP-sharded shared expert.
```

输入 AG 留默认流，shared expert 计算放独立流；不要在 aux stream 上发起会与默认流 EP collective 冲突的输入 AG，否则可能死锁。

## 性能证据

1114 相对 1112：

- `MoeGatingTopK`：`15.95→3.02 ms`，因为由全量约 11634 行变为每 rank 1455 行；
- shared expert：`21.1→9.5 ms` busy time，并转到独立 stream；
- MoE 合计约 `92.3→69.1 ms`；
- 代价是增加约 48 次小 AG、约 1.0 ms，不能只看 kernel 累计。

## 验证与回退

验证 P/D、TP4/TP8、replicated 与 sharded shared expert、非整除 rows、event 顺序和全 rank collective 顺序。若 shared expert 不是 replicated、probe 失败或 stream 资源不足，所有 rank 一致回退原 dispatcher；不能只让单 rank 进入 AGRS。
