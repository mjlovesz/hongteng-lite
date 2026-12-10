# 红藤 Web 观察台设计（设计稿，未实现）

> 状态：**待评审**（2026-12-09）。本文件只做设计，不改任何现有代码。
> 参考界面：`C:\workspace\20261230\littlesix\.agents\skills\hongteng\engine\webview.py` 生成的静态站
> （`examples/rsi-demo/project/web/`、`projects/qwen4_test_2/web/`：总览 / 交互链 / 阶段 / 试次 / 说明）。
> 本设计沿用它的**视觉语言与信息架构**，但数据源换成现在我们这套 **`msg` 文件邮箱 + 状态机账本**，
> 并且默认是**实时**的（不只生成一次静态页）。

---

## 1. 定位

一句话：**把 `<workdir>/.rsi/` 里已经存在的事实，投影成一张能实时看的视图**——不改流程、不替 workflow 做判断、不引入第二种真源。

它回答四个问题（也是验收的四条）：

| # | 问题 | 现在只能怎么办 | 观察台给什么 |
|---|---|---|---|
| Q1 | 现在卡在哪、在等谁、等到什么时候？ | `status` 打印几万字 JSON 自己找 `waits` | 阶段图高亮 + 在途等待表（谁 / 等什么 / 剩余期限 / 第几次重试） |
| Q2 | 消息到底怎么流转的？哪条回了、哪条没回？ | 翻 `mailbox/*/inbox.jsonl` 并手工配对 | 交互链：一条消息一行，请求↔回执配对、耗时、落在哪个文件 |
| Q3 | 出了什么事，要不要我做什么？ | `incidents` 命令 + 主 Agent 复述 | 事故列表（fatal/retryable/bypass × 影响 × 下一步）+ ack |
| Q4 | 这一步的定义是什么，回执合规吗？ | `python -m rsi.flow steps` 再猜是哪一步 | 28 步定义 + 该步 `io_spec` 快照 + `violations` 定位到字段 |

**非目标（写死，避免长成第二个系统）**：

- 不是第二个 workflow：状态**只能**由 `workflow` 改；网页最多发一条 `COMMAND`（见 §11）。
- 不做状态修复、不做契约编辑、不做基线切换、不提供业务命令。
- 不引入任何第三方依赖（`pyproject.toml` 现在 `dependencies = []`），不引入前端构建（无 npm / 无打包）。
- 不做权限系统、不做多用户、不做公网暴露（默认只绑 `127.0.0.1`）。
- 不展示 `mainAgent ↔ subAgent` 的对话：铁律 2 规定它们**不走 msg**（DESIGN §19.3），账本和邮箱里本来就没有，编不出来。

---

## 2. 从 littlesix 继承什么 / 改什么

| 维度 | littlesix web | 本设计 | 理由 |
|---|---|---|---|
| 生成方式 | `cli.py web --project` 一次性生成静态页 | 同源两份产物：**实时服务**（默认）+ **静态快照导出**（`--snapshot`，三期） | 观察"卡在等谁"必须实时；但留一份可归档的静态站给复盘/交付 |
| 数据源 | `state.db` 注册表 + `dialog/` + `transmit` 手工补记 | 只读 `flow_runs/<run>/state.json`、`incidents.jsonl`、`mailbox/<role>/*` | 我们的事实就这两处，且都是 append-only / 原子写 |
| 导航 | 总览 / 交互链 / 阶段0-4 / 全部试次 / 系统怎么运转 | 总览 / 交互链 / 状态机 / 等待簿 / 实验 / 事故 / 总线 / 定义 / 说明（含阶段子页） | 阶段点换成我们 7 个阶段（`SELECT_WORKDIR` 只是拿不到 workdir 的兜底，正常 run 从 `ALIGN_CONTRACT` 起）+ 收场 |
| "试次" | `tNNN` | `exp_id`（`exp0` 基线、后续 `expN`） | 我们的实验号 |
| 交互链 10 列 | `# / 时间 / 环节 / 对象 / 从→到 / 载体 / 目的 / 传了什么 / 结果 / 落在哪` | **原样保留这 10 列**（映射见 §7.3） | 这套列恰好覆盖信封所有关键字段，不重新发明 |
| 视觉 | 奶油底 `#fbf9f7` + 红藤红 `#b02a44`、左 nav 248px、`.panel/.badge/.callout/.kpi/.phases/.flowmap/.tbl` | 调色板与组件类名**照抄**，新增"实时"徽标与状态色 | 用户明确要求以它为参考，外观一致才能无障碍切换 |
| 诚实标注 | 补记时间前带 `~`，"推定" | 沿用：凡是**档案推断**出来的字段一律带 `~` 并在悬停说明来源（见 §4.3） | 观察台最怕把猜的东西显示得像事实 |

---

## 3. 硬边界：只读两份事实

**规则：观察台只读"run 账本"与"消息总线"这两份事实；其余一切以文件条目 / 路径引用出现，不解析其业务内容。**

| 事实 | 位置 | 读法 | 干什么用 |
|---|---|---|---|
| run 账本 | `.rsi/flow_runs/<run_id>/state.json` | 纯文件读 + `json.loads`。**不取 `.lock`**（`common.atomic_write` 是 temp+`os.replace`，读到的永远是完整的一个版本） | 阶段、状态、轮次、实验、等待簿、卡池、契约、角色、事故摘要、人评窗口 |
| 事故日志 | `.rsi/flow_runs/<run_id>/incidents.jsonl` | 逐行 JSONL，坏行跳过（`IncidentLog.read` 同语义） | 完整事故时间线（`state.incidents` 只留最近 200 条） |
| 消息 | `.rsi/mailbox/<role>/inbox.jsonl` | 只读打开，从 offset 增量 tail；半行丢弃重试 | 交互链、消息详情、因果链 |
| 未读游标 | `<role>/read_cursor.json` | 只读 | 未读数 = 游标后未被 `acked` 的行数（**不调 `FileMailbox.unread_count`**，它会取锁） |
| 重试计数 | `<role>/attempts.json` | 只读 | "这条消息被处理失败过几次" |
| 死信 | `<role>/dead_letter.jsonl` | 只读 | 死信视图 |
| handler 输出 | `<role>/handler.log` | tail N 行 | `eval` 这类 `detached` 模块的执行输出 |
| worker 事故 | `.rsi/mailbox/incidents.jsonl` | 只读 | worker 崩溃 / 死信的**上游**事故（driver 也是从这转发） |
| driver 游标 | `.rsi/mailbox/.driver_incident_offset`、`.driver_dead_letters.json` | 只读 | 显示"driver 已巡视到哪" |
| 步骤定义 | `schemas/messages/*.json` + `flow/steps.py` | `steps.export()` / `render_markdown()`（只读导出） | 定义页、`io_spec`、字段校验规则 |
| 状态图 | `phases.RunMachine.states` / `experiment.ExperimentMachine.states` 的类属性（`name/label/targets/terminals/common_targets`） | import 只读常量 + `self_check()` | 两张图；**不维护第三份图**，改状态类图自动跟着变 |
| 产物 | `<workdir>/contract.yaml`、`eval_env.yaml`、`experiences/`、`exp<N>_*/`（`RESULT.md`、`aiperf/`、`prof/`、`log/`、`result/`） | 一期**只列条目 + 给绝对路径**；三期再可选浅读 `measured.json` / 渲染 `RESULT.md` | 定位证据 |

