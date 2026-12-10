# 框架地图（修复时看的那张图）

修复一起卡死事故之前，先在这张图上确认"卡在哪一层、谁在等谁"。细节以仓库 `DESIGN.md` 为准（§24 状态机、§25 worker 与期限、§27 并行邮箱、§22 事故分级），这里只给修复用得上的部分。

## 1. 一句话

`workflow`（Python 状态机）独占流程推进；主 Agent 只做协调与人机中转；`SE` / `EXEC` / `EVAL_INIT` / `CODE_PULLER` 是 subAgent，按 `subagent.task` 干活并用 `COMPLETION` 回执；`eval` / `resource` / `compare` / `experience` 是独立 Python 模块，按邮箱里的 `COMMAND` 干活并用 `EVENT` 回执。**所有跨模块交互只走文件邮箱**，状态只由 `workflow` 写。

- run 的状态：`<workdir>/.rsi/flow_runs/<run_id>/state.json`
- 邮箱：`<workdir>/.rsi/mailbox/<角色>/`（`inbox.jsonl` / `read_cursor.json` / `attempts.json` / `dead_letter.jsonl` / `handler.log`）
- 修复账本：`<workdir>/.rsi/flow_runs/<run_id>/repairs.jsonl`
- 代码与配置在仓库：`src/rsi/`、`handlers.json`、`schemas/messages/*.json`

## 2. 组件职责（谁坏了找谁）

| 组件 | 文件 | 管 | 出问题时的典型症状 |
|---|---|---|---|
| 状态机壳 | `flow/engine.py` | 收消息、按等待认领、一步失败算谁失败、期限扫描、落盘幂等、发出 | 阶段不动、等待没人接、回执被拒 |
| run 阶段 | `flow/phases.py` | 8 个阶段 + 收场；基线结束、整轮结束、资源池、实验卡登记 | 卡在 `BASELINE` / `SE_REVIEW` / `STOPPING` |
| 实验步骤 | `flow/experiment.py` | 12 个步骤；失败/取消/中止/超时怎么收尾 | 某台实验的 `step` 不动、卡漏还 |
| 等待簿 | `flow/waits.py` | `state["waits"]`：谁在等、等到何时、回执谁接 | 有 `overdue` 的等待、迟到回执 |
| 定义校验 | `flow/steps.py` + `schemas/messages/*.json` | 每条消息的字段与条件规则、`reply_type` | 发出前报错（什么都不发）、回执不合规被退回 |
| 事故 | `flow/reporting.py` + `incident.py` | 三级分级、连续失败升级、落盘 `incidents.jsonl` | 页面事故页、`workflow.incident` |
| 命令 | `flow/commands.py` | 7 条 COMMAND（stop / abort / wake / incident.ack / 人评 …） | 指令没反应 |
| 外环 | `flow/outer_loop.py` | 经验治理与人评窗口（不阻塞内环） | 人评不弹、超时不落 |
| driver | `flow/driver.py` | 常驻：叫醒 workflow、巡视死信/坏状态、重拉死掉的 worker | run 静默不动、worker 死了没人管 |
| 模块 | `flow/eval.py` / `resource.py` / `compare.py` / `experience.py` | 测压/精度/prof、卡池、判定、经验 | 模块回执不来、模块报 `ModuleFailure` |
| 观察台 | `flow/ui/` | 只读投影（含事故页的修复记录） | 页面不刷新、字段不显示 |
| msg 核心 | `rsi/mailbox.py` / `handler_worker.py` / `post_send.py` | 邮箱、认领/锁、重试与死信、并行邮箱 | 消息重复、死信、worker 崩 |

## 3. 两张状态图

**run（`state["stage"]`）**

```text
SELECT_WORKDIR → ALIGN_CONTRACT → EVAL_INIT → BASELINE → PULL_CODE
   → SE_PLAN → EXPERIMENTS → SE_REVIEW → EXPERIMENTS …   （轮次循环）
任意阶段 → STOPPING（人停/达标/轮数用完/失败）→ STOPPED | FAILED
```

