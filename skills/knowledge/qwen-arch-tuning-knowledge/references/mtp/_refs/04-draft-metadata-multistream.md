# Draft metadata 多流

## 优化原理

后续 draft steps 的 metadata 只做索引和填充，不依赖 draft forward 输出。
将其移到专用 stream：入口等待主流完成 seq_lens/block_table/slot_mapping
写入，完成后 record event，主流在 graph replay 前 wait，从而隐藏 metadata
构建时间。

## 适用条件

- Decode 多步 MTP，通常 K=3；
- metadata 输入写入和 proposal 之间依赖关系已明确；
- 仅在 D 开启，P prefill 不需要；
- stream/event 可在 graph capture/replay 中稳定复现。

## 实现位置与关键代码

- `spec_decode/llm_base_proposer.py`：`_draft_metadata_overlap`；
- `envs.py`：`VLLM_ASCEND_DRAFT_META_MULTISTREAM`；
- kernel：`_build_qsa_metadata_kernel` 及 Fill/Add/Pad/MaskedFill。

```python
def _draft_metadata_overlap(self):
    # metadata stream waits for main stream;
    # main stream waits before draft graph replay.
    ...
```

## 性能证据

Worklog 记录 overlap 时间减少约 `468 µs/step`，以 1114 D 的 29.5 ms/step
计约 1.6%。profile 可见 stream 31 为 draft metadata 专用流，主流为 stream 47。

## 回退与风险

event 顺序错误会读到未完成 metadata 或产生死锁；关闭开关回退单流路径。
多流成本主要是 event record/wait 和调度槽位，不应误报为 HCCL 资源消耗。
