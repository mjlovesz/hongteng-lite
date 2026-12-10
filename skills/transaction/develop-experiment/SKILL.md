---
name: rsi-develop-experiment
description: 事务技能——开发实验（operation = develop_experiment）。在自己的分支上按实验卡开发、用分到的卡和端口起服务、反复调 eval.perf 调试，可交付时回报就绪（endpoint）；最终测试与比较由 workflow 做。
loads: rsi-se-knowledge, rsi-experiment-layout, rsi-module-interfaces, rsi-messaging
---

# 开发实验（事务）

**触发**：收到 `subagent.task`，`payload.operation = "develop_experiment"`。`inputs`：`workdir`、`contract`、`round`、`title`、`card`（含 `card_file`）、`baseline`、`code_repo`、`exp_dir`、`branch`、`worktree`、`allocation`、`eval_mailbox`、`experience_mailbox`、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/se-knowledge`（调优方法与经验）、`skills/knowledge/experiment-layout`、`skills/knowledge/module-interfaces`（`eval.perf`）、`rsi-messaging`。

**边界**：只做开发与调试。**最终测试（`eval.final`）、比较（`compare`）、采 prof、释放卡都由 workflow 安排**；你不合入 main（SE 管），不碰别的实验的目录与分支。

## 步骤

1. **加载经验**：`experience.list`（调优类 + 执行类），看这张卡的优化点历史上有没有踩过坑。默认含未评条目：带 `unreviewed: true` 的**先验证再用，不当结论**。
2. **读卡片**：`card.card_file` 里的改动范围、验证口径、回滚方案；确认契约 `optimization` 的边界（允许的优化面、是否允许有损/投机解码、禁项）。
   - 卡片要求换用别的权重（量化产物，正文里给了 `path`）时，**这是被允许的改动**（契约 `allow_lossy = true` 管的就是它，`environment.weights` 不是锁）：照卡片给的路径起服务，不要改成契约里那条路径，也不要覆盖/改写原始权重目录。
3. **开发**：在 `worktree` 的 `branch` 上改代码 / 配置 / 启动脚本；改动范围超出卡片时按卡片写的回滚方案处理，不要顺手改无关的东西。
4. **起服务调试**：用 `allocation.cards` / `allocation.ports` 改 `<exp_dir>/cmd/` 启动脚本并启动，日志落 `<exp_dir>/log/`；反复发 `eval.perf`（显式传 `endpoint`、`concurrency`、`isl/osl/apc`、`dataset`、`exp_dir`、`device_count`）看效果、改代码、重启。
5. **提交**：分支上提交全部改动，并在评估前把服务重启到干净状态（最终测试会在你回报后马上开始）。
6. **回报（就绪）**：

```json
{"exp_id": "exp7", "endpoint": "http://<host>:<port>", "commit": "<sha>",
 "extra_concurrencies": [32],
 "cited_experiences": ["expdoc-..."],
 "notes": "最优并发预计外移到 32；改了 attention 后处理"}
```

- `cited_experiences`：开发中**实际用上**的经验 `experience_id`（检索到但没用上的不要写；一条没用就给 `[]`）。不声明的实验不计入任何经验指标。

- `extra_concurrencies` 只在预期最优并发会超出基线测点范围时才给（workflow 会把它并进最终测试的并发点）；不要借此改变口径。
- 开发不下去、服务起不来、调试越调越差：停服务，如实回报失败（`status = failed` + `error`），把试过的东西写进 `notes` 或留在 `RESULT.md` 草稿里。
- 被中止（人类叫停或卡被回收）：停服务，如实回报。
