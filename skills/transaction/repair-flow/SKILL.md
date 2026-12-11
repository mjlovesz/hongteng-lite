---
name: rsi-repair-flow
description: 事务技能——流程卡住、超时或报错之后的修复。先判「环境问题还是 hongteng 代码问题」，只在重试真的耗尽之后动手；一次 run 一条修复分支（repair/<run_id>），每处修复记进修复账本，事故页上显示「修了什么、在哪个分支」。适用于主 Agent 收到卡死/重试耗尽/死信/worker_stalled 之后，以及人直接要求「把这个 run 救回来」。
loads: rsi-messaging, rsi-overview, rsi-module-interfaces
---

# 修复（事务）

**你不是来"重启一下看看"的。** 你是来把"流程为什么停在原地"定位清楚、判清是谁的问题、用最小的手段让它继续跑，并留下能被人复核的记录。

**框架细节读**：[references/framework-map.md](references/framework-map.md)（状态机、等待簿、事故分级、邮箱与 driver 的职责、关键文件）。下面只写动作与判断。

## 0. 什么时候进来（缺一条都不进）

同时满足才动手：

1. **已经重试耗尽**：`incidents.jsonl` 里同一条消息的 `attempt` 用满 `max_attempts`（失败回执写着 `exceeded max_attempts=N: ...`），或同一 `source` 连续 `retryable` 到阈值（默认 3，`failure_streaks`）；
2. **流程真的不动了**：run 停在某阶段且 `waits` 里有 `overdue` 的等待、消息进死信没人处理、driver 巡视报 `worker_stalled`、或 `stage` 打到 `STOPPING` 之后收不干净。

反面（不进，等它自己走）：一次失败还能重试、事故级别是 `retryable` 且没耗尽、`bypass` 级被跳过的产物（prof 失败不参与判定，不算卡死）。

> 一次失败→重试→还在失败，才是修复窗口。**重试没耗完就去改代码，等于把系统的自动重试废掉，还会掩盖真问题。**

## 1. 第一步永远是判责：环境问题，还是 hongteng 的问题

**只有 hongteng 的问题才改代码。环境问题记一笔就算完，不修。**

| 现象（`incidents` 的 `error` / `error_type`、`handler.log`） | 归谁 | 依据 |
|---|---|---|
| 卡被别人占了、端口冲突、机器掉线、SSH/网络断、镜像/驱动/CANN/权重路径不对、数据集缺、`aiperf`/`evalscope` 没装、被 OOM killer 杀掉、别人任务把卡打热 | **env** | 换一台/重装/等人腾卡就能好；改我们的代码没有意义 |
| 状态机报 `IllegalMessage` / `IllegalTransition`；回执字段与定义不一致；`reply_type` 配错；期限/排位算错；邮箱认领、重拉、并发处理错；模块 handler 自己的 bug（`KeyError` / `TypeError` / 空指针）；`steps.py` 的定义与模块实际回执不一致 | **hongteng** | 同一现场稳定复现，且与我们自己的代码路径有关 |
| 分不清 | **先取证再问人** | 看"换环境会不会好"：同一步在正常卡上重跑一次能过 → 更像 env；同样的代码错误每次都一样 → more like hongteng |

**判责要落到证据上**（写进记录，别只写结论）：

- `python -m rsi.flow incidents --workdir <wd> --run-id <run> --all`：那条事故的 `error_type` / `attempt` / `message_type` / `step`；
- 那个邮箱的 `dead_letter.jsonl` + `attempts.json`（消息本身坏 vs 执行失败）；
- 对应角色的 `handler.log` 尾部（真实堆栈，`incidents` 可能只有一句话）；
- `state.json` 里那一步的 `step` / `error` / `profiles`；
- driver 是否在跑、那个邮箱现在有没有人持锁（见 §2）。

**归 `env` 时**：`repair add --blame env --status skipped`，把"为什么是环境、证据是什么、需要人做什么"写清楚，转告用户。**不要为了让流程动起来去改代码或改状态。**

## 2. 定位：卡在谁身上

