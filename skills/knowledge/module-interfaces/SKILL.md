---
name: rsi-module-interfaces
description: Python 模块接口（知识）。resource / eval / compare / experience 各自能干什么、要什么参数、回什么；发消息的信封格式与认领回执的 call_id；各 Agent 的邮箱名怎么取；谁可以调谁。
---

# Python 模块接口（知识）

所有模块都注册在 `handlers.json`，**统一用 `msg` 调用**：给模块邮箱发一条 `COMMAND`（带唯一 `extensions.idempotency_key`），回执回到**你自己的邮箱**，按回执里的 `call_id` 认领（请求里夹带、模块原样带回），再 `ack`。信封细节见 `skills/knowledge/rsi-messaging/SKILL.md`。

```json
{
  "kind": "COMMAND",
  "message_type": "eval.perf",
  "run_id": "<run_id>",
  "actor": "<我的邮箱名>",
  "recipient": "eval",
  "payload": {"workdir": "<workdir>", "endpoint": "http://host:port", "concurrency": 4, "...": "..."},
  "extensions": {"idempotency_key": "<模块-操作-<exp/任务号>-<序号>>"}
}
```

## 1. 邮箱名

| 谁 | 邮箱名（`actor` 同名） |
|---|---|
| 主 Agent | `mainAgent` |
| SE（对齐 / 规划 / 复盘） | `SE` |
| 测试环境准备 | `EVAL_INIT` |
| 拉代码 | `CODE_PULLER_<run_id>` |
| 基线（准备 / 探并发 / 收尾） | `BASELINE_EXEC` |
| 某个实验（准备 / 开发 / 收尾） | `EXPERIMENTER_<exp_id>`（如 `EXPERIMENTER_exp7`，每个实验独立邮箱，避免并行实验互相抢消息） |

## 2. `resource`（卡与端口，同步）

| 消息 | payload | 回执要点 |
|---|---|---|
| `resource.status` | `workdir` | `pool`：`initialized`、`machines[{name, usable, free, free_count}]`、`capacity`、`total_free`、`queue`、`allocations` |
| `resource.apply` | `workdir`、`requester`、`exp_id`、`purpose`、`cards`、`wait: true` | `status = granted`（`allocation`：`alloc_id`、`cards{machine:[卡]}`、`ports{machine:[端口]}`、`contiguous`、`split`、`card_count`）/ `queued`（`request_id`、`position`）/ `denied`（`reason`） |
| `resource.query` | `workdir`、`request_id` | 同上；`status = revoked` 表示卡已被回收 |
| `resource.release` | `workdir`、`alloc_id`（排队中放弃用 `request_id`） | `released` / `cancelled_requests` |
| `resource.update` | `workdir`、`machines[{server|name, cards, unavailable?}]`、`ports?` | `capacity`、`revoked[]`、`denied_requests[]`（只由 workflow 调） |

## 3. `eval`（测试与 prof，异步）

| 消息 | payload | 回执要点 |
|---|---|---|
| `eval.perf` | `workdir`、`endpoint`、`exp_dir`、`concurrency`、`isl`、`osl`、`apc`、`dataset`、`device_count`、`warmup_runs?` | `results[]`，每条含 `measured`（`concurrency`、`qps_total`、`qps_per_card`、`ttft_ms`、`tpot_ms`、`extracted`）与 `measured_file` |
| `eval.accuracy` | `workdir`、`endpoint`、`exp_dir`、`datasets` | `score`、`details` |
| `eval.prof` | `workdir`、`endpoint`、`exp_dir`、`concurrency`、`isl`、`osl`、`apc`、`label`（`single`/`multi`）；可选 `ttft_ms`/`tpot_ms`（估 step 用的平均值）、`prof_steps`（直接给步数）、`warmup_runs` | `prof_dir`、`hostprof_dir`、`parse_dir`、`prof_steps`、`steps_source`、`parse_ok`、`warnings` |
| `eval.final` | `workdir`、`exp_id`、`endpoint`、`exp_dir`、`device_count`、`sweep_from`（基线 exp）或 `concurrencies`、`isl`/`osl`/`apc`/`dataset`、`accuracy_datasets?` | 记录视图：每点每轮的 `qps_per_card` 与 `ttft_ms`/`tpot_ms` 分位数、`complete`、`problems`、`record_file`（**只由 workflow 调**） |
| `eval.record_get` | `workdir`、`exp_id` | 同上的记录视图（读历史结果用） |
| `eval.env_get` / `eval.env_save` | `workdir` / `workdir` + `eval_env` | `eval_env` 内容 / `eval_env_file`（测试环境准备用） |

