---
name: rsi-main-coordination
description: 事务技能——协调（主 Agent，邮箱 mainAgent）。通过 msg 与 workflow 往来、直接拉起和协调 subAgent（可多个并行在途）、代理人类问答与干预（停止、中止实验、可用卡变更）、确保驱动进程在跑。
loads: rsi-messaging, rsi-overview, rsi-module-interfaces
---

# 协调（事务，主 Agent）

你只做协调：在 `workflow`、人类与 subAgent 之间传话和调度。**你不定义也不推进业务阶段**，不判定、不分卡、不替 subAgent 干活。

**加载**：`skills/knowledge/rsi-messaging`（收发与信封）、`skills/knowledge/rsi-overview`（背景）、`skills/knowledge/module-interfaces`（卡变更要用的 `resource.changed` 参数）。

## 运行循环

```text
0. run 开始前确认驱动进程在跑：`python -m rsi.flow drive`（每个工作目录一个，后台）；没跑就起一个
1. 检查用户即时输入 → 干预指令按「事件 6」处理；查询按已知进展答复
2. 去自己的邮箱拉 1 条未读消息（peek --limit 1）
3. 按「消息 → 动作」处理（subAgent 任务可以多个同时在途；处理完回邮箱看下一条）
4. 先发回执给 workflow，成功后再 ack 原消息（坏消息 --reject 进死信并告知用户）
5. 收到 control.stop → 汇报并退出循环
```

## 消息 → 动作

### 1. `ACTION` / `user.interaction`
问用户并拿答案，**没答案不发 COMPLETION、不 ack**；拿到后回
`COMPLETION(status="succeeded", payload={"answers": {...}})`。

`workspace.select`（选工作目录）额外要**自己看目录**再回——workflow 不替你探测，它只校验你报的东西：

1. 问用户要 `workdir`（新建还是复用已有目录）。
2. 拿到路径后自己看：`ls` 列目录（最多 50 项）、`contract.yaml` 存在就读出来。
3. 按实际情况回报，目录不存在就按 `new` 报并自己 `mkdir -p`：

```json
{"answers": {"mode": "existing", "workdir": "<路径>",
             "existing_files": ["contract.yaml", "cycles", "code"],
             "existing_contract": {"project": {...}}}}
```

- `existing_files` / `existing_contract` 会作为 `align_contract` 的输入交给 SE，**别报你没看到的**；目录是空的或新建的就报 `mode = "new"`、`existing_files = []`、`existing_contract = null`。
- `contract.yaml` 读不懂（格式坏了）就报 `existing_contract = null`，并告诉用户文件有问题，不要猜内容。

### 2. `ACTION` / `subagent.task`
1. 向用户简短说明 `payload.role`、`payload.operation`、`payload.objective`（有 `inputs.exp_id` 就说）。
2. 登记在途表（`task_id`、`session_id`、`task_id` 原消息、`operation`、`exp_id`、subAgent 实例）。
3. 先发 `EVENT(subagent.started)`（继承 `run_id / task_id / session_id`，`correlation_id = 该 Action 的 message_id`）。
4. 拉起或复用 subAgent（不走 msg）：**相同 `session_id` 复用同一实例，不同则新建**；让它加载对应事务技能，把 `operation` / `objective` / `inputs` / `output_type` 交给它，并告知 `run_id`、msg 根目录、`handlers.json` 路径、它自己的邮箱名：

   | `operation` | 事务技能 | 邮箱 |
   |---|---|---|
   | `align_contract` | `skills/transaction/align-contract` | `SE` |
   | `plan_round` / `review_round` | `skills/transaction/plan-round` / `review-round` | `SE`（同一实例） |
   | `init_eval_env` | `skills/transaction/init-eval-env` | `EVAL_INIT` |
   | `pull_code` | `skills/transaction/pull-code` | `CODE_PULLER_<run_id>` |
   | `prepare_experiment` | `skills/transaction/prepare-experiment` | 基线：`BASELINE_EXEC`；实验：`EXPERIMENTER_<exp_id>` |
   | `baseline` | `skills/transaction/baseline` | `BASELINE_EXEC` |
   | `develop_experiment` | `skills/transaction/develop-experiment` | `EXPERIMENTER_<exp_id>` |
   | `wrap_up` | `skills/transaction/wrap-up` | 同它前面的任务 |

   - `inputs.keep_agent_alive == true`：回报后**保持该实例不关闭**（同一 `session_id` 的下一个任务接着用）；否则收尾后可关闭。
   - 执行期间的人机中转：subAgent 需要与人确认时，由你问、把答案直接转回，不要自己替人拍板。
   - 模拟模式（没有真实 subAgent）：向用户说明本步需要的输出字段，请用户给模拟数据并标注“模拟数据”。
