---
applies_when: 一台机器上并行跑多条 RSI run；被测服务容器用 --privileged 起；只分到机器上部分 die（非 0 起头的 die，如 davinci8/9）。
conclusion: "--privileged 容器能看到全部 davinci 设备，必须显式 export ASCEND_RT_VISIBLE_DEVICES=8,9（宿主的 die 号）把服务锁在分配到的 die 上；不 pin 就会落到 davinci0/1 抢掉并行 run 的卡。"
created_at: "2026-12-09T15:54:34.185620+00:00"
cycle: 0
evidence: "6173 实测（rsi-ws-qwen4-35b-t2 / exp0）：容器 rsi-qwen4-35b-a3b-t2-exp0 用 --privileged --network host --device=/dev/davinci8:/dev/davinci8 --device=/dev/davinci9:/dev/davinci9 起，容器内 `ls -l /dev/davinci*` 仍列出 davinci0..davinci15、容器内 npu-smi info 也列出全部 16 chip。设 ASCEND_RT_VISIBLE_DEVICES=8,9 后容器内 torch.npu.device_count()=2（logical 0/1 都能 set_device 并算），vllm 起来后宿主 npu-smi：die8=58004MB、die9=57679MB，die0/1/2/3 仍是 3178/2883/3169/2883MB 基线值（并行 run 的 davinci0/1 未被触碰）；服务停掉后 die8/9 回落 3157/2896MB。"
exp_id: exp0
experience_id: expdoc-2df6fa5b60a2441daac1d88efeab1c06
expired_review_id: review-77614985f58c4311b5648f4f9362f21e
incomplete:
  - valid_until

kind: execution
metadata: {}
not_applies_when: 整机独占、或改用 ascend-docker-runtime 的 ASCEND_VISIBLE_DEVICES 做容器级设备隔离时（那时容器内 die 会重编号）。
owner: BASELINE_EXEC
project_visible: true
promotion:
  at: "2026-12-10T06:26:24.818585+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\execution\\expdoc-2df6fa5b60a2441daac1d88efeab1c06.md"
  status: promoted

reason: "--privileged 关闭了设备隔离，容器内 /dev/davinciN 与宿主同一批设备节点、编号不变，所以“只 --device 挂 8/9”并不能限制 vllm 取卡；限卡只能靠 ASCEND_RT_VISIBLE_DEVICES。"
review_expired: false
review_expired_at: "2026-12-09T16:33:28.857339+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.547982+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2
shared_status: shared
source: "baseline 环节实测（run qwen4-35b-t2，exp0，机器 127.0.0.1:6173）"
source_message_id: msg-31e6365cd7044bd493220c850a274ea9
source_role: BASELINE_EXEC
status: accepted
tags:
  - parallel-run
  - device-isolation
  - docker
  - privileged
  - ascend
  - vllm

title: 共享机器上用 --privileged 起 vLLM 容器必须显式 pin ASCEND_RT_VISIBLE_DEVICES 到分到的 die，否则抢别人的卡
valid_until: ""
---

docker run --privileged 会让容器看到宿主全部 /dev/davinci0..15（写 --device=/dev/davinci8:/dev/davinci8 之类并不会把别的 die 藏起来），因此“只挂了两张卡”这个心理预期是错的：容器内 die 号 = 宿主 die 号，vllm 若没有显式限卡就从 davinci0 开始取，会直接落到另一条并行 run 正在跑的 davinci0/davinci1 上，把对方服务毁掉。做法：起服务脚本里 export ASCEND_RT_VISIBLE_DEVICES=<宿主分到的 die 号>（本 run 是 8,9），并在起服务后用宿主 npu-smi info 核对显存只长在分到的 die 上、别的 die 维持基线值。
