# qwen-qsa_prefill-optimization References

## 按工作流使用

| 阶段 | 首选文档 |
|---|---|
| 模型 / 算子结构分析 | `qsa-prefill-operator-inventory.md` |
| Worklog 证据和边界 | `qsa-prefill-worklog-mapping.md` |
| 瓶颈到方案选择 | `qsa-prefill-method-selection.md` |
| 基线、精度、性能验收 | `qsa-prefill-validation-profiling.md` |

## 按优化方法使用

| 方法 | 文档 |
|---|---|
| QSA Cube / GBSA kernel、tiling、流水 | `qsa-cube-attention-kernel.md` |
| QSA Prolog 融合 | `qsa-prefill-qsa-prolog.md` |
| Compress + Norm + mRoPE | `qsa-compress-norm-rope.md` |
| LightningIndexerV2 | `lightning-indexer-v2-prefill.md` |
| Page / KV cache / metadata / tiling | `qsa-prefill-tiling-layout-cache.md` |
| AG/RS、MMRS/AGMM、SP 通信 | `qsa-prefill-communication-fusion.md` |
| Zero-bubble、MTP、首 token 调度 | `qsa-prefill-scheduling-mtp.md` |
| BF16 Matmul NZ | `qsa-prefill-matmul-nz.md` |

## 证据约定

- Worklog 中没有给出 FIA、GBSA 与具体 kernel 名称的一一映射；
  使用时必须通过当前仓库调用链和 profile 现场确认。
- Worklog 中只在 Decode 出现的 QSA 融合不自动迁移到 Prefill。
- 不同版本 profile 若聚合口径不同，只能报告方向性结果，不能直接计算收益。
- 关键代码章节优先提供真实文件、commit、符号和检索锚点；
  未提供源码时不虚构完整实现代码。
