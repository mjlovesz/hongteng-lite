# 共享专家多流与 AG/RS Dispatcher 内聚

## 优化原理

共享专家链和路由专家通信使用不同资源：共享专家主要消耗 HBM/Vector，EP dispatch/combine 主要消耗通信。将共享专家切到独立 stream，并把 MoE AG/RS 放入 dispatcher，可以让共享专家填充通信窗口。

同时，router/top-k 在 SP shard 上计算，避免对全量 token 重复计算。AG/RS 仍是独立 kernel；“内聚”改变的是调用位置和 pacing，不等于算子融合。

## 适用条件

- P 侧存在 HC-SP；
- shared expert 可复制并消费 pre-gather shard；
- 通信和共享专家确有稳定的可重叠窗口；
- 不能在同一辅助流上同时发起可能死锁的 HCCL 集合通信；
- Decode 侧可用独立 stream，但输入布局和 P 侧不同。

## 实现位置

- `model.py`；
- `hc_sp.py`；
- `shared_experts.py`；
- `token_dispatcher.py`。

相关 commit：`344d131b8`、`770c83c5c`。

## 关键代码

```text
shared expert:
  input gather -> default stream
  gate_up/down/gate -> shared_experts_calculation_stream()

MoE dispatcher:
  token_dispatch -> AG + _AGRS_AG_EVENT
  token_combine  -> unpermute + RS + _AGRS_RS_EVENT

router:
  SP shard (1455 rows) -> top-k -> gather result
```

Worklog 特别指出：输入 gather 留默认流是为了避免辅助流上的 TP AG 与默认流 EP collective 死锁。

## 性能证据

1112→1114 P：

- `MoeGatingTopK` 15.95 → 3.02 ms，因全量 11634 行变为 SP 1455 行；
- shared expert 21.1 ms 主流串行 → 9.5 ms busy time 独立流；
- MoE 总计 92.3 → 69.1 ms；
- 代价是约 +1.0 ms AG 和 +2.8 ms RS 壳，说明需要看墙钟和重叠而非只看 kernel 累计。

## 风险与验证

- 记录每条 stream 的 event wait/record 顺序；
- 验证输入 gather 不会与 EP collective 形成环等待；
- 比较 shared expert 复制权重和 TP-shard 权重的两种路径；
- 如果重叠度没有提高，不要把独立流本身写成收益；
- 关闭开关后应与原路径数值一致。
