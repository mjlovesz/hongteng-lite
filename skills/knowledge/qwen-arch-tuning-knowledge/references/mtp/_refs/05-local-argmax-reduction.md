# Vocab-shard local argmax reduction

## 优化原理

标准路径先 all-gather `[batch, vocab]` logits，再在每个 rank 重复 argmax。
local argmax 先在每个 vocab shard 上求 `(value, index)`，只通信
`[batch, 2*tp]`，将通信复杂度从 `O(vocab)` 降到 `O(2*tp)`。

## 适用条件

- 仅 draft proposal decode 路径；
- greedy draft；
- vocab-parallel LM head，shard 连续、不重不漏；
- 不启用细粒度 LM-head TP、draft vocab remapping 或 PCP 不兼容切分；
- probabilistic draft 必须回退全量 logits 采样。

## 实现位置与关键代码

- `patch/worker/patch_qwen4_exp_mtp.py`：`_get_top_tokens`；
- `llm_base_proposer.py`、`speculator.py`：上游 top-token 路径；
- 配置：`use_local_argmax_reduction=true`。

```json
{"method":"qwen3_5_mtp","num_speculative_tokens":3,
 "use_local_argmax_reduction":true}
```

## 性能证据

Worklog 给出通信量理论收益 `O(vocab)→O(2*tp)`，1118 profile 可见
`_local_argmax_block_kernel` 3 次/step、旧 `MaxDim/ArgMaxWithValue` 链消失。
未提供独立端到端耗时，必须补做 A/B。

## 回退与风险

连续 shard 的 tie-breaking 必须与全量 argmax 一致；不满足条件由
`_can_use_local_argmax_reduction` 回退。local argmax 与 probabilistic draft
互斥，不得把接受率变化归因给通信优化。