**实验（`state["experiments"][exp_id]["step"]`）**

```text
applying → (queued ⇄ polling)* → prepare → probe | develop → final → compare
   → prof_single → prof_multi → wrap_up → release → done
```

基线走 `probe`（探并发），其余走 `develop`；基线不经过 `compare`。每一步都接受失败 / 被取消 / 被中止 / 超时四类消息：服务已经起来的先 `wrap_up` 再还卡，没起来的直接 `release`。

**"state = 正在等的那条消息"**：进入状态时发出它要等的请求，回执来了由 `on_reply` 决定下一个状态。所以"卡住"永远是"某个状态在等一条不会来的消息"。

## 4. `state.json` 顶层键（修复最常看的）

| 键 | 含义 |
|---|---|
| `stage` / `status` | run 现在在哪；`status` 由阶段名推出（非收场/终点即 `ACTIVE`） |
| `state_version` | 消息关联用（在途 agent 的 `COMPLETION` 带着它）；**修复时默认不动** |
| `round` / `current_batch` | 第几轮 / 这一批实验卡 |
| `experiments` | 每台：`status` / `step` / `exp_dir` / `allocation` / `endpoint` / `final_record` / `verdict` / `decision` / `profiles` / `error` |
| `waits` | 在途等待簿（见 §5） |
| `main_exp` / `baseline` | 当前最优（champion）与基线记录 |
| `contract` / `contract_path` | 对齐后冻结的契约（每个 `submit/exec` 都校验） |
| `pool` | 卡池与占用（`resource` 模块的账，workflow 只读视图） |
| `incidents` / `incident_acks` / `failure_streaks` | 最近 200 条事故、已确认、连续失败计数 |
| `spec_version` | 这一 run 用的定义版本（`steps.py` 规范化 JSON 的 sha256 前 12 位） |
| `roles` | 本 run 各角色邮箱名（不硬编码） |
| `exp_counter` / `task_seq` / `module_seq` / `send_seq` | 编号用 |
| `end_status` / `stop_reason` | 收场结论与原因 |

## 5. 等待簿一条记录

```json
{"id": "<task_id 或 call_id>", "kind": "agent|module|human|outer",
 "owner": "run | exp:<id>", "step": "<发出时所在步骤>", "to": "<邮箱>",
 "message": "<message_id>", "message_type": "eval.final", "reply_type": "eval.result",
 "sent": 1765..., "deadline": 1765..., "attempts": 1, "max_attempts": 1,
 "state_version": 41, "gating": true, "outer": false, "bound": true,
 "on_reply": null, "late_replies": 0, "state": "pending"}
```

修复时关注：

- `bound = true` 的等待随状态取消（换状态就没它了）；`on_reply` 指定的是 run 级调用（卡池更新、评审包）；
- `gating = true` 的等待挡住收场（`STOPPING` 要等它）；
- `outer = true` 只是告知对方，不影响内环；
- 期限规则：串行邮箱按"排在它前面几条"给时间（`now + timeout × (排位+1)`，前面的回了会提前）；并行邮箱（`eval`）从发出算。

## 6. 事故三级与升级

| 级别 | 含义 | 谁判 |
|---|---|---|
| `fatal` | 依赖它的产物且无法替代（基线失败、无卡池、状态损坏、run 失败） | 中止相关范围、释放资源、等人决定 |
| `retryable` | 瞬时失败（超时、进程崩、锁争用） | 自动重试 + 退避，耗尽后按影响升级 |
| `bypass` | 产物可缺失/可替代（单实验失败、外环失败、指标没取到） | 记录并继续，但仍要告知用户 |

同一 `source` 连续 `bypass` 到阈值（默认 3）→ 升 `retryable`；一次成功清零（`failure_streaks`）。

**升级到"该修了"的三个信号**：同一条消息 `attempt` 用满；同源连续 retryable；`worker_stalled`（同一条消息被重拉 3 次仍处理不掉）。

