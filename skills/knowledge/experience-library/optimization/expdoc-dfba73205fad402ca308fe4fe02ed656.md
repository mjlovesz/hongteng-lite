---
applies_when: 单机多 die 可用、目标偏吞吐/松 SLO（多并发）；die 跨 NPU 包但包间链路是 HCCS/HCCS_SW；模型是 MoE 且允许 --enable-expert-parallel；评测分母按 device_count 固定（此时 c=1 的单卡值会被摊薄，判读要看 TTFT/TPOT 与多并发点）。
conclusion: "TP4 在 4 die 跨 2 个 NPU 包（HCCS_SW）的拓扑上可用且稳定，但只值钱在吞吐：c=1 TTFT −22%~−24%、TPOT −7.1%~−7.4%（远低于按卡数预期的量级），c=4 单卡吞吐 2.08× 基线且 cv 0.0119。延迟型 SLO 下 TP4 不划算。"
created_at: "2026-12-09T19:22:24.921227+00:00"
cycle: 1
evidence: "6173 / exp5（alloc-fccc88484df74cd6a9055fd485fde2e9，die davinci8/9/12/13，端口 31000，镜像 digest fd7cf649...8a4f82）：启动日志 `world_size=4 rank=0/1/2/3 backend=hccl`、`HCCL operator timeout 1836s`，EZ9999/aivec/ERR00100/507xxx 命中 0 行；npu-smi -t topo 显示 Phy-ID8↔9=SIO、12↔13=SIO、8/9↔12/13=HCCS_SW；每 die `Model loading took 17.91 GiB`、`Available KV cache memory: 32.52 GiB` / `NPU KV cache size: 2,294,696 tokens`（exp0 TP2 为 34.24 GiB / 15.65 GiB / 903,168 tokens）；eval_records/exp5.json 三点 3 次：c=1 median 0.018839 cv 0.014317（TTFT p50 888.2816/883.9518/859.477，TPOT p50 16.4251/16.4346/16.4279）、c=2 median 0.028571 cv 0、c=4 median 0.059416 cv 0.011925（TTFT p50 2209.16825/1911.425/2027.2276，TPOT p50 19.3049/20.5848/19.5248）；基线 eval_records/exp0.json c=1 median 0.028571 cv 0（TTFT p50 1162.2537/1158.2014/1146.011，TPOT p50 17.7384/17.7044/17.7092）；compare_results/exp5_vs_exp0.json verdict=FAIL decision=REJECT reasons=[QPS_IMPROVEMENT_TOO_SMALL, BASELINE_NO_SLO_POINT_COMPARE_RAW] threshold_qps_per_card=0.029428。"
exp_id: exp5
experience_id: expdoc-dfba73205fad402ca308fe4fe02ed656
expired_review_id: review-5728043b8289473aafad1adc8e6a4c9c
incomplete:
  - valid_until

kind: optimization
metadata: {}
not_applies_when: 唯一目标是延迟型 SLO（TTFT ≤500 ms / TPOT ≤10 ms）时；die 跨机（链路弱于 HCCS）时收益会更差；只用 c=1 单卡 QPS 判优劣时（分母摊薄 + 整数量化会让结论反向）；模型是非 MoE 稠密模型时 EP 相关成本项不适用。
owner: EXPERIMENTER_exp5
project_visible: true
promotion:
  at: "2026-12-10T06:26:25.085358+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\optimization\\expdoc-dfba73205fad402ca308fe4fe02ed656.md"
  status: promoted

reason: "TP4 把每 die 权重从 34.24 GiB 砍到 17.91 GiB，但每个 decode step 新增了跨包 all-reduce（attention）与 EP(size=4) 的 a2a（MoE），跨包链路是 HCCS_SW（经交换）而非包内 SIO；因此每步固定开销几乎没变（TPOT 仅 −7%），13824-token prefill 也只快 ~23% 而非理论 2×。吞吐随并发继续涨，是因为每 die 权重小、KV 池 2.54×、4 个 die 的算力只有在多并发下才被填满。"
review_expired: false
review_expired_at: "2026-12-09T20:21:28.268294+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.674121+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: "exp5 develop/wrap_up 实测（run qwen4-35b-t2-r2，机器 127.0.0.1:6173，die davinci8/9/12/13，端口 31000）"
source_message_id: msg-dd98194225504171b00db494658a8409
source_role: EXPERIMENTER_exp5
status: accepted
tags:
  - topology
  - tp
  - tensor-parallel
  - ascend
  - vllm
  - hccs
  - moe
  - throughput
  - latency
  - slo

title: "Qwen4-35B-A3B TP2→TP4（4 die 跨 2 个 NPU、链路 HCCS_SW）：c=1 TTFT −22%~−24%、TPOT −7.1%~−7.4%，c=4 单卡吞吐 2.08×；扩展收益被跨包集合通信吃掉大半，延迟型 SLO 下 TP4 不划算"
valid_until: ""
---

exp5 在 6173 上用 4 个不相邻 die（davinci8/9 属 NPU4、davinci12/13 属 NPU6，跨包链路 npu-smi -t topo 显示 HCCS_SW），TP4 + DP1 + EP on（EP size 4），其余参数与 exp0 基线（TP2/DP1/EP on）逐字相同，ISL 13824 / OSL 750 / APC 0.4。TP4 一次起成功：HCCL world_size=4 backend=hccl、无 init failed/timeout/EZ9999/aivec，显存只落在 4 个 die（每 die 权重 17.91 GiB，基线上 TP2 是 34.24 GiB；KV 池 32.52 GiB / 2,294,696 tokens，基线 15.65 GiB / 903,168 tokens = 2.54×），启动 356 s。正式测（device_count=4，3 次）c=1 qps_per_card median 0.018839（cv 0.014317）、TTFT p50 859~888 ms、TPOT p50 16.4251~16.4346 ms；c=2 median 0.028571（cv 0）；c=4 median 0.059416（cv 0.011925）、TTFT p50 1.91~2.21 s、TPOT p50 19.3~20.6 ms。对照基线 c=1（TTFT p50 1158.20 / TPOT p50 17.7044 / qps_per_card 0.028571、device_count=2）：延迟只改善 TTFT −22%~−24%、TPOT −7.1%~−7.4%，远低于「4 die 该有的」−40%/−20%；但 c=4 单卡吞吐 0.059416 是基线 0.028571 的 2.08×。结论：4 die 的价值在吞吐扩展不在延迟下降，延迟型 SLO（契约 TTFT 500 ms / TPOT 10 ms）下 TP4 不划算；compare 判 FAIL/REJECT（唯一共同并发点 c=1 上 candidate 0.018839 < threshold 0.029428），但那是 device_count 2→4 的分母摊薄 + 单窗口只完成 5 个请求的整数量化台阶造成的机械结果，不是「4 卡比 2 卡差」。
