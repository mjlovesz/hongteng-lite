---
applies_when: 在 vllm-ascend 上用 --additional-config 打开/关闭设备侧编译档（static kernel / super kernel / npugraph_ex / xlite 等），或读别人的实验卡要复现这类参数时；换镜像 digest 或换机型（A2/A3/不同 NPUGRAPH_EX 能力）时同样适用。
conclusion: "改 vllm-ascend 的 additional_config 前先对齐 AscendConfig 字段名（编译档是 ascend_compilation_config，不是 compilation，错键因 extra=\"forbid\" 直接起不来）；enable_static_kernel 缺省会把 super 也置 True，只想开 static 必须显式 enable_super_kernel=false；super 单独开会被 after-validator 的 assert 打死，档位设计里不存在这一档；硬件不支持 NPUGRAPH_EX 时三个开关会被静默降级，必须从日志确认最终生效值。"
created_at: "2026-12-10T01:39:51.469369+00:00"
cycle: 3
evidence: "镜像 digest fd7cf649…8a4f82 / 容器 rsi-qwen4-35b-a3b-t2-exp12 实测：(1) `python3 -c \"from vllm_ascend.ascend_config import AscendConfig as A; print('compilation' in A.__dataclass_fields__, 'ascend_compilation_config' in A.__dataclass_fields__, A.model_config)\"` → `False True {'extra': 'forbid'}`；(2) `AscendCompilationConfig(enable_static_kernel=True)` → (True, True)，`AscendCompilationConfig(enable_static_kernel=True, enable_super_kernel=False)` → (True, False)；(3) `AscendCompilationConfig(enable_super_kernel=True)` → ValidationError `Assertion failed, Super kernel generation requires static kernel to be enabled.`；(4) 起服务失败留证（cmd/start_p_superonly_FAILCASE.sh，die 12-15/端口 31001）：20~40 s 内进程自杀，日志即上面那段 ValidationError，停后 pgrep=0、/health=000、4 die 回落 3156/2890/3168/2881 MB；(5) 三档 info_once 对照：base `Static kernel compilation is disabled. SuperKernel is disabled.` / A（static 只开）`... enabled through model compilation. SuperKernel is disabled.` / B（static 自动带 super）`... SuperKernel is enabled.`；(6) `HardwareCapability.NPUGRAPH_EX` = True（A3 profile），日志无 'Disabling ... for hardware profile' 命中 ⇒ 未降级。"
exp_id: exp12
experience_id: expdoc-8203c99d8da545a1a2df8f22d70ece3a
expired_review_id: review-795115c4a40c4fed875488e224d06ea7
incomplete:
  - valid_until

kind: execution
metadata: {}
not_applies_when: "纯 vLLM（无 vllm-ascend 补丁）的 --additional-config，或该版本的 AscendConfig 没有 extra=\"forbid\"、字段名就是 compilation 时（要现场用 __dataclass_fields__ 核）；也不适用于只改 vLLM 自身 compilation_config（cudagraph_mode 等）的场景，那是另一套 pydantic 树。"
owner: EXPERIMENTER_exp12
project_visible: true
promotion:
  at: "2026-12-10T06:26:24.867918+00:00"
  path: "C:\\workspace\\20261230\\hongteng\\skills\\knowledge\\experience-library\\execution\\expdoc-8203c99d8da545a1a2df8f22d70ece3a.md"
  status: promoted

reason: "additional_config 是一个 extra=\"forbid\" 的 pydantic 配置树：键名必须与 dataclass 字段逐字一致（上游文档/别的版本里常见的 compilation 在本镜像不存在），而两个布尔开关之间存在 before/after 两条 validator（static→super 复制、super 依赖 static 的断言）和一条硬件降级路径，所以「写了参数」≠「开到了想开的档」，必须靠日志回读生效值。"
review_expired: false
review_expired_at: "2026-12-10T02:11:49.043169+00:00"
review_id: review-e9ac117618034c01b1810a3cac3b5e14
review_note: 有效经验：有实测证据，且未被后续轮次证伪/超越。判据见 cycles/self_evolution_review.md、各实验 RESULT.md 与 compare/eval 回执；引用覆盖 40/45、undeclared=0。
reviewed_at: "2026-12-10T06:31:53.785407+00:00"
reviewer: human-directive-2026-12-10 (executed by SE)
revision: 0
run_id: qwen4-35b-t2-r2
shared_status: shared
source: "exp12 实测（run qwen4-35b-t2-r2，127.0.0.1:6173，davinci12-15，端口 31001，镜像 digest fd7cf649…8a4f82）；日志 log/vllm_31001_exp12.log、RESULT.md §4/§5/§9"
source_message_id: msg-8eb6b9fbade143998c7fb7f9a597c1b2
source_role: EXPERIMENTER_exp12
status: accepted
tags: []
title: vllm-ascend 的 --additional-config 键名必须等于 AscendConfig 字段名：用 compilation 会 pydantic ValidationError 直接起不来；enable_static_kernel 会自动带出 super，enable_super_kernel 不能单独开
valid_until: ""
---

