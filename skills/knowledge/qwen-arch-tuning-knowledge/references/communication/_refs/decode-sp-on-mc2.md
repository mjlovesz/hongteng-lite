# Decode SP on MC2

## 优化原理

Decode SP 将 attention 输出和 MoE 通信统一到 SP/MC2 布局，减少 TP/EP 边界来回转换：

- attention 输出走 ReduceScatter；
- 关闭 out_proj 的额外 all-reduce；
- MoE 使用 MC2 `replace_allreduce`；
- 唯一一次 TP AllGather 推迟到 post-MoE HC combine；
- 每次 forward 对齐 `padded_num_tokens`。

这是结构性通信优化，适合与 Decode 的小 token 形态一起评估。

## 适用条件

- `HC_SP_LIBRARY` 已启用；
- TP/EP/DP 组合满足代码约束；
- `VLLM_ASCEND_DECODE_SP=1`；
- 下游 HC combine 能消费 SP shard；
- P/D 的 state/cache layout 与该模式一致。

Worklog 1125 profile 中该开关未开启，且 `d.sh` 缺少 `HC_SP_LIBRARY`，所以不能把它写成已验证收益。

## 实现位置

- `hc_sp.py`；
- `model.py`；
- `ple.py`。

相关 commit：`3f76500c0`。

## 关键代码语义

```text
attn output -> reduce_scatter_output
out_proj all-reduce -> disabled
MoE -> MC2 replace_allreduce
TP all-gather -> post-MoE HC combine
padded_num_tokens -> each forward align
```

## 性能证据

当前 Worklog 只有实现和启用条件，没有独立 profile A/B，状态为“未开”。应以 D 步墙钟、AG/RS/AR 次数、通信 exposed time 和 HC 输出精度为验收指标。

## 回退

关闭 Decode SP 或缺少 library 时回到普通 TP/EP 通信；不得只在部分 rank 开启。
