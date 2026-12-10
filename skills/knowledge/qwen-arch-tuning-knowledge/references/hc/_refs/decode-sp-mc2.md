# Decode SP on MC2

## 优化原理

Decode SP 将 attention 输出直接 ReduceScatter，关闭 out_proj 的重复 all-reduce；MoE 使用 MC2 `replace_allreduce`，把唯一 TP AllGather 推迟到 post-MoE HC combine，从而减少 TP/EP 往返和中间全量特征。

## 适用条件

- `HC_SP_LIBRARY`、TP/EP/DP 组合和 padding 约束满足；
- 每 forward 重新对齐 `padded_num_tokens`；
- attention、GDN、MoE、HC combine 的 row ownership 能串成一个一致 contract；
- `VLLM_ASCEND_DECODE_SP` 全 rank 一致开启。

## 实现位置与关键代码

- `hc_sp.py`：`HCSPWorkspace(decode_mode=True)`、`reduce_scatter_output`、`bind_gdn_rs`；
- `model.py`：MC2 `replace_allreduce`；
- `ple.py`：对应 decode SP 输入/输出；
- commit：`3f76500c0`。

## 性能证据

1125 profile 未开启：`d.sh` 缺少 `HC_SP_LIBRARY`，因此不能把理论通信次数变化当成实测收益。预期是减少 AR、增加 RS/AG，必须用 hcom 调用次数和 D 步墙钟验证。

## 验证与回退

先验证库和 collective 顺序，再验证 TP/EP/DP、padding、MTP、短 batch、长 batch。任一 shape/库/probe 失败时回退非 Decode-SP 路径；禁止部分 rank 开启。
