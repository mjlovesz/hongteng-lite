# GDN fused BA gating 与布局适配

## 优化原理

GDN 的 gating 输入可能是融合的 `[b|a]` 张量。若下游仍按旧版 `a/b` 契约处理，会产生每层 `chunk`、`contiguous`，某些 `in_proj_qkvz` 分支还会追加 `cat`。fused BA 直接消费合并布局，消除物化和额外 copy。

对应优化与修复：`4a2586fea` / `b53c69531`，1125 相关门控修复 `7b327c0da`，full-stream 对齐修复 `8c4b1ceb6` / `702c1c816`。

## 适用条件

- 当前 GDN in-proj 输出确实采用 `[b|a]`；
- `CloudFusedGdnGating` 支持 BA 签名；
- full-stream/capture 模式使用同一参数契约；
- `in_proj_qkvz` 和其它分支都完成布局适配；
- 未启用时必须保留旧 4 参数 gating 路径。

门控：`VLLM_ASCEND_ENABLE_CLOUD_FUSED_GDN_GATING_BA`。

## 实现位置

```text
vllm_ascend/ops/gdn.py
vllm_ascend/ops/gdn_chunk_meta.py
full-stream/capture 判定相关实现
```

## 关键代码

```python
if enable_gating_ba:
    # ba is consumed as one fused tensor; no chunk/cat materialization.
    y = cloud_fused_gdn_gating_ba(A_log, ba, dt_bias)
else:
    b, a = ba.chunk(2, dim=-1)
    y = cloud_fused_gdn_gating(A_log, a, b, dt_bias)
```

full-stream 侧不能把 `[b|a]` 当旧版 `a` 传入；capture 判定也必须与 `GATING_BA` 保持一致。

## 性能证据

1125 中 BA 未打开时出现回归：`CloudFusedGdnGating` 1.42→2.09 ms/fw，`Slice` 36→121 次/fw；Worklog 判断二者同源，打开 `=1` 预计恢复到约 1.4 ms/fw 和 36 次 Slice。该恢复数字必须复采确认，不能直接当已实现收益。
