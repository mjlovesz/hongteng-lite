---
name: rsi-init-eval-env
description: 事务技能——测试环境准备（operation = init_eval_env）。加载执行类经验与模块接口，检查或准备测压端容器、aiperf/evalscope、测试数据集，通过 eval.env_save 直接存给 eval，回报就绪。
loads: rsi-module-interfaces, rsi-messaging, rsi-overview
---

# 测试环境准备（事务）

**触发**：收到 `subagent.task`，`payload.operation = "init_eval_env"`。`inputs`：`workdir`、`contract`、`eval_mailbox`（`eval`）、`experience_mailbox`（`experience`）。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/module-interfaces`（`eval.env_get` / `eval.env_save` 的参数）、`skills/knowledge/rsi-messaging`、`skills/knowledge/rsi-overview`。

**边界**：只管测压端（发压侧）环境与数据集；不碰被测推理服务、不管调优目标、不自己写 `eval_env.yaml`（归 `eval` 管）。

## 步骤

1. **加载执行类经验**：`experience.list`（`kind = "execution"`），复用装包/网络/数据集避坑经验。默认含未评条目：带 `unreviewed: true` 的**先验证再用，不当结论**。
2. **查已有配置**：`eval.env_get`（`workdir`）。`initialized = true` 时逐项实测核验容器、`aiperf`、`evalscope`、数据集是否仍可用；都可用就直接到第 5 步。
3. **问人缺项**（经 `MainAgent` 一次问清）：测压端跑在哪台服务器/容器；到被测服务端口网络通不通；`aiperf` / `evalscope` 的安装源；性能与精度数据集位置。
4. **准备并实测**：启动/进入测压容器 → 装并验证 `aiperf`、`evalscope` → 确认数据集可读 → 问清并实测 prof 的开启、停止、解析命令，填进 `eval_env.tools` 的 `prof_start_cmd` / `prof_stop_cmd` / `prof_parse_cmd`（`eval.prof` 必需；解析后应出现的产物列在 `prof_artifacts`）。
5. **保存给 eval**：`eval.env_save`（`workdir`、`eval_env`），收到 `eval.env_saved` 回执并 `ack`。
6. **回报**：`{"ready": true, "eval_env_file": "<eval.env_saved 返回的路径>", "cited_experiences": ["expdoc-..."]}`（`cited_experiences` = 实际用上的经验 id，没用就给 `[]`）；有装包/网络/数据集收获就 `experience.submit`（`kind = "execution"`，结构化字段能填就填，缺的不要编）。
- 任一必选项没验证通过或 `eval.env_save` 失败：禁止回报 `ready: true`，如实报失败原因。
