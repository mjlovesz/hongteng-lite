# GDN Decode 准备路径消除

## 优化原理

Decode M 很小时，`zeros`、`contiguous`、索引切片、seq-boundary padding/clamp 等准备操作可能比实际计算更显著。已验证的做法是让 recurrent v2 kernel 负责尾行零填充，并透传已有 row-pitch/二维 cache indices，避免无意义物化。

## 方法一：去前置 zeros

- Commit：`7b6827834`。
- 位置：`ops/gdn.py`。
- 条件：v2 + turbo + `num_prefills == 0`。
- 实现：`core_attn_out = torch.empty(...)`，尾行由 v2 kernel 清零。
- 证据：1125 `ZerosLike` 36→20/step。
- 风险：v2 缺失或尾行保证失效时必须恢复 `zeros`。

## 方法二：MTP 不参与 seq-boundary 补零/clamp

- Commit：`eedfd66a9` / `1f79e7b2b`。
- 位置：`ops/gdn.py`。
- 实现：用 `_dflash_draft_active()` 区分 DFlash；只有 DFlash 才执行对应 padding/clamp。
- 证据：profile 少 `ConcatD`/`ClipByValueV2`。
- 风险：不能把 MTP 误套入 DFlash 语义，否则有 AIVEC trap 风险。

## 方法三：透传 row-pitch 与二维 cacheIndices

- Commit：`c5490b48a`。
- 实现：去掉 `mixed_qkv.contiguous()` 和 `cache_indices[:, 0]`。
- 条件：下游 kernel 支持原 stride/二维 indices。
- 证据：减少显式物化；需通过 shape/stride profile 和精度验证确认。

## 方法四：不要复用已回滚 `_gdn_prep_kernel`

`b79b8827d` 曾将补零与 clamp 合并，声称 5.00→1.30 µs/layer-step，但已被 `1514b1b3c` revert；目标 HEAD 和 1125 profile 均不存在。该方案不属于可复用现状。
