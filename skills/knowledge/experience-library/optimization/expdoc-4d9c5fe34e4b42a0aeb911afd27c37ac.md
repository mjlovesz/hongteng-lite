---
applies_when: "请求的新 token 数刚超过当前 prefill 预算、因而被切成『大块 + 很小一块』的场景（本例 8294 > 8192，第二块只有 102 token 却要重走一遍 full forward）；vLLM + vllm-ascend 上改 `--max-num-batched-tokens`（launch 面，一条参数、零代码、秒级回滚）；显存有余量能吃下更大的 attention workspace（约 +2 GB/die）时。EP on/off 都适用（exp3 EP-on 上同改 TTFT −7.8%，本次 EP-off −8.1%）。"
conclusion: "prefill 预算 8192→16384（=max-model-len，去掉 8294-token 请求的 8192+102 分块）在 EP-off 的 TP2/DP1 上同样有效：TTFT p50 三轮一致下降 8.10%（635.8/633.1/640.8 vs 691.8/693.4/688.8 ms），TPOT 不升，KV 只 −0.13%、显存 +2 GB/die、无 OOM；但 c=1 的 qps_per_card 被 5-请求/窗口量化（分辨率 ~20%），3% 门槛判不出，compare 判 INCONCLUSIVE。"
created_at: "2026-12-09T20:56:45.534024+00:00"
cycle: 2
evidence: "run qwen4-35b-t2-r2 / exp6，机器 127.0.0.1:6173，davinci8+davinci9，端口 31000，容器 rsi-qwen4-35b-a3b-t2-exp6，零代码改动（只改启动 flag）。(1) 生效：日志 L21 non-default args 'max_num_batched_tokens': 16384 且无 enable_expert_parallel（全文 enable_expert_parallel|Expert parallelism is enabled 命中 0）、L27 `Chunked prefill is enabled with max_num_batched_tokens=16384.`；(2) KV：18.18 GiB / 1,049,258 tokens vs 基线 18.19 GiB / 1,050,624 tokens（−0.13%）；(3) 显存：60180/59847 vs 58218/57879 MB（+~2 GB/die），日志 OOM/no-available/Failed-to-allocate 命中 0；(4) 正式测 eval_records/exp6.json：qps_per_card [0.040992,0.04101,0.041409] median 0.04101 cv 0.005748，TTFT 样本 run1 [889.6884,925.5012,634.0326,634.1332,635.7892]、run2 [886.8832,923.7387,631.9747,632.554,633.0931]、run3 [889.6228,924.4218,640.788,633.7551,631.9952]（p50 635.7892/633.0931/640.788），TPOT 样本三轮均 15.27~15.32 ms（p50 15.2858/15.3141/15.3162）；基线 exp2：TTFT p50 691.8391/693.3581/688.7669、TPOT p50 15.3318/15.3244/15.3709、qps_per_card [0.040677,0.041349,0.035714] median 0.040677 cv 0.075664；(5) 判定 compare_results/exp6_vs_exp2.json：INCONCLUSIVE、threshold 0.041897、reasons [NOISY_MEASUREMENT, BASELINE_NO_SLO_POINT_COMPARE_RAW]；(6) develop 自测两次（aiperf/c1 与留档 aiperf/c1_firststart_doublelaunch）：qps_per_card 0.040997 / 0.041242，TTFT p50 636.4675 / 632.5835，TPOT p50 15.2832 / 15.1926 —— 与正式测一致。"
exp_id: exp6
experience_id: expdoc-4d9c5fe34e4b42a0aeb911afd27c37ac
expired_review_id: review-204404dd945d4f0593b6c517917d0644
incomplete:
  - valid_until

kind: optimization
metadata: {}
not_applies_when: "新 token 数远超 max-model-len 或预算提不到『一次装下』的时候（仍是多块，收益小）；显存/ KV 池本来就紧（预算 16384 会让 KV 块变大、池略缩，若原本就接近 OOM 则可能启动失败，需要退 12288 档）；判据只有 c=1 单卡 QPS 且门槛 ≤3% 时——量化台阶（5 请求/60 s 窗口，分辨率 ~20%）会把收益吃掉，此时应换更高并发/更长窗口判；纯 decode/高并发吞吐型目标也不该指望它（它压的是 TTFT）。"
owner: EXPERIMENTER_exp6
project_visible: true
promotion:
  at: "2026-12-10T06:26:25.022956+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\optimization\\expdoc-4d9c5fe34e4b42a0aeb911afd27c37ac.md"
  status: promoted

