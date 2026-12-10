---
name: rsi-qwen-arch-tuning-knowledge
description: Qwen 系（Qwen3.8-Flash-Next 家族 / Qwen4-35B-A3B 同谱系）在 Ascend NPU + vllm-ascend 上的分段调优方法库（知识）。按 segment 组织：communication / gdn / hc / moe / qsa_decode / qsa_prefill / operator / ple / mtp。每个 segment 一份"工作流 + 优先级表 + 反模式"（_source-workflow.md）与若干方法卡（_refs/），给出"改哪里、改之前要什么证据、改完怎么验、回退怎么做"。被 plan-round（选候选）、develop-experiment（动手）、review-round（判收益）共同使用。
source: 外部 RSI skills 包，原始路径 C:\7daytmp\qwen3.8-skill-1202\qwen3.8-skill-1202，2026-12-10 导入；包内无 LICENSE / 作者 / commit 元数据（见 §1），内容自述提炼自团队内部 `qwen38_optimization_worklog.md`。
---

# Qwen 架构分段调优方法库（外部方法卡，非本 run 证据）

## 1. 来源与许可（如实登记）

| 项 | 值 |
|---|---|
| 原始路径 | `C:\7daytmp\qwen3.8-skill-1202\qwen3.8-skill-1202`（**临时目录，可能被删**；正文已 vendor 到本目录，不再依赖原包） |
| 导入时间 | 2026-12-10 |
| 包形态 | 10 个技能目录（`qwen-*`/`qwen_*`），每目录 `SKILL.md` + `references/`，共 115 文件 / ~250 KB；**顶层无 README / LICENSE / NOTICE** |
| 作者 / 仓库 / commit | **包内均未提供**（各 `SKILL.md` front matter 只有 `name`/`description`）。内容自述提炼自内部 `qwen38_optimization_worklog.md`，并引用其内部编号（如 "1114 / 1118 / 1125"） |
| 上游模型 / 平台 | **Qwen3.8-Flash-Next**，**Ascend 910C**，vLLM / vllm-ascend，含 PD 分离与 MTP 场景 |
| 许可 | **未声明**。按保守处理：**仅本组织内部参考，不外发、不再分发原包**；如需对外引用，先补许可 |
| vendor 范围 | 9 个 segment 的 `SKILL.md`（改名 `_source-workflow.md`）+ `references/*`（放 `_refs/`）；**multimodal 未 vendor**（本 run 不跑视觉输入），只在 §6 登记回源 |

## 2. 怎么用（先按 segment 选，再读方法卡）

| 场景 | 读哪个 segment |
|---|---|
| 通信占比高 / 集合通信暴露 / all-gather 贵 | `references/communication/`（14 份）：先分 **AICPU 通信壳 vs AIV 真传输**；P2 方法 `tp-edge-mmrs-agmm.md`（GEMM partial 直接 RS） |
| HC（HyperConnection）路径 | `references/hc/`（8 份）：HC-SP 的 AG/RS、decode 小 token（T≤4）、prefill 大 M 融合不可用于 decode |
| GDN / Mamba / linear-attention 层 | `references/gdn/`（9 份）：recurrent v2、norm+out_proj 融合、gating BA、量化/NZ、decode 准备路径消除 |
| MoE 路由/专家/通信 | `references/moe/`（12 份）：AG/RS 内聚、分片 router/top-k、shared expert 重叠、decode MoE 融合、GEMM roofline |
| QSA / LightningIndexer decode | `references/qsa_decode/`（10 份）：step wall 口径、paged gather 延迟、metadata/tile、d-head 稀疏注意力 |
| QSA prefill | `references/qsa_prefill/`（13 份）：prefill 调用链、cube attention、NZ/布局、通信融合、LI v2 |
| 工程稳定性 / 算子验证 / 图捕获 | `references/operator/`（11 份）：build 可复现、**config-profile 一致性三方核对**、算子 eligibility/fallback、`graph-capture-stability.md`、async stream/probe 安全 |
| PLE（额外特征检索） | `references/ple/`（7 份）：UVA prefetch、offload、gather 直写、short-conv+gate 融合 |
| MTP / 投机解码 | `references/mtp/`（12 份）：draft KV 异步、**local-argmax 减少全量 logits 通信**、zero-bubble/D2H 重叠、接受率口径（本 run 的 MTP 不可用，但其中"减少 logits 通信""D2H 重叠"两法不依赖 MTP） |

## 3. 硬规则：这些数字**不是**本 run 的证据

