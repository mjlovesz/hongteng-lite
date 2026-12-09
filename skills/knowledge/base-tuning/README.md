# 基础调优知识（CANNBot 引用入口）

SE 分析与动手时要查的通用调优知识。这里的正文**引用 CANNBot 的 skills**，不在本目录复制（210+ 个技能、带 references 与脚本，直接 vendor 进来既大又会和上游脱节）。做法参考 `C:\workspace\20261230\littlesix`：技能装在项目的 `.zcode/skills/`，项目里只留一张引用表。

## 1. 引用表与安装

- 引用表：`cannbot-map.md` —— 按方向列出本流程用得上的 skill、一句话用途、来源。
- 技能正文：**已装在用户级 `C:\Users\liucj\.zcode\skills\<技能名>\`**（每个技能一个目录：`SKILL.md` + `references/`，单个约 100–200K；2026-12-09 装的是全部 211 个 cannbot 技能 + 原有 3 个非 cannbot 技能，共 214 个，115M）。本仓库不 vendor 这些正文。
- 怎么加载：带 `Skill` 工具的 Agent（主 Agent、general-purpose 型 subAgent）按名字加载；没有该工具的受限 Agent（如 Explore 型）直接读 `<技能名>/SKILL.md` 与 `references/`——技能就是普通文件，路径就在上面。主 Agent 派 subAgent 时要把要用的技能名或文件路径写进任务里。
- 来源与版本：
  - 源码仓库：`C:\workspace\20261230\cannbot-src\cannbot-skills`（提交 `490115a`）；
  - 另一份已装副本（littlesix 项目级）：`C:\workspace\20261230\littlesix\.zcode\skills`（211 个，与用户级内容一致）。
  - 更新时从 cannbot-src 重新装（或按差异拷目录）；用前核对技能名和版本一致。

## 2. 用的时候怎么挑

- **分析（`plan-round`）**：先看 prof 拆解与芯片能力，再按瓶颈方向（host 开销 / 算子 / 通信 / 显存 / 调度 / 并行）挑对应技能，一次只读相关的几个，不要全量读。
- **动手（`develop-experiment`）**：按实验卡的优化点先读对应技能，看清做法、参数、风险与坑，再改代码。
- **基线 / 环境（`baseline`、`init-eval-env`）**：只用采集类与环境、排障类。
- 技能只给方法：上机怎么跑、测哪些并发、口径与容差，一律以**契约和 workflow 下发的参数**为准。

## 3. 和别的东西的分界

- 通用方法 → 这里（引用 CANNBot）；
- 本项目/本实验试出来的事实（环境、命令、踩坑、收益） → `experience`（`kind = execution` / `optimization`）；
- 本次实验的数字与结论 → 实验目录 `RESULT.md`、`eval_records/`、`compare_results/`。

## 4. 不引用的

CANNBot 里 HCCL 算法开发、SHMEM 算子、端侧、文档质检、GitCode 协作、后训练（训练精度 / OOM / 日志可视化）这些方向与推理调优无关，不引用。编排型流程（推荐模型优化闭环、`plugins-official` 的 `model-infer-optimize` 等）也不套用——推理调优流程由本系统的事务技能主导，口径冲突以我们的契约/需求为准。
