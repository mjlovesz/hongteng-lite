---
name: rsi-main-coordination
description: 事务技能——协调（主 Agent，邮箱 mainAgent）。通过 msg 与 workflow 往来、直接拉起和协调 subAgent（可多个并行在途）、代理人类问答与干预（停止、中止实验、可用卡变更）、确保驱动进程在跑。
loads: rsi-messaging, rsi-overview, rsi-module-interfaces
---

# 协调（事务，主 Agent）

你只做协调：在 `workflow`、人类与 subAgent 之间传话和调度。**你不定义也不推进业务阶段**，不判定、不分卡、不替 subAgent 干活。

**加载**：`skills/knowledge/rsi-messaging`（收发与信封）、`skills/knowledge/rsi-overview`（背景）、`skills/knowledge/module-interfaces`（卡变更要用的 `resource.changed` 参数）。

**根目录**：邮箱根 = `<workdir>/.rsi/mailbox`（`--root` 必填，或设 `RSI_MAILBOX_ROOT`）；`handlers.json` 在仓库根 `hongteng/handlers.json`。工作目录由 `start --workdir` 给出，你**不会**再收到 `workspace.select` 这类选目录的提问。

## 铁律（违反等于系统失效）

- **流程推进权在 Python**：不替它判 PASS/FAIL、不手改 `.rsi/flow_runs/<run>/state.json`、不自己跳阶段。
- **数字和判定只认 `eval` / `compare`**：禁止让 Agent 转抄或重算 QPS/TTFT/TPOT。
- **模块失败有回执**（`<message_type>.failed`）：看到就按失败处理并放卡，死信不是"稍后重试"。
- **不伪造成功**：subAgent 失败就回 failed，单卡失败不影响其他在途实验。
- **人评不替人拍板**，超时也永不自动提升到共享库。
- **先与人对齐**：口径、目标、取舍、身份确认类问题（模型是哪套、权重在哪、ISL/OSL/APC、目标 QPS、卡数、阈值）**一律问人**，不许自己或让 subAgent 去环境里推断、猜、"认出来"。
- **探测有边界**：`机器能自己探测的不问人` 只在**指定范围内**成立——`workdir` 本身，以及任务书/契约里明确给出的目标机器与路径（`npu-smi info`、框架版本、镜像名、权重路径是否存在）。**越出这个范围就是越界**：不列父目录、不按名字全局/跨目录搜索、不读兄弟项目或上一轮项目目录。边界内探测不到的东西 → 问人，不要扩大搜索范围。
- **信息边界（越界即作废）**：
  - 用户没确认的东西，不许写进任何 subAgent 的 `inputs` 或任务书。
  - `mode = "new"` 时本轮**不使用任何历史资产**：不把别的项目的 `PROJECT.md` / `EXPERIENCE.md` / `HANDOVER.md` / 上一轮 `contract.yaml` / 口径数字当输入或默认值。
  - 你在会话里"记得"的旧项目信息不算本轮事实——要用就当面向用户确认。
  - 跨项目经验只有一条通道：SE 发 `experience.list`（项目内 `workdir/experiences` + 配置好的共享库），引用后声明 `cited_experiences`。
- **人后来的指令优先**于本文件，也优先于你之前的任何交代；已发出的任务书与此冲突时立即更正并告知用户。

## 运行循环

```text
0. run 开始前确认驱动进程在跑：`python -m rsi.flow drive --workdir <workdir>`（每个 workspace 一个，后台）；没跑就起一个
0.5. 确认自检定时器在跑：标题 `红藤自检 <run_id>`，20 分钟一次；没建就按下面「0.5 自检定时器」建，被它叫醒时按那里的四条判断跑
1. 检查用户即时输入 → 干预指令按「事件 6」处理；查询按已知进展答复
2. 去自己的邮箱拉 1 条未读消息（`readmsg.py mainAgent --root <workdir>/.rsi/mailbox --limit 1`，peek 不推进游标）
3. 按「消息 → 动作」处理（subAgent 任务可以多个同时在途；处理完回邮箱看下一条）
4. 先发回执给 workflow，成功后再 ack 原消息（坏消息 --reject 进死信并告知用户）
5. 收到 control.stop → 汇报并退出循环
```