## 7. 邮箱与 `handlers.json`

| 字段 | 含义 |
|---|---|
| `entrypoint` | `模块:函数`，worker 子进程按它 import |
| `mode` | `sync`（短耗时，状态流转/经验）/ `detached`（长耗时，压测/精度/prof） |
| `timeout` / `max_attempts` | 期限与重试次数；期限是 workflow 判"调用超时"的依据 |
| `parallel` | `true` = 一条消息一个进程（目前只有 `eval`）；`false` = 一个邮箱一次一个 worker、按序清队列 |

- 串行邮箱判"worker 活着"看 `<邮箱>/.handler.lock` 有没有人持；并行邮箱看每条消息的认领锁（`claims/<hash>.lock`）；
- 消息进死信前**先**给请求方发 `<message_type>.failed`；`ModuleFailure`（执行失败）与 `PermanentMessageError`（消息坏了）区别对待；
- 同一条消息最多被 driver 重拉 3 次，之后只报一次 `worker_stalled`。

## 8. driver 每轮（默认 5 秒）做什么

1. `workflow.wake`：`ACTIVE` / `STOPPING` 的 run 有未读、有到期等待（`reason=deadline`）、有人评窗口到期；
2. 转发 worker 顶层事故、报坏掉的 run、报死信（按 key 去重）；
3. 给"有信没人处理、最早那封放了 15 秒以上、没人持锁"的模块邮箱重拉 worker（同邮箱 60 秒冷却，同消息最多 3 次）。

**没有 driver，`eval` 这类 detached 模块的回执回来也不会唤醒流程——第一件事永远是确认 driver 在跑。**

## 9. 修复接口速查

```powershell
$py -m rsi.flow repair begin --workdir <wd> --run-id <run>            # 一次 run 一条分支 repair/<run_id>
$py -m rsi.flow repair add   --workdir <wd> --run-id <run> --symptom … --blame hongteng|env --level L1|L2|L3 …
$py -m rsi.flow repair list  --workdir <wd> --run-id <run> [--format json]
$py -m rsi.flow repair state get --path <a.b.0.c>
$py -m rsi.flow repair state set --set <path>=<json> --symptom … --blame … --reason …
```

账本一条记录（`repairs.jsonl`，只追加）：

```json
{"repair_id": "R1", "run_id": "...", "at": "...", "blame": "hongteng", "level": "L2",
 "status": "fixed", "symptom": "...", "where": {"stage": "...", "exp_id": "...", "step": "...",
 "message_type": "...", "call_id": "...", "incident_ids": ["..."]},
 "cause": "...", "action": "...", "verification": "...", "resumed": "...",
 "files": ["src/rsi/flow/phases.py"], "branch": "repair/<run_id>", "commit": "abc1234",
 "operator": "mainAgent", "state_changes": [...], "warnings": [...]}
```

观察台在**事故页**把它显示成「本 run 的修复记录」：表格（编号/时间/归责/手段/状态/现象/关联/分支·提交）+ 每条展开（根因/处置/验证/续跑/文件/状态改动）。

## 10. 只追加、不许改的东西

| 东西 | 谁写 | 修复时 |
|---|---|---|
| `state.json` | `workflow`（唯一写者） | 只能通过 `repair state set`，且 L3 要人批 |
| `incidents.jsonl` | `reporting` / worker / driver | 只读；不删不改 |
| `repairs.jsonl` | `repair add` / `repair state set` | 只追加 |
| `compare_results/*.json` | `compare` 模块 | 只读（判定口径不能改） |
| `RESULT.md` / 实验目录 | `EXEC` subAgent | 只读 |
| `contract.yaml` | `SE` 对齐后由 `workflow` 落盘 | 修流程 bug 时不改语义；要改走新契约 + 人批 |
| `handlers.json` | 人（代码级配置） | 可以改（比如把 `eval` 的 `parallel` / `timeout` 调回来），改完要提交 |