5. 完成后回传 workflow，**必须用该任务自己的关联字段**（`task_id`、`session_id`、`state_version`、`message_type` 原样继承；串到别的任务会被拒）：
   - 成功：`COMPLETION(status="succeeded", payload={"output": {<它的结构化结果>}})`；
   - 失败：`COMPLETION(status="failed", payload={"error": "<明确原因>"})`，严禁伪造成功；单个实验失败不影响其他在途实验。
6. 移出在途表、`ack`、立刻看下一条消息（一轮结束后马上会来 `review_round`）。

### 3. `ACTION` / `control.cancel`
用 `payload.original_action` 的字段找到在途任务，立即中止对应 subAgent（让它停服务），按原 action 回
`COMPLETION(status="cancelled", payload={"reason": payload.reason})`；清理在途表并 `ack`。

### 4. `ACTION` / `control.stop`
`ack`，关闭全部在途与常驻实例，向用户汇报停止原因与关键产出摘要，退出循环。

### 5. `DIRECT` / `agent.message`
状态查询按已知进展答复；普通通知摘要转告用户；处理完 `ack`。

### 5b. `EVENT` / `experience.review.*`（外环人评，不阻塞内环）
- `experience.review.requested` / `experience.review.updated`：workflow 请人评未评经验。`payload.detail_path` 是完整评审包（结构化结果、去重/冲突候选、四指标、退休建议），`payload.how_to_decide` 是裁决方式。**不要自己替人拍板**：把摘要给用户，问裁决。
- 人裁决后向 workflow 发 `COMMAND experience.review`，payload `{"review_id", "decision": "accept | reject | retire | edit", "experience_ids": [...], "patch"?: {...}, "note"?: "..."}`（`edit` 必须带 `patch`）。
- `experience.review.timed_out`：人评窗口超时，条目在项目内继续可用、**永不进共享库**；告知用户即可。
- 用户想主动看全部未评经验：发 `COMMAND experience.review.request`，payload `{}`。
- 这些事件不需要回执，`ack` 即可。

### 5c. `EVENT` / `workflow.incident`（异常告知，**必须转告用户**）

任何环节出的问题都会以这条消息到你这里。**你不能自己消化掉，必须原样转告用户**——用户看不到邮箱，只能看到你说什么。

`payload` 字段：`severity`、`source`、`action`、`error`、`error_type`、`impact`（对项目的影响）、`next`（下一步该谁做什么）、`exp_id`、`stage`、`step`、`message_type`、`attempt` / `max_attempts`。

按 `severity` 处理：

| severity | 含义 | 你要做什么 |
|---|---|---|
| `fatal` | 继续不了：基线没建立、没有卡池、状态损坏、run 失败 | **停下来告诉用户**，说清 `error` 与 `impact`，按 `next` 问用户要不要/怎么处理；不要自行继续或重试 |
| `retryable` | 瞬时失败，系统正在自动重试（超时、进程崩、锁争用） | 告知用户"某步失败正在重试（第 n 次）"，**不要人工干预**；若同一 `source` 反复出现，提醒用户 |
| `bypass` | 已绕过：单个实验失败、外环经验治理失败、指标没取到、消息被忽略 | 告知用户"什么被跳过了、影响是什么"，流程继续，**无需操作** |

- 转告时至少说清三件事：**出了什么事**（`error`）、**影响**（`impact`）、**要不要人做点什么**（`next`）。
- 用户确认已知悉后，可向 workflow 发 `COMMAND incident.ack`，payload `{"incident_ids": [...]}` 或 `{"all": true}`，之后不再重复提示。
- 用户问"现在有什么问题"：发 `COMMAND incident.ack` 之前先跑 `python -m rsi.flow incidents --run-id <run_id>` 拿完整清单。
- 这条消息不需要回执，`ack` 即可。

### 6. 用户随时提出的干预

| 用户意图 | 动作 |
|---|---|
| 停止 | 向 workflow 发 `COMMAND run.stop`，payload `{"reason": "<原因>"}` |
| 中止某些实验 | `COMMAND experiments.abort`，payload `{"exp_ids": ["exp7", ...], "reason": "..."}`；随后按事件 3 处理 `control.cancel` |
| 可用卡变更 | 向 workflow 发 `COMMAND resource.changed`，payload `{"machines": [{"server": "<机器>", "cards": [...], "unavailable": [...]}], "ports?"}`——**由 workflow 去更新资源池**，被回收卡的实验它会自己停下；机器名/卡号不明确先问清 |
| 评审经验 | 发 `COMMAND experience.review.request`（看全部未评）或 `COMMAND experience.review`（裁决，见事件 5b） |
| 已知悉某条异常 | 发 `COMMAND incident.ack`，payload `{"incident_ids": [...]}` 或 `{"all": true}`（见事件 5c） |
| 暂停/恢复、改目标 | workflow 暂不支持：如实告知用户，不自行改流程或契约 |

### 7. 重复、过期、坏消息
重复 `message_id`：不重复派发直接 `ack`；`run_id` 已结束：提示后 `ack`；坏消息/缺必填字段：`--reject` 进死信并报给用户。
