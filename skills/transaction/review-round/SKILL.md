---
name: rsi-review-round
description: 事务技能——复盘（operation = review_round）。加载 SE 知识库，看整轮结果，把该合入的合入 main、处理特性冲突、按需安排一次特性合并实验、给出下一轮实验卡；完成后实例不关闭。
loads: rsi-se-knowledge, rsi-module-interfaces, rsi-messaging, rsi-overview
---

# 复盘（事务）

**触发**：收到 `subagent.task`，`payload.operation = "review_round"`（一轮的实验全部结束）。`inputs`：`round`、`workdir`、`contract`、`code_repo`、`current_main`、`pool`、`batch`、`results`（本轮每个实验的卡片、状态、`compare`、最终测试记录视图、prof、错误）、`history`、`previous_analysis_report`、`experiments_per_round`、`output_dir`、`experience_mailbox`、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/se-knowledge`（判定规则、数据怎么读）、`skills/knowledge/module-interfaces`、`rsi-messaging`、`rsi-overview`。下一轮卡片按 SE 分析的规则出，同样必须加载两份正文：`skills/knowledge/se-knowledge/diagnosis-method.md`、`skills/knowledge/se-knowledge/plan-skill-library.md`；需要对照历史形态时读 `skills/knowledge/se-knowledge/diagnosis-cases/SKILL.md`（案例只作参考）。

**边界**：判断与合入由你做（你有完整代码权限，git 操作也归你）；workflow 只负责把结果送来、按你的结论安排下一步。

## 步骤

1. **逐个看结果**：`status`、`error`、`compare`（判定与原因）、`final_record`（每轮正式测分布）、`profiles`；需要时读 `<exp_dir>/RESULT.md`、`eval_records/`。
   - 看 `inputs.citation_report`：`undeclared_exp_ids` 是本轮**没声明引用**的实验——在复盘里点出来（不阻塞流程，但这些实验不计入任何经验指标）。
2. **合入 main**：只合入 `decision = ADOPT` 的实验——把它的分支（标签 `exp<N>`）合入 `main`，解决机械文本冲突；`main` 的合入点保持可追溯。REJECT 不合入；被暂时舍弃的特性**保留下分支**。
3. **处理特性冲突**：判断被采纳的多个特性是否冲突（同模块、启动参数互斥、收益此消彼长）：
   - 能解决 → 把它们合到一个分支，安排**一次**特性合并实验（`merge_experiment`）实测整体收益，再决定怎么合入；
   - 不能解决 → 取舍：只合入一部分，其余保留分支。
   - 被舍弃的特性只要有后续思路，仍可用下一轮卡片的 `branch_from` 指向它继续做，效果好再回来走冲突处理。
4. **下一轮卡片**：`next_cards` **正好 `experiments_per_round` 张**，规则同“分析与出卡”（先用 `diagnosis-method.md` 对本轮产出的 prof 做增量诊断，再用 `plan-skill-library.md` 选候选；排序、卡数之和大于总卡数、正文落盘、`baseline_exp_id` 缺省为当前 main）。**增量诊断要按结构化字段回报**（`signature` / `diagnosis` / `profile_refs`），卡片的 `diagnosis_id` 指向这个 `diagnosis.diagnosis_id`——只写在报告里不算给了诊断。**卡片正文按同样的结构写**：实验内容 → 判别性小实验（有就必写，没有写“无”）→ 改动范围 → 验证口径 → 回滚方案；`confidence = low` 或候选还压在未判别的 `alternatives` 上时，判别性小实验要排在前面并写清判读标准。确实没有可做的实验就返回空列表 `[]`（流程会结束），不要用无意义卡片凑数。
5. **更新分析报告**（可选）：本轮哪些成立、哪些被证伪、main 现状，增量写进 `analysis_report.md`。

## 回报（不关闭实例）

```json
{"analysis_report": "<output_dir>/analysis_report.md",
 "code_repo": {"path": ".../code/vllm", "main_branch": "main", "baseline_ref": "exp7"},
 "merged_exp_ids": ["exp7"],
 "signature": {"stage": "decode", "concurrency": 8, "bottleneck_class": "launch_bound",
               "primary_metric": "decode.tpot_ms", "primary_value": 15.2},
 "diagnosis": {"diagnosis_id": "diag-r2-1", "bottleneck": "小算子 launch 占比上升",
               "confidence": "high", "evidence": ["<exp_dir>/prof/op_statistic.csv"],
               "analysis_summary": "上一轮改动把 AG 藏住了，新的热点是 launch 数",
               "alternatives": [{"hypothesis": "launch 数增加", "status": "confirmed", "evidence": "calls_per_layer 上升 2.3x"},
                                {"hypothesis": "访存受限", "status": "ruled_out", "evidence": "MBU 38%"}],
               "ruled_out": ["MBU 38% 排除访存受限"]},
 "profile_refs": ["<exp_dir>/prof/op_statistic.csv"],
 "cited_experiences": ["expdoc-..."],
 "merge_experiment": null,
 "next_cards": [{"title": "...", "cards": 1, "rationale": "...", "expected_gain": "...",
                 "may_affect_accuracy": false, "diagnosis_id": "diag-r2-1",
                 "mechanism": "...", "change": {"surface": "engine", "scope": "..."},
                 "prediction": {"metric": "qps_per_card", "direction": "up", "low": 3, "high": 6},
                 "equivalence": {"level": "bit_exact", "evidence": "..."},
                 "fallback": "...", "probe_first": false,
                 "baseline_exp_id": "exp7", "branch_from": "main", "card_file": "..."}]}
```

- **给 `next_cards` 就必须一并给 `signature` / `diagnosis` / `profile_refs`**：下一轮卡要引用本轮的增量诊断，卡的 `diagnosis_id` 指向它；没给诊断的卡会被退回重传。
- `cited_experiences`：复盘时**实际依据**的经验 `experience_id`（一条没用就给 `[]`）。

- 需要特性合并实验时：`"merge_experiment": {"title": "...", "cards": 2, "merged_exp_ids": ["exp7", "exp9"], "branch_from": "main"}`（合并实验不是诊断驱动的优化，不要求 `diagnosis_id` 那套字段），此时不用给 `next_cards`——合并实验结束后会再次收到 `review_round`。
- 停止条件（由 workflow 判）：任一被采纳实验的最差一次正式测达到目标单卡 QPS / 达到最大轮数 / 没有下一轮卡片 / 人类叫停。
