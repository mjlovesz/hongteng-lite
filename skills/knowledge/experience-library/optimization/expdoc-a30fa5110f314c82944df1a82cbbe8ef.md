---
applies_when: "Qwen4-35B-A3B 这类「路由专家 + shared expert」MoE 在 Ascend 910 上跑 TP4/TP2 且 EP off（MoE 走 TP 分片 + 一次 all-reduce）、目标指标是 decode/TPOT 或吞吐、且预算是「零代码 launch 面」时；KV 池充裕（本卡 35 GiB、峰值 <1%）时叠加无容量风险。"
conclusion: "multistream_overlap_shared_expert 在 Qwen4-35B-A3B（TP4+EP off）上确实生效并真实降低 decode 步长：TPOT p50 −2.2~2.8%、隐含单请求延迟 −1.8%，零 KV 容量代价；代价是 prefill 抢核导致 TTFT 热态 +6.4~7.8%。对 decode 主导 / TPOT 优先场景是正收益，对 TTFT 敏感或延迟型 SLO 不足（3% 门槛判 FAIL）。"
created_at: "2026-12-10T00:16:41.957248+00:00"
cycle: 3
evidence: "run qwen4-35b-t2-r2 / exp11（6173，davinci8-11，31000，TP4+EP off，镜像 fd7cf649…8a4f82）：base 探针 TTFT p50 575.20825 / TPOT p50 14.53525 / 隐含延迟 11462.111；A 档三次探针 TPOT 14.12795 / 14.146 / 14.20495、隐含延迟 11258.719 / 11209.182 / 11256.027、TTFT p50 676.88（含 734.0 离群，热态 618~619）/ 613.83（热态 610.7~614.0）/ 616.52（热态 610.9~619.4）；正式测 c=1 三轮 TTFT 615.31/616.06/617.07、TPOT 14.191/14.200/14.212；compare_results/exp11_vs_exp9.json：FAIL/REJECT、candidate_latency_ms median 11252.1608 vs baseline 11460.93795、threshold 11117.11、reasons [LATENCY_IMPROVEMENT_TOO_SMALL, BASELINE_NO_SLO_POINT_COMPARE_LATENCY]；KV 35.05 GiB / 2,473,984 tokens（base 35.06 GiB / 同 token 数）；日志 shared_experts.py:804 验证行 A 档 1 次、base 0 次；EZ9999/aivec/OOM/RuntimeError 全 0。"
exp_id: exp11
experience_id: expdoc-a30fa5110f314c82944df1a82cbbe8ef
expired_review_id: review-55a20f61bcd043bfaa264619f57afa51
incomplete:
  - valid_until

kind: optimization
metadata: {}
not_applies_when: "目标 SLO 对 TTFT 敏感（本卡 TTFT 热态 +6.4~7.8%，若红线是「任一项退化 >2% 即失败」则不适用）；EP on 或 MLA/DSA 类模型未验证；若同时开 enable_fused_mc2=1 会被互斥 validator 强制关掉该 flag；只靠这一档过不了 −3% 的延迟门槛（实测 −1.8%）。"
owner: EXPERIMENTER_exp11
project_visible: true
promotion:
  at: "2026-12-10T06:26:25.050070+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\optimization\\expdoc-a30fa5110f314c82944df1a82cbbe8ef.md"
  status: promoted

reason: "共享专家计算搬独立流后与路由专家重叠：decode 临界路径变短（每 step −0.33~0.41 ms），prefill 因 compute-bound 抢 AICore 变慢（+40~70 ms）；osl 750 时 decode 收益 749×0.39 ≈ −290 ms 远大于 TTFT 代价，故隐含延迟净 −1.8%，但达不到 −3% 门槛。"
review_expired: false
review_expired_at: "2026-12-10T00:49:20.806004+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.758595+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: "exp11 develop + wrap_up 实测（run qwen4-35b-t2-r2，机器 127.0.0.1:6173，davinci8/9/10/11，端口 31000，2026-12-10）"
source_message_id: msg-747c2c60e11c4a848b05bb734d445f68
source_role: EXPERIMENTER_exp11
status: accepted
tags:
  - vllm
  - ascend
  - moe
  - shared-expert
  - multistream
  - additional-config
  - tpot
  - decode
  - ttft
  - launch
  - qwen4
  - negative-result

