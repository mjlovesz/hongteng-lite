---
name: rsi-baseline
description: 事务技能——基线探并发（operation = baseline）。写基线启动脚本、用分到的卡和端口起被测服务、1→4→8 往上探到首次超约束、按契约可选测精度，回报 endpoint 与已测并发；最终测试由 workflow 调 eval.final。
loads: rsi-experiment-layout, rsi-module-interfaces, rsi-messaging, rsi-overview
---

# 基线探并发（事务）

**触发**：收到 `subagent.task`，`payload.operation = "baseline"`（exp0，目录已由准备事务建好）。`inputs`：`workdir`、`contract`、`exp_id`（`exp0`）、`exp_dir`、`allocation`、`eval_mailbox`、`experience_mailbox`、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/experiment-layout`、`skills/knowledge/module-interfaces`（`eval.perf` / `eval.accuracy` 的参数）、`rsi-messaging`、`rsi-overview`。

**边界**：只负责被测服务与探并发策略。**最终测试（`eval.final`）、比较、采 prof、释放卡都由 workflow 安排，你不要自己调**。卡已由 workflow 申请并随任务下发，不要重复申请。

## 步骤

1. **加载执行类经验**：`experience.list`（`kind = "execution"`）。默认含未评条目：带 `unreviewed: true` 的**先验证再用，不当结论**。
2. **写基线启动脚本**：按契约 `engine.start_cmd` / `engine.config` 在 `cmd/` 下写干净可复现的脚本，用 `allocation.cards` 里的卡和 `allocation.ports` 里的端口；完整保存环境变量与启动参数。
3. **起服务**：`mkdir -p log` 后启动，日志落 `<exp_dir>/log/`；确认 `endpoint` 健康就绪。
4. **探并发**：从 `1 → 4 → 8` 依次发 `eval.perf`（显式传 `concurrency`、`isl`、`osl`、`apc`、`dataset`、`endpoint`、`exp_dir`、`device_count = allocation.card_count`）：
   - 每测完一个并发对照契约 `constraints`（`ttft_ms`、`tpot_ms`、`percentile`）：未超约束继续；跑完 `8` 还没超就继续倍增（`16 → 32 → 64 …`）；**首次超过约束就停**，记录全部已测并发。
5. **精度（按契约）**：`contract.accuracy.enabled = true` 时必测；数据集取 `contract.accuracy.dataset`，没配就经 `MainAgent` 问人。发 `eval.accuracy` 并保留回执里的 `score` 与数据集列表。
6. **回报**（服务保持运行，最终测试马上要用）：

```json
{"exp_id": "exp0", "endpoint": "http://<host>:<port>",
 "concurrencies": [1, 4, 8, 16],
 "accuracy_datasets": ["<数据集>"], "accuracy": {"datasets": ["..."], "score": 0.95},
 "cited_experiences": ["expdoc-..."],
 "notes": "探到 16 首次超 TPOT 约束"}
```

- `cited_experiences`：这一轮**实际用上**的经验 `experience_id`（检索到但没用的不要写；一条没用就给 `[]`）。不声明的实验不计入任何经验指标。

- 服务起不来、端口不通、某次 `eval.perf` 失败：保留完整 `log/`，停服务后如实回报失败（`status = failed`，payload 带 `error`），不要伪造数据。
- 被中止（卡被回收或人类叫停）：停服务，如实回报。
