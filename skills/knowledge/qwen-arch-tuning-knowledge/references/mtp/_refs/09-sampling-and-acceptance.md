# 采样融合与接受率分析

## 优化原理

将 top-k 过滤、top-p 过滤和随机采样从三个 kernel 合并为
`torch_npu.npu_top_k_top_p_sample` 一个 kernel，全程 fp32。该优化同时作用于
target 和 draft sampling，但不改变 acceptance 算法。

接受率本身不是一个可由 profile 直接优化的项。应通过
`sample_recovered_tokens_kernel`、`rejection_random_sample_kernel`、accepted
token 数和输出序列定位：接受率下降优先排查 draft KV、graph padding、权重、
位置编码和状态布局。

## 适用条件

- 非 `BATCH_INVARIANT`、非 `enable_reduce_sample`；
- draft sampling 语义与原实现一致；
- greedy/probabilistic 路径分开比较。

## 实现位置与关键代码

- `patch/platform/patch_sampler.py`；
- `torch_npu.npu_top_k_top_p_sample`；
- profile：`sample_recovered_tokens_kernel`、`rejection_random_sample_kernel`。

## 性能证据

1114 D：`TopKTopPSampleV2` 2 次/step、0.18 ms；融合前为 top-k/top-p/sample
三类调用。该数据证明 kernel 合并命中，但需补端到端 TPOT 与 acceptance A/B。

## 回退与风险

batch-invariant/reduce-sample 必须保持原路径。不能因 sampling kernel 变快就
假设 acceptance 提升；输出分布、随机种子和 rejection 结果必须单独验证。