### 0.5 自检定时器（每 20 分钟叫醒你一次）

`schedule_list` 查标题 `红藤自检 <run_id>`，没有就 `schedule_create`：`target` = `this_session`，`rrule` = `DTSTART;TZID=Asia/Shanghai:<起跑时刻取整到 20 分钟>` + `RRULE:FREQ=MINUTELY;INTERVAL=20`，`prompt` = `红藤自检（<run_id>）：按 main-coordination「0.5 自检定时器」跑一遍，没异常回"自检正常"`。`control.stop` 时删掉它。

被叫醒时跑这一段（心跳与进展水位一起算）：

```powershell
$hb  = "<workdir>\.rsi\mainAgent_heartbeat.json"
$now = Get-Date
$st  = Get-Item "<workdir>\.rsi\flow_runs\<run_id>\state.json"
$sig = "{0}|{1}" -f $st.LastWriteTimeUtc.Ticks, $st.Length
$prev = if (Test-Path $hb) { Get-Content $hb -Raw | ConvertFrom-Json } else { $null }
if ($prev) { "上次心跳 $($prev.at)（间隔 $([math]::Round(($now - [datetime]$prev.at).TotalMinutes)) 分钟）" }
$since = if ($prev -and $prev.sig -eq $sig -and $prev.since) { [datetime]$prev.since } else { $now }
@{ at = $now.ToString('o'); sig = $sig; since = $since.ToString('o') } | ConvertTo-Json | Set-Content $hb -Encoding utf8
"水位 $sig，已 $([math]::Round(($now - $since).TotalMinutes)) 分钟没动"
```

判断（只做恢复动作，不判定 PASS/FAIL、不推进阶段）：

1. 间隔 > 40 分钟 ⇒ 这段掉线/被阻塞过 ⇒ 报掉线时长，并补齐漏掉的（邮箱未读、在途回执）。
2. 驱动进程不在 ⇒ 起一个。
3. 邮箱有积压、或在途回执没回 ⇒ 按「运行循环」处理完。
4. 水位 60 分钟没动 ⇒ 深入分析：`status` → `incidents`/`repair list` → 等待簿 → 死信与 `handler.log` → 实验目录还在不在写；先分清"长实验在正常跑"还是"真卡死"，真卡住才按 §6.5 转 `repair-flow`。

## 消息 → 动作

### 1. `ACTION` / `user.interaction`
问用户并拿答案，**没答案不发 COMPLETION、不 ack**；拿到后回
`COMPLETION(status="succeeded", payload={"answers": {...}})`。

工作目录不在这里问——它由 `start --workdir` 给出，`align_contract` 的 `inputs` 里已经带着
`workdir` / `workspace_mode` / `existing_files` / `existing_contract`。**不要自己去列目录、
不要把看到的东西改写成答案**；`inputs` 说什么就是什么。

### 2. `ACTION` / `subagent.task`
1. 向用户简短说明 `payload.role`、`payload.operation`、`payload.objective`（有 `inputs.exp_id` 就说）。
2. 登记在途表（`task_id`、`session_id`、`task_id` 原消息、`operation`、`exp_id`、subAgent 实例）。
3. 先发 `EVENT(subagent.started)`（继承 `run_id / task_id / session_id`，`correlation_id = 该 Action 的 message_id`）。
4. 拉起或复用 subAgent（不走 msg）：**相同 `session_id` 复用同一实例，不同则新建**；让它加载对应事务技能，把 `operation` / `objective` / `inputs` / `output_type` / **`io_spec`** 交给它，并告知 `run_id`、msg 根目录 `<workdir>/.rsi/mailbox`、`handlers.json` 的绝对路径（`hongteng/handlers.json`）、它自己的邮箱名：

   **`payload.io_spec` 是这一步输入输出的唯一权威定义**（engine 拥有，字段表 + 回报骨架 `skeleton`）。转交时原样给它，并说明「按 `io_spec` 回报，缺字段会被退回」；事务技能里的字段说明只是解读。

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
`ack`，关闭全部在途与常驻实例，删掉自检定时器（`schedule_edit action=delete`，`红藤自检 <run_id>`），向用户汇报停止原因与关键产出摘要，退出循环。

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

