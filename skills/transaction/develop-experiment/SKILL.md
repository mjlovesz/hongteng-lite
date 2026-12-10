---
name: rsi-develop-experiment
description: 事务技能——开发实验（operation = develop_experiment）。在自己的分支上按实验卡开发、用分到的卡和端口起服务、反复调 eval.perf 调试，可交付时回报就绪（endpoint）；**读完卡片先写理论分析（ANALYSIS.md）、动手前优先做判别性小实验、效果不如预期必须做到根因（RCA.md）再决定继续还是提交**；最终测试与比较由 workflow 做。
loads: rsi-se-knowledge, rsi-experiment-layout, rsi-module-interfaces, rsi-messaging
---

# 开发实验（事务）

**触发**：收到 `subagent.task`，`payload.operation = "develop_experiment"`。`inputs`：`workdir`、`contract`、`round`、`title`、`card`（含 `card_file`）、`baseline`、`code_repo`、`exp_dir`、`branch`、`worktree`、`allocation`、`eval_mailbox`、`experience_mailbox`、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/se-knowledge`（调优方法与经验）、`skills/knowledge/experiment-layout`、`skills/knowledge/module-interfaces`（`eval.perf`、`experience.list`）、`rsi-messaging`。

**边界**：只做开发与调试。**最终测试（`eval.final`）、比较（`compare`）、采 prof、释放卡都由 workflow 安排**；你不合入 main（SE 管），不碰别的实验的目录与分支。

**两份必写文档**（都在 `exp_dir` 里，**名字不能改**：观察台按 `exp*/ANALYSIS.md`、`exp*/RCA.md` 这两个模式展示，改了名就等于没写）：

| 文件 | 什么时候写 | 写什么 |
|---|---|---|
| `<exp_dir>/ANALYSIS.md` | 读完卡片、动任何代码之前 | 这次实验为什么可能有效（第 3 步） |
| `<exp_dir>/RCA.md` | 每次发现效果不如预期时，追加一条 | 根因分析，到根因、以及能不能继续（第 7 步） |

## 步骤

1. **加载经验**：向 `experience` 模块发 `experience.list`，**调优类与执行类各调一次**（`kind` 不给会把 `process` 改-skills 提案也带回来）。

   ```json
   {"kind": "COMMAND", "message_type": "experience.list", "run_id": "<run_id>",
    "actor": "EXPERIMENTER_<exp_id>", "recipient": "experience",
    "payload": {"workdir": "<workdir>", "kind": "optimization", "call_id": "exp7:exp-list-opt-1"},
    "extensions": {"idempotency_key": "experience-list-exp7-opt-1"}}
   ```

   - 第二次把 `kind` 换成 `execution`，`call_id` 与 `idempotency_key` 换个序号；
   - `workdir` **必填**（空串直接 `PermanentMessageError`，连回执都没有）；`call_id` 自己编唯一值，回执按它认领；回执是 `experience.listed`，载荷 `{count, experiences[]}`；
   - 看这张卡的优化点历史上有没有踩过坑。默认含未评条目：带 `unreviewed: true` 的**先验证再用，不当结论**。
2. **读卡片**：`card.card_file` 里的**实验内容**（含其中的判别性小实验）、改动范围、验证口径、回滚方案；确认契约 `optimization` 的边界（允许的优化面、是否允许有损/投机解码、禁项）。
   - 卡片要求换用别的权重（量化产物，正文里给了 `path`）时，**这是被允许的改动**（契约 `allow_lossy = true` 管的就是它，`environment.weights` 不是锁）：照卡片给的路径起服务，不要改成契约里那条路径，也不要覆盖/改写原始权重目录。
   - 卡片写了判别性小实验：**先按它做**（第 4 步），不要跳过直接上完整改动。
3. **写理论分析（`<exp_dir>/ANALYSIS.md`）——没写完不许动代码**：先把"为什么这样可能有效"分析透，再谈实现。文件一级标题写 `# <exp_id> 理论分析`（观察台的文档标题取它），正文至少覆盖：
   1. **机制假设**：这条改动作用在哪条链路的哪一段（host 调度 / 通信 / 某个 kernel / 访存），为什么会因此变快或变慢；一句话说清"改了什么 → 谁变快 → 怎么反映到 QPS / TTFT / TPOT"。
   2. **与诊断对齐**：对应 SE 的 `Signature` / `Diagnosis` 哪一条、卡片的 `mechanism` / `prediction` 怎么说；不一致就写明差在哪（可能这卡的前提已经变了）。
   3. **量级估算**：理论上限是多少（能省多少 ms、占当前耗时多少）、预期收益区间，与卡片 `expected_gain` 对不对得上。**算出来接近 0 就先别做**——要么改成判别性小实验先验证前提，要么如实说明这卡不划算（写进 `notes` 回报，不要硬凑）。
   4. **影响面与耦合**：还会牵动哪些路径（batch 组成、KV cache、通信重叠、精度），可能带来什么副作用（精度、TTFT 抖动、显存）。
   5. **可观测判据**：如果有效，**哪些指标应该怎么动**（例：decode 单步时间降 X ms、host 空泡占比下降、MBU 上升、`tokens/s` 上升但 TTFT 不变）；如果无效，哪条信号会最先证伪它。
   6. **反驳自己**：最可能无效的三种原因（数据/场景不匹配、被别的瓶颈掩盖、改动没真正命中），每种给出一个 10 分钟内能做的验证动作。
   7. **结论**：值得做 / 先做判别性小实验 / 不做（不做也要留档，避免这条思路下一轮被重复提出）。
