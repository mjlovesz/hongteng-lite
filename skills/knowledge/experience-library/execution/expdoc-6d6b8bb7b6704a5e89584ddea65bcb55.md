---
applies_when: 一台机器上并行跑多个 RSI 实验/多条 run、各自只分到部分 die；容器用 --privileged 起（默认不是 --pid host）；需要在实验之间切换或收尾停服务时。
conclusion: "共享机上的停服务/清残留一律限定在自有容器内执行（docker exec + pkill），起服务前按 die 用 npu-smi proc-mem 精确核对而不是宿主级 pkill；defunct 的 VLLM::Worker 是别人的僵尸，不占显存、无需也无法回收。"
created_at: "2026-12-09T19:22:30.640150+00:00"
cycle: 1
evidence: "exp5（run qwen4-35b-t2-r2，6173，我只有 davinci8/9/12/13 + 端口 31000）实测：起服务前 `npu-smi info -t proc-mem -i 4 -c 0/1`、`-i 6 -c 0/1` 四个查询全部 `No process in device`、HBM 3159/2897/3156/2892 MB → 直接起服务成功；探测期间邻居在 davinci0/1（~59 GB，AICore 81%）与 6/7（~60 GB，AICore 78%）上确有活着的 vllm；wrap_up 停服务时执行 `docker exec rsi-qwen4-35b-a3b-t2-exp5 bash -lc \"pkill -9 -f 'VLLM::Worker'; pkill -9 -f 'vllm serve'; pkill -9 -f EngineCore\"`，随后容器内 `ps -ef | grep -E 'VLLM|vllm'` 为空、`ss -ltnp | grep 31000` 无输出、`curl /health` 返回 000、宿主 npu-smi 全部 `No running processes found in NPU 0..7` 且 8/9/12/13 回落到 3160/2898/3156/2892 MB；期间宿主 ps 一直挂着多批 `[VLLM::Worker_TP] <defunct>`（别的容器的僵尸），未影响显存与重启。"
exp_id: exp5
experience_id: expdoc-6d6b8bb7b6704a5e89584ddea65bcb55
expired_review_id: review-5728043b8289473aafad1adc8e6a4c9c
incomplete:
  - valid_until

kind: execution
metadata: {}
not_applies_when: "整机独占、机器上只有自己一个服务时，宿主级 pkill 不会误伤（但仍建议用容器内 kill 保持口径一致）；容器若用 --pid host 启动，则 `docker exec pkill` 也能看到宿主全部进程，此时必须按 die/PID 精确指定而不能用 pkill -f。"
owner: EXPERIMENTER_exp5
project_visible: true
promotion:
  at: "2026-12-10T06:26:24.861320+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\execution\\expdoc-6d6b8bb7b6704a5e89584ddea65bcb55.md"
  status: promoted

reason: 宿主级 pkill 按进程名匹配，不看 die 归属，同机并行的其它实验进程同名；而我们分到的 die 是否干净，npu-smi 的 proc-mem/HBM 能直接回答，比盲杀安全且可验证。
review_expired: false
review_expired_at: "2026-12-09T20:21:28.271474+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.680553+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: "exp5 develop/wrap_up 实测（run qwen4-35b-t2-r2，机器 127.0.0.1:6173，容器 rsi-qwen4-35b-a3b-t2-exp5）"
source_message_id: msg-369bcffb7dc04d5d96d13b56468368f1
source_role: EXPERIMENTER_exp5
status: accepted
tags:
  - parallel-run
  - vllm
  - ascend
  - docker
  - pkill
  - process
  - npu-smi

title: "共享机上停/清 vLLM 服务必须限定在自己容器内（docker exec … pkill）并按 die 核对 npu-smi proc-mem，宿主级 pkill -9 -f 'VLLM::Worker' 会打死邻居实验"
valid_until: ""
---

同一台 6173 上并行跑着多条 RSI run/多个实验（本轮 exp0..exp5 + 另一条 run 的基线服务同时在用不同 die）。宿主级 `pkill -9 -f 'VLLM::Worker'` 是不分实验的：会连带杀掉别人正在 davinci0/1、6/7 上的 vllm worker，把邻居实验毁掉。正确做法两条：(1) 清残留/停服务只在**自己容器内**执行 —— 容器不是 --pid host，`docker exec <我的容器> bash -lc "pkill -9 -f 'VLLM::Worker'; pkill -9 -f 'vllm serve'"` 只能看到并杀掉本容器的进程，邻居不受影响；(2) 起服务前用**按 die 的精确核对**代替盲杀 —— `npu-smi info -t proc-mem -i <npu> -c <chip>` 对分到的每个 die 查询，返回 `No process in device` 且 HBM 回到 ~3 GB 基线即可起服务。注意宿主 ps 里的 `[VLLM::Worker_TP] <defunct>` 是别的容器的僵尸子进程：不占显存、pkill 回收不了，也不该由我们处理（真正的显存判据是 npu-smi 的 HBM 与进程表，不是 ps 里的 defunct 行）。另外 vllm worker 的进程名是 `VLLM::Worker_TP0_EP0` 这类，`pkill vllm` 匹配不到；停完要核验：`ss -ltnp | grep <port>` 无输出、`curl /health` 返回 000、宿主 npu-smi 上分到的 die 显示 `No running processes found in NPU <n>`。