**三不碰**：

1. **不碰锁**：不取 `.lock`、不取 `.mailbox.lock`（这两个锁是 workflow / worker 的互斥手段；观察台为了看热闹去抢锁，会变成流程卡顿的一个新来源）。
2. **不写任何东西**：不写 state、不推进游标、不 rebuild index、不改 `attempts`、不落到 `.rsi/` 下任何文件。
3. **不 import 写路径**：`ui` 包不许 import `FlowEngine`、`atomic_write`、`handler_worker`、任何模块 handler。可用的是：`json/pathlib`、`steps`（纯声明）、`phases`/`experiment`（取类属性）、`messages.validate_role_name`、`common.safe_id`、`IncidentLog.read`、`driver.active_run_ids` 这类纯读函数。

---

## 4. 架构

### 4.1 三层，一层一句话

```
事实层 facts.py   只读磁盘：账本快照、事故增量、邮箱增量 tail、文件指纹
        ↓（纯数据，无 HTTP）
投影层 view.py    纯函数：事实 → 视图模型（RunView / ChainItem / WaitView / …）
        ↓（视图模型，无磁盘）
呈现层 pages.py   视图模型 → HTML 片段（服务端渲染，首屏不靠 JS）
        server.py  路由 + JSON 接口 + SSE 敲门
```

- **投影层是唯一算"怎么显示"的地方**：CLI、HTML、JSON 接口、静态快照导出**共用**同一批纯函数（对应 DESIGN §16.15 的"三种界面消费同一个 RunView"）。指标算术一律复用 `flow/judge.py` 的纯函数，不在这里重算 QPS。
- **呈现层不判断业务**：没有 `if 有效 else 无效`，只有"怎么把它显示出来"。

### 4.2 两种运行模式

| 模式 | 入口 | 用途 |
|---|---|---|
| 实时服务（默认） | `python -m rsi.flow.ui --workdir <workdir> [--port 8765]` | 边跑边看：SSE 敲门 + 拉 JSON |
| 静态快照（三期） | `python -m rsi.flow.ui --workdir <workdir> --snapshot web` | 生成与 littlesix 同构的静态站（`index.html` / `chain.html` / `stages/N.html` / `experiments/…` / `about.html`），可归档、可离线看 |

同一个投影喂两边，差别只在"取一次"还是"反复取"。

### 4.3 诚实的推断（不编造）

有些字段只有"发出那一刻"才存在，事后算不出来。规则：

| 情况 | 处理 |
|---|---|
| `state.waits[id]` 还是 `pending` | `sent` 快照完整 → 时间、目标、step **精确显示** |
| 等待已 `answered/cancelled/expired` | `waits.finish()` 丢掉 `sent/spec/io_spec` → 用配对到的**回执**反推请求 `created_at`，并在时间前加 `~`，悬停说明"由回执时间推断" |
| 两者都拿不到 | 显示 `—`，绝不填中间值 |
| 一条消息找不到回执 | 显示"无回执"+ 若对应 wait 已 `cancelled/expired` 则标原因；否则标"仍在等" |

---

## 5. 视图模型（字段 → 来源）

| 视图模型 | 关键字段 | 来源 |
|---|---|---|
| `RunView` | run_id、status、stage、stage_label、round、spec_version、updated_at、age_seconds、workdir、roles | `state.json` + `phases.RunMachine.states[stage].label` |
| `StageTrack` | 7 个阶段 + `SELECT_WORKDIR` 兜底 + 收场（`STOPPING` → `STOPPED/FAILED`）的（名字、中文名、是否走过、进入时间、当前） | 状态类 `targets` 拓扑（`phases.RunMachine.states` 9 个类）+ `state.stage` + incidents/experiments 里出现过的阶段名（走过的痕迹） |
| `WaitView` | id、kind(agent/human/module)、owner(run/exp)、message、message_type、step、sent_at、deadline、remaining、attempts/max、gating、outer、state、late_replies | `state.waits[*]` |
| `ExperimentView` | exp_id、round、kind、title、step、step_label、status、final_status、cards、allocation、endpoint、concurrencies、final_record、compare(verdict/decision/reasons)、profiles、target_reached、error、abort_reason、cited_experiences、failure_tags、exp_dir | `state.experiments[*]` + `experiment.ExperimentMachine.states[step].label` |
| `ChainItem` | n、at、stage、owner、from、to、kind、message_type、purpose、payload_summary、result、artifact、source_file | 全部角色 `inbox.jsonl` 的信封 + 配对结果 |
| `IncidentView` | severity、source、action、error、error_type、impact、next、exp_id、stage、step、message_type、call_id、attempt/max、occurred_at、acked | `incidents.jsonl` + `state.incident_acks` |
| `BusRoleView` | role、total、unread、bytes、last_at、attempts_count、dead_letters、handler_log_tail、registered(handlers.json 里有没有) | `inbox.jsonl` + `read_cursor.json` + `attempts.json` + `dead_letter.jsonl` + `handler.log` + `handlers.json` |
| `StepSpecView` | 28 步的 kind/message_type/operation/role/to/inputs/outputs/rules/deadline/max_attempts/writes | `steps.export()` |
| `GraphView` | 两张图的 states/labels/targets/terminals/common_targets + SVG 坐标 | 状态类属性（`self_check()` 保证完整） |
| `ReviewView` | review_id、status、deadline、entry_ids、summary、detail_path | `state.experience_reviews[*]` |

### 5.1 交互链怎么配对（这是整张页面最硬的一块）

一次扫描，建两个索引（都只在内存里，按 run 过滤）：

```
请求  → key: message_id
回执  → 认领键（按优先级）：
        1) payload.call_id == 请求 payload.call_id   （模块调用，reply_envelope 会回声 call_id）
        2) correlation_id == 请求 message_id         （标准回执）
        3) causation_id  == 请求 message_id          （handler 稳定出站）
        4) task_id 相同 + 回执方向相反               （agent COMPLETION）
```

`ChainItem.result` 的取值（只用这五种说法，不自由发挥）：

| result | 判定 |
|---|---|
| `已回：<reply_type>` | 配到了回执，且是 EVENT/COMPLETION 成功 |
| `失败回执：<req>.failed` | 配到了 `<请求>.failed` 或 `receipt.module_failed`（§21 的失败回执） |
| `仍在等（剩余 Ns，第 k/m 次）` | 请求对应的 wait 还是 `pending` |
| `不等了（<cancelled/expired/aborted>）` | wait 已结束且没配到回执 |
| `已回：超时 <Ns>` | 回执晚于 wait 结束（`late_replies` 计数） |

