# LightningIndexerV2 Prefill 优化

## 1. 优化原理

LightningIndexerV2 为 QSA 提供稀疏索引 / query 相关计算。其主要风险
不是传统 GEMM 算力不足，而是 TP/SP 分片、query 分组、fill 小算子、
block/page gather 和 metadata 构建造成的访问或 launch 延迟。

Worklog 中的方向包括：

- LI-v2 适配 SP 切分；
- 删除前后 fill 小算子；
- 通过组合环境开关选择 indexer、query 和 E3V 分片；
- 与 QSA page / APC layout 对齐。

## 2. 适用条件

- `CloudLightningIndexerV2` 或实际 indexer kernel 是 QSA Prefill 热点；
- profile 显示 Vector pipe、query gather、metadata 或小 kernel 链主导；
- TP4 / TP8 下存在不均衡或重复填充；
- 能确认 block-table、page table 和 query 分片契约。

不适用：

- QSA Cube 远大于 indexer；
- 只有 Decode profile 证据；
- 未确认 TP/SP 分片后索引语义；
- 仅凭减少 kernel 数而未做 index correctness 验证。

## 3. 实现位置

```text
lightning_indexer.py
cloud LI-v2 op
qsa.py: _indexer_query_group
```

Worklog 优化项 #30、#31：

```text
LI-v2 适配 SP 切分
删除前后 fill 小算子
env 组合门控：
  QSA_INDEXER_SP
  QSA_QUERY_SP
  ENABLE_QSA_E3V
```

## 4. 关键代码与检索锚点

检查：

- `_indexer_query_group`；
- query、indexer 的 TP/SP 分片边界；
- block-table / page-table stride；
- fill 前后是否存在冗余小 kernel；
- E3V 路径和 fallback；
- 各环境变量的组合约束；
- indexer 输出的排序、位置和 top-k 语义。

建议将组合门控整理成显式配置矩阵，而不是多个环境变量隐式叠加：

| indexer SP | query SP | E3V | 预期路径 | 验证 |
|---:|---:|---:|---|---|
| 0 | 0 | 0 | baseline | 必测 |
| 1 | 0 | 0 | indexer 分片 | 必测 |
| 1 | 1 | 0 | indexer + query 分片 | 必测 |
| 1 | 1 | 1 | E3V 路径 | 若硬件支持 |

## 5. 性能证据

Worklog 1125：

- `CloudLightningIndexerV2`：约 `2.16 ms/fw`；
- 1118 约 `2.20 ms/fw`；
- 1125 侧 Vector 比例约 77%；
- Worklog 认为它是向量 pipe 主导项，未把该轮变化归因于新的
  LightningIndexer 优化。

因此该方法只有在新 profile 证明 indexer 是当前主瓶颈时才应成为
本轮主优化，不能直接引用 `2.20 → 2.16` 作为收益。

## 6. 回退路径

- 任意分片组合不满足时回退 baseline indexer；
- page / block-table 不匹配时禁止启用优化；
- E3V 不支持时关闭 `ENABLE_QSA_E3V`；
- 保留前后 fill 小算子的兼容路径。

## 7. 验收重点

- index top-k、位置和排序；
- TP4、TP8；
- page size 128、384；
- 短序列、长序列、请求数变化；
- block-table 非连续页；
- indexer 输出与原实现逐元素、集合和排序一致。
