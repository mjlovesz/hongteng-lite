---
name: rsi-messaging
description: RSI 公共文件邮箱 msg 核心交互规范（所有角色共享的知识）。定义可靠收发消息（peek/limit/ack/reject/sendmsg）、通用消息信封关联规则、调用 Python 模块时按 call_id 认领回执、大产物 ArtifactRef 引用与幂等约定。
---

# RSI 公共消息交互规范（知识）

本技能是所有 Agent 与底层文件邮箱交互的公共规范。事务技能只定义“做什么”，具体怎么收、怎么发、怎么确认一律遵循本规范。

## 0. 根目录约定（先定这个，再收发）

- **邮箱根 = `<workdir>/.rsi/mailbox`**，run 的账本在 `<workdir>/.rsi/flow_runs/`。一个 workspace 一套 `.rsi`，状态**只**在 workspace 里，代码仓库里不放任何状态。
- `--root` **没有默认值**，必须显式给（`--root <workdir>/.rsi/mailbox`）或设环境变量 `RSI_MAILBOX_ROOT`；两者都没有时命令直接报错，**不要自己猜一个路径**（猜错会把状态写到代码仓库里）。
- `handlers.json` 是代码级配置，留在仓库根（`hongteng/handlers.json`），`--handlers` 默认就指向它；它**不**携带状态根路径。
- `python -m rsi.flow` 的四个子命令（`start` / `drive` / `status` / `incidents`）都必填 `--workdir <workdir>`。

## 1. 通用收信流程（peek → 处理 → ack / reject）

可靠消费必须单条拉取、处理后确认。`readmsg` **默认就是 peek**，读取不会推进游标，因此读到消息后崩溃不会丢消息：

1. 拉取 1 条未读消息，不移动游标：

   ```bash
   python readmsg.py <my_role> wait --root <mailbox_root> --limit 1 --timeout 30
   ```

   非阻塞探查用 `nowait`；多项目共用根目录时增加 `--namespace <project>`；同一邮箱跑多个 run 时增加 `--run-id <run_id>` 只看自己那个 run。

2. 处理成功并完成必要回执后确认：

   ```bash
   python ackmsg.py <my_role> <message_id> --root <mailbox_root>
   ```

3. 消息格式永久错误或业务上不可恢复时，移入死信：

   ```bash
   python ackmsg.py <my_role> <message_id> --reject --reason "<失败原因>" --handler <name> --root <mailbox_root>
   ```

可重试失败不要 reject；保持消息未确认，等待下一次处理。

**消费语义要点**

- 只有显式 `--consume` 才会「读即推进」游标，仅适合允许丢失的简单读取。
- 坏记录（非法信封或损坏 JSON）默认自动进入死信并推进游标，不会卡住邮箱。
- **同一 run 内必须按邮箱顺序确认**；不同 run 之间允许乱序确认。
- 重复确认同一条消息是幂等空操作。
- 不要用多个进程同时消费同一个角色邮箱：邮箱没有租约机制。

## 2. 通用发信流程（`sendmsg`）

- 发送结构化信封（文件或 stdin）：

  ```bash
  python sendmsg.py --file <envelope.json> --root <mailbox_root> --handlers <handlers.json>
  cat envelope.json | python sendmsg.py --file - --root <mailbox_root> --handlers <handlers.json>
  ```

  默认且只按信封内 `recipient` 投递。未注册接收方只投递；已注册 Python handler 会以一次性进程运行。

- 发送普通文本上下文：`--to <target_role> --from <my_role> --context "<内容>" --run-id <run_id>`。

## 3. 信封与关联字段规则（`rsi.message.v1.0`）