`artifact`（落在哪）= 这条消息所在的 `inbox.jsonl` 相对路径，点开即 JSON 详情抽屉。

---

## 6. 页面与版式

沿用 littlesix 的骨架：**左 nav（248px，可收起，记 localStorage）+ main**；`h2` 带红藤红竖条；首屏先给结论，再给过程。

### 6.1 总览 `/r/<run>/`

```
[h1] <run_id> · RSI 调优进展
[meta] [项目阶段 基线测试中] [ACTIVE] [spec vX] [契约 vN] [事故 2 未处理] [实时●]
[muted] 目标：单卡 QPS ≥ …；约束：ttft_p50 ≤ … / tpot_p50 ≤ …；轮次 2/20

[h2] 结论
  ┌ 当前阶段 ────────┬ 当前最优 ─────────┬ 距目标 ──────────┬ 已跑实验 ────────┐
  │ 基线测试中 (BASELINE) │ exp0 · c=8 · 0.188 qps/卡 │ 还差 41%（0.188 → 0.266） │ 3 个（1 进行 / 2 完成） │
  └──────────────────┴───────────────────┴──────────────────┴──────────────────┘

[h2] 走到哪一步
  [立项✓]→[测压环境✓]→[基线●]→[拉代码]→[分析出卡]→[实验]→[复盘]  （.phases 阶段条，当前格红框）

[h2] 现在在做什么        （两栏 .now）
  ┌ 在等谁 ───────────────────────────┐ ┌ 最近发生了什么 ───────────────────┐
  │ exp0 · probe · exp.baseline       │ │ 14:02:11  incident bypass eval …   │
  │ 已等 3m12s / 期限 30m / 第 1 次     │ │ 14:02:03  COMMAND eval.final → eval │
  │ 目标 BASELINE_EXEC                │ │ 14:01:58  EVENT eval.result → wf    │
  └───────────────────────────────────┘ └───────────────────────────────────┘

[h2] 实验
  exp_id | 轮 | 类型 | 状态 | 步骤 | 卡 | 并发点 | qps/卡 | verdict | decision | 目标
  （点击进 /r/<run>/exp/<exp_id>）

[h2] 待处理事故（未 ack）
  severity | 来源 | 影响 | 下一步 | 时间 | [ack]
```

### 6.2 交互链 `/r/<run>/chain`（实时追加）

表头完全沿用 littlesix 的十列，映射如下：

| 列 | 我们填什么 |
|---|---|
| `#` | 全局序号（跨角色合并后按 `created_at` 排序） |
| `时间` | `created_at`（本地时区）+ 下方 `距上条 +Ns`；推断值前面带 `~` |
| `环节` | `stage` 或 `exp_id/step`（来自 wait 快照；拿不到就 `~`） |
| `对象` | 关联的 exp / 契约 / run 级（`run`、`exp3`、`pool`） |
| `从 → 到` | 信封 `actor → recipient` |
| `载体` | `kind`：ACTION / COMPLETION / COMMAND / EVENT / TASK_MESSAGE / DIRECT |
| `目的` | `message_type` +（agent 任务额外 `operation`，模块调用额外 `payload.call_id`） |
| `传了什么` | payload 摘要（键名 + 关键值；>200 字符折叠，点击看完整 JSON） |
| `结果` | §5.1 的五种说法之一 |
| `落在哪` | `<role>/inbox.jsonl`（等宽字体，点击展开消息抽屉） |

顶部固顶筛选：角色、`kind`、`message_type` 前缀、只看"仍在等 / 失败 / 迟到"。默认只渲染最近 300 条，向上滚动/`?since=` 增量加载。

**消息抽屉**（点任意行）：完整信封（含 `state_version`/`task_id`/`call_id`/`correlation_id`/`causation_id`）、payload 全文、`artifacts`、`extensions`、以及三组跳转：→ 它的请求、→ 它的回执、→ 对应的 `waits[id]` 记录。

### 6.3 状态机 `/r/<run>/state`

- **两张图**（`graph.py` 从状态类派生，服务端生成 SVG，无绘图库）：
  - run：`SELECT_WORKDIR → ALIGN_CONTRACT → EVAL_INIT → BASELINE → PULL_CODE → SE_PLAN → EXPERIMENTS → SE_REVIEW …`，公共出边 `STOPPING → STOPPED/FAILED`；
  - exp：`applying → (queued ⇄ polling)* → prepare → probe|develop → final → compare → prof_single → prof_multi → wrap_up → release → done`。
- 当前状态：实心红框 + 中文 `label`；可选出边：淡红；已走过的状态：绿勾；终态：灰。
- 图下面是**这张图的语义说明**（从代码 docstring 取，不另写）：
  - 一个状态 = 正在等的那条消息；
  - 七种投给状态的动作 `reply / failed / cancelled / aborted / timed_out / woken / experiment_finished`，当前状态接受哪几种（从状态类覆写的 `on_*` 反射出来）；
  - 到达当前状态的**进入路径**（从待办推断：`waits.step` + incidents 的 `step` 序列，标注 `~`）。
- 双击一个状态 → 过滤交互链到"这一步的所有收发"。

### 6.4 等待簿 `/r/<run>/waits`（本设计最想要的一屏）

| 谁在等 | 等什么 | 发到哪 | 发出 | 期限 | 剩余 | 第几次 | 阻塞流程 | 迟到回执 |
|---|---|---|---|---|---|---|---|---|
| `exp0` | `exp.baseline` (agent) | `BASELINE_EXEC` | 14:02:11 | 30m | `3m12s` 剩 | 1/3 | 是 | 0 |

- 顶部三条统计：**在途 N 条 / 其中阻塞收场 M 条 / 已过期未处理 K 条**。
- `已过期未处理` 单列红条：对应 DESIGN §24.6 已知问题（超时判定要等有消息进来），观察台把它**显式暴露**——这是"看内部细节"的直接收益。
- 每条展开：`sent` 信封快照、`spec` 快照指纹、`io_spec` 字段表、`bound/on_reply/outer` 语义说明。
- 挂在状态上的（`bound=true`）与不挂的（`on_reply`）用不同图标，因为它们的取消规则不一样。

### 6.5 实验 `/r/<run>/experiments`、单实验 `/r/<run>/exp/<exp_id>`

列表列：`exp_id / 轮 / 类型(基线|卡片|合并) / 标题 / 状态 / 步骤 / 卡 / 并发点 / qps·卡 / verdict / decision / 目标达成`。

单实验页（对齐 littlesix 试次页的分块）：

