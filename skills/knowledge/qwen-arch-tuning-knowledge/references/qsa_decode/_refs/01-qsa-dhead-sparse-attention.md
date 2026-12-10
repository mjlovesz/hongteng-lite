# QSA D-head Sparse Attention

## 优化原理

将 Decode D-head 从旧的 `CloudQsaPagedGqaA2DHead` 收敛到
`CloudQsaSparseAttention`，去除不可达的 `expanded_d_head` 分支，并把
compress/head 合同显式化，减少 dispatch 分支和错误路径。

## 适用条件

- Decode-only QSA D-head；
- `QSA_BOTH_TRIAL` 与 `QSA_D_HEAD` 路径已启用；
- `compress_ratio == 4`、`token_topk == 2048`；
- head 数在 1..6，page table、bounds 和 cache layout 满足新 kernel 契约。

不满足条件必须回退到原 paged attention 路径；不能静默放宽压缩约束。

## 实现位置

- `models/qwen4_exp/qsa.py`
- commit `90af14143`
- profile 名：`CloudQsaSparseAttention`

## 关键代码

```python
# qsa.py：D-head 选择应先做 eligibility
if self._qsa_d_head_eligible(
        compress_ratio=compress_ratio,
        token_topk=token_topk,
        num_heads=num_heads):
    return cloud_qsa_sparse_attention(...)
return legacy_paged_gqa_a2d_head(...)
```

关键约束是 `compress_ratio==4 && token_topk==2048`，而 head 合法范围从
`{3, 6}` 扩展为 `1..6`。

## 性能证据

1125 profile：新 kernel 15 次/step、0.51 ms/step；旧 kernel 消失。
该数字说明路径收敛，但不应与整个 QSA 链或整个 Decode TPOT 混算。

## 风险与验证

- 非法压缩参数是否清晰回退；
- TP4 的 6 heads、MTP draft 的 3 heads；
- page table、bounds、slot mapping 逐元素检查；
- FULL graph replay 与 eager fallback 均需验证。