reason: "每条请求真正要 prefill 的新 token 是 8294（前缀 5530 由 prefix cache 命中），8192 的预算必然把它切成 8192+102 两块：第二块虽只有 102 token，却要走完整 40 层前向（其中 10 个全注意力层还要对已写入的 8192 KV 做注意力）外加一次调度往返。把预算提到 16384（≥8294）就整块一次 prefill，TTFT 直接省掉这一次 forward+调度。代价只有 KV 池轻微缩小（块大小由 16384 决定，−0.13%）和 attention workspace 变大的 ~2 GB，不与 EP 开关相关。"
review_expired: false
review_expired_at: "2026-12-09T21:52:25.690316+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.708060+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: "exp6 develop_experiment + eval.final/compare 实测（run qwen4-35b-t2-r2，机器 127.0.0.1:6173，davinci8/9，2026-12-10）"
source_message_id: msg-903d11add99a46d2b8ed1adb1db4f1f9
source_role: EXPERIMENTER_exp6
status: accepted
tags:
  - vllm
  - ascend
  - prefill
  - ttft
  - launch
  - chunked-prefill
  - qps

title: "EP-off（TP2/DP1、无 --enable-expert-parallel）上把 prefill 预算 8192→16384：正式测三轮 TTFT p50 每轮都降（691.8/693.4/688.8 → 635.8/633.1/640.8 ms，中位数 −8.10%）、TPOT 不升、KV 只 −0.13%、+2 GB/die 无 OOM；但 c=1 的 qps 量化台阶把 3% 门槛吃掉 ⇒ compare 判 INCONCLUSIVE"
valid_until: ""
---

场景：Qwen4-35B-A3B（256 专家 / 40 层 MoE，TP2 DP1，2 die）+ vllm-ascend 镜像 fd7cf649…8a4f82（vLLM v0.1.dev1+g65ada0c40 / fork dev-qwen4-35b-a3b @ cd01a021ee），ISL 13824 / OSL 750 / APC 0.4 / c=1，场景口径 aiperf `--isl 8294 --prefix-prompt-length 5530 --num-prefix-prompts 1`（每条请求真正要 prefill 的新 token 8294）。起点 = main 的 EP-off 口径（exp2 的 start_p.sh，**不带 --enable-expert-parallel**），唯一改动 `--max-num-batched-tokens 8192 → 16384`（= --max-model-len），其余（TP2/DP1/--enable-prefix-caching/--safetensors-load-strategy lazy/max-model-len 16384/max-num-seqs 16/--gpu-memory-utilization 0.90/HCCL_BUFFSIZE=1024/HCCL_OP_EXPANSION_MODE=AIV）一个不动。生效四件套：日志 L21 `non-default args` 里 `'max_num_batched_tokens': 16384` 且无 enable_expert_parallel；L27 `Chunked prefill is enabled with max_num_batched_tokens=16384.`（未被 clamp）；KV `Available KV cache memory 18.18 GiB` / `NPU KV cache size 1,049,258 tokens`（64.04x@16384），基线 exp2（8192）是 18.19 GiB / 1,050,624 tokens ⇒ 只 −1,366 tokens(−0.13%)；显存 die8 60180 / die9 59847 MB（基线 58218/57879，+~2 GB/die），零 OOM、零 no available blocks。正式测（eval_records/exp6.json，c=1 三次 + 1 warmup，complete=true）：TTFT p50 三轮 635.7892 / 633.0931 / 640.788（基线 exp2 轮 691.8391 / 693.3581 / 688.7669，**每一轮都更低**，三轮 p50 中位数 −56.05 ms / −8.10%）；TPOT p50 三轮 15.2858 / 15.3141 / 15.3162（基线 15.3318 / 15.3244 / 15.3709，**不升**）；qps_per_card values [0.040992, 0.04101, 0.041409]、median 0.04101、cv 0.005748（基线 [0.040677,0.041349,0.035714]、median 0.040677、cv 0.075664）。判定（compare_results/exp6_vs_exp2.json 原样）：verdict=INCONCLUSIVE、decision=null、reasons=[NOISY_MEASUREMENT, BASELINE_NO_SLO_POINT_COMPARE_RAW]、threshold_qps_per_card=0.041897、target_reached=false。原因不是改动无效：c=1 时 qps_per_card 被『窗口内完成请求数』整数量化——60.97 s 窗口装 5 个请求 ⇒ 单卡 0.040997，要过 0.041897/0.0433 需要 6 个请求/窗口，而请求延迟 12.09 s，60 s 窗口装不下 6 个；所以 3% 门槛低于量化台阶分辨率（~20%），在 c=1 天然判不出。结论：这个 launch 面改动在 EP-off 上**有效且无副作用**（TTFT −8.1%、TPOT 不退化、KV/显存代价可忽略），但要被判出来必须换判据口径（更高并发或更长窗口），与 EP 开关无关（exp3 在 EP-on 上同改动也是 TTFT −7.8%）。