1. **结论块**：`compare` 的 `verdict/decision/reasons`（原样，不翻译）；
2. **指标表**：`final_record` 各并发点的 `qps_per_card / ttft_p50 / tpot_p50 / complete / problems`（原样透传，空就写"—"，不补）；
3. **步骤轨迹**：这台实验机走过的 `step` 序列 + 每步耗时（由 `waits` 的 `sent_at` 与回执时间配对得出，缺的标 `~`）；
4. **prof**：`profiles.single/multi` 的 `prof_dir/hostprof_dir/parse_dir` 路径 + 是否齐（`judge.missing_profiles` 复用）；
5. **引用与踩坑**：`cited_experiences` / `failure_tags`（§20.3 采集）；
6. **产物**：`exp_dir` 下的一层目录清单（`cmd/ aiperf/ log/ prof/ hostprof/ parse/ result/ RESULT.md`），只列不解析；
7. **缺口**：`error`、`abort_reason`、`prepare_notes`、`develop_notes`、`wrapped/service_stopped`。

> 注意：**没有 agent 对话块**（littlesix 有 dialog_block）。我们的铁律 2 让 subAgent 交互不走 msg，账本里没有，观察台不假装有。

### 6.6 事故 `/r/<run>/incidents`

- 三档分区（fatal 红 / retryable 黄 / bypass 灰），每档显示条数；
- 每条：`severity / source / action / error / 影响 / 下一步 / 何时 / 关联(exp·stage·step·message_type·call_id) / [ack]`；
- `failure_streaks` 单独一栏（同一 source 连续失败几次 → 会不会升级）；
- 过滤：`--severity` 等价、只看未 ack（默认）、按 source 聚合。

### 6.7 总线 `/r/<run>/bus`

- 角色矩阵：`role / 总条数 / 未读 / 字节 / 最后一条时间 / attempts / 死信 / 是否注册 handler / handler.log 尾 3 行`；
- 展开某角色：未读列表（游标之后未 ack 的）、`attempts.json` 明细（哪条、错了几次、最后错误）、死信全文；
- `handler.log` tail 200 行（`detached` 模块唯一的执行痕迹）。
- 每个角色旁边标注注册模式（`sync` / `detached` / 未注册）与 timeout/max_attempts —— 这三个数直接决定"多久算超时、几次算失败"。

### 6.8 契约与经验 `/r/<run>/contract`、`/r/<run>/experience`

- 契约：`contract` 全量只读渲染（分节 + 锚点），`contract_path`、`spec_version`、`workspace_mode`、`workspace_scan.existing_files`；
- 经验/人评：`experience_reviews` 的 open 窗口（`deadline` 倒计时）、`entry_ids`、`summary`、`detail_path`（三期渲染），以及"超时 = 项目内可用、永不提升"的固定提示。

### 6.9 定义 `/steps`（不属于某个 run）

`schemas/messages/` 现有 39 个定义文件（`agent_task 9 / module_call 7 / outer_call 4 / command 7 / human_input 1 / event 6 / control 2 / receipt 3`）+ `_types.json`（记录类型 `experiment_card / change / prediction / equivalence / ref / signature / diagnosis / alternative / merge_card / final_record / allocation`）；其中进 `steps.REGISTRY` 的是 **28 步**。页面按 kind 分组列出这 28 步，其余定义文件归到"非步骤消息"一栏（回执、控制、事件也要能查，否则"回执类型从哪来"这一条（§24.1 第 5 条）就看不到）。点开某步：inputs/outputs 字段表（type/required/enum/description）、`rules`、`deadline_seconds`、`max_attempts`、`writes`、以及"哪个 run 的哪一步用了它的哪个版本"（从 `state.waits[*].spec` 快照的指纹比出来）。

### 6.10 说明 `/about`

对齐 littlesix 的"系统怎么运转"：两张状态图 SVG + 七种动作 + 三级事故 + 三条铁律 + 邮箱目录布局 + 一份"从零到一次实验"的时序。**内容全部从代码派生**（状态类、`steps`、`handlers.json`），不手写第二份说明。

---

## 7. 视觉规范

### 7.1 令牌（照抄 littlesix，新增 4 个）

```css
:root{
  --bg:#fbf9f7; --panel:#fff; --line:#e8dfdb; --line2:#f5f0ed; --txt:#2b2426; --dim:#8c7b7e;
  --acc:#b02a44; --good:#1a8a64; --bad:#d6453d; --warn:#a8740f; --info:#276f9f;
  /* 新增：状态色 */
  --st-active:var(--acc); --st-stopping:var(--warn); --st-stopped:var(--good); --st-failed:#8f1f35;
  --st-wait:var(--info); --live:#1a8a64;
}
```

字体、`h2::before` 红竖条、`.panel/.badge/.callout/.kpi/.phases/.tbl/.flowmap/details/.foot/.nav-toggle` 全套照抄；断言式要求：**新加的组件必须复用这些类名，不引入第二套样式体系**。

### 7.2 组件约定

| 场景 | 组件 | 规则 |
|---|---|---|
| 阶段/步骤 | `.phases` + `.phase.done/.doing/.pause/.here` | 当前阶段 `outline` 红框 |
| 状态 | `.badge` | `ACTIVE` 红 / `STOPPING` 黄 / `STOPPED` 绿 / `FAILED` 暗红；`queued` 蓝 |
| 事故 | `.callout.bad/.warn/.why` | 一级一块，不混排 |
| 数字 | `td.num` + `font-variant-numeric: tabular-nums` | 指标列右对齐 |
| 实时 | `.badge.b-ok` + 呼吸点 `●` | SSE 连接断开变灰并显示"已断开，重连中" |
| 推断值 | `span.inferred`（前缀 `~`，`title` 写依据） | 任何非精确值都必须用它 |
| 大 payload | `<details>` | 折叠，默认关 |

### 7.3 不做暗色、不做动画库、不做图表库

指标曲线（三期）用手写 SVG polyline；不引入 ECharts/Chart.js。

---

## 8. HTTP 接口

| 方法 | 路径 | 返回 | 说明 |
|---|---|---|---|
| GET | `/` | 302 → `/r/<run>/`（单 run）或 workspace 的 run 列表 | |
| GET | `/r/<run>/` | HTML | 总览 |
| GET | `/r/<run>/chain` `/state` `/waits` `/experiments` `/incidents` `/bus` `/contract` `/experience` | HTML | 各页 |
| GET | `/r/<run>/exp/<exp_id>`、`/r/<run>/stage/<STAGE>` | HTML | 单实验 / 单阶段 |
| GET | `/steps`、`/about`、`/static/*` | HTML / 静态 | 与 run 无关 |
| GET | `/api/run/<run>/summary.json` | JSON | 总览投影（小，首屏就靠它） |
| GET | `/api/run/<run>/waits.json` | JSON | 等待簿 |
| GET | `/api/run/<run>/chain.json?since=<seq>&limit=` | JSON | 交互链增量 |
| GET | `/api/run/<run>/incidents.json?severity=&acked=` | JSON | 事故 |
| GET | `/api/run/<run>/experiments.json` | JSON | 实验列表 |
| GET | `/api/run/<run>/experiment/<exp_id>.json` | JSON | 单实验全貌 |
| GET | `/api/run/<run>/bus.json` | JSON | 总线矩阵 |
| GET | `/api/run/<run>/message/<role>/<message_id>.json` | JSON | 单条消息详情 |
| GET | `/api/run/<run>/raw/state` | 原样下载 | `state.json`（含 `command_responses` 等大块），给人排查用 |
| GET | `/api/run/<run>/dir?key=<白名单键>` | JSON | 只列**服务端推出**的目录一层（`exp:<id>:root`、`exp:<id>:prof`、`workdir`），不接受任意路径 |
| GET | `/api/steps.json`、`/api/graph.json` | JSON | 定义与图 |
| GET | `/api/stream?run=<run>` | `text/event-stream` | 敲门事件 `state/bus/incidents/chain` |
| POST | `/api/command` | JSON | **控制面，默认关闭**（§10） |

