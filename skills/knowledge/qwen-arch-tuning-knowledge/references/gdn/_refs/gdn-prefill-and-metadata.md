# GDN Prefill 链路与 Metadata 批处理

## 优化原理

Prefill 的 GDN 不是单一 recurrent kernel，而是 chunk、causal conv、gating、状态更新和 metadata 构建组成的链。将 GDN core-attention 之外的常用路径接入 cloud kernel，并把 chunk metadata 从“每组多个小 kernel”改成批量 kernel，可减少 launch 和 Python/Host 调度。

Worklog 对应：

- GDN 模块迁移：`b2a2e0836` / `3118ef0d5` / `71ea580a2`。
- GDN core atten 之外：`4a2586fea` / `b53c69531`。
- GDN chunk metadata：`b53c69531`。
- batched spec metadata：`f80167b8b`。

## 适用条件

- Prefill/chunk 场景，存在多组 GDN attention 或多层 metadata 构建。
- cloud causal conv、gating、chunk-meta kernel 在当前平台可用。
- 组数足够多；单组 metadata 不建议强行走 batch kernel。
- 需要保留 Triton/reference fallback。

## 实现位置

```text
vllm_ascend/ops/gdn.py
vllm_ascend/ops/chunk.py
vllm_ascend/ops/gdn_chunk_meta.py
vllm_ascend/ops/gdn_attn_builder.py
vllm_ascend/ops/triton/mamba/gdn_metadata.py
vllm_ascend/worker/model_runner_v1.py
```

## 关键代码

```python
# 逻辑结构：收集所有 group 后一次构建
groups = builder._build_pure_spec_graph_metadata(...)
if len(groups) > 1:
    metadata = build_gdn_spec_metadata_batch(groups)
else:
    metadata = build_gdn_spec_metadata(groups[0])
```

应在 kernel 入口检查 group 数、block table、chunk 边界和 dtype；单组保留旧路径，避免 batch kernel 的固定成本。

## 性能证据

1114 D profile 中 GDN 不再逐组出现独立 metadata kernel；`_build_qsa_metadata_kernel` 仍可在 draft meta 流和主流看到，但 GDN metadata 已批量化。Worklog 未给出一个可独立归因的端到端毫秒收益，因此应报告为“减少 dispatch 链”，不能虚构精确加速比。

## 验证重点

- 单组与多组结果一致。
- MTP/draft metadata 不混用 dflash 的 padding/clamp 语义。
- 尾 chunk、空组、真实请求数小于最大请求数。
- profile 中确认独立 GDN metadata kernel 消失或调用次数下降。
