---
name: rsi-code-change-knowledge
description: 改 vllm / vllm-ascend 代码时的变更纪律与验证方法（知识）。实现根固定（/vllm-workspace/vllm、/vllm-workspace/vllm-ascend）、改动最小化与单次交付、dummy→real 两段验证（绝不用 dummy-only 证据签收）、false-ready 判定与隔离手段（TORCHDYNAMO_DISABLE、limit-mm-per-prompt、enforce-eager）、死代码扰动体检、编译缓存清理、等价性判据（bit-exact 自噪声底线）、以及镜像内非 git 改动的 patch 落盘与幂等 apply。被 develop-experiment 事务技能与 SE 出"operator/engine 面"卡时使用。
source: 本 run 从 RSI skills package（C:\7daytmp\rsi-skills-package，2026-12-10 导入）的 remote-agents/.agents/skills/vllm-ascend-model-adapter 提炼，并补入本 run（qwen4-35b-t2-r2）实测结论。原文正文见 references/。
---

# 代码面变更纪律（vllm / vllm-ascend）

## 1. 实现根与运行方式（先确认，否则改的文件可能是死代码）

- 实现根由镜像 Dockerfile 固定：**`/vllm-workspace/vllm`** 与 **`/vllm-workspace/vllm-ascend`**（`vllm_ascend` 是从后者源码直接 import 的）。
- 本 run 实测：Qwen4 在 **NPU 上走 `vllm_ascend/models/qwen4_exp/*`**（`AscendQwen4ExpForCausalLM`），它 patch 的是 `vllm.models.qwen4_exp.**amd**` 命名空间 ⇒ **改 `vllm/models/qwen4_exp/nvidia/*` 在 NPU 上是死代码**（exp8 用扰动实验证明）。
- 起服务默认从 `/workspace` 直接 `vllm serve`；本 run 端口由资源模块分配（默认 8000 仅作外部原文参考，**不要照抄**）。

## 2. 改动纪律

1. **最小化**：只动目标模型/目标 kernel 相关文件；不做无关重构；权重映射显式可审计。
2. **不升级 `transformers`**：远端 code 需要新符号时，拷所需 modeling 文件并明确范围，而不是升依赖（升依赖会整体破坏镜像兼容）。
3. **不在主环境装包**：需要额外工具（如量化/分析）时用**同一 digest 的一次性容器**或 `--target` 隔离 venv。
4. **交付形态**：仓库内改动 = **一次提交**（外部原文要求 signed single commit；本 run 用普通单提交 + 清晰 message）；镜像内非 git 的改动（`/vllm-workspace/vllm-ascend`）= 保存 `git diff` 为 `rsi_patches/<name>.patch` 提交到实验分支，并在起服务脚本里加**幂等 apply**（`patch -p1 -N -r - -d /vllm-workspace/vllm-ascend < …`，已 apply 则跳过），保证容器重建后仍可复现。

## 3. 两段验证（强制）

### 段 A：dummy 快速门（可选，求快）
- `--load-format dummy` 起服务，验证**架构路径/算子路径/API 路径**能通。
- **不把 `Application startup complete` 当通过**：至少要 `/v1/models` 200 + 一次真实请求 200（多模态再加一条图文请求）。

### 段 B：真实权重门（签收前必须过）
- 去掉 dummy，用真实 checkpoint：验证权重键映射、量化反量化路径、KV/QK norm 分片在真实 shape 下成立、加载与运行稳定性。
- **绝不用 dummy-only 证据签收**（外部原文原话：dummy is NOT fully equivalent to real weights）。

## 4. false-ready 与隔离手段

- "启动成功但首个请求崩" = 运行时失败，按失败处理并继续定位，不算通过。
- 隔离手段（按代价从低到高）：`--enforce-eager`（关图，慢但能定位问题是否在图/编译）、`TORCHDYNAMO_DISABLE=1`（`torch._dynamo` + `interpolate` + NPU contiguous 一类失败）、`--limit-mm-per-prompt` 把 image/video/audio 置 0（把多模态 processor 问题与权重加载问题分开）。
- 定位顺序：先确认**文件是否真在执行路径**（§5），再谈性能。

## 5. 死代码体检（本 run 强制，外部原文没有）

改任何"以为在跑"的代码前，先做一次**扰动体检**：
1. 在目标函数里加一处**故意的错误**（如 `x * 1.01` 或一行副作用日志）；
2. `rm -rf /root/.cache/vllm/torch_compile_cache`（不清缓存源码改动会被静默吞掉）；
3. 起服务比对输出/日志：**输出与日志都没变 ⇒ 这个文件不在执行路径上**，立刻回滚、另找真实路径。
反例（本 run 代价）：exp8 只在 `nvidia/hyperconnection.py` 里做"优化"，bit-exact 10/10 一致、指标 ±0.7% 噪声内，最后证明该文件在 NPU 上从未执行 —— 一张卡白烧。

## 6. 等价性判据（本 run 口径，覆盖外部原文的"bit-exact"要求）

- **先测自噪声底线**：同一服务、同一配置连跑两次 greedy（≥200 token、`temperature=0`），本 run 实测只有 **2/8** 逐字一致。
- ⇒ 判据是"**改后与改前的一致数 ≥ 自噪声底线（2/8）**"，永远不要要求 8/8（那永远判不过）。
- 禁用 <200 token 的短 prompt（本镜像会 `aivec 0x800000` 打死引擎）。

## 7. 交付与留痕

- 最终交付附：改动文件清单、关键日志、提交 sha（或 patch 路径 + sha256）、功能矩阵（supported / unsupported / checkpoint-missing / not-applicable）、dummy-vs-real 验证矩阵与"两者不等价"的说明、已知限制。
- 文档与结论用中文、紧凑；`.runtime`/中间产物不往任务根目录堆。

## 8. 参考（本目录内已 vendor）

- `references/workflow-checklist.md`（外部原文的完整工作流清单，最值得逐条对照）
- `references/troubleshooting.md`（启动/推理失败排查）
- `references/multimodal-ep-aclgraph-lessons.md`（feature-first 清单）
- `references/fp8-on-npu-lessons.md`（fp8 checkpoint 在 NPU 上的前提）
- `references/deliverables.md`（交付物清单）
- **与本 run 冲突、须以本 run 实测为准的两条**：①外部原文把 `--enable-expert-parallel` / flashcomm1 / MTP 当"默认必验特性"——本 run 实测 **EP off 更好**、**MTP 在本 fork 不可用**（k>1 崩引擎、k=1 提前 EOS），不要照抄；②外部原文把 `max-model-len=128k + bs16` 当容量基线——本 run 契约是 `16384 / max-num-seqs 16`。