约定：所有 JSON 带 `{"ok":true,"data":…}` 或 `{"ok":false,"error":{"code","message"}}`；`code` 取 `not_found / bad_request / forbidden / read_error`。所有 HTML 输出经 `esc()`。

---

## 9. 实时机制

```
watch.py 每 1.0s 扫一次"关注集合"（有限枚举，绝不递归全盘）：
  flow_runs/<run>/state.json, incidents.jsonl
  mailbox/<role>/inbox.jsonl, read_cursor.json, attempts.json, dead_letter.jsonl, handler.log
  mailbox/incidents.jsonl
指纹 = (st_mtime_ns, st_size)

变了 → 重算受影响的投影（state → summary/waits/experiments；inbox → bus/chain）
     → 向该 run 的 SSE 连接推 {"topic":"state","seq":N}
```

设计取舍：

1. **SSE 只敲门不带数据**：数据一律走 `GET *.json`。好处是重连/丢事件都不影响正确性，前端收到就拉，不需要两套序列化。
2. **不做文件系统事件**（Windows 上没有 inotify，用 watchdog 又要加依赖）。
3. **inbox 增量读**：`facts.py` 记住每个文件的 `(offset, size)`，只解析新增字节；半行（末尾没 `\n`）留到下一轮。删/截断（`size < offset`）就重头再来。
4. **不取锁**（§3），因此不会与 workflow / worker 争 `.lock` / `.mailbox.lock`。
5. **state.json 只取白名单键**：`command_responses` / `message_responses` 已知会随 wake 增长（DESIGN §20.9 第 10 条），投影只显示"条数 + 字节数"，不展开；要看原始内容走 `raw/state` 下载。
6. **空闲成本**：每 tick 只 `stat` 十几个文件，无数据库、无后台线程池。

---

## 10. 控制面（默认关闭）

开启：`--enable-control`。未开启时 `POST /api/command` 直接 403，页面上根本不渲染按钮。

| 命令 | 页面位置 | 备注 |
|---|---|---|
| `run.stop` | 总览顶栏 | reason 必填 |
| `experiments.abort` | 实验行 / 单实验页 | exp_ids 多选，reason 必填 |
| `incident.ack` | 事故行 / 全部 ack | incident_ids 或 all |
| `experience.review` | 经验页 | accept/reject/retire/edit + reviewer |
| `experience.review.request` | 经验页 | 全量未评预检 |

`resource.changed` 与 `workflow.wake` **不在网页开放**：前者要结构化确认卡池、后者是 driver 的活，都不该由鼠标误触。

实现要点（这条决定了"网页不是第二个 workflow"）：

```
POST /api/command {run_id, message_type, payload, confirm:true}
  → 校验 message_type ∈ 白名单、payload 走 steps 定义校验（复用 steps.definition / build_request 的只读校验函数）
  → MessageEnvelope.command(actor="webui", recipient=state.roles.workflow 邮箱名, idempotency_key="webui:<run>:<uuid>")
  → MessageBus(mailbox).send(...)     ← 和 CLI / 主 Agent 完全同一条路径
  → 返回 {delivered:true, triggered:true|false, message_id}
页面显示："已投递 · 等待 workflow 处理"，之后靠 SSE 观察 state 变化，绝不自己改状态。
```

页面必须显示的三句话：**发给谁**（`workflow` 邮箱）、**不可撤销**、**失败只会进死信并在事故里看到**。

---

## 11. 安全

| 项 | 设计 |
|---|---|
| 监听 | 默认 `127.0.0.1:8765`；`--bind 0.0.0.0` 需显式，启动横幅红字警告"无鉴权" |
| 路径 | `run_id` / `exp_id` / `role` / `message_id` 全部先过正则（复用 `common.safe_id` 与 `messages.validate_role_name` 的规则），任何 `.rsi/` 之外或含 `..` 的路径直接 400 |
| 任意文件读 | **不提供**。产物目录用 `/api/run/<run>/dir?key=…` 白名单键，路径由服务端从 state 推 |
| 身份边界 | `actor="webui"` 明写；沿用 §17.10 已知边界（内部信任，无令牌） |
| 注入 | 所有页面文本 `esc()`；JSON 用标准序列化；不把 payload 拼进 HTML 属性 |
| 大 payload | 折叠 + 200 字符截断 + 单独接口取全文；单条 1 MiB 上限本来就在邮箱层 |
| 只读默认 | 控制面关闭时全站零写入，可静态审计（§13 测试） |

---

## 12. 性能与规模

| 场景 | 上限 | 手段 |
|---|---|---|
| 首屏 | < 300 ms（10 万行 inbox） | summary 投影只读 state + 各 inbox 的最后一行（按 offset 反向读尾部） |
| 交互链 | 单次渲染 ≤ 300 行 | `since` 增量 + 向上加载；全量走导出 |
| state.json 几 MB | 不卡 | 白名单投影 + 大块只给条数 |
| SSE | 每标签 1 条连接 | ThreadingHTTPServer 一线程一连接，够用 |
| run 数 | 一个 workspace 多个 run 都列出 | 首页只 stat 每个 `state.json` 取 `stage/status/updated_at` |

---

## 13. 落地结构与测试

```
src/rsi/flow/ui/
  __init__.py
  __main__.py     # python -m rsi.flow.ui  （零改动既有文件）
  facts.py        # 只读事实读取（账本、事故增量、inbox 增量 tail、文件指纹）
  view.py         # 纯投影（事实 → 视图模型），复用 judge 纯函数
  graph.py        # 两张图：状态类 → 节点/边/SVG
  pages.py        # HTML 片段（用 static/style.css 的类名）
  server.py       # ThreadingHTTPServer + 路由 + SSE
  control.py      # 控制面白名单 + MessageBus 发送（默认关闭）
  static/style.css, app.js
docs/webui-design.md   # 本文件
```