- 方法卡里的所有数字（例：D 步墙钟 28.6→22.05 ms、`recurrent 0.78→0.55 ms/step`、`GdnStridedNormOutproj 0.48 ms/step`、`MoeGatingTopK 15.95→3.02 ms`、`CloudCombineMix 23.11 ms/fw`）**一律标注为「他人实测，机型/版本/模型均不同」**，只能当**方向与量级的参考**，不得写进本 run 的报告当证据、不得用于 compare/判定。
- 引用时必须带三件套：`来源=外部方法卡`、`机型/模型/软件版本=910C + Qwen3.8-Flash-Next + 其 worklog 版本`、`口径=对方口径（见 §4 差异）`。
- 对方明确的反模式与本 run 的教训高度一致，可直接采用：**"看到通信 kernel 名就直接做通信优化"**、**"kernel 累计下降 ≠ 端到端收益"**、**"只看 commit message 不看 profile 命中"**、**"最大变体 vs 全变体合计不能直接相减"**。

## 4. 与本 run 契约 / 实测的冲突与改写清单（**冲突时一律以本 run 为准**）

| # | 外部方法卡的写法 | 本 run 的口径 / 实测 | 改写 |
|---|---|---|---|
| 1 | `--enable-expert-parallel`、flashcomm1、MTP 属"默认必验特性"（feature-first） | **EP off 显著更好**：exp2（TP2 删该 flag，TTFT −40%/TPOT −13.6%）、exp9（TP4+EPoff，隐含延迟 −13.1%）、exp15（TP8+EPoff+static，−19.2%） | 不要默认开 EP；EP 相关方法（AG/RS 内聚、shared expert 重叠）只在"重新启用 EP"的实验里用 |
| 2 | MTP / speculative decode 是常规优化面（含 draft KV、接受率） | **MTP 在本 fork 不可用**：k>1 触发 `aivec error 0x800000` 打挂引擎；k=1 提前 EOS（osl_mismatch 18/21） | 只取与 MTP 无关的两法：`local-argmax-reduction.md`、`zero-bubble-and-d2h-overlap.md` |
| 3 | 稀疏注意力预算可调（indexer topk / budget） | **`text_config.indexer_budget` 被 QSA 实现钉死 2048**：1024 → `QSA Union packed width must be a positive power of two` 崩；1020 可跑但 TPOT +0.008 ms/step | 不要在预算上出卡；QSA 相关只走 tiling/布局/元数据方向 |
| 4 | 基线模型 36 层 GDN、decode `M=4`（1 target + 3 MTP draft） | 本 run **30 层 linear-attention / 40 层总**；**M=1（无 MTP）** | GDN 方法要先核对：层数、**方法卡算子名（`GdnStridedNormOutproj` / `CloudRmsnormSilu` / `recurrent v2`）↔ 本 run 真实核名（`postprocess_mamba_fused_kernel` / `_prepare_gdn_kernel`）**、M 维度；映射不出来不许开卡 |
| 5 | 压测口径：`formal_requests = 4×并发`（普通）/ `10×`（稳态），AISBench 体系 | 本 run 用 **aiperf 60 s + 10 s grace**；判定走"隐含单请求延迟" `ttft_p50+(osl−1)·tpot_p50` | 对方吞吐/请求数数字**不可与本 run 混算**；引用前换算或只取方向 |
| 6 | 平台 Ascend 910C（A2/A3 代际） | 本 run 是 950-class（INT8 属标准权重格式；FP8 属 950 专属集合） | "某算子已接近上限/没有空间"的判断不可直接搬；必须在本机重测 |

## 5. 三种口径的适用范围（本 run 已写死，读方法卡时一并遵守）

| 口径 | 给出什么 | 允许用法 | 禁止用法 |
|---|---|---|---|
| 斜率法（NPUGraph K=32/128） | 关键路径归因 | **上界**：排序候选、判断值不值得看 | 当墙钟占比、当收益归因 |
| sqlite 墙钟（HostTask×TaskInfo×HCCL + 同流 gap 代理） | 每步墙钟分摊 | **真值**（前提：kernel/family 名匹配正确；命名不全时只作下界） | 命名不全时给单段绝对占比 |
| 真实核微基准 | 单算子/单段真实耗时 | **定点值**：决定改不改、改哪个 | 直接外推端到端（要乘调用次数并看 overlap） |

另：对方 D 步墙钟分母是 `sample_recovered_tokens_kernel` 相邻间隔中位数，本 run 用 per-step kernel 计数（如 2858 步）+ 同流 gap 代理——**两者不可互换**。

## 6. 未 vendor 的部分（按技能名回源）

- `qwen_multimodal_optimization`（276 行 + 7 refs：图像预处理 offload、idar 压缩、Vit 融合、OnePass patch fusion、sidecar 异步流水）：**本 run 只跑纯文本合成请求，不 vendor**；若将来要测图像链路，按此技能名从原包（若仍在）或内部源重取。
- 原包内 `references/README.md`（qsa_prefill）等索引文件已随 `_refs/` 一并带入，无需另取。

## 7. 目录结构

```
qwen-arch-tuning-knowledge/
  SKILL.md                      ← 本文件（索引 / 来源 / 冲突改写 / 口径）
  references/
    communication/  _source-workflow.md + _refs/*.md
    gdn/  hc/  moe/  qsa_decode/  qsa_prefill/  operator/  ple/  mtp/   ← 同构
```
