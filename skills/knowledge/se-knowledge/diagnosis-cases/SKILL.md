---
name: rsi-diagnosis-cases
description: 诊断案例目录与用法（参考材料，不是判定依据）。案例卡放在 skills/knowledge/se-knowledge/diagnosis-cases/cases/，一张卡一个文件，记录某模型/硬件/引擎组合下 signature 长什么样。诊断时先算本次 signature 再对照形态，plan 时只用它排除错误方向。被 plan-round / review-round 按需加载。
---

# 诊断案例目录与用法

案例卡是**参考材料**：它记录"某套 scope 下，profile 的 signature 长这样、当时怎么读"。它不参与判定、不作证据、不必逐条对齐格式。

## 1. 目录

```
skills/knowledge/se-knowledge/diagnosis-cases/
  SKILL.md                   ← 本文件（怎么用案例）
  cases/qwen38-910c.md       ← diag-case-qwen38-910c（Qwen3.8-Flash-Next / 910C）
```

| doc_id | 正文 | scope | 一句话形态 |
|---|---|---|---|
| `diag-case-qwen38-910c` | [cases/qwen38-910c.md](cases/qwen38-910c.md) | Qwen3.8-Flash-Next / Ascend 910C / vllm-ascend fork / P=TP8-EP8、D=TP4 | P 头部 = attention+通信融合+MoE 路由；D 头部 = 小 GEMM+MoE 融合（`MatMulV2` 505 次/step、≈22 µs/call）；P 的 `Free≈33%` 属请求节奏 |

新增案例：往 `cases/` 放一个 `.md`（frontmatter 至少有 `doc_id`、`doc_type: diagnosis_case`、`scope`、`status`、`expires_on`、`source`），在上表加一行即可。别无其他登记动作。

## 2. 诊断时怎么用

1. 先按 [diagnosis-method.md](../diagnosis-method.md) 从本次 profile 算 `Signature`（按 `units` 归一化）；
2. 按 `scope`（模型 / 硬件 / 引擎 / 阶段 / 拓扑）挑一张形态接近的案例；
3. 对比**形态**，不比绝对毫秒；
4. 像 → 当先验写进 `analysis_summary` / `alternatives` 的证据；不像 → 写进 `Signature.signature_gap` 并适当降置信度；
5. 引用就写进 `Diagnosis.knowledge_refs`（可选字段，只在真有对照时写）——原始 prof 证据仍然放 `evidence` / `profile_refs`。

| 本次 signature | 卡里的形态 | 用法 |
|---|---|---|
| P，`QsaCubeAttention` 高、MRS/AGMM/CombineMix 高 | P 头部是 attention+通信融合 | 支持"先看 attention/通信"，不要先查大 GEMM |
| D，`MatMulV2` 500+ calls/step、20 µs/call | D 头部是小 GEMM+MoE | 支持"小 M / launch / 布局"，不要套大 GEMM roofline |
| P 的 Top-N 是 `MatMulV2`，不是 QSA | 与卡里 P 形态不一致 | 先查版本 / chunking / 模型变化，别硬套卡 |
| MBU > 100% 的 Grouped/MoE | 卡里标为无效 | 排除"带宽受限"结论 |
| `Free` 高，但落在请求间 | 卡里提示 Free 可能是请求节奏 | 不要提"填 Free" |

## 3. plan 时怎么用

案例卡不选候选，只给两样：**瓶颈类别**（P 是 attention/通信、D 是小 GEMM/MoE）和**排除规则**（P/D Top-N 不可互换、MBU>100% 不可用、Free 高未必是气泡）。

候选仍按 [plan-skill-library.md](../plan-skill-library.md) 的 `when` 选。例：D 的 `MatMulV2` 505 calls/step → 先看 `OPT-12`（Kernel 实现优化）/ `OPT-11`（算子融合/替换），不是 `OPT-15`（量化与数据布局）先上。

## 4. 别这么用

- 不把卡里的 45.23 ms/fw、505 calls/step 当本轮预期收益；
- 不跨模型 / 引擎 / 拓扑直接套；
- `expires_on` 过期后不再当默认事实（只作历史快照）；
- 不替代本次原始 profile 证据，也不绕过契约 `optimization` 边界。

一句话：案例卡是带 scope 的对照表 —— 先算自己的 signature，再问"这次形态像不像它"；像就作先验、不像就记 gap，选什么改仍听 skill 库和契约的。