4. **先做判别性小实验（优先级高于完整改动）**：在用最便宜的方式把待验证的假设分开之前，不要一头扎进正式代码。
   - **什么情况必须做**：卡片的实验内容里写了判别性小实验；一次改动里同时动了几件事（配置 + 代码 + 拓扑）；诊断里有两条还没被证据分开的解释；要依据的经验条目带 `unreviewed: true`；理论分析算出来的收益区间宽得没法判断；自己上手后发现"改了没反应/不知道是不是这段改动起的作用"。
   - **怎么算判别性小实验**：**单变量**（一次只翻一处开关、或只加一处最小改动，不同时动两件事）、**代价小**（优先只改启动参数/环境变量/一行临时开关，只测 1–2 个并发点，用调试级别的 `eval.perf`，不进 `aiperf/final_*`）、**判读先写死**（动手前就写清"哪个指标落在哪一侧说明哪条假设成立"，不要事后解释数字——判读标准可以直接抄第 3 步第 5 条）。
   - **留痕**：调试输出进 `<exp_dir>/aiperf/c<n>/`，判读结论写进 `<exp_dir>/RCA.md`（第 7 步统一记）或回报的 `notes`；临时注入的代码在正式开发前**要么回滚要么明确标注**，不许带着"实验开关"混进提交。
   - **判完再选路**：证实 → 继续做卡片要求的正式改动；证伪 → 按卡片回滚方案放弃这条思路，如实在 `notes` 里写"哪条假设被排除、用什么证据排除的"，不要硬推。
   - **它不是收益结论**：判别性小实验只负责选路。它的数字**不许当成收益写进结论**，也不许替代最终测试（`eval.final`）；未经 `compare` 的口径变化一律不当结论。
5. **开发**：在 `worktree` 的 `branch` 上改代码 / 配置 / 启动脚本；改动范围超出卡片时按卡片写的回滚方案处理，不要顺手改无关的东西。改完对照 `ANALYSIS.md` 的机制假设自查：改动真的落在预测的那段链路上吗？
6. **起服务调试**：用 `allocation.cards` / `allocation.ports` 改 `<exp_dir>/cmd/` 启动脚本并启动，日志落 `<exp_dir>/log/`；反复发 `eval.perf`（显式传 `endpoint`、`concurrency`、`isl/osl/apc`、`dataset`、`exp_dir`、`device_count`）看效果、改代码、重启。
   - 每次测完拿结果对一次 `ANALYSIS.md` 的预期：**符合预期 → 进第 8 步**；**不如预期 → 不许往下走，先做第 7 步**。