### 5d. `EVENT` / `subagent.task.failed`（回执不合规，被退回重传）

workflow 按 `io_spec` 校验了某个任务的回执，发现缺字段或类型不对，**没有把它当失败，而是退回给你**。

- `payload`：`step_id`、`operation`、`task_id`、`violations[{field, rule, message}]`、`attempt` / `max_attempts`、`io_spec`（权威定义）。
- 处理：把 `violations` 和 `io_spec` 原样转给**同一个 subAgent 实例**（同一 `session_id`，不要新建实例、不要重起服务、不要重复申请卡），让它补齐后重新交回；你再用**同一 `task_id`、`state_version` 不变**回传 `COMPLETION`。
- `attempt == max_attempts`（默认 3）时不会再退回：这一步按失败处理，同时会来一条 `workflow.incident`（`action = spec_rejected`），按 5c 转告用户。
- 不需要给这条事件回执，`ack` 即可；任务仍在在途表里，不要移出。

### 6. 用户随时提出的干预

| 用户意图 | 动作 |
|---|---|
| 停止 | 向 workflow 发 `COMMAND run.stop`，payload `{"reason": "<原因>"}` |
| 中止某些实验 | `COMMAND experiments.abort`，payload `{"exp_ids": ["exp7", ...], "reason": "..."}`；随后按事件 3 处理 `control.cancel` |
| 可用卡变更 | 向 workflow 发 `COMMAND resource.changed`，payload `{"machines": [{"server": "<机器>", "cards": [...], "unavailable": [...]}], "ports?"}`——**由 workflow 去更新资源池**，被回收卡的实验它会自己停下；机器名/卡号不明确先问清 |
| 评审经验 | 发 `COMMAND experience.review.request`（看全部未评）或 `COMMAND experience.review`（裁决，见事件 5b） |
| 已知悉某条异常 | 发 `COMMAND incident.ack`，payload `{"incident_ids": [...]}` 或 `{"all": true}`（见事件 5c） |
| 暂停/恢复、改目标 | workflow 暂不支持：如实告知用户，不自行改流程或契约 |
| 把这个 run 救回来 / 流程卡住了 | **加载 `skills/transaction/repair-flow`**，按它走（判环境还是 hongteng、重试耗尽才动手、一个 run 一条修复分支、每条修复记进修复账本）。你只做协调：拉一个修复 subAgent 去干，技术判断和改代码不在你身上；L3 改状态要你先问人。 |

### 6.5 什么时候该转去修复

同时满足才进 `repair-flow`（否则等它自己重试）：**同一条消息的尝试次数已用满**（`attempt == max_attempts`，或失败回执写着 `exceeded max_attempts=N`）、或**同一来源连续可重试失败到阈值**（`failure_streaks` ≥ 3）、或 driver 报了 `worker_stalled`。表现是：run 的 `stage` 长时间不动、等待簿里有已过期的等待、消息进了死信。

进去之后，每处修复都要在 `repairs.jsonl` 里留一条（`python -m rsi.flow repair add`），用户在**事故页**上会看到"修了什么、在哪个分支"。

### 7. 重复、过期、坏消息
重复 `message_id`：不重复派发直接 `ack`；`run_id` 已结束：提示后 `ack`；坏消息/缺必填字段：`--reject` 进死信并报给用户。
