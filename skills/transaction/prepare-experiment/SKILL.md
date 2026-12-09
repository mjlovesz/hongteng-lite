---
name: rsi-prepare-experiment
description: 事务技能——准备实验（operation = prepare_experiment）。只做三件事：按规范建实验目录、完整拷贝基线 cmd/、在代码仓拉独立分支与 worktree；不开发、不启动服务。
loads: rsi-experiment-layout, rsi-module-interfaces, rsi-messaging
---

# 准备实验（事务）

**触发**：收到 `subagent.task`，`payload.operation = "prepare_experiment"`。`inputs`：`workdir`、`exp_id`、`kind`（`baseline` / `cards` / `merge`）、`title`、`card`、`baseline`（基线实验的 `exp_id` / `exp_dir`）、`code_repo`、`suggested_exp_dir`、`allocation`（`cards` / `ports` / `contiguous` / `split` / `card_count`）、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/experiment-layout`（目录结构与铁律）、`skills/knowledge/module-interfaces`、`rsi-messaging`。

**边界**：只建目录、拷脚本、拉分支。不写启动脚本（基线事务写）、不改代码（开发实验事务改）、不申请卡、不启动服务。

## 步骤

1. **建目录**：用 `suggested_exp_dir`（`exp<N>_<日期>_<标签>`）建标准子目录：`cmd/ aiperf/ log/ prof/ hostprof/ parse/ result/`，**先 `mkdir -p log`**。
2. **拷基线 `cmd/`**：`kind = "baseline"` 不拷（没有参考）；其余把 `<baseline.exp_dir>/cmd/` **完整拷贝**到 `<exp_dir>/cmd/` 再改（先拷后用，防止漏掉已有优化）。
3. **拉分支**（`kind = "baseline"` 不拉）：
   ```bash
   git -C <code_repo.path> worktree add <workdir>/worktrees/<exp_id> -b <exp_id> <branch_from>
   ```
   `branch_from` 取卡片 `branch_from`（默认 `main`）；特性合并实验从 SE 指定的合并起点拉。worktree 不在代码仓目录里，避免并行实验互相干扰。
4. **回报**：

```json
{"exp_id": "exp7", "exp_dir": "<绝对路径>", "branch": "exp7",
 "worktree": "<workdir>/worktrees/exp7", "notes": "分到的卡跨机/不连续等需要留意的地方"}
```

- 分到的卡不连续（`contiguous = false`）或跨机（`split = true`）时在 `notes` 里写清楚，后面开发按实际拓扑来；
- 分支已存在、worktree 已存在、目录已非空：如实回报失败原因，不要覆盖已有内容。
