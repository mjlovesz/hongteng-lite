# LightningIndexer to QSA Direct Metadata

## 优化原理

将 LightningIndexer 输出的 groups/bounds 直接生成并传给 QSA D-head，省掉
`GatherV3 + cat + 两次 contiguous`。`_bounds_reuse_kernel` 还可把 bounds
写入 514 宽 scratch 的固定位置，减少中间 buffer。

## 适用条件

- Decode-only；
- LI 输出 layout 与 QSA D-head 直接 metadata 合同一致；
- rows、groups、scratch stride 和 bounds `[rows,2]` 可静态验证；
- `VLLM_ASCEND_QSA_LI_DHEAD_FUSION` 开启。

## 实现位置

- `models/qwen4_exp/dhead_direct_metadata.py`
- `lightning_indexer.py`
- `qsa.py`
- commits `7922521cc`、`eff60b06a`、`bfba4e256`

## 关键代码

```python
groups, bounds = direct_metadata(indexer_state, ...)
scratch[..., 512:514] = bounds
return qsa_sparse_attention(groups, bounds, ...)
```

## 性能证据

Worklog 明确给出省掉的算子链，但 1125 profile 未看到 `_bounds_*`，因此当前
状态是“已实现、未确认生效”，不能填写实测 TPOT 收益。

## 风险与验证

验证 LI SP 分片、多请求全局 rows、scratch alias、bounds 内容和 fallback。
