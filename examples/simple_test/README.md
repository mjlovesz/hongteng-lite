> 注：本示例针对早期的 `rsi.simple_workflow`（已由 `src/rsi/flow` 取代）。现行流程与技能路径见 `skills/transaction/` 与 `skills/knowledge/`；文中旧路径仅作历史参考。

# RSI 极简测试版 Workflow 验证指南

用于快速验证 **主 Agent（知识库：`rsi-messaging` + `rsi-overview`；自身业务流程：`skills/main-agent/SKILL.md`） ↔ `msg` 核心 ↔ 极简测试版 `simple_workflow`** 的完整闭环：

```text
立项对齐 (INIT) → 基线测试 (BASELINE) → 内环实验 (INNER_LOOP) → 外环人评 (OUTER_REVIEW) → 停止/下一轮
```

## 配套文件说明

- `contract.yaml`：极简立项契约（目标 QPS=110，最多 3 轮，开启外环人评窗口 300s）。
- `handlers.json`：接收方 `workflow` 到标准 handler `rsi.simple_workflow:handle` 的注册配置；worker 统一负责 peek、处理、发送、ack/retry/reject。

## 方式 A：让主 Agent 直接跑（推荐）

1. 启动一个测试 run，投递第一条 `project.alignment` Action 到 `mainAgent` 邮箱：
   ```bash
   PYTHONPATH=src python -m rsi.simple_workflow --handlers examples/simple_test/handlers.json start --run-id demo-1 --contract examples/simple_test/contract.yaml
   ```
2. 给主 Agent 加载两块前置：
   - **知识库**：`skills/shared/rsi-messaging/SKILL.md` + `skills/shared/rsi-overview/SKILL.md`
   - **主 Agent 自己的业务流程**：`skills/main-agent/SKILL.md`
   并告知它：
   - `run_id = demo-1`
   - 邮箱目录 `.rsi/mailbox`
   - handlers 配置为 `examples/simple_test/handlers.json`
   - 当前处于简单测试模拟模式
3. 接下来你只需像真实用户一样和主 Agent 对话：
   - 确认立项契约草稿；
   - 给一个模拟基线数值（例如 `qps: 80`）；
   - 给第 1 轮模拟实验数值（例如 `qps: 115` + 一句执行经验 + 一句优化经验）；
   - 在外环人评回复 `accept` 或 `reject`；
   - 观察主 Agent 收到 `control.stop` 并输出总结。

## 方式 B：手工逐步验收每步结果

- 查看实时进度看板（每步自动更新）：
  ```bash
  PYTHONPATH=src python -m rsi.simple_workflow status --run-id demo-1
  ```
  或直接打开 `.rsi/simple_runs/demo-1/progress.md`。
- 查看沉淀出的两类经验 Markdown（带 `kind: execution` / `kind: optimization` 与人评 `status`）：
  查看 `.rsi/simple_knowledge/` 目录下的 `*.md`。
- 测试中途人类干预（例如随时停止、改卡重测基线）：
  向 `workflow` 发送 `COMMAND`（`run.stop` 或 `environment.change`），观察 `mainAgent` 邮箱收到 `control.cancel` / `control.stop` 或新的 `baseline` Action。

## 极简 `output` 输入格式（方便手工/模拟测试）

`simple_workflow` 在 `BASELINE` 和 `INNER_LOOP` 阶段既支持完整的 `runs` 原始样本数组（或 `artifacts` 中 `kind="raw_samples"` 的文件引用），也支持极简测试简写：

- **基线 `BASELINE` 最小 `payload.output`**：
  ```json
  {
    "qps": 80,
    "ttft_p50_ms": 80,
    "tpot_p50_ms": 10,
    "profiles": {"single": "sim://prof/single", "multi": "sim://prof/multi"}
  }
  ```
- **内环 `INNER_LOOP` 最小 `payload.output`**：
  ```json
  {
    "proposal": {"title": "开启 prefix caching", "may_affect_accuracy": false},
    "qps": 115,
    "ttft_p50_ms": 75,
    "tpot_p50_ms": 11,
    "execution_experience": "启动前需先校验显存空闲，避免并发 OOM",
    "optimization_experience": "APC=0.5 场景开启 prefix caching，QPS 从 80 提升到 115"
  }
  ```
