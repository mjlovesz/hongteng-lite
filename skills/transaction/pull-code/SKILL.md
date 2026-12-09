---
name: rsi-pull-code
description: 事务技能——拉代码（operation = pull_code）。只做一件事：把被测推理框架的源码从容器拷到本地目标目录，用 git 管起来，main 分支即 exp0 基线代码并打标签 exp0，回报 code_repo。
loads: rsi-overview, rsi-messaging
---

# 拉代码（事务）

**触发**：收到 `subagent.task`，`payload.operation = "pull_code"`（只在首轮、还没建代码仓时）。`inputs`：`workdir`、`contract`、`framework`（如 `vllm` / `sglang`）、`target_dir`（如 `<workdir>/code/vllm`）。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**边界**：只拉代码 + 建仓 + 打基线标签；不改框架代码、不建实验目录、不动资源池。

## 步骤

1. **已有仓库就先核对**：`target_dir` 存在且是 git 仓时，核对框架版本与 `main`/`exp0` 是否存在；一致就直接按第 5 步回报（复用，不覆盖）。
2. **定位源码**：按契约 `environment.servers` / `environment.image` 进容器，用
   `python -c "import vllm, os; print(os.path.dirname(vllm.__file__))"`（sglang 同理）找到框架源码路径；记录版本（`vllm.__version__` 或包元数据）。
3. **拷到本地**：`docker cp <container>:<源码路径>/. <target_dir>/`（或 `kubectl cp` / `scp`）。清掉不该进仓的东西：`__pycache__`、`*.pyc`、`build/`、`.git/`（容器里带来的一律不要）。
4. **建仓**（在 `target_dir` 内）：

   ```bash
   git init
   git add -A
   git commit -m "exp0: baseline framework source (<framework> <version>)"
   git branch -M main
   git tag exp0
   ```

5. **核验**：`git rev-parse --is-inside-work-tree`、`git rev-parse main`、`git tag -l exp0` 都通过。
6. **回报**：

```json
{"code_repo": {"path": "<target_dir>", "framework": "vllm", "version": "<版本>",
               "main_branch": "main", "baseline_ref": "exp0", "commit": "<exp0 提交 sha>"}}
```

- 容器里找不到源码、拷贝失败、`target_dir` 已有非空非 git 内容：如实回报失败原因，不要编造路径，也不要覆盖已有内容。
