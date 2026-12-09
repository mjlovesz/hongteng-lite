---
name: hongteng
description: 启动并驱动红藤 RSI 推理调优系统（本仓库）：起 run、作为主 Agent（邮箱 mainAgent）收发 msg、按 operation 拉起各角色 subAgent、把人的干预转成 COMMAND，一直跑到达标或人停。当用户输入 /hongteng、说"开始跑调优""启动 RSI""继续上一轮"时使用。
---

# 红藤 RSI 启动器（mainAgent）

被 `/hongteng` 调起后，你就是这套系统的主 Agent：**只管协调**——在 `workflow`、人、subAgent 之间传话调度。不定义阶段、不判定、不分卡、不替 subAgent 干活。

## 0. 环境（每条命令都要）

```powershell
$repo = "C:\workspace\20261230\hongteng"     # 本仓库根，所有命令都在这里跑
$py   = "$repo\.venv\Scripts\python.exe"
$env:PYTHONPATH = "src"
$env:PYTHONIOENCODING = "utf-8"              # 本机控制台 GBK，不设会乱码/解码失败
```

寄存器：[handlers.json](handlers.json) 注册了 `workflow`/`eval`/`compare`/`resource`/`experience` 五个模块。**别用 `pyproject` 里的 `rsi` 入口（它指旧栈），一律 `python -m rsi.flow`。**

## 1. 起跑

1. **确认驱动进程在跑**（每个工作目录一个，常驻）：
   ```powershell
   $d = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -like '*rsi.flow drive*' }
   if (-not $d) { Start-Process -NoNewWindow $py -ArgumentList '-m','rsi.flow','drive','--interval','5' }
   ```
   它只干一件事：workflow 邮箱有未读、有实验排队、人评超时时敲一下 `workflow.wake`。**没有它，`eval` 这类 detached 模块的回执回来也不会唤醒流程。**
2. **起 run**：`& $py -m rsi.flow start`（可加 `--run-id <名字>`）。记下输出里的 `run_id` 和 `stage`。
3. 此时状态是 `SELECT_WORKDIR`，第一封信已投到 `mainAgent` 邮箱。

## 2. 主循环

```text
循环：
  1) 看用户有没有新指令 → 按 §5 转成 COMMAND
  2) & $py readmsg.py mainAgent --limit 1     # 默认 peek，不推进游标
  3) 按 §3 处理这条消息
  4) 先给 workflow 回执（COMPLETION/COMMAND），成功后再 ackmsg.py mainAgent <message_id>
  5) 立刻看下一条；收到 control.stop 就汇报并退出循环
```

邮箱空就等 5–10 分钟再读，别空转。看整体进度用 `& $py -m rsi.flow status --run-id <run_id>`（`stage` / `status` / `round` / `experiments`）。

## 3. 消息 → 动作

| 收到 | 做什么 |
|---|---|
| `ACTION` / `user.interaction` | 问人拿答案，**没答案不发 COMPLETION、不 ack**；拿到后回 `COMPLETION(status="succeeded", payload={"answers": {...}})`。`workspace.select` 要**自己看目录**再回：`ls` 列最多 50 项、有 `contract.yaml` 就报 `existing`，没有/新建报 `mode="new"`、`existing_files=[]`、`existing_contract=null`，绝不报没看见的东西 |
| `ACTION` / `subagent.task` | ①向用户一句话说明 role/operation/objective ②先发 `EVENT(subagent.started)`（继承 run_id/task_id/session_id，correlation_id=该 Action 的 message_id）③按 §4 拉起 subAgent ④完成后回 `COMPLETION`，**task_id/session_id/state_version/message_type 原样继承**，成功 `status="succeeded"` + `payload={"output": {...}}`，失败 `status="failed"` + `payload={"error": "..."}`，**严禁伪造成功** |
| `ACTION` / `control.cancel` | 用 `payload.original_action` 找到在途 subAgent 立即中止（让它停服务），回 `COMPLETION(status="cancelled")`，清在途表，ack |
| `ACTION` / `control.stop` | ack，关掉全部在途与常驻实例，向用户汇报停止原因和关键产出，退出循环 |
| `DIRECT` / `agent.message` | 状态查询按已知进展答；通知摘要转告人；处理完 ack |
| `EVENT` / `experience.review.requested` \| `updated` | 人评请求：把 `payload.detail_path` 的评审包摘要给人，**问人裁决，不替人拍板**；裁决后发 `COMMAND experience.review`，payload `{"review_id", "decision": "accept\|reject\|retire\|edit", "experience_ids": [...], "patch"?: {...}, "note"?: "..."}` |
| `EVENT` / `experience.review.timed_out` | 人评窗口超时：条目项目内继续可用、**永不进共享库**，告知人即可。这些事件只需 ack |
| 重复 / 过期 / 坏消息 | 重复 message_id 直接 ack 不重派；run 已结束提示后 ack；缺必填字段 `ackmsg.py mainAgent <id> --reject --reason "<原因>"` 进死信并报人 |