title: "Qwen4-35B-A3B（TP4/DP1、EP off）上 --additional-config multistream_overlap_shared_expert=true：c=1 TPOT p50 −2.2~2.8%（14.52→14.13~14.21 ms）但 TTFT 热态 +6.4~7.8%（575→611~619 ms），隐含单请求延迟只 −1.8%（11462→11252 ms），3% 门槛判 FAIL/REJECT；KV 池不变（35.05 vs 35.06 GiB）"
valid_until: ""
---

场景：Qwen4-35B-A3B / Ascend 910（6173）/ 镜像 digest fd7cf649…8a4f82（容器 Image id sha256:c2e4c4ea…）/ TP4 + DP1 + **无 --enable-expert-parallel**（main=5045b41=tag exp9-merged 口径）/ 4 die = davinci8,9（NPU4 包内 SIO）+ davinci10,11（NPU5 包内 SIO），两对之间 HCCS_SW / 端口 31000 / ISL 13824、OSL 750、APC 0.4。

做法（零代码，launch 面）：把 exp9 的 start_p.sh 完整拷贝，只加 `--additional-config '{"multistream_overlap_shared_expert": true}'`；对照组（同 die、同端口、无 additional-config）另起一次。两档各自完整重启（初始化期开关）。

实测（同机同卡对照，7 组数据一致）：
- 对照 base：c=1 TTFT p50 575.208 / TPOT p50 14.5353 / 隐含延迟 11462.1 ms（6 请求，qps_per_card 0.021639）
- A 档探针三次：TPOT p50 14.128 / 14.146 / 14.205（−2.80% / −2.68% / −2.27%），隐含延迟 11258.7 / 11209.2 / 11256.0（−1.78% / −2.21% / −1.80%），TTFT 热态 611~619 ms（+6.4~7.8%）
- A 档正式测 3 轮（c=1）：TTFT p50 615.31 / 616.06 / 617.07、TPOT p50 14.191 / 14.200 / 14.212；compare：candidate_latency_ms median 11252.16 vs baseline 11460.94、门槛 11117.11 ⇒ verdict FAIL / decision REJECT / reasons [LATENCY_IMPROVEMENT_TOO_SMALL, BASELINE_NO_SLO_POINT_COMPARE_LATENCY]
- TPOT 样本区间 14.10~14.22 与 base 的 14.52~14.56 完全不重叠 ⇒ 不是噪声；qps_per_card +3.6~6.8% 不可当吞吐结论（都是 6 请求、窗口 65~69 s，窗口量化）
- KV：A 档 Available KV cache memory 35.05 GiB / 2,473,984 tokens，base 35.06 GiB / 同样 token 数 ⇒ 重叠不吃容量
- 生效硬证据：A 档日志 1 次 `[shared_experts.py:804] [fused_moe/layer] Shared expert split computation validation passed. Integrated and split-path results are consistent.`（该行只在 flag=True 时安装的 validate_consistency 包装里打印），**base 档 0 次**；non-default args 回显 'additional_config': {'multistream_overlap_shared_expert': True}；enable_fused_mc2 互斥 warning 0 次（默认 enable_fused_mc2=0，不会被联动关掉）

机理：共享专家的 gate_up/act/down 被搬到独立流与路由专家重叠。prefill 是 compute-bound，两路抢 AICore ⇒ prefill 变慢（TTFT +40~70 ms）；decode 每 step 临界路径变短 ⇒ TPOT 稳降 0.33~0.41 ms/step，osl=750 时 749×~0.39 ≈ −290 ms，扣掉 TTFT 仍净赚 → 隐含延迟 −1.8%。TTFT 只占隐含延迟 5.1%，所以「方向对、量级差最后 0.8%」。