三问，按顺序答：

1. **run 在等谁？** `python -m rsi.flow repair state get --path waits`（或看事故页的「等待簿」）：每条的 `owner`（run 还是某个实验）、`message_type`、`to`、`deadline`、`attempts`。
2. **那条消息在哪？** 去 `mailbox/<role>/inbox.jsonl` 按 `message_type` / `call_id` 找；不在了就查 `dead_letter.jsonl`（说明已经被判死）。
3. **那个邮箱有人干活吗？** 串行邮箱看 `.handler.lock` 有没有人持；并行邮箱（`eval`）看消息自己的认领锁。driver 每 5 秒巡视一次，会给"有信没人处理"的邮箱重拉 worker。

配套命令：

```powershell
$repo = if ($env:RSI_REPO) { $env:RSI_REPO } else { (Get-Location).Path }   # 仓库根：cd 到仓库根就有；换机器用 RSI_REPO
if (-not (Test-Path "$repo\handlers.json")) { throw "当前目录不是 hongteng 仓库根（没有 handlers.json）：cd 到仓库根，或设 `$env:RSI_REPO" }
$py = "$repo\.venv\Scripts\python.exe"; if (-not (Test-Path $py)) { $py = "python" }
$env:PYTHONPATH = "src"; $env:PYTHONIOENCODING = "utf-8"