**对既有代码的改动：无。** 不碰 `engine.py` / `mailbox.py` / `steps.py` / `handlers.json` 的行为；新入口用 `python -m rsi.flow.ui`（若之后想在 `flow` CLI 加 `ui` 子命令，是独立的一小步，不进一期）。

测试（新增 `tests/test_webui.py`）：

1. 投影纯函数：用测试里现造的 state fixture + 几个手写信封，断言 `WaitView.remaining`、`ChainItem.result` 五种取值、`IncidentView` 分级与 ack 过滤。
2. 配对：`call_id` / `correlation_id` / `causation_id` / `task_id` 四条路径各一例，外加"无回执"与"迟到回执"。
3. 增量 tail：往 inbox 追加两批、中间裁半行，断言不重复、不丢、不炸。
4. 图自检：`graph.py` 产出的节点集合 == `self_check()` 认可的状态集合；边集合 == `targets ∪ common_targets`。
5. **只读断言**：`ast` 扫描 `flow/ui/*.py`（除 `control.py`），不得出现 `atomic_write` / `os.replace` / `open(..., "w")` / `FileMailbox` / `FlowEngine`。
6. **e2e**：临时 workdir 起一个 run（`FlowEngine.create_and_start`），起服务，遍历全部 GET 路由断言 200 且非空；对比 `.rsi/` 下全部文件的 `(size, mtime_ns, sha256)` 前后一致；`POST /api/command` 未开控制面时 403；`?key=../../etc/passwd` 返回 400。
7. 控制面（开）：发 `incident.ack` → 断言 workflow 邮箱多一条 `COMMAND inc.ack`、`state.incident_acks` 更新、`idempotency_key` 重复发送不重复迁移。

---

## 14. 分期

| 期 | 内容 | 验收 |
|---|---|---|
| **一期（只读核心）** | `facts/view/graph/pages/server/static` + 总览 / 状态机 / 等待簿 / 交互链 / 事故 / 定义 / 说明；SSE 敲门；零写入 | §1 的 Q1–Q4 都能在页面上回答；§13 的 1–6 全绿 |
| **二期（细节铺满）** | 实验页与单实验页、总线页（attempts/死信/handler.log tail）、契约与经验页、单阶段页 | 一次真实 run 全程只用网页就能复盘 |
| **三期（写与产物）** | 控制面 5 条命令（二次确认 + 幂等 + 回执观察）、产物浅读（`measured.json` 折线、`RESULT.md` 渲染）、`--snapshot` 静态导出（与 littlesix 同构） | 静态站与实时站同一投影；控制面重复点击不重复迁移 |
| **四期（可选）** | 多 workspace 注册表、prof 目录树/热力图、跨 run 对比 | — |

---

## 15. 风险与未决

| 风险 | 缓解 |
|---|---|
| 投影层慢慢长出业务判断（"这个实验算成功"） | 只允许"转述"，判定一律读 `verdict/decision/severity`；代码评审卡这一条 |
| `state.json` 越来越大（`command_responses`） | 白名单投影 + `raw/state` 下载；后续若 engine 分文件，观察台只改 `facts.py` 一处 |
| 读半行 / 读到正在 replace 的文件 | 半行下一轮重试；`atomic_write` 保证读到完整版本；解析失败降级为"该文件暂时不可读"，不 500 |
| 网页被当成控制台乱发命令 | 默认关闭 + 5 条白名单 + 二次确认 + 幂等键 + 事故可见 |
| 静态快照与实时站漂移 | 同一个 `pages.py`，快照只是"取一次投影"，测试里对比两边的 HTML 片段哈希 |
| 真相第三份（手写状态说明） | 图与说明全部从状态类/`steps`/`handlers.json` 派生；测试断言 `about` 里的状态数与 `self_check()` 一致 |

**待确认（3 条，评审时定）**：

1. **形态**：实时服务为主 + 静态快照为辅（推荐），还是只做 littlesix 那样的静态生成？
2. **控制面**：一期就开放 5 条命令，还是先纯只读、二期再加（推荐先纯只读，先把"看"做好）？
3. **默认端口**：`8765`（推荐，避开 littlesix 的站点常用端口），或沿用某个固定端口便于书签。

**按推荐默认值执行的一期**：实时服务 + 纯只读 + 默认端口 8765（被占时报错、不自动换端口）。

---

## 16. 实现记录（一期，2026-12-10）

**落在哪**

| 位置 | 内容 |
|---|---|
| `src/rsi/flow/ui/facts.py` | 只读事实层：账本、事故日志、append-only 增量读（`InboxReader`）、游标/重试/死信/`handler.log` 尾部、文件指纹、`handlers.json` 注册信息 |
| `src/rsi/flow/ui/view.py` | 纯投影：`run_head` / `stage_track` / `run_kpis` / `wait_rows` / `experiment_rows` / `incident_rows`·`incident_groups` / `bus_rows` / `chain_items` / `state_size` |
| `src/rsi/flow/ui/graph.py` | 两张图从状态类派生（`states/label/targets/common_targets/terminals` + 覆写的 `on_*`），排层用声明顺序，输出 SVG |
| `src/rsi/flow/ui/pages.py` | 7 张页面 + 5 个 `frag-*` 片段（服务端渲染，类名沿用 littlesix） |
| `src/rsi/flow/ui/server.py` | 路由 / JSON 接口 / SSE（只敲门）/ 静态文件 / 错误码；`POST /api/command` 返回 403 |
| `src/rsi/flow/ui/static/` | `style.css`（littlesix 调色板 + 组件）、`app.js`（EventSource → 换片段） |
| `tests/test_webui.py` | 42 项：配对四路径 + 五种结果、投影、尾读、图与声明一致、只读 AST、HTTP 端到端（含"浏览前后 `.rsi/` 文件哈希不变"） |

入口：`python -m rsi.flow.ui --workdir <workdir> [--port 8765] [--bind 127.0.0.1]`。**对既有文件零改动**。

**与设计稿的偏差（都是踩出来的）**

1. **端口被占不再静默共享**：Windows 上 `SO_REUSEADDR` 允许两个进程绑同一端口、后绑的接管连接，表现成"我的页面返回了别人的内容"（实测 8765 已被另一个 python 进程占用）。所以 `UiServer.allow_reuse_address = False`，端口占用直接报错。
2. **`SELECT_WORKDIR` 不上阶段条/导航**：有 `--workdir` 的 run 永远不经过它，摆出来会让人以为漏了一步；状态机页的表格里保留并标"兜底未用"。
3. **失败回执的说法**：交互链里 `<请求>.failed` / `receipt.module_failed` / `status=failed` 一律显示"失败回执：<type>"，比"已回"更不容易误读。
4. **`stage_track` 的 `waits` 入参兼容字典与列表**：账本里是 `state["waits"]` 字典，第一版直接迭代它，把键当成了等待记录（`AttributeError: 'str' object has no attribute 'get'`）。
5. **排层用状态类的声明顺序，不用最短路**：`applying → release` 有直接边，按最短路算会把 `release` 画在 `applying` 旁边，图就骗人了。
6. **未读自己算**：不调 `FileMailbox.unread_count`（它会取 `.mailbox.lock`），改为按 `read_cursor.json` 的 `position` + `acked` 自己数。
7. **SSE 只敲门**：服务端按文件指纹变化推 `summary/waits/experiments/incidents/chain/bus` 事件，前端拿 `/r/<run>/frag/<topic>` 的 HTML 换那一块；断线重连后首屏仍是对的（数据永远走 HTTP）。

