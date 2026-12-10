# QSA Metadata 8-entry Tile

## 优化原理

将 metadata 的 `TOKEN_BLOCK_SIZE` 从 128 改为 8。8 个 int32 正好是一个
32-byte store granule，避免每次只更新少量 token 时写入过大的 tile。

## 适用条件

- metadata 写入按 8-entry 对齐；
- 下游 kernel 接受相同逻辑内容和 padding；
- `VLLM_QSA_DECODE_METADATA_FAST` 已显式登记并可回退。

## 实现位置

- `params/qsa_patch.py`
- commit `7cbdf0126`
- 门控：`VLLM_QSA_DECODE_METADATA_FAST`

## 关键代码

```python
TOKEN_BLOCK_SIZE = 8  # 8 * int32 = 32 B store granule
```

只改变物理写入粒度，不改变 metadata 的逻辑 rows、bounds 和 block table。

## 性能证据

Worklog commit micro-benchmark：49.26 → 5.83 µs/call。
该收益是 commit 级证据；1125 profile 未单独隔离该开关，因此不能直接归因
到整步 TPOT。

## 风险与验证

验证非 8 倍 rows、尾部 padding、graph capture buffer 大小和 metadata 逐元素一致。