& $py -m rsi.flow status    --workdir <wd> --run-id <run>      # stage / state_version / 未处理事故
& $py -m rsi.flow incidents --workdir <wd> --run-id <run> --all
& $py -m rsi.flow repair list --workdir <wd> --run-id <run>    # 这个 run 已经修过什么、在哪个分支
```

## 3. 修复手段：按 L1 → L2 → L3 顺序试，能停在前一级就别往下走

### L1 运维（不动代码、不动状态）

- **driver 不在**：起一个（每个 workspace 一个，常驻）：
  `Start-Process -NoNewWindow $py -ArgumentList '-m','rsi.flow','drive','--workdir','<wd>','--interval','5'`
- **worker 死了/没人处理**：等 driver 巡视重拉（新 worker 会接着处理队列）；同一邮箱 60 秒内不会重复拉，同一条消息最多拉 3 次。
- **重发**：按**同一 `call_id`**（模块调用）或**同一 `task_id` + 不变 `state_version`**（agent 任务）重发，`message_id` 必须换新的（邮箱按 id 去重）。
  - 只有**幂等**的步骤可以重发。会起服务、建目录、申请卡的 agent 任务默认不重发（`resend_on_timeout = false`），重发等于让它干两遍。
- **死信**：先看它是"消息坏了"（`PermanentMessageError`，重发没用）还是"执行失败了"（`ModuleFailure`，修好环境/代码后按原 `call_id` 重发）。

### L2 代码（要分支，这是本技能的主场）

1. **拿分支**（一次 run 只做一次，后面所有修复都在这一条上）：
   `& $py -m rsi.flow repair begin --workdir <wd> --run-id <run>` → 打印 `repair/<run_id>`；
2. 改 `src/rsi/flow/*`（或 `src/rsi/*` 的 msg 核心），**改最小面**：一处修复一处根因；
3. **补测试**：`tests/test_*.py` 里加一条能复现这次卡死的用例（状态机/等待簿/回执类型这类问题必须有）；
4. 跑相关测试 + 全量：`& $py -m unittest discover -s tests -q`（已有 2 条 `test_mailbox` 用例在本机是既存失败，与修复无关，别当成你改坏了）；
5. `git add` + `git commit`（信息写清"修了什么、为什么"，与 `repair add` 的 `action` 对齐）；
6. **重启 driver**：driver 是常驻进程，代码改了必须重启它；worker 是一次性进程，会自动用新代码；
7. **叫醒 workflow** 让卡住的 run 继续（`workflow.wake` 由 driver 巡视发出；重启 driver 后会自己叫）。

### L3 状态（只能走接口，禁止手改 `state.json`）

接口：`python -m rsi.flow repair state get|set ...`。它做三件事：工作流正在处理消息时**拒写**（加 `--force` 才闯）、改完核对确实变了、把改前/改后写进修复账本。

```powershell
& $py -m rsi.flow repair state get --workdir <wd> --run-id <run> --path experiments.exp3.step
& $py -m rsi.flow repair state set --workdir <wd> --run-id <run> `
    --set experiments.exp3.step=prof_single --set stage=SE_REVIEW `
    --symptom "compare 回执到不了，实验永远停在 compare" `
    --blame hongteng --reason "回执类型配错，已按 L2 修好；这条实验的 compare 结果已在 compare_results 里"
```

- **什么时候才配用**：L1/L2 都做完了、run 仍停在一个**已经无法自然推进**的状态（等待簿里挂着一条永远等不到的回执、实验卡在一步而它的产物其实已经落盘）。
- **默认不动 `state_version`**：在途 agent 任务的 `COMPLETION` 带着它，改了会被判 `stale`，等于把在途任务全废掉。只有在"故意放弃在途任务"时才加 `--bump-state-version`。
- 改完看等待簿：被留在旧状态上的等待可能再没人接（接口会在 `warnings` 里提醒）。
- **L3 必须人批**：把"要改哪个字段、改前、改后、为什么"告诉用户，得到同意再改。**不要用 `state set` 把失败改成成功**——那是伪造结论，比卡住更严重。

### 都救不活 → 重开 run（允许，且要写清楚）

`python -m rsi.flow start --workdir <wd> --run-id <新的>`。重开前确认保留：`contract.yaml`（SE 只对齐缺项）、已完成的实验目录（`exp*/`）、`compare_results/`、`experiences/`。重开不是修复，是止损；记录里写 `--status escalated`，由人定。

## 4. 判断"真的修好了"（这是目标，不是改完代码就结束）

三条都要满足才算修好，然后把记录从 `fixed` 推到 `verified`：

1. **那个等待消失**：`waits` 里不再有待它的那条；
2. **阶段真的动了**：`status` 的 `stage` 变了，或 `state_version` 在涨（说明 handler 在处理消息）；
3. **后续步骤出产物**：下一个步骤该有的东西有了（基线出 `final_record`、实验出 `compare`、进 `SE_REVIEW` 出 `analysis_report`）。

只看"进程起来了"不算修好；只看"消息不报错了"也不算——**流程往前走才算**。

## 5. 记账（页面显示的**唯一**来源）

一处修复一条记录，一次 run 可以有 N 条，**都在同一分支**上：

```powershell
& $py -m rsi.flow repair add --workdir <wd> --run-id <run> `
    --symptom "基线采 prof 后 run 卡在 BASELINE 不动" `
    --blame hongteng --level L2 --status fixed `
    --stage BASELINE --message-type eval.prof --incident-id inc-xxxx `
    --cause "worker 最后一次尝试失败后消息留在队列头，回执永远不来（§25 现象）" `
    --action "handler_worker 在最后一次尝试时当场回执并进死信；补 test_post_send 用例" `
    --verification "unittest tests.test_post_send 全绿；重启 driver 后 run 从 BASELINE 走到 PULL_CODE" `
    --resumed "重启 driver，巡视重拉 worker 后基线收尾完成" `
    --file src/rsi/handler_worker.py
