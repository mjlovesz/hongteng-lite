# Local Argmax Reduction

## 优化原理

vocab-parallel LM head 的常规路径先 AllGather 全量 logits，再在每个 rank 上重复 argmax。对于 greedy draft，可先在每个 rank 的 vocab shard 上求局部最大值，只通信每个 rank 的 `(value, index)`，再做全局归约：

```text
O(batch × vocab) -> O(batch × 2 × TP)
```

这是减少传输字节数和重复计算的方法，不改变 greedy argmax 的数学结果。

## 适用条件

必须满足：

- vocab shard 不重不漏；
- shard 在 vocab 维连续；
- reduce 的同值 tie-breaking 为最小 index；
- draft 是 greedy，不是 probabilistic；
- 没有 draft vocab remapping；
- 没有细粒度 lm-head TP 或不兼容 PCP 切分。

## 实现位置

- `patch_qwen4_exp_mtp.py`；
- `llm_base_proposer.py`；
- `speculator.py`；
- `LogitsProcessor.get_top_tokens`。

相关 commit：`15e015d22`。

## 关键代码/配置

```json
{
  "method": "qwen3_5_mtp",
  "num_speculative_tokens": 3,
  "use_local_argmax_reduction": true
}
```

实现入口是 `_get_top_tokens`，复用上游 `get_top_tokens(lm_head, hidden_states)`；核心改变是先本地 argmax，再 reduce `[batch, 2*tp]`。

回退条件：

```text
lmhead_tp_enable()
_uses_draft_vocab_remapping()
pcp_size > 1 且 PCP embedding lmhead 被切分
probabilistic draft
```

## 性能证据

Worklog 给出的量级：vocab=248320、batch=4 时，全量 logits 约 2 MB/次；局部归约只传 `O(2×TP)`。该项必须在实际 batch、TP 和网络上测量 draft proposal 的通信时间与 acceptance，不应只用理论字节数声明端到端收益。

## 精度验证

- 连续 vocab shard；
- shard 边界最大值；
- 完全相同最大值的 tie-breaking；
- greedy 输出与全量 argmax 逐 token 一致；
- probabilistic 路径确认不误用该优化。
