# PLE Offload and UVA Prefetch

## 优化原理

PLE 大表放在 device 会挤占 KV cache。将表放到 CANN pinned host，通过 UVA
gather 在 device 输出，lookup 在独立 `_prefetch_stream` 上提前发起，使主流
同时执行 embedding、all-reduce 和第一层 decoder。

## 适用条件

- PLE 表是显存主要压力；
- lookup 可以在 forward 起点取得 ids；
- pinned host 容量和带宽足够；
- consumer 在 forward 后段才需要 lookup 结果；
- 能正确建立 stream/event 顺序。

## 实现位置

- `ple_offload.py`
- `model_runner_v1.py`
- `ngram_embedding.py`
- commit：`fce1457c6`、`2d690b5dc`

## 关键代码

```python
# ngram_embedding.start_prefetch
prefetch_stream.wait_stream(torch.npu.current_stream())
with torch.npu.stream(prefetch_stream):
    self._lookup(gathered_ids, output=active_output)

# _finalize_prefetch
torch.npu.current_stream().wait_stream(self._prefetch_stream)
embeddings = self._reduce_etp_embeddings(active_output)
embeddings = self._select_embeddings(embeddings)
output.copy_(embeddings.flatten(-2))
```

这里的 `_lookup` 是 UVA gather kernel，不是显式 non-blocking memcpy。当前证据
只支持 lookup 异步；dequant、`key_proj`、`value_proj` 仍在主流。

## 性能证据

Worklog 1114：

- `CloudLookupPleEmbedding`：1/fw，stream 39；
- fallback `_lookup_ple_embedding_from_pinned_kernel`：0；
- PLE 相关从 4.19 ms 降到 0.35 ms。

## 风险与回退

- pinned buffer 容量和生命周期必须覆盖异步 consumer；
- finalize 前不能复用 active output；
- ETP all-reduce 仍可能暴露；
- 关闭 offload 时走 device 原路径；
- 必须 profile 验证 stream 归属，不能只看代码。
