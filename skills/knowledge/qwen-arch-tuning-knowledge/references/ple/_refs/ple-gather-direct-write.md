# PLE Gather Direct Write

## 优化原理

默认 lookup 返回一个新张量，调用方再 copy 到 output。out-mode 让 cloud lookup
直接填充调用方 output view，消除一次中间张量和 HBM 往返。

## 适用条件

- profile 明确存在 lookup 后的 copy；
- output shape、stride 和 lifetime 可由 kernel 安全写入；
- lookup 已经走 cloud/UVA 路径；
- fallback 仍可覆盖不支持的 dtype/layout。

## 实现位置

- `ngram_embedding._lookup`
- PLE patch
- commit：`2b27292f5`
- 开关：`VLLM_ASCEND_ENABLE_CLOUD_LOOKUP_PLE_EMBEDDING`

## 关键代码

```python
if envs.VLLM_ASCEND_ENABLE_CLOUD_LOOKUP_PLE_EMBEDDING:
    cloud_lookup_ple_embedding(
        self._host_uva.ptrs, flat_ids, self.embedding_dim,
        self.shard_indices.org_vocab_start_index,
        self.shard_indices.org_vocab_end_index,
        output.view(-1, self.embedding_dim),
    )
else:
    _lookup_ple_embedding_from_pinned_kernel[(flat_ids.numel(),)](...)
```

## 性能证据

Worklog 1114 证明 cloud out-mode 生效：`CloudLookupPleEmbedding` 1/fw，
fallback 0；PLE 相关合计为 0.35 ms。Worklog 未单独给出 direct-write 的边际
收益，因此只能报告为结构性消除 copy，不能把 0.35 ms 全部归因于本 commit。

## 风险与验证

验证 non-contiguous output、空 rows、边界 vocab、跨 rank owner、异步 stream
写入和 buffer 复用。关闭开关必须回到 fallback，不能产生未初始化 output。
