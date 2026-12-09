---
name: rsi-align-contract
description: 事务技能——立项对齐（operation = align_contract）。在指定边界内自行探测客观项，其余缺项与人类对齐，产出契约对象给 workflow 保存为 contract.yaml。禁止越出 workdir 与指定机器读任何目录或历史资产。
loads: rsi-se-knowledge, rsi-alignment-knowledge, rsi-messaging, rsi-overview
---

# 立项对齐（事务）

**触发**：收到 `subagent.task`，`payload.operation = "align_contract"`。`inputs`：`workdir`、`workspace_mode`（`existing` / `new`）、`existing_files`、`existing_contract`、`existing_contract_error`（`contract.yaml` 读不出来时的原因，正常为 `null`）、`contract_template`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

工作目录已经由 `start --workdir` 定好并扫描过，**你不会再被问目录**：`inputs` 里给什么就是什么，不要自己去 `ls`、不要改写。`existing_contract_error` 非空时，把"已有 `contract.yaml` 读不出来"这件事告诉人（经 `MainAgent`），不要猜内容。

**加载**：`skills/knowledge/alignment-knowledge`（问什么）、`skills/knowledge/se-knowledge`（SE 后面要用的东西）、`skills/knowledge/rsi-messaging`（信封与 ack）、`skills/knowledge/rsi-overview`（背景）。

**边界**：只对齐、产出契约；不做基线、不建目录、不碰资源池、不写 `contract.yaml`（由 workflow 校验后保存）。

## 铁律（动手前先读）

- **机器能自己探测的不问人——但探测有边界。** 边界 = `workdir` 本身 + 任务书/契约里**明确给出**的目标机器与路径。边界内可自己探测：卡数与显存（`npu-smi info`）、框架版本、镜像名、权重路径是否存在。**先在边界内探测，再把「探测结果 + 仍然缺的项」一次问人**，别拿能探测的东西去烦人。
- **越出边界就是越界（越界即作废）**：不列父目录、不按名字全局或跨目录搜索、不读兄弟项目或上一轮项目目录、不把他项目的 `PROJECT.md` / `EXPERIENCE.md` / `HANDOVER.md` / `contract.yaml` 当输入或参考默认值、不把上一轮的口径数字（ISL/OSL/APC/目标 QPS/卡数/阈值）搬进本轮。**边界内探测不到的东西就问人**（例：任务书只说"qwen5 35B"，边界内认不出是哪套权重 → 问人，不要去父目录搜出来）。
- **探测不替代人**：身份与口径类信息（模型是哪套、权重路径、ISL/OSL/APC、目标 QPS、卡数、阈值、允许动哪些面）必须由人确认；探测只用来减少问题数量和验证人的说法。探测与人说法冲突 → 摆出差异让人定，不自行采信。
- **来源可追溯**：写进契约的每个值都要能说出来源（人确认 / 边界内探测 / 模板默认），说不出来的值不写进契约，改成问题问人。
- 人后来给的指令优先于本文件，也优先于主 Agent 之前的任何交代。

## 步骤

1. **边界内探测（可先做，不越界）**：只在 `workdir` 与任务书给出的机器/路径上探测客观项（卡数、显存、框架版本、镜像名、权重路径是否存在）。
2. **一次问清**：对照 `contract_template` 与对齐知识，把仍然缺的项按 3 块（目标与口径、优化与精度边界、工程与环境入口）列出来，连同探测结果经 `MainAgent` 一次交给人。
   - `new`：从零开始，所有项都缺；`existing`：只问 `existing_files` / `existing_contract` 里没有的项和与现状不符的项（读 `workdir` 内的 `contract.yaml` 是允许的，那是本项目自己的东西）。
   - **人没回答前不要越界找答案。**
3. **成稿**：把对齐结果整理成契约对象（字段名以 `contract_template` 为准，别名不用管），包含 `environment.machines`（初始机器与卡）与 `execution.baseline_cards`（基线用几张卡）。在 `notes` 里标明哪些值是人确认的、哪些是探测得到的。
4. **回报**（不关闭实例）：

```json
{"contract": {"project": {...}, "environment": {...}, "engine": {...}, "scenario": {...},
              "constraints": {...}, "target": {...}, "optimization": {...}, "accuracy": {...},
              "evaluation": {...}, "execution": {...}, "notes": "..."}}
```

- 校验失败（workflow 会拒绝并说明缺哪个字段）→ 补齐后重传，不要猜；确实问不到的值不要编，写明缺项与原因回报失败。
