# Decode Zero-bubble and Draft Metadata

## 优化原理

Decode QSA 每步依赖 attention metadata。zero-bubble 路径不把 device
`seq_lens` `.tolist()` 回 host，而按 `max_model_len` 在 device 上构建乐观 mask，
用少量 padding 计算换掉 D2H 排空。MTP draft 的后 2 步 metadata 独立到专用流，
与主流 draft forward 重叠。

## 适用条件

- zero-bubble：`DecodeOnly`、seq_lens 在 device、graph/async scheduling 开启；
- draft metadata：MTP K 固定、metadata 只依赖索引和静态配置；
- 短请求且 `max_model_len` 很大时需评估额外 mask 计算。

## 实现位置与关键代码

- `attention/attention_v1.py`、commit `6e635bde5` / `f08cd2719`；
- `spec_decode/llm_base_proposer.py`、commit `8f3b069c7`；

```python
if (
    zero_bubble
    and attn_state == DecodeOnly
    and seq_lens.device.type != "cpu"
):
    mask = build_mask_on_device(seq_lens, max_model_len)
```

```python
# 后续 draft metadata 走独立 stream
with torch.npu.stream(draft_meta_stream):
    build_qsa_metadata(...)
```

## 性能证据

Worklog：host 同步可使后续 launch 延迟放大到约 5×；1114 profile 中
`_build_qsa_metadata_kernel` 明确分布在专用流和主流。它是调度/墙钟优化，
不能仅凭单 kernel 串行时延评估。

## 风险与验证

检查 device mask 的真实可见长度、短请求 padding、stream event、graph replay、
MTP acceptance 和 host fallback。不要遗漏 `metadata_lens` off-by-one。