镜像 quay.nju.edu.cn/ascend/vllm-ascend@sha256:fd7cf649218cb648b44723623e84264495744a0e076cc737c76e16b25e8a4f82（vllm-ascend 在 /vllm-workspace/vllm-ascend，CANN 9.3.0.P253）上实测：

1) 键名：`AscendConfig.__dataclass_fields__` 里 **没有 `compilation`**，编译相关子配置的真字段是 **`ascend_compilation_config`**；`AscendConfig.model_config = {'extra': 'forbid'}` ⇒ 传 `--additional-config '{"compilation": {...}}'` 会在 config 初始化阶段抛 `pydantic_core.ValidationError: 1 validation error for VllmConfig / Extra inputs are not permitted`，**服务直接起不来**（不是静默忽略，也不是被降级）。
   正确写法：`--additional-config '{"ascend_compilation_config": {"enable_static_kernel": true, "enable_super_kernel": false}}'`。
   同一份默认 additional_config 模板（ascend_config.py 约 L565）也写作 `"ascend_compilation_config": {...}`，可以拿它当权威键名表。

2) static → super 自动复制：`AscendCompilationConfig` 的 before-validator `_default_super_kernel_to_static_kernel` —— 当 dict 里**缺** `enable_super_kernel` 且给了 `enable_static_kernel` 时，把后者复制给前者。实测 `AscendCompilationConfig(enable_static_kernel=True)` → `enable_static_kernel=True, enable_super_kernel=True`。所以「只想开 static」必须显式写 `enable_super_kernel: false`（实测得到 True/False）；否则你以为的「只 static」其实是 static+super 一起开。

3) super 不能单独开：after-validator `_apply_unsupported_hardware_downgrade_and_static_kernel_check` 末尾 `assert self.enable_static_kernel, "Super kernel generation requires static kernel to be enabled."`。实测 `{'enable_super_kernel': True}` → 起服务 20~40 s 内自杀，日志原文 `Assertion failed, Super kernel generation requires static kernel to be enabled. [type=assertion_error, input_value={'enable_super_kernel': True}, input_type=dict]`。⇒ 「super 单独」这一档在设计上不存在，不要把它排进实验档位。

4) 硬件降级是静默的（同一 validator 的前半段）：硬件 profile 不支持 `HardwareCapability.NPUGRAPH_EX` 时，会把 npugraph_ex / static_kernel / super_kernel **全部强制改 False** 并只打 warning（`Disabling npugraph_ex/static kernel/SuperKernel for the current hardware profile.`）。本机是 A3 profile 且 NPUGRAPH_EX=True，所以没被降级；换机型时必须先 `python3 -c "from vllm_ascend.device.hardware_profile import get_current_hardware_profile as g, HardwareCapability as H; print(g().supports(H.NPUGRAPH_EX))"` 确认，并从服务日志核 `Static kernel compilation is ... SuperKernel is ...` 那行（worker.py:677 的 info_once）与 `AscendCompiler hash factors` 里的两个布尔值。

生效证据模板（本镜像）：`Static kernel compilation is enabled through model compilation. SuperKernel is disabled.` + hash factors `enable_static_kernel: True, enable_super_kernel: False` + 60 次 `[op_compiler] static kernel compile start` 每次配 `[summary] 2/2 JSON files compiled successfully` + `Graph capturing finished` 从 76 s 变成 842 s（冷）/ 84 s（编译缓存暖）。
