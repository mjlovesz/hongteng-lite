---
applies_when: Ascend 单机多 die 上跑 vLLM/vllm-ascend 的 MoE 或稠密模型，想用 prefill 上下文并行（PCP）把 TTFT 打下来；尤其当 die 组合横跨两个以上 NPU 包、或 PCP 组内 rank 落在不同包时。
conclusion: "TP2×PCP2 在 Ascend NPU 上可运行但净负收益：TTFT 仅 −7%（未进 500 ms SLO），TPOT +13%（越过 >18 ms 失败线），单卡吞吐 c=1 −24.2% / c=4 −27.9%，compare 判 FAIL/REJECT。"
created_at: "2026-12-09T20:55:48.069987+00:00"
cycle: 2
evidence: "exp7：c=1 TTFT p50 822.4 ms（探针）/802.6~807.1 ms（final 三轮），TPOT 18.59 ms；c=4 qps_per_card median 0.042856；compare exp7_vs_exp5 verdict=FAIL decision=REJECT threshold=0.061198；prefill_throughput_per_user p50=16852 tok/s vs main 口径 ~12k；日志 VLLM::Worker_PCP0_TP0 等 4 个 worker、world_size=4；npu-smi info -t topo 显示仅相邻 Phy-ID 为 SIO。"
exp_id: exp7
experience_id: expdoc-ceae4b55ad9341cfb594d8e7dc369285
expired_review_id: review-204404dd945d4f0593b6c517917d0644
incomplete:
  - valid_until

kind: optimization
metadata: {}
not_applies_when: PCP 组内 rank 全在同一 NPU 包内（SIO 链路）、或场景是 prefill 占比极高且 decode 允许更慢时，本条的负面对比不直接成立，需要重测。
owner: EXPERIMENTER_exp7
project_visible: true
promotion:
  at: "2026-12-10T06:26:25.071837+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\optimization\\expdoc-ceae4b55ad9341cfb594d8e7dc369285.md"
  status: promoted

reason: "prefill 确实并行化了（prefill 段 ≈ −29%），但 decode 每 step 多 2.2~3.3 ms，且 PCP 组的两个 rank 恰好跨 NPU 包、只能走 HCCS_SW，通信代价吃掉全部收益；4 die 的 exp7 反而比 2 die 的 exp2（TP2 EP-off）TTFT +19% / TPOT +21%。"
review_expired: false
review_expired_at: "2026-12-09T21:52:25.678854+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.688661+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: exp7（run qwen4-35b-t2-r2，第 2 轮卡 02）
source_message_id: msg-f7ba17f212e5470daed0bc56dee7bbe2
source_role: EXPERIMENTER_exp7
status: accepted
tags:
  - pcp
  - prefill
  - context-parallel
  - topology
  - vllm-ascend
  - ascend
  - qwen4
  - hccs
  - ttft
  - tpot
  - slo
  - negative-result

title: "Qwen4-35B-A3B 上 TP2×PCP2（prefill 上下文并行）在 Ascend NPU 可跑但净负收益：prefill −29% 被 decode TPOT +13% 与跨包 HCCS_SW 通信吃掉；PCP rank 对恰好跨包是关键"
valid_until: ""
---

在 vllm-ascend 镜像 digest fd7cf649…8a4f82（vLLM 0.1.dev1+g65ada0c40）上给 Qwen4-35B-A3B 加 --prefill-context-parallel-size 2（--tensor-parallel-size 2 --data-parallel-size 1，EP off，world=TP2×PCP2=4 rank，占 davinci10/11/12/13，端口 31001）。PCP 确实被 NPU 后端实现了：启动参数回显 prefill_context_parallel_size=2，world_size=4 backend=hccl，worker 进程名同时带两维 VLLM::Worker_PCP0_TP0 / PCP0_TP1 / PCP1_TP0 / PCP1_TP1，无任何 PCP/DCP ValueError、无 NotImplementedError、无 NPU 不支持报错，A 档一次起成功（无 OOM），/health 200，greedy 长 prompt 两跑逐字一致。但收益为净负：相对基线 exp5（TP4，4 die，c=1/2/4）c=1 TTFT p50 884→822.4 ms（仅 −7.0%，离 SLO 500 ms 很远），TPOT p50 16.43→18.59 ms（+13.1%，越过「>18ms 说明 PCP 影响到 decode」的失败线），单卡吞吐 c=1 −24.2%、c=4 −27.9%；eval.final 三轮后 compare 判 FAIL/REJECT（candidate median 0.042856 vs baseline 0.059416，threshold 0.061198）。机制：prefill 段其实变快了——prefill_throughput_per_user p50=16852 tok/s（8294 token ≈ 492 ms），main/exp2 的 TP2 口径约 12k tok/s（≈691 ms），约 −29%；但 (a) decode 每 step 被抬高 2.2~3.3 ms，(b) rank→die 映射把 PCP 这一维恰好放在跨包侧：TP 对 {rank0,rank1}=NPU10+NPU11（NPU5 包内）、{rank2,rank3}=NPU12+NPU13（NPU6 包内），PCP 对 {rank0,rank2}=NPU10↔NPU12、{rank1,rank3}=NPU11↔NPU13，而 npu-smi info -t topo 显示除相邻 Phy-ID 的 SIO 外全部 HCCS_SW，PCP 的集合通信只能走低速链路。与 main 口径 exp2（TP2+EP off，2 die，c=1 TTFT 691.8 / TPOT 15.33）比，本卡花 4 个 die 反而 TTFT +19%、TPOT +21%。结论：PCP 不是把 TTFT 打进 SLO 的可行手段，除非能把 PCP 组整体放在同一 NPU 包内（SIO 链路）且 prefill 占比更高。