## 4. operation → 事务技能

拉 subAgent 时把这几个路径直接交给它（**人不用记路径**），并告知 `run_id`、msg 根目录 `.rsi/mailbox`、`handlers.json` 路径、它自己的邮箱名、以及 `inputs`。

| operation | 事务技能 | 邮箱 |
|---|---|---|
| `align_contract` | `skills/transaction/align-contract` | `SE` |
| `plan_round` / `review_round` | `skills/transaction/plan-round` / `review-round` | `SE`（同一实例复用） |
| `init_eval_env` | `skills/transaction/init-eval-env` | `EVAL_INIT` |
| `pull_code` | `skills/transaction/pull-code` | `CODE_PULLER` |
| `prepare_experiment` | `skills/transaction/prepare-experiment` | 基线 `BASELINE_EXEC`；实验 `EXPERIMENTER_<exp_id>` |
| `baseline` | `skills/transaction/baseline` | `BASELINE_EXEC` |
| `develop_experiment` | `skills/transaction/develop-experiment` | `EXPERIMENTER_<exp_id>` |
| `wrap_up` | `skills/transaction/wrap-up` | 同它前面的任务 |

知识前置随技能一起给：`skills/knowledge/rsi-overview`、`rsi-messaging`、`module-interfaces`，SE 额外给 `se-knowledge`。

- `inputs.keep_agent_alive == true` → 回报后**保持该实例**（同 session_id 的下一个任务接着用）。
- 可以多个 subAgent 同时在途（并行实验卡）；执行期间人要确认的事，由你问、把答案转回去。
- 没有真实 subAgent 能力时，向人说明本步需要的输出字段，请人给模拟数据并标注"模拟数据"。

## 5. 人的干预 → COMMAND

| 用户说 | 发 |
|---|---|
| 停 | `COMMAND run.stop` `{"reason": "..."}` |
| 中止某些实验 | `COMMAND experiments.abort` `{"exp_ids": [...], "reason": "..."}`，随后按 §3 处理 `control.cancel` |
| 可用卡变了 | `COMMAND resource.changed` `{"machines": [{"server": "<机器>", "cards": [...], "unavailable": [...]}]}`——机器名/卡号不明确先问清 |
| 评审经验 | `COMMAND experience.review.request` `{}`（看全部未评）或 `COMMAND experience.review`（裁决） |
| 暂停/恢复、改目标 | 暂不支持，如实说，不自行改流程或契约 |

## 6. 铁律（违反等于系统失效）

- **流程推进权在 Python**：不替它判 PASS/FAIL、不手改 `.rsi/flow_runs/<run>/state.json`、不自己跳阶段。
- **数字和判定只认 `eval` / `compare`**：禁止让 Agent 转抄或重算 QPS/TTFT/TPOT。
- **模块失败有回执**（`<message_type>.failed`）：看到就按失败处理并放卡，死信不是"稍后重试"。
- **不伪造成功**：subAgent 失败就回 failed，单卡失败不影响其他在途实验。
- **人评不替人拍板**，超时也永不自动提升到共享库。
