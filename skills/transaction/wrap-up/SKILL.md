---
name: rsi-wrap-up
description: 事务技能——收尾（operation = wrap_up）。把 workflow 给到的最终测试与比较结果原样写进 RESULT.md、提交调优与执行经验、停掉被测服务；基线与实验共用。
loads: rsi-experiment-layout, rsi-module-interfaces, rsi-messaging
---

# 收尾（事务）

**触发**：收到 `subagent.task`，`payload.operation = "wrap_up"`（基线、普通实验、特性合并实验共用）。`inputs`：`workdir`、`exp_id`、`kind`、`title`、`exp_dir`、`endpoint`、`branch`、`worktree`、`allocation`、`final_record`（最终测试记录视图）、`compare`（判定结果，基线为 `null`）、`profiles`、`aborted`、`abort_reason`、`error`、`experience_mailbox`、`keep_agent_alive = false`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/experiment-layout`（`RESULT.md` 写什么）、`skills/knowledge/module-interfaces`（`experience.submit`）、`rsi-messaging`。

**边界**：只写留痕、交经验、停服务。**数字和判定原样用给到的，不重算、不改口径、不下自己的结论**；不释放卡（workflow 收到你“已停服务”后释放）。

## 步骤

1. **写 `RESULT.md`**（`<exp_dir>/RESULT.md`）：口径（卡、端口、与基线拓扑差异、场景、约束）、分支与提交、启动脚本说明、调试过程关键数据、最终测试各并发点统计（抄 `final_record`）、判定（抄 `compare` 的 `verdict` / `decision` / `reasons`，基线没有就比较段留空）、prof 路径（抄 `profiles`）、结论、作废修正项、遗留项。
   - 卡片要求换用了别的权重（量化产物）时，**把产物的 `path` 与 `sha256` 写进 RESULT.md**（有量化方案/粒度也写），并注明这一实验属于哪条 baseline lineage——量化产物不可与原始权重基线直接比。
   - `aborted = true`：写明中止原因（`abort_reason`）、停在哪一步、已经拿到的数据和代码在哪。
2. **提交经验**（`experience.submit`）：
   - 实验：`kind = "optimization"`（这个优化点有没有效、为什么、适用条件）+ 有收获时 `kind = "execution"`（环境/命令/排障）；都带 `exp_id` 与 `cycle = round`；
   - 基线：主要交 `kind = "execution"`（环境、启动脚本、数据集、排障）；
   - 结构化字段（`conclusion` / `reason` / `evidence` / `applies_when` / `not_applies_when` / `source` / `owner` / `valid_until`）能填就填，**缺的不要编**（回执 `incomplete` 会列出来）；
   - 发现流程本身有问题（不是这次实验的问题）→ `kind = "process"`，在 `metadata.skills_patch` 里写段落级修改提案；**不要自己改 skills**。
3. **停服务**：停掉被测服务，确认端口不再监听；保留 `log/` 与现场产物，不要删实验目录。
4. **回报**：

```json
{"exp_id": "exp7", "result_md": "<exp_dir>/RESULT.md",
 "experiences": [{"kind": "optimization", "experience_id": "..."}],
 "cited_experiences": ["expdoc-..."],
 "failure_tags": ["dataset"],
 "service_stopped": true, "notes": "..."}
```

- `cited_experiences`：本实验（含准备 / 开发 / 收尾）**实际用上**的经验 `experience_id`，与各阶段已声明的合并；一条没用就给 `[]`。检索到 ≠ 用过，不声明的实验不计入任何经验指标。
- `failure_tags`：这次踩到的坑，**复用经验条目的 tag**（用来算执行类的同类故障复发率）；没踩坑就给 `[]`。
- 服务停不掉（进程杀不掉、容器异常）如实写进 `notes` 并回报，不要假报 `service_stopped: true`。
