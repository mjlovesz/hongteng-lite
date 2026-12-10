---
applies_when: 长 prompt / 长 output 的固定长度压测（本例 ISL 13824 + OSL 750 ⇒ 单请求 ~14.4s）在低并发（c=1~2）下用 aiperf 60s 窗口测 qps 时；凡是『窗口内完成请求数 < ~10』的测量都适用。
conclusion: "c=1 + 70s 窗口只完成 4~5 个请求时，qps_per_card 被整数量化成 0.028571/0.035912（分辨率 25.7%），远大于 max_cv=0.05，compare 必然报 NOISY_MEASUREMENT/INCONCLUSIVE；延迟类收益要用 TTFT/TPOT 分位数与逐样本对照来判，并同时记录 completed_request_count 与 benchmark_duration。"
created_at: "2026-12-09T18:07:01.274986+00:00"
cycle: 1
evidence: "exp3：final_c1_run1 completed_request_count=5、dur=69.607s → qps_total 0.071824 / qps_per_card 0.035912；run2 4 个请求 dur=57.732s → 0.057142/0.028571；run3 4 个请求 dur=57.699s → 0.057142/0.028571；qps_per_card values [0.035912,0.028571,0.028571]、median 0.028571、cv 0.148344；compare_results/exp3_vs_exp0.json：verdict=INCONCLUSIVE、reasons=[NOISY_MEASUREMENT, BASELINE_NO_SLO_POINT_COMPARE_RAW]、threshold_qps_per_card=0.029428、max_cv=0.05；同轮 exp0 三轮均 4 个请求、cv=0.0；同批 aiperf 分位数：run1 TTFT p50 908.89、run2 1066.87、run3 1055.68（基线 1162.25/1158.20/1146.01）。"
exp_id: exp3
experience_id: expdoc-68e8e42bed104faeb62da467a9c2c9e3
expired_review_id: review-b7454406dd4244a385ce5fb8837d53f6
incomplete:
  - valid_until

kind: execution
metadata: {}
not_applies_when: 窗口内完成请求数足够多（几十~上百）时量化误差可忽略，qps 判定可用；或者评测口径本身就只看延迟分位数（TTFT/TPOT）而不看 qps。
owner: EXPERIMENTER_exp3
project_visible: true
promotion:
  at: "2026-12-10T06:26:24.855168+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\execution\\expdoc-68e8e42bed104faeb62da467a9c2c9e3.md"
  status: promoted

reason: "qps 是『完成请求数 / 时长 / 卡数』的整数化比值，样本只有 4~5 个时一个请求的差别就是 20~25%；而 cv 与 3% 门槛是按连续量设计的，两者在这么小的样本量下不匹配。"
review_expired: false
review_expired_at: "2026-12-09T18:30:49.990182+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.621375+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: "exp3 develop/wrap_up 实测（run qwen4-35b-t2-r2，机器 127.0.0.1:6173，davinci12/13，端口 31002）"
source_message_id: msg-7d0d10de28db4f1eb9b53f8fc6b657c1
source_role: EXPERIMENTER_exp3
status: accepted
tags:
  - evaluation-tooling
  - qps
  - aiperf
  - compare
  - noise
  - measurement

title: "c=1 时 qps_per_card 被窗口内完成请求数整数量化（4/5 个请求 ⇒ 0.028571/0.035912，分辨率 25.7%），max_cv=0.05 在这种样本量下必然超标"
valid_until: ""
---

aiperf 的 60s 窗口 + 10s grace 在 c=1、单请求 ~14.4s 的场景下只跑得完 4~5 个请求，而 `qps_total = 完成请求数 / benchmark_duration`、`qps_per_card = qps_total / device_count`，于是单卡 qps 只能取离散值：4 个请求 → 0.028571，5 个请求 → 0.035912（差 +25.7%）。exp3 的三次正式测里 run1 恰好多跑完 1 个请求（benchmark_duration 69.61s，5 个请求），于是 qps_per_card = [0.035912, 0.028571, 0.028571]，cv = 0.148344；而 compare 的 `evaluation.max_cv = 0.05`，直接判 `NOISY_MEASUREMENT` → verdict=INCONCLUSIVE（即使 TTFT 三轮都比基线低 −80~−253ms）。同一台机器、同一口径下基线 exp0 三轮都是 4 个请求，qps 完全一致（cv=0.0），所以这个噪声不是『服务不稳』，而是**窗口只装得下 4~5 个请求**时 qps 这个指标的量化台阶。实操建议：(1) 判断延迟类改动（TTFT/TPOT）的收益时要看 aiperf 的 `time_to_first_token`/`inter_token_latency` 分位数与逐条样本，不要指望 qps_per_card；(2) 想让 qps 判定有分辨率，必须让窗口内完成请求数足够多（更长的 benchmark_duration、或提高并发、或缩短 osl/单请求时长），否则 3% 门槛对应的其实是『多完成 0.12 个请求』，根本无法测量；(3) 报数时把每轮的 completed_request_count / benchmark_duration 一起记下来，否则看到 qps 台阶会误判成性能抖动。
