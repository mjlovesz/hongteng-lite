# MoE 优化措施完整目录

来源：`qwen38_optimization_worklog.md` §1.3、§1.4、§2.1～§2.6、§3.3、
§3.5、§3.6、§4、§6。本文用于防止遗漏和误归因；具体实现细节见同目录其他
reference。

## A. 通信和并行

| Worklog 项 | 方法 | 阶段 | 状态 | Reference |
|---:|---|---|---|---|
| #5 | MoE AllGather + ReduceScatter 通信方案迁移 | Prefill | 已合入 | [01](01-moe-communication.md) |
| #15 | shared expert 独立多流 | P/D | 已合入 | [02](02-shared-expert-overlap.md) |
| #16 | SP 分片 router/top-k | Prefill | 已合入 | [03](03-sharded-router-topk.md) |
| #17 | AG/RS 内聚到 TokenDispatcher | Prefill | 已合入 | [01](01-moe-communication.md) |
| #18 | TP 边界 MMRS + AGMM | Prefill | 已合入 | [04](04-moe-edge-fusion.md) |
| #20 | MC2/TokenDispatcherWithMC2 | P/D | 部分/依赖平台 | [01](01-moe-communication.md) |
| #71 | Decode SP on MC2 | Decode | 未在 1125 profile 开启 | [01](01-moe-communication.md) |

## B. 路由、专家计算和融合

| Worklog 项 | 方法 | 阶段 | 状态 | Reference |
|---:|---|---|---|---|
| #36/#37 | 量化/NZ 使能，影响专家 GEMM 形态 | P/D | 已合入 | [09](09-moe-gemm-roofline.md) |
| #54 | CloudMoeFusion：路由+EP+专家 GEMM+合并 | Decode | 1125 已生效 | [05](05-cloud-moe-fusion.md) |
| #55 | shared expert 填入 EP dispatch 窗口 | Decode | 1125 相关 | [02](02-shared-expert-overlap.md) |
| #64 | F4：routed + shared join 吸收进 HC combine | P/D | 仅部分命中 | [07](07-moe-join-and-pointwise.md) |
| #65 | F5：去除无效 fp32 router cast | P/D | 未生效 | [07](07-moe-join-and-pointwise.md) |
| #66 | MoE pointwise 小核 | Decode | 未确认 | [07](07-moe-join-and-pointwise.md) |
| #74 | MoeGatingTopK fast path/tournament | Prefill | 已生效 | [06](06-moe-gating-fastpath.md) |
| #75 | RedKnot token-selective sparse FFN | Prefill | 已生效 | [08](08-redknot-sparse-ffn.md) |
| 1118 `dbba6faf6` | `foreach_add→torch.add` MoE combine 快路径 | Decode | 已生效 | [07](07-moe-join-and-pointwise.md) |

## C. 工程和测量护栏

| Worklog 项 | 方法 | 状态 | Reference |
|---:|---|---|---|
| #80 | 构建依赖修复，避免旧 MoE kernel 被复用 | 已合入 | [10](10-build-and-reproducibility.md) |
| §1.4.3 | 专家 GEMM/路由 roofline 分析 | 分析方法 | [09](09-moe-gemm-roofline.md) |
| §1.4.4 | 未归因项隔离和统一口径 | 待验证规则 | [11](11-moe-validation-and-comparison.md) |
| #21/#25/#63 | HC/GR 算子、token 打包、Decode 小 T mix 门槛 | MoE 边界相关 | [12](12-hc-mix-small-token.md) |

## D. 明确不归入本 Skill 主优化的内容

QSA attention、GDN recurrent/projection、PLE、ViT、MTP metadata、通用多模态
预处理等虽然会影响整网性能，但不是 MoE 主链优化。HC/GR 的 mix 和边界操作
属于本 Skill 的“边界相关项”，只有 profile 证明它们直接暴露在 MoE 前后关键
路径时才选择；不得把 QSA/GDN/PLE 等独立收益归因给 MoE。

以下事项在 Worklog 中明确为没有对应代码、未合入或已 revert：

- GDN in-proj 权重合并：不在目标分支；
- L0C 双缓冲：来自其他项目；
- MTP 接受率定位：只有测量，没有专门 commit；
- `_gdn_prep_kernel`：已被官方 revert，不计入收益。