**eval 采的数据都是 warmup 之后的**：`eval.perf`、`eval.final`、`eval.prof` 在正式测（采 prof）之前都先跑同参数的 warmup（默认 1 次，结果丢弃），`warmup_runs` 不能给 0。warmup 没跑成会在回执 `warnings` 里说明。

**`eval.prof` 的顺序**：warmup → 开启 profiling → 发请求 → 停止 → 解析 → 检查产物。开启和解析的命令模板（`eval_env.tools.prof_start_cmd` / `prof_parse_cmd`）没配，`eval.prof` 直接失败。步数按"约 2 秒"估：`1 步 prefill + (2000 − ttft) / tpot 步 decode`，ttft / tpot 取这个实验最终测试记录里该并发的平均值（eval 按 `exp_dir` 自己找记录）；没做过最终测试就给 `ttft_ms`/`tpot_ms` 或直接给 `prof_steps`，都不给则用默认步数并在 `warnings` 里说明。

## 4. `compare`（判定，同步）

`compare.run`：`workdir`、`exp_id`、`baseline_exp_id`、`candidate`（候选记录视图）、`baseline`（基线记录视图）、`policy`（门槛）。回执：`verdict`、`decision`、`reasons`、`notes`、`candidate`/`baseline`（每轮单卡 QPS 的 values/median/min/max/cv）、`threshold_qps_per_card`、`accuracy`、`target_reached`、`result_file`。**只由 workflow 调**。

## 5. `experience`（经验，同步）

三类 `kind`（其他值直接拒）：`process`（流程改进，只能提 skills 修改提案）/ `execution`（执行避坑）/ `optimization`（调优）。

**"调优类 + 执行类"是两次调用**（`kind = "optimization"`、`kind = "execution"`）：`kind` 不给会把三类全部返回，包括 `process`（改 skills 的提案，不是给人照做的经验）。

| 消息 | payload | 回执 |
|---|---|---|
| `experience.list` | `workdir`（**必填**，空串直接 `PermanentMessageError`）、`call_id`（**自己编**，模块原样带回）、`kind?`、`cycle?`、`statuses?`、`include_hidden?` | `experience.listed`：`count`、`experiences[]`。**默认返回项目内可见的全部（含未评）**，已评在前，未评带 `unreviewed: true`；`rejected` / `retired` 不返回（`include_hidden: true` 才给）。每次调用记一条检索事件（进 `experiences/.events/retrievals.jsonl`），所以"检索过"会被记账——但**检索到 ≠ 引用过**，回执里仍要声明 `cited_experiences` |
| `experience.submit` | `workdir`、`kind`、`title`、`content`、`exp_id`、`cycle`、`tags`、结构化字段 `conclusion` / `reason` / `evidence` / `applies_when` / `not_applies_when` / `source` / `owner` / `valid_until` | `experience_id`、`status`（`pending_review`）、`incomplete[]`（缺哪些结构化字段）、`file_path` |
| `experience.cite` | `workdir`、`run_id`、`exp_id`、`role`、`experience_ids`（可空）、`decision?`、`failure_tags?` | `event_id`、`declared`、`duplicate` |
| `experience.misuse` | `workdir`、`experience_id`、`reason` | `event_id` |
| `experience.preprocess` | `workdir`、`scope`、`contract?`、`trigger?` | `review_id`、`summary`、`entry_ids`、`retire_suggestions`、`duplicates`、`conflicts`、`metrics`、`detail_path`（完整评审包落盘） |
| `experience.review` | `workdir`、`experience_ids`、`decision`（`accept` / `reject` / `retire` / `edit`）、`reviewer`、`review_id`、`patch?`（`edit` 必填）、`note?` | `updated[]`、`promoted[]`、`withdrawn[]`、`promotion_skipped[]` |
| `experience.review.timeout` | `workdir`、`review_id`、`experience_ids`、`auto_project_accept` | `expired[]`；**永不提升** |
| `experience.metrics` | `workdir`、`contract?`、`now?` | `by_entry`、`by_kind`、`declarations`、`retire_suggestions`、`totals` |

