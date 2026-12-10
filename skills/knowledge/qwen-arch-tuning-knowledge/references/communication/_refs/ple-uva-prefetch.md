# PLE pinned-host/UVA Prefetch（相邻传输场景）

> 该方法是 Host↔NPU 数据传输，不是不同 NPU 之间的通信。只有当通信瓶颈分析发现显存受限并且 PLE lookup 暴露在关键路径时才纳入。

## 优化原理

将大型 PLE 表放在 pinned host memory，通过 UVA gather kernel 在独立 `_prefetch_stream` 上读取；主流同时执行 embedding、all-reduce 和前层计算，forward 内再 join。`cloud_lookup_ple_embedding` 的 out 模式直接写调用方输出，消除额外 copy。

## 适用条件

- PLE 表显存压力明显；
- pinned host buffer 稳定；
- lookup 可以和主流工作重叠；
- lookup kernel 能直接从 UVA 读取，不依赖显式 memcpy；
- 可接受 Host 内存占用和访问延迟。

## 实现位置

- `ple_offload.py`；
- `ngram_embedding.py`；
- `model_runner_v1.py`。

相关 commit：`fce1457c6`、`2d690b5dc`、`2b27292f5`。

## 关键代码

```python
prefetch_stream.wait_stream(torch.npu.current_stream())
with torch.npu.stream(prefetch_stream):
    self._lookup(gathered_ids, output=active_output)

torch.npu.current_stream().wait_stream(self._prefetch_stream)
embeddings = self._reduce_etp_embeddings(active_output)
```

out 模式：

```python
cloud_lookup_ple_embedding(
    self._host_uva.ptrs, flat_ids, self.embedding_dim,
    self.shard_indices.org_vocab_start_index,
    self.shard_indices.org_vocab_end_index,
    output.view(-1, self.embedding_dim),
)
```

## 性能证据

1114 PLE 相关耗时从 4.19 ms 降至 0.35 ms；`CloudLookupPleEmbedding` 1 次/fw 在 stream 39，主流保留 dequant/projection。该证据说明 lookup 被移出关键路径，但不能推导整个 PLE 链都在 prefetch 流。

## 风险与回退

- pinned host 内存和 UVA 访问受拓扑影响；
- prefetch stream 必须有明确入口 wait 和出口 join；
- 关闭 cloud out mode 时保留原 Triton lookup；
- 监控 Host 带宽、page fault、lookup tail latency；
- 不把该方法与 P/D NPU KV transfer 的收益混合归因。