7. **效果不如预期：根因分析（写进 `<exp_dir>/RCA.md`，追加，不覆盖）**：效果不如预期指的是——QPS 没提升或比基线差、过了约束但收益在噪声带内、TTFT/TPOT 恶化、波动（CV）大得没法判、精度回退、或者"改了根本没变化"。
   - **必须做到根因，不是做到现象**。每轮追问三层并写下来：`现象`（哪个并发点哪个指标、引用具体 `aiperf/c<n>/` 数据）→ `直接原因` → `为什么会出现这个直接原因` → `它的成立条件是什么`（什么情况下会再现、什么情况下不会）。至少连问三轮；只写到"某算子慢""某配置没生效"这种层级，**不算根因**。
   - **这就是根因了吗？——每条 RCA 必须有这一节**：如果这是根因，那么另一个独立观测应该呈现出什么（预测），然后**真去验一下**（换一个并发点、关掉某个开关、看另一个日志/prof 文件、加一次最小实验）。给不出可验证的预测，说明还停在上层；验证不成立，说明判错了，回去重列候选原因。
   - **每条 RCA 的固定字段**（`RCA-<n>` 编号，按时间顺序追加）：
     1. 现象与数据（引用具体目录/并发点/指标，别写"感觉"）；
     2. 候选原因清单（**至少 3 条**，一条的"根因"基本等于没分析）；
     3. 逐条排除的证据（做了什么、看了哪个文件、结果如何）；
     4. 根因判定（一句话，指到具体文件/参数/代码行为）；
     5. 根因自检（上面的预测 + 验证结果）；
     6. 影响面（这个根因只影响这一处，还是整条链路/整轮实验都受影响）；
     7. 去向（继续 / 放弃 / 换方向，以及为什么）。
   - **判完选路**：
     - **还能继续** → 根因指向一个能改的东西（代码、启动参数、拓扑、数据口径）且代价可接受：回**第 5 步（开发）**改，改完再测；同时在 `RCA.md` 里记下"打算怎么修 + 下次指标预期怎么动"，下一轮复测就用这条预期来判。
     - **不能继续** → 根因是不可动的边界（契约禁项、镜像/驱动/硬件限制、卡片思路本身不成立、改造代价超出这轮、改进空间被理论上限吃掉）：停手，进第 8 步提交，并在 `RCA.md` 与 `notes` 里写清"为什么不能继续"。
   - **禁止**：没做根因分析就提交；把"调参没效果"当根因；把猜测写成结论（尤其 `unreviewed` 经验里的说法，要用数据验过）。判别性小实验的判读结论也归到这条 RCA 链里，别散落在聊天记录里。
8. **提交**：分支上提交全部改动，并在评估前把服务重启到干净状态（最终测试会在你回报后马上开始）。
   - 提交前自查：`ANALYSIS.md` 写了；效果不如预期的每一轮都有对应 `RCA-<n>` 且有结论（能继续的已经改完复测，不能继续的写明原因）。
9. **回报（就绪）**：

```json
{"exp_id": "exp7", "endpoint": "http://<host>:<port>", "commit": "<sha>",
 "extra_concurrencies": [32],
 "cited_experiences": ["expdoc-..."],
 "notes": "ANALYSIS.md 预期省 3ms/step，实测 2.1ms；RCA-1 根因是 KV cache 命中率下降，已改回分块大小后复测达标"}
```

- `cited_experiences`：开发中**实际用上**的经验 `experience_id`（检索到但没用上的不要写；一条没用就给 `[]`）。不声明的实验不计入任何经验指标。

- `extra_concurrencies` 只在预期最优并发会超出基线测点范围时才给（workflow 会把它并进最终测试的并发点）；不要借此改变口径。
- **`notes` 里带上两份文档的结论**：`ANALYSIS.md` 的关键预期与实测对比、`RCA.md` 里做过的每一条根因与最终去向；没做 RCA 就说明"结果符合预期，无需根因分析"。
- **判别性小实验的结论也写进 `notes`**：做了哪些判别、排除了哪条假设、依据什么数字；没做也要能说清为什么不需要做（例如卡片没给、改动只有一处、诊断置信度本来就高）。
- 开发不下去、服务起不来、调试越调越差：停服务，如实回报失败（`status = failed` + `error`），把试过的东西写进 `notes`、`ANALYSIS.md` 与 `RCA.md`。
- 被中止（人类叫停或卡被回收）：停服务，如实回报。
