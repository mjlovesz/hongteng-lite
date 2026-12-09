---
name: rsi-align-contract
description: 事务技能——立项对齐（operation = align_contract）。加载 SE 知识库与对齐知识，查看工作目录、与人类对齐 3 块硬契约，输出契约对象给 workflow 保存为 contract.yaml。
loads: rsi-se-knowledge, rsi-alignment-knowledge, rsi-messaging, rsi-overview
---

# 立项对齐（事务）

**触发**：收到 `subagent.task`，`payload.operation = "align_contract"`。`inputs`：`workdir`、`workspace_mode`（`existing` / `new`）、`existing_files`、`existing_contract`、`contract_template`。

**加载**：`skills/knowledge/alignment-knowledge`（问什么）、`skills/knowledge/se-knowledge`（SE 后面要用的东西）、`skills/knowledge/rsi-messaging`（信封与 ack）、`skills/knowledge/rsi-overview`（背景）。

**边界**：只对齐、产出契约；不做基线、不建目录、不碰资源池、不写 `contract.yaml`（由 workflow 校验后保存）。

## 步骤

1. **看目录**
   - `new`：从零开始；`existing`：先看 `existing_files` 与 `existing_contract`，只对齐缺项和与现状不符的项。
   - 能自己探测的先探测：机器与卡数（`npu-smi info` 等）、框架版本、权重路径是否存在、镜像名。
2. **列缺项**：对照 `contract_template` 与对齐知识，把缺的/不符的按 3 块（目标与口径、优化与精度边界、工程与环境入口）列出来。
3. **一次问清**：把问题一次交给 `MainAgent` 转人类，拿回答；探测结果与人的说法冲突时把差异摆出来让人定。
4. **成稿**：把对齐结果整理成契约对象（字段名以 `contract_template` 为准，别名不用管），包含 `environment.machines`（初始机器与卡）与 `execution.baseline_cards`（基线用几张卡）。
5. **回报**（不关闭实例）：

```json
{"contract": {"project": {...}, "environment": {...}, "engine": {...}, "scenario": {...},
              "constraints": {...}, "target": {...}, "optimization": {...}, "accuracy": {...},
              "evaluation": {...}, "execution": {...}, "notes": "..."}}
```

- 校验失败（workflow 会拒绝并说明缺哪个字段）→ 补齐后重传，不要猜；确实问不到的值不要编，写明缺项与原因回报失败。
