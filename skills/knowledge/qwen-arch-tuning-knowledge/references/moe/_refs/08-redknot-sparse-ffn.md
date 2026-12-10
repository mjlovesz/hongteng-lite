# RedKnot Token-Selective Sparse FFN

## 1. 优化原理

根据 token 的质量/质量阈值，只对选中的 token 执行 FFN；同时按 attention head
类型选择 local/global/retrieval/dense 路径。通过 `dense_until`、`recent_n`
和 `min_tokens` 控制稀疏度，减少 Prefill 中 FFN 和相关 MoE 工作量。

这不是普通 expert GEMM tiling，而是算法级 token 数削减；必须把精度和模型
策略当作一等公民。

## 2. 适用条件

- 已有 RedKnot sparse FFN 配置和 head 配置；
- token 重要性策略允许稀疏；
- `dense_until`、`recent_n`、`min_tokens` 已冻结；
- 长上下文/Prefill 场景收益大于筛选和索引开销；
- 有 thinking/非-thinking、长短 prompt 的精度和质量评估。

## 3. 实现位置

- `vllm_ascend/redknot/sparse_ffn.py`；
- `vllm_ascend/redknot/head_config.py`；
- `vllm_ascend/redknot/mask_plan.py`；
- `attention/redknot_v1.py`；
- 开关/配置：`REDKNOT_SPARSE_FFN_CONFIG`、
  `REDKNOT_HEAD_CONFIG_PATH`、`REDKNOT_LENGTH_THRESHOLD`。

相关 commit：`d3086fe9d`。

## 4. 关键代码

```python
if layer_id < config.dense_until:
    selected = all_tokens
else:
    selected = select_by_mass(
        hidden_states, threshold=config.mass_threshold,
        recent_n=config.recent_n, min_tokens=config.min_tokens)
```

实际实现还会生成 mask plan 并按 head 类型派发；不能只复制“少算 token”的概念，
必须保留恢复原 token 顺序和 dense 下限。

## 5. 性能证据

1125 P profile 中 RedKnot 稀疏 FFN 相关链（`LpNormV2`、`Sort`、`TopKV2`、
`InplaceIndexAddWithSorted`）每个约 7 次/forward；Worklog 将其标记为新增的
稀疏 FFN 链。收益依赖实际 sparse config，Worklog 没有给出可跨版本的单独
TTFT delta，因此不得填入虚构收益。

## 6. 回退和验证

配置缺失、短序列、筛选开销超过 FFN 节省或质量不达标时回退 dense FFN。验证
token mask、index_add 恢复顺序、逐层输出和端到端生成质量；把该方法视为算法
级主优化，不与通信/融合改动同时提交。
