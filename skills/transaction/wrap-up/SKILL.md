---
name: rsi-wrap-up
description: 事务技能——收尾（operation = wrap_up）。把 workflow 给到的最终测试与比较结果原样写进 RESULT.md、提交调优与执行经验、停掉被测服务；基线与实验共用。
loads: rsi-experiment-layout, rsi-module-interfaces, rsi-messaging
---

# 收尾（事务）

**触发**：收到 `subagent.task`，`payload.operation = "wrap_up"`（基线、普通实验、特性合并实验共用）。`inputs`：`workdir`、`exp_id`、`kind`、`title`、`exp_dir`、`endpoint`、`branch`、`worktree`、`allocation`、`final_record`（最终测试记录视图）、`compare`（判定结果，基线为 `null`）、`profiles`、`aborted`、`abort_reason`、`error`、`experience_mailbox`、`keep_agent_alive = false`。

**加载**：`skills/knowledge/experiment-layout`（`RESULT.md` 写什么）、`skills/knowledge/module-interfaces`（`experience.submit`）、`rsi-messaging`。

**边界**：只写留痕、交经验、停服务。**数字和判定原样用给到的，不重算、不改口径、不下自己的结论**；不释放卡（workflow 收到你“已停服务”后释放）。

## 步骤

1. **写 `RESULT.md`**（`<exp_dir>/RESULT.md`）：口径（卡、端口、与基线拓扑差异、场景、约束）、分支与提交、启动脚本说明、调试过程关键数据、最终测试各并发点统计（抄 `final_record`）、判定（抄 `compare` 的 `verdict` / `decision` / `reasons`，基线没有就比较段留空）、prof 路径（抄 `profiles`）、结论、作废修正项、遗留项。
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