**回归状况**：全量 218 项里 216 通过。2 项 `test_mailbox` 的 stdin 子进程用例在沙箱里本就失败（改动前一致）；2 项 `tests/test_flow_recovery.py`（`wrap_up` 的 `final_status` 没被标 failed）在主仓库当前工作区的**纯净副本**上同样失败，属别人在途的 WIP，与本观察台无关。

**一期外（未做）**：单实验页、产物浅读（`measured.json`/`RESULT.md`）、控制面 5 条命令、`--snapshot` 静态导出、多 workspace。

### 16.1 接真数据后的修正（2026-12-10，`rsi-ws-qwen4-35b-t2`）

拿真实 run（`qwen4-35b-t2-r2`：账本 4.1 MB、1576 条等待登记、16 台实验、workflow 邮箱 3653 条）跑了一遍，
下面这些是"测试造的小账本"照不出来的，已改：

| 现象 | 根因 | 改法 |
|---|---|---|
| "当前最优 —（main_exp 为空）"，实际账本里有 | `state["main_exp"]` 不是实验编号字符串，而是**一份基线样子的记录**（`exp_id/exp_dir/final_record/profiles/summary`） | `view.champion_id()` 两种形态都认（dict 取 `exp_id`、字符串原样、兜底从 `exp_dir` 前段取）；KPI 的副标题改用 `summary.status / best_qps_per_card / target_reached` 照抄 |
| 基线 KPI 只有 "exp0 —" | `baseline` 也没有 `status/target_reached` 这两个键，都在 `baseline.summary` 里 | `view.record_digest()` 从 `summary` 读，缺就不写（不编） |
| 实验表"并发点"几乎全是 `—` | 实验终态后 `exp["concurrencies"]` 被清空，真正的并发点在 `exp.final_record.concurrencies` | 显示时回落到 `final_record.concurrencies`（同页照抄，不算数） |
| 等待簿里已结束的等待显示"剩 -8h14m" | `waits.finish()` 只丢 `sent/spec/io_spec`，`deadline` 还在账本里，减现在就是负数 | 已结束的一律写 `已结束（<state>）`；只有 `pending` 才谈"还剩多久" |
| 等待簿 1576 行一页画完，浏览器会卡 | 每发一条请求就有一次登记 | 在途全画 + 已结束只画最近 40 条，页尾给"还有 N 条"+ `?all=1` |
| `STOPPING`（收场中）被当成流水线的一站 | 它是 `RunMachine.common_targets` 的公共出边，任何阶段都可能去 | `stage_track` 标 `branch`，阶段条与导航里不画，状态机页表格里标"公共出边" |
| 每次请求都重解析 4 MB 账本 | 没缓存 | `Workspace.read_state` 按 `(mtime_ns, size)` 缓存解析结果；文件没变就复用 |
| 交互链每次请求重排几千条消息（≈1 s） | 配对要建全量索引 | 按"每邮箱条数 + 账本 `updated_at`"做一代缓存，只缓存最近 300 行；热态从 ~1000 ms 降到 ~60 ms |
| **`PermissionError: [WinError 5]` 替换 `state.json` 失败**（真实账本 03:52 就有一条这个事故） | Windows 上 `os.replace` 无法覆盖正被打开的文件（本仓 `src/rsi/filelock.py` 文件头也写着这条）。实测更狠：即使 `CreateFileW` 带 `FILE_SHARE_DELETE`，`MoveFileExW` 仍报 5，只有关句柄才成功 | 观察台把"句柄开着"的窗口压到最短：`read_bytes_quickly()` 一次顺序读、立刻关，`json.loads` 在关掉之后跑（4 MB 账本解析比读慢得多）；**不抢锁**（抢锁要么在别处留下 `.lock`，要么和 worker 的 `.mailbox.lock` 抢几小时） |

由此多出 4 项测试：失败等待的显示、`reads` 之后立刻 `os.replace` 必须成功（Windows 专用）、
`read_state` 的缓存只在文件变化时失效、KPI 对 `main_exp` 两种形态都认。

**仍然存在的残余风险**（写进设计边界，不假装没有）：观察台读 `state.json` 的那 ~10 ms 里，
workflow 的一次 `os.replace` 仍可能失败，表现为一条 `retryable` 事故 + 下一次唤醒重试。
真正的消除要改写端（例如写端失败后退避重试，或状态读走副本），不在一期。

### 16.2 控制面：网页上的经验裁决（2026-12-10）

**要什么**：在网页上直接裁决经验——通过（项目 + hongteng 都生效）、不通过（都不生效）、跳过
（hongteng 不生效，项目默认生效）。

**怎么落**：`--enable-control` 起服务 → 经验页多三个按钮 → 点下去经 `control.send_command()` 把
一条 `COMMAND experience.review` 投到 `workflow` 邮箱（**和 CLI / 主 Agent 完全同一条路径**）。
`control.py` 是 `ui` 包里唯一 import `MessageBus` 的模块，它也不写任何文件。

| 按钮 | 发的 decision | 实际后果（`experience._apply_decision`） | 项目内检索 | hongteng 共享库 |
|---|---|---|---|---|
| 通过 | `accept` | `accepted`、`shared_status=shared`、写一份副本进共享库 | 生效 | **生效** |
| 跳过 | `skip`（**新增**） | `project_accepted`、`project_visible=true`、`shared_status=project_only`、`promotion.reason=review_skipped` | 生效 | **不生效（写死）** |
| 不通过 | `reject` | `rejected`、`project_visible=false`、共享库副本改写成 `rejected`（从不删除） | 不生效 | **不生效** |

**为什么必须新增 `skip`**：现有四个 decision 里没有"项目内生效但不提升"。
`retire` 是归档（项目内也不可见、不检索），`accept` 会提升，`reject` 两边都不生效，`edit` 是改完回到待评。
而"跳过"要的正是**超时**那条路（`expire_reviews`：`project_accepted` + 永不提升）。
所以把 `skip` 加进 `REVIEW_DECISIONS`，语义与超时完全一致，只是由人当场决定：

| 改的地方 | 改了什么 |
|---|---|
| `src/rsi/flow/experience.py` | `REVIEW_DECISIONS` 加 `skip`；`_apply_decision` 里加 `skip` 分支（照抄超时语义）；`review()` 文档补一句 |
| `src/rsi/flow/steps.py` | `review_decision_valid` 的枚举集加 `skip`（命令进来时先按定义校验） |
| `schemas/messages/cmd.experience.review.json` | `decision` 的 enum 加 `skip` |
| `src/rsi/flow/outer_loop.py` | 人评通知里的 `how_to_decide` 文案补 `skip` |

