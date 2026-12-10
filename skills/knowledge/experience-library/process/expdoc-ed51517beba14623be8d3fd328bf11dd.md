---
applies_when: RSI 多轮调优 run 的 SE 出卡与复盘；尤其是同一台机器多实验并行、工具链有已知坑的场景
conclusion: 经验库对避坑/加速有效但对发现收益无效；且引用靠自觉会失效。把通用铁律脚本化加出卡前强制检索，才能让经验真正影响执行。
created_at: "2026-12-10T06:18:04.147615+00:00"
cycle: 3
evidence: "experience.metrics: citations 23 / declarations 23 / undeclared 0 / hit exec 17-21 (81%) opt 12-21 (57%)；eval_bridge 复发见 exp3 第5节、exp4 第10节坑1、exp8 第8节遗留4；漏引 expdoc-9e2d7e98 / expdoc-2706130d / expdoc-c886b8d8 均 0 citation；错误固化 expdoc-c6eb64e0 / expdoc-3c651608 / expdoc-55880579 三条 project_accepted 与第 3 轮实测（import 35s 出 sqlite、export 卡在 host 段）冲突。"
exp_id: se_self_evolution_round3
experience_id: expdoc-ed51517beba14623be8d3fd328bf11dd
incomplete:
  - valid_until

kind: process
metadata: {}
not_applies_when: 单轮一次性实验；或经验库条目少于 10 条的冷启动期（此时先积累再谈强制检索）
owner: SE
patch_pending: false
project_visible: true
promotion:
  at: "2026-12-10T06:26:25.098816+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\process\\expdoc-ed51517beba14623be8d3fd328bf11dd.md"
  status: promoted

reason: 引用 40/45 但仍有 3 次同坑复发（eval_bridge），5 条零引用中 3 条是漏引，且一条错误经验被固化为 project_accepted 并误导两轮，说明记得不足以约束执行。
review_expired: false
review_id: review-e9ac117618034c01b1810a3cac3b5e14-2
review_note: ① expdoc-325d6d12：修正版 prof 取证经验（import 快 / export 只卡 host 段 / .gz 是 CPU-only 截断件 / sqlite 直读重建 + 图节点未解析占比），替代被 reject 的两条错误结论；② expdoc-ed51517b：SE 自进化流程提案（铁律脚本化 preflight + 出卡前强制检索），仅提案，不改 skills。
reviewed_at: "2026-12-10T06:34:36.542611+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: SE 自评（qwen4-35b-t2-r2 第 3 轮后），数据取自 experience.metrics / experience.list / 60 份实验回报
source_message_id: msg-7d47b8bb15e144249e14028811bd6fc6
source_role: SE
status: accepted
tags:
  - process
  - preflight
  - experience-citation
  - se
  - self-evolution
  - skills-proposal

title: SE 出卡两件前置：铁律脚本化 preflight + 出卡前强制 experience.list（把引用变成执行）
valid_until: ""
---

本 run（qwen4-35b-t2-r2）复盘发现：经验库 45 条、40 条有引用、undeclared=0，机制合规；但 (1) eval_bridge 跨实验回放已有 2 条经验、19 次引用，exp3/exp4/exp8 仍各踩一次 —— 引用不等于执行；(2) 5 条零引用条目里 3 条是 SE 该引没引（greedy 2/8 自噪声、斜率法是上界、aiperf 挂死精确 kill），因为检索发生在写卡之后而非之前；(3) 一条错误经验（本镜像 prof 只能 raw 兜底，其实是 msprof.py import 35 秒可出 sqlite）被存成 3 条 project_accepted，直接把 SE 引向放弃 prof 两个轮次并浪费一张卡。提案：a) 把通用铁律固化成每实验必跑的 cmd/preflight.sh（die pin 断言 / pgrep 双断言 / 小于 200 token 探针长度校验 / local_out tag 唯一性 / bit-exact 自噪声基线 / 编译缓存清理）；b) 在 plan-round 与 review-round 事务技能里加一条硬步骤：出卡前先 experience.list(kind=optimization) 与 (kind=execution)，并在每张卡里写明引用了哪条、防哪个坑、证据路径，然后才写 cited_experiences；c) 经验条目增加验证等级与最后复核轮次，超过 N 轮未复核自动降级为 hypothesis，能力缺失类结论必须写成可测边界而不是不可用。