```

必写四个字段（会被页面直接显示，也是别人复核的依据）：

- `--symptom`：人话现象（"什么卡住了"），不是错误码；
- `--cause`：根因判断 + 证据指向（哪一行日志/哪个字段错了）；
- `--action`：实际做了什么（改了哪个文件、哪一条逻辑）；
- `--verification` + `--resumed`：怎么验的、流程怎么续上的。

记录要点：

- `--blame env --status skipped` 表示"判过、不是我们的问题、不修"，页面会显示"判为环境问题不修 N 条"——**别不记**，用户最想知道的就是"为什么这个 run 卡了但我们没动代码"；
- `--level`：`L1` 运维、`L2` 代码、`L3` 状态；
- 分支与提交默认取当前 git 分支和 HEAD，不在修复分支时 `add` 会给你一条 `warnings`；
- `state set` 会**自动**写一条 L3 记录（含改前/改后），不用手记；
- 状态生命周期：`open`（已定位、正在修）→ `fixed`（改完、流程继续）→ `verified`（后续步骤/测试确认）；要人决定时 `escalated`。

## 6. 页面上会显示什么（用户就在这里看）

**事故页**（`incidents`）底部「本 run 的修复记录」：编号、时间、归责、手段、状态、现象、关联、**分支 / 提交**；每条展开是根因、处置、验证、流程怎么续上的、改动文件、状态改动（改前→改后）。顶部事故摘要里也会写"已记 N 条修复"。

所以：`symptom` 写人话、`branch`/`commit` 必须真实、`action` 写清楚改了哪个文件。

## 7. 铁律（违反等于把系统改坏）

- **不改判定器**：`compare.py` / `judge.py` 的门槛与算法、契约里的 `evaluation` 段、任何 gate——这些定义"算不算数"。修流程 bug 不许顺手改它们；要改必须开新契约并人批。
- **不改契约语义**：SLA、场景口径、精度门槛、预算。契约变了就不是同一个 run 了。
- **不改历史证据**：`incidents.jsonl`、`compare_results/`、`RESULT.md`、`repairs.jsonl` 都只追加，不修改、不删除。
- **不伪造成功**：修不了就 `escalated` 或重开 run；把 FAIL 改成 PASS 比卡死严重得多。
- **一处根因一处改动**：顺手重构另开记录、另开提交；不要把三个不相关的修复塞进一个 commit。
- **L3 必须人批**；归责判不清时问人，别猜。
- **修复不是重跑**：卡住的 run 有已经跑完的实验与卡时，能救就救；重开是最后一步。

## 8. 开工清单（照着勾）

1. 重试真耗尽了？（`attempt` / `max_attempts` / `failure_streaks`）
2. 归谁？（证据落在哪个文件哪一行）
3. 卡在哪个阶段/步骤，等的是哪条消息，那个邮箱有人吗？
4. 分支有了吗？(`repair begin`，一个 run 一条)
5. 最小改动是什么？用哪个测试证明？
6. `repair add` 记了吗？事故页能看到吗（现象/根因/分支/提交）？
7. 流程真的动了？（`stage` 变了或 `state_version` 在涨）

## 9. 速查：常见卡点

| 现象 | 判据 | 归责 | 手段 | 记账 |
|---|---|---|---|---|
| run 停在 `BASELINE`，`eval.final` 有失败回执 | `handler.log` 是真实堆栈（代码 bug） | hongteng | L2 | `--level L2` |
| 事故写着 `exceeded max_attempts=1: …` 但原因被覆盖 | 重试逻辑（§25） | hongteng | L2 | `--level L2` |
| worker 进程消失、锁随进程没了 | 邮箱有信、无人持锁 | env（OOM/被杀）或 L1 | L1 重拉 | `--blame env` 或 L1 |
| 消息进死信，原因是 `PermanentMessageError` | 消息本身缺字段/类型错 | hongteng（谁发的） | L2 修发送方 | `--level L2` |
| `STOPPING` 收不干净 | `waits` 里仍有未放弃的等待；实验收尾回执不来 | 看证据分 | L1/L2 | 按实际 |
| `compare` 回 `BLOCKED`、`candidate`/`baseline` 为 null | 定义允许为空；视图缺数据是预期 | 不是 bug | 不改 | 不用记 |
| driver 不在 | 没有 `rsi.flow drive` 进程 | env（运维） | L1 起 driver | `--level L1 --blame env` |
| `state.json` 读不出来 | 文件被截断/手改坏 | 先记、问人 | 不要拿备份乱盖 | `--status escalated` |
| 实验卡在 `compare`，但 `compare_results/*.json` 已经在 | 回执丢了，产物在 | 看是回执 bug 还是邮箱 | L2，最后才 L3 | 记录里写清产物路径 |
