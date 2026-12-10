# 基础调优知识（CANNBot 引用入口）

SE 分析与动手时要查的通用调优知识。这里的正文**引用 CANNBot 的 skills**，不在本目录复制（210+ 个技能、带 references 与脚本，直接 vendor 进来既大又会和上游脱节）。做法照“技能装在外面、项目里只留引用表”：技能装在 `.zcode/skills/`，本目录只放入口与引用表。

## 1. 引用表与安装

- 引用表：`cannbot-map.md` —— 按方向列出本流程用得上的 skill、一句话用途、来源。
- 技能正文：装在**用户级 skills 目录** `~/.zcode/skills/<技能名>/`（Windows 是 `%USERPROFILE%\.zcode\skills\<技能名>\`；每个技能一个目录：`SKILL.md` + `references/`，单个约 100–200K）。当前环境装的是全部 211 个 cannbot 技能（共 214 个目录、约 115M）；本仓库不 vendor 这些正文。
- 怎么加载：带 `Skill` 工具的 Agent（主 Agent、general-purpose 型 subAgent）按名字加载；没有该工具的受限 Agent（如 Explore 型）直接读 `~/.zcode/skills/<技能名>/SKILL.md` 与 `references/`——技能就是普通文件。主 Agent 派 subAgent 时要把要用的技能名或文件路径写进任务里。
- 来源与版本：
  - 来源：CANNBot 官方 skills 仓库（本环境装的那份对应提交 `490115a`）；
  - 别的项目/机器上已装的副本可以直接拷 `.zcode/skills/<技能名>/` 过来，不必重装。
  - 更新时按仓库的安装脚本重装（或按目录差异拷）；用前核对技能名和版本一致。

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

## 5. 外部来源登记

| 来源 | 位置/形态 | 处理方式 |
|---|---|---|
| **CANNBot 官方 skills**（提交 `490115a`，211 个技能 ~115M） | 用户级 `~/.zcode/skills/` | **只引用不 vendor**：入口与引用表见本目录 `README.md` / `cannbot-map.md` |
| **RSI skills package**（2026-12-10 导入，来源 `C:\7daytmp\rsi-skills-package`：`local/` 3 个自建技能 + `remote-agents/.agents/` 13 个远端技能 + `ascend_llm_cli` + `skill-eval`，539 文件） | 临时包，**可能被删** ⇒ 高价值部分已 vendor | 见下 |

**从 RSI skills package 已 vendor 的知识（不再依赖原包）**

| 目标知识库 | 来源技能 | vendor 内容 | 判定 |
|---|---|---|---|
| `skills/knowledge/ascend-deploy-knowledge/` | `local/vllm-ascend-deploy` | 提炼 `SKILL.md` + `references/{deployment-guide,parameter-tuning,version-matrix,model-weights,troubleshooting}.md` + `scripts/{env_probe.sh,gen_launch.py,verify_deploy.sh}` | **有用**：环境探测/参数清单/排障正是本项目手工在做的事 |
| `skills/knowledge/code-change-knowledge/` | `remote-agents/.agents/skills/vllm-ascend-model-adapter` | 提炼 `SKILL.md` + `references/{workflow-checklist,troubleshooting,multimodal-ep-aclgraph-lessons,fp8-on-npu-lessons,deliverables}.md` | **有用**：代码面 dummy→real 两段验证与 false-ready 判定 |
| `skills/knowledge/qwen-arch-tuning-knowledge/` | **另一个包**：`qwen3.8-skill-1202`（10 个 Qwen 架构专用技能，115 文件 / ~250KB，原路径 `C:\7daytmp\qwen3.8-skill-1202\qwen3.8-skill-1202`，2026-12-10 导入；**包内无 LICENSE / 作者 / commit 元数据**，许可未声明 ⇒ 仅内部参考、不外发） | 9 个 segment 的 `_source-workflow.md` + `_refs/*`：communication / gdn / hc / moe / qsa_decode / qsa_prefill / operator / ple / mtp；**multimodal 未 vendor**（本 run 只跑纯文本） | **最有用**：与本 run 同谱系（GDN/QSA/LI/MoE/PLE/HC 全在），每段带"工作流 + 优先级表 + 反模式 + 方法卡"；**其 worklog 数字一律是"他人实测（910C + Qwen3.8-Flash-Next，口径不同）"，不得当本 run 证据**；冲突以本 run 为准（该知识库 `SKILL.md §4` 有 6 条改写清单） |
| `skills/knowledge/se-knowledge/SKILL.md` §8 | `aisbench-devflow` / `ascend-llm-{router,plan,deployment,eval,release}` / `pr-checklist` / `ci-failure-triage` / `check-api-compat` | 归纳"判定语义 + 计量口径对照 + 幂等/归属纪律"（只取约束语言，不 vendor 技能本体） | **部分有用**：技能本体是给 AISBench 仓库提 PR 用的，与本 run 无关 |

**明确不 vendor 的（与本 run 无关，需要时按技能名回源）**

- `remote-agents/.agents/skills/vllm-ascend-release`（649 行发版管理，强依赖 `gh` 写 `vllm-project/vllm-ascend`）；
- `aisbench-devflow` / `pr-checklist` / `ci-failure-triage` / `check-api-compat`（PR/CI 流水线）；
- `local/rsi-ascend-deploy-eval`（92 文件/475KB、42 脚本的 deploy+bench 全链路）：链路与我们重复，且默认"缺权重联网下载 + 询问用户"与契约冲突；确实需要批量 deploy+bench 时，按它的 `job_spec/bindings → review_job → run.py` 形态回源；
- `local/rsi-ascend-auto-deploy`（规格驱动部署，设计可借鉴，链路同样重复）；
- `remote-agents/.agents/ascend_llm_cli`（v2 契约 CLI 源码，需 `pip install .`）、`skill-eval`（技能离线测评框架）、`skill-eval/template/demo-*`（空壳模板）。

**导入时必须做的口径改写（已写进两处 vendor 知识的 §0/§8）**：外部原文普遍"缺信息问用户、缺权重就联网下载、默认端口 8000、默认 `--enable-expert-parallel`/flashcomm1 必验"——本 run 一律改为：不提问、权重只读、端口由资源模块分配、EP 实测 off 更好、MTP 在本 fork 不可用。
