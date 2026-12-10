# Zero Bubble 与 num_accepted_tokens D2H 重叠

## 优化原理

部分“通信瓶颈”其实是 Host/NPU 同步把 NPU 队列排空：

- Decode 用 device 上的 `seq_lens` 构建乐观 mask，跳过 `.tolist()` 和精确 D2H；
- 采样完成后立即发起 `num_accepted_tokens` D2H，让 bookkeeping 并行；
- 不依赖该值的 `req_indices/query_pos/num_scheduled_tokens` H2D 提前发起。

这不是 NPU↔NPU 通信方法，但会直接决定跨 NPU 传输和下一步 decode 是否暴露在关键路径。

## 适用条件

- Decode-only，device `seq_lens` 可用；
- `max_model_len` 上界带来的额外 mask 计算可接受；
- D2H 的消费者确实在下一步才读取；
- MTP sampling 已完成并记录 event。

Prefill/mixed batch 仍用精确 Host 路径。

## 实现位置

- `attention/attention_v1.py`；
- `attention_mask.py`；
- `worker/model_runner_v1.py`。

相关 commit：`6e635bde5`、`f08cd2719`、`d8f4a5683`。

## 关键代码

```python
return (
    common_attn_metadata.attn_state == AscendAttentionState.DecodeOnly
    and common_attn_metadata.num_computed_tokens_cpu is None
    and seq_lens is not None
    and seq_lens.device.type != "cpu"
)
```

```python
sampling_done_event.record()
self._update_states_after_model_execute(...)  # D2H 与 bookkeeping 重叠
req_indices.copy_(..., non_blocking=True)
num_accepted_tokens_event.synchronize()
```

## 性能证据

Worklog：

- zero-bubble 用 device `seq_lens` 避免固定同步气泡，通用路径曾出现约 5× launch latency 放大；
- `num_accepted_tokens` D2H 原来约 11.5 ms 阻塞；
- 1114 D 步墙钟约 29.5 ms。

这些数字来自不同改动，必须在目标版本做开关 A/B，不要合并归因。

## 风险与回退

- 短请求且 `max_model_len` 很大时，乐观 mask 可能多算；
- D2H 消费者若提前读取，会产生旧值；
- 关闭开关回退精确 Host 路径；
- 检查 stream/event 顺序，避免用“减少同步”引入竞态。
