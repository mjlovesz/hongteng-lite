---
name: rsi-overview
description: RSI AI 服务化推理调优系统的全局背景知识（只读参考，属于知识层，不是执行流程）。说明硬流程与事务的分工、整体阶段、通信与模块职责边界、资源与判定规则。
---

# RSI 系统全局背景知识（知识）

> **定位**：只读背景，帮助理解整个系统怎么运转、怎么与人沟通汇报。**它不是执行流程**——你实际做什么动作，一律以你要执行的事务技能为准；流程推进完全由 Python `workflow engine` 控制。

## 1. 两类流程怎么分

- **硬流程归 `workflow engine`**：每个实验都必须做、顺序和参数能由流程定死、不需要判断的步骤，由 engine 硬控——它决定“下一步是什么、该谁做、做完没有、什么时候停”。engine **自己不动手**：要测就发 msg 给 `eval`，要比较就发 msg 给 `compare`，要卡就发 msg 给 `resource`，要动手的活就派给 subAgent。
- **判断和动手的事归 subAgent**：对齐契约、准备测试环境、拉框架代码、分析出卡、准备实验目录与分支、开发调试、写留痕与经验、复盘合入 main。

## 2. 整体阶段

```text
立项：
  1) 主 Agent 先问用户工作目录（已有 / 新建），`start --workdir` 起 run；全部状态写在 `<workdir>/.rsi/` 下
  2) 立项对齐：与人对齐 3 块硬契约 → workflow 保存 contract.yaml
  3) 测试环境准备：测压端容器、aiperf/evalscope、数据集 → 直接存给 eval

基线（exp0）：
  workflow 初始化资源池、申请卡 → subAgent 起服务、探并发（可选精度）
  → workflow 调 eval.final 存最终测试记录、未达标则采两份 prof
  → subAgent 收尾（RESULT.md、经验、停服务）→ workflow 释放卡

内环（并行；一个 SE 实例全程常驻做规划与复盘）：
  首轮：拉框架代码建 git 仓（main = exp0）
  → SE 分析并出一轮实验卡（默认 5 张，卡数之和大于总卡数）
  → 每张卡一个实验 Agent：准备目录与分支 → 开发到就绪
    → workflow 调 eval.final、compare.run、采纳时采 prof
    → 收尾 → 释放卡
  → SE 复盘：合入该合入的到 main、处理冲突、按需一次特性合并实验、给下一轮卡

外环（后续接入，当前不考虑）：经验人评、更新知识库

停止：达到目标单卡 QPS / 达到最大轮数 / 没有下一轮实验 / 人类随时叫停
```

## 3. 通信与职责边界

- **所有 Python 模块（`workflow` / `eval` / `compare` / `resource` / `experience`）都注册在 `handlers.json`，统一通过 `msg` 调用**。
- **`MainAgent ↔ subAgent` 直接交互，不走 `msg` 系统**。
- **每个模块只管自己的数据**：`workflow` 管流程与 `contract.yaml`；`eval` 管测量与 `eval_records/`；`compare` 管判定与 `compare_results/`；`resource` 管卡与端口；`experience` 管经验。模块之间不 import、不读对方的文件，数据只经 msg 传递。
- **一个 Agent 的两块前置**：知识（只读）+ 当前要办的那件事务技能。

## 4. 核心业务规则

- **契约 3 块**：目标与口径（场景、约束、目标单卡 QPS）、优化与精度边界（允许的优化面、精度红线、判定门槛）、工程与环境入口（工程路径、服务器/容器、初始机器与卡、基线卡数、权重、镜像）。
- **卡**：由 `resource` 统一分配，申请立即答复（分到 / 排队 / 不可能等到），排队方轮询、先到先得；一轮里在做的＋待做的实验卡数之和大于总卡数；每个实验可申请多卡甚至多机；可用卡变更由用户通知。
- **基线与 main**：exp0 冻结保留；每个实验有自己的基线实验（最初 exp0）；被采纳的修改由 SE 合入 main，main 即当前最优代码。
- **判定**：最终测试对基线做多次正式测再比较——`PASS → 采纳`、`FAIL → 拒绝`、`INCONCLUSIVE / BLOCKED → 无定论`（复测或修好再判）。
- **经验**：调优类与执行类分开存，谁有经验谁直接发给 `experience`；默认待审，人评（外环，后续接入）决定是否共享。