约定：

- **字段表以定义文件为准**：`schemas/messages/` 里有 `experience.list` / `experience.preprocess` / `experience.cite` / `experience.review` 的定义文件（如 [`experience.list.json`](../../../schemas/messages/experience.list.json)），与上面这张摘要表不一致时按定义文件；没有定义文件的消息（`experience.submit` / `misuse` / `review.timeout` / `metrics`）以 `src/rsi/flow/experience.py` 的 `handle()` 为准。
- **检索到 ≠ 引用过**：回执里必须带 `cited_experiences`（这一轮实际用了哪几条 `experience_id`，一条没用就给空数组）。未声明的实验不计入任何指标。
- 收尾时给本次踩到的坑打 `failure_tags`（复用经验条目的 tag），用来算执行类的「同类故障复发率」。
- 未评条目（`unreviewed: true`）是 agent 自己写的、没人看过：**先验证再用，不当结论**。
- 结构化字段缺了就缺（回执 `incomplete` 会列出来），**不要编造**。
- 人评超时只让条目在项目内可用，**永不进共享库**；共享库 `skills/knowledge/experience-library/` 只收 `accepted`。
- `process` 类经验只存 skills 修改提案，**不自动改 skills**。

## 6. 谁可以调谁

- **workflow engine** 调 `resource` / `eval` / `compare`：卡、最终测试、比较、prof 都是它硬控的步骤；
- **subAgent** 调 `eval.perf` / `eval.accuracy` / `eval.prof`（调试和探并发）、`eval.env_get` / `eval.env_save`（准备环境）、`experience.list` / `experience.submit` / `experience.cite` / `experience.misuse`（经验），以及 `resource.status` / `resource.apply` / `resource.query` / `resource.release` **只在自己确实要独立申请卡时才用**（正常流程里卡由 workflow 申请并随任务下发，不要重复申请）；
- **主 Agent（人评）** 给 `workflow` 邮箱发 `COMMAND`：`experience.review.request`（加载全部未评经验）或 `experience.review`（裁决 `accept` / `reject` / `retire` / `edit`），由 workflow 转给 `experience` 模块；不要直接改经验文件；
- 谁都不直接读写别的模块的文件。

## 7. 模块失败会怎么回你（重要）

模块的失败分两类，**你必须都处理**，否则会一直等一条永远不来的回执：

| 情况 | 模块行为 | 你收到什么 |
|---|---|---|
| **请求本身坏了**（缺字段、类型错、未知 `message_type`） | 消息进死信（`dead_letter.jsonl`），**没有任何回执** | 什么都收不到 |
| **请求没问题，但执行失败**（服务没起来、aiperf 挂了、超时、磁盘满、环境没准备好） | 回一条 `<message_type>.failed` 事件，带原来的 `call_id` 和 `error` | `EVENT`，`payload.error` 是原因 |

所以：

- 发完请求后**不要无限等**。轮询自己邮箱时如果看到 `<type>.failed`，按失败处理：停止当前步骤、把原因写进 `notes` / `RESULT.md`，该释放的卡要释放。
- 判断「失败」不要只看 `payload` 里有没有结果字段——失败回执的 `message_type` 以 `.failed` 结尾，`payload` 里是 `error` / `error_type`，没有 `call_id` 之外的业务字段。
- 死信是「这条消息不该重试」，不是「稍后重试」。看到自己发的消息进了死信，说明 payload 写错了，改了再发。

workflow engine 收到 `.failed` 会把该实验标为 failed 并走收尾（停服务 → 释放卡 → 报给 SE），**一个实验失败不会让整个 run 失败**；但基线失败会让 run 失败（没有基线可依赖）。