| 场景 | `kind` | 必填关联字段 | 幂等/注意 |
|---|---|---|---|
| 回复一个 `ACTION` | `COMPLETION` | `run_id`、`task_id`、`session_id`、`state_version`、`message_type`、`payload_version` 原样继承；`correlation_id = causation_id = 原 Action.message_id`；`recipient = 原 Action.actor`；`status ∈ {succeeded, failed, cancelled}` | 同一 `message_id` 和相同内容重复投递会去重 |
| 发送任务内提问 | `TASK_MESSAGE` | `run_id`、`task_id`、`session_id`、`sequence` | 点对点发给目标角色邮箱 |
| 上报状态事件 | `EVENT` | `run_id`、`task_id`、`correlation_id = 原 Action.message_id` | 如 `subagent.started` |
| 发送控制指令 | `COMMAND` | `run_id`、`extensions.idempotency_key`（全局唯一非空字符串） | 相同 key 重放原响应 |
| 发送普通文本 | `DIRECT` | `message_type = "agent.message"`、`payload = {"context": "..."}` | 不触发状态机迁移 |

**关联要按 `task_id` 和 `call_id` 认**：msg 核心会把发出的消息 id 换成基于触发消息的稳定 id，所以
- 回复 `subagent.task` 时 workflow 按 `task_id` 认领（`task_id`、`state_version`、`message_type` 必须原样继承，不能串到别的任务上）；
- 调用 Python 模块时请求里会带 `call_id`，模块的回执原样带回 `call_id`，按它认领；模块自己的 `request_id` 是它的队列号，不要混用。

`actor` 与 `recipient` 必须非空。角色名允许 Unicode 字母、数字、下划线、点和连字符，不允许路径分隔符、控制字符、首尾点或 Windows 保留设备名，长度不超过 128。

## 4. 大产物引用规范（`ArtifactRef`）

原始压测逐请求样本、prof、代码 diff、长日志不得直接塞进 `payload`。消息默认最大 1 MiB，大产物应落盘后在 `artifacts` 中引用：

```json
{"kind": "raw_samples", "uri": "/abs/path/to/artifact.json", "media_type": "application/json", "sha256": "<64 位小写十六进制，可选>", "size_bytes": 1048576}
```

`kind` 和 `uri` 必填。

## 5. 通用幂等与边界要求

- 先发送回执，再 ack；发送失败时不要 ack。
- 同一 `message_id` 携带不同内容会被邮箱拒绝，不会静默覆盖。
- 各角色只读自己的邮箱，不直接篡改 workflow 状态或其他角色的游标。
- 传输层只校验通用信封；具体 `message_type + payload_version` 的格式由消费者校验。
- handler 重试次数有上限（`max_attempts`），超过后消息自动进入死信，不会无限阻塞队头。

## 6. 有哪些 `message_type`：怎么查

模块方法不是工具也不是文件，**是发给某个模块邮箱的一条 `COMMAND`**（`recipient` = 模块名）。要知道有哪些方法、各要什么参数，按这三处查，**不要凭记忆编**：

1. **`handlers.json`**（仓库根）——模块名单与模式：`handlers.<模块名>.entrypoint`（如 `rsi.flow.experience:handle`）、`mode`（`sync` 会等它跑完，`detached` 立刻返回）、`timeout`、`max_attempts`。
2. **该入口的 `handle()` docstring**——`message_type` 的权威清单。例：`src/rsi/flow/experience.py` 的 `handle()` 列了 `experience.submit` / `list` / `preprocess` / `cite` / `misuse` / `review` / `review.timeout` / `metrics`；分支处就是各自读哪些 payload 字段、回什么。
3. **`schemas/messages/<message_type>.json`**——字段表（`inputs` / `outputs` / `reply_type`）。名字对不上就是没有定义文件，此时以第 2 条的实现为准，并在汇报里说明"用的是实现而不是定义"。

发之前自检三件事：`recipient` 是模块名、`payload` 里有这个模块要求的必填项（如 `experience.*` / `eval.*` / `resource.*` 都要求非空 `workdir`）、`payload.call_id` 由**你自己**编一个唯一值（模块回执原样带回，msg 核心会重写消息 id，只能靠 `call_id` 认领）。