**投递语义**（页面回执只报"投没投到"，不解释效果）：

```
POST /api/command {run_id, message_type, payload, confirm:true}
  → 白名单（experience.review / experience.review.request / incident.ack / experiments.abort / run.stop）
  → steps.definition + build_request 按定义校验（字段多一个少一个都拒）
  → MessageEnvelope.command(actor="webui", recipient="workflow", idempotency_key="webui:<run>:<uuid>")
  → MessageBus.send(...) → 回执 {delivered, triggered, reason, message_id}
```

- **二次确认**：页面 `confirm()` 把"这条判为 X → 项目内 / 共享库各是什么后果"写进对话，`confirm:true` 才收。
- **幂等键带随机后缀**：一次点击一条命令；同一条消息重复投递由邮箱去重兜住。
- **投递失败照实说**：`handlers.json` 没注册 workflow 时返回 `delivered=true, triggered=false`，页面显示"已落盘但没人处理"，不假装成功。
- **审计**：信封 `actor="webui"`，payload 带 `reviewer="webui"` + `note="decided in web ui"`，`extensions.idempotency_key` 以 `webui:` 开头。

**联调证据**（2026-12-10，demo workspace）：网页发 `run.stop` → 回执 `delivered=true, triggered=true` →
账本 `stage=STOPPED`、`stop_reason` 记下那句话、在途等待变 `cancelled`，页面同步显示 `STOPPED`。

**测试**：`tests/test_webui.py` 新增 9 项——三种决定的实际后果（含"共享库副本只改状态、从不删除"）、
`skip` 通过命令定义校验、只读服务拒收、白名单外拒收、缺 `confirm` 拒收、payload 不合定义拒收、
`skip` 命令落进 workflow 邮箱（`actor/decision/experience_ids/idempotency_key` 全核对）、
按钮只在 `--enable-control` 时渲染。全量 241 项里 238 通过（3 项为改动前既有失败，见 §16.1）。

### 16.3 首页驾驶舱与分析报告页（2026-12-10）

**首页**按用户给的参考稿（Qwen Tuner 监控平台）重做：深色、固定侧栏（品牌 + 分组导航 + 阶段点 +
WORKFLOW 现场卡）、顶栏面包屑与 pill、KPI 卡（值 + 基线 + Δ%）、12 栏卡片网格、表格标签化。

- 两张图都从账本算：**迭代寻优**（每台实验 `final_record` 里 qps/卡 中位数最大的点，柱按判定着色 +
  历史最优包络）、**延迟趋势**（TTFT/TPOT 双轴，没测过就断点）。缺口一律 `None`，图上写"未测"，不补零。
- **图表是手写 SVG**（`ui/charts.py`），不引 Chart.js CDN：内网/断网也能看。坐标轴按量级取
  （0.078 → 0~0.1），不用一刀切。
- `main_exp` 还停在基线记录时（合并前不更新），KPI 兜底到"决定=ADOPT 里 QPS 最高"的那台，
  卡上写明来源（`当前 exp12 · c=4 · 决定=ADOPT 里 QPS 最高（main_exp 仍是 exp0）`），不假装它已更新。

**分析报告页**（`/r/<run>/reports`）：把 SE 的产出原样呈现，只认三种扫描模式：

| kind | 位置 | 说明 |
|---|---|---|
| `report` | `cycles/round_*/analysis_report.md` | SE 每轮复盘报告；账本 `analysis_report` 指向的那份标"当前" |
| `card` | `cycles/round_*/cards/*.md` | SE 出的实验卡（本轮卡 + 下一轮卡） |
| `result` | `exp*/RESULT.md` | 实验收尾记录 |

- 左栏清单（按 kind 分组、新轮在前），右栏渲染正文；`原文` 链接到
  `/api/run/<run>/report?doc=<id>`（`text/plain`）。
- **文档 id 只能来自服务端扫出来的清单**，`read_report()` 会对不在清单里的路径抛错——不接受任意路径。
- 渲染器 `ui/mdlite.py`：标题、段落、列表、表格、代码块、引用、行内代码、粗体/斜体、http(s) 链接。
  先整体 `html.escape` 再贴标签，所以报告里的裸 HTML 只会显示成文字；`javascript:` 这类协议不变成链接。
  故意不做完整 CommonMark（嵌套列表、脚注、内嵌 HTML 都不支持）——文档作者写的是"给人读"的 markdown。

### 16.4 静态快照：每个 workspace 一个 `web/` 目录（2026-12-10）

**要什么**：不想为了看页面非得起一个端口（端口会被占、复盘/交接时没人守着服务、也不想联网）。

**怎么落**：`python -m rsi.flow.ui --workdir <wd> --snapshot` → 把同一套页面写成
`<workdir>/web/`（可用 `--out` 改），**双击 `web/index.html` 就能看**（`file://` 直接打开）。

- `ui/snapshot.py`：`SnapshotContext(server.Context)` 只改"链接出口"——
  `url()` 返回 `experiments.html` 这类相对文件名，`doc_link`/`exp_link` 指向
  `reports--<slug>.html` / `experiments--<slug>.html`，原文链接指向 `raw/*.txt|.md|.json`。
  投影逻辑一行没改，所以快照与在线版内容必然一致（同一批 `pages.py`）。
- 快照里**没有 SSE、没有接口**：页面不带 `app.js`、不显示"实时"徽标，改成「快照 <更新时间>」。
- 快照没法用 `?exp=` / `?doc=`，就把选区做成文件：每台实验一页、每份文档一页
  （这台 run：76 页 / 187 个文件 / 110 份原文，约 12 MB）。
- `raw/` 里放：`contract.yaml`、每份报告、每条经验的可粘贴文本、每个评审包、`state.json`。
- **只写输出目录**：`snapshot.py` 是 `ui` 包里唯一允许写文件的模块，测试断言它里面不出现
  `.rsi` / `mailbox_root` / `read_cursor` / `inbox.jsonl`——快照永远不碰运行中的状态。
- 测试：`SnapshotTests` 5 项（index/style.css 存在、全站零绝对链接、无脚本无 live 徽标、
  每实验/每文档分页、raw 文件写全）。

**常驻刷新（`--watch`）**：`--snapshot --watch [--interval 60]` 让同一个进程盯着 run，
**阶段 / 状态 / 轮次 / 实验数 / 文档数 / 经验数 / 事故数** 变了才重写一遍（`snapshot_key()`）。
不按文件指纹刷是因为一次快照要写十几 MB、七十多页，运行中的 run 每几秒就变一次，照指纹刷等于压测磁盘。
关掉就停，不需要跟 engine 的 `drive` 进程绑定——快照完全在观察台这一侧，引擎零改动。




