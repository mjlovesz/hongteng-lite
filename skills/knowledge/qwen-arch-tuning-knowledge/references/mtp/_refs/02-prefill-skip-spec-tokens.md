# Prefill MTP：skip spec tokens 与无 CPU 状态更新

## 优化原理

P 侧只需建立 draft KV，不需要完整生成 K 个 draft token。两种强度不同的路径：

- `VLLM_ASCEND_PREFILL_MTP_CACHE_ONLY=1`：0 次完整 draft pass，只写 KV；
- `ASCEND_VLLM_PREFILL_SKIP_SPEC_TOKENS=1`：将 K clamp 到 1，只跑一次完整
  draft forward，省掉后 K−1 次。

另有 `update_num_computed_tokens_for_batch_change_no_cpu_values`，在整个 batch
都参与上一步 spec decode 时用 GPU gather 更新状态，避免 CPU 值 D2H。

## 适用条件

cache-only 需要纯 producer、DP/PP/DCP 约束、eager drafter、单层 full-attention
且无 PLE。无 CPU 快路径要求当前 batch 全部参与上一步 speculative decode；
新请求加入时必须回退通用路径。

## 实现位置与关键代码

- `llm_base_proposer.py:1184`：`min(num_speculative_tokens, 1)`；
- `llm_base_proposer.py:1737`：`prefill_cache_only`；
- `worker/spec_decode_utils.py`：无 CPU 状态更新；
- 配置入口：`VLLM_ASCEND_PREFILL_MTP_CACHE_ONLY`、
  `ASCEND_VLLM_PREFILL_SKIP_SPEC_TOKENS`。

```python
gather_indices = prev_positions.clamp(min=0)
valid_counts = valid_sampled_token_count[gather_indices]
num_computed_tokens[:n].copy_(
    num_computed_tokens[gather_indices] + valid_counts.int())
```

## 性能证据

1114 P profile 无 draft sampling/rejection，且 QSA attention 仍为 12/fw，
与 cache-only 结构一致。该证据是间接证据，不能替代严格 A/B。

## 回退与风险

cache-only 优先级高于 one-step；两者同时开不应重复计收益。batch 条件不满足
时回退 CPU 路径。保持 max K 和 buffer 容量，避免 D 侧后续 K 变化重新分配。
