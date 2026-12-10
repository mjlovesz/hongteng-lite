# QSA Metadata Per-request Grid (R2-D)

## 优化原理

旧 token-grid 路径对每个 token 做向量查找/二分定位所属请求，带来多次小 kernel
和固定 launch 开销。per-request kernel 让一个 program 处理一个真实请求，只需
读取 `query_start_loc[req]`、`query_start_loc[req+1]`、`seq_lens[req]` 三个
标量，并用尾部 program 复现 padding 语义。

## 适用条件

- 每个请求的 query span `<= 16`；
- `num_reqs_actual`、`max_num_reqs` 和 graph bucket 已冻结；
- padding 行语义与旧 token-grid 完全一致。

不满足 query span 条件时回退 token-grid。

## 实现位置

- `ops/triton/qwen4_exp/qsa.py`
- `qsa_patch.py`
- commit `fccc4256b`
- 与 R2-A/B/C 共用 `VLLM_ASCEND_QSA_R2_FUSION`

## 关键代码

```python
@triton.jit
def _build_qsa_metadata_per_req_kernel(query_start_loc, seq_lens, out, num_reqs_actual,
                                       BLOCK: tl.constexpr):
    req = tl.program_id(0)
    if req < num_reqs_actual:
        start = tl.load(query_start_loc + req)
        end = tl.load(query_start_loc + req + 1)
        seq = tl.load(seq_lens + req)
        # 只生成该请求范围内的 metadata
        ...
    else:
        # 保留旧路径 padding 语义
        ...
```

## 性能证据

1125 profile：`_build_qsa_metadata_per_req_kernel` 约 2 次/step；Worklog 将其
与旧 token-grid 的约 8 次 launch、约 0.48 ms/step 固定开销作对比。

## 风险与验证

重点验证请求数变化、span=16/17、空 padding、graph replay 和 block-table stride。
