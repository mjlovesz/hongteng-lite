# Zero-bubble 调度与 accepted-token D2H 重叠

## 优化原理

Zero-bubble 在 DecodeOnly 且 seq_lens 位于 device 时，不把 seq_lens 镜像回
host 再构建 mask，而是按 `max_model_len` 上界在 device 生成 mask，以额外的
masked 计算换掉 D2H 气泡。

`num_accepted_tokens` 优化则把采样完成后的 D2H 前移到
`sampling_done_event.record()` 后，让它与 bookkeeping 重叠；不依赖 accepted
数的 H2D 也提前发起。

## 适用条件

- zero-bubble 仅 DecodeOnly；prefill/mixed batch 保留精确 host 路径；
- accepted-token D2H 的消费者必须在下一步才读取；
- MTP graph/replay 与 event 依赖已固定。

## 实现位置与关键代码

- `attention/attention_v1.py`：optimistic mask；
- `model_runner_v1.py`：`_update_states_after_model_execute`；
- `spec_decode_utils.py`：状态更新；
- 配置：`VLLM_ASCEND_ZERO_BUBBLE`、`--async-scheduling`。

```python
sampling_done_event.record()
self._update_states_after_model_execute(...)
req_indices.copy_(..., non_blocking=True)
num_accepted_tokens_event.synchronize()
```

## 性能证据

1117 记录 Communication(Not Overlapped) `147.5→132.5 ms`、Stage
`1795→1741 ms`；该数据是综合调优证据，不能单独归因 zero-bubble。
accepted-token 路径的原始阻塞实测约 `11.5 ms`，需通过同口径 A/B 确认实际
步墙钟收益。

## 回退与风险

短请求大 max_model_len 会多算大量 masked 位置；host 值仍被调度器维护，不能
误删真正需要更新的 device seq_lens/block_table/slot_mapping/positions。
