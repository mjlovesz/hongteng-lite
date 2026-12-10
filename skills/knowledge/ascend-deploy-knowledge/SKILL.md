---
name: rsi-ascend-deploy-knowledge
description: 昇腾 NPU 上部署 vllm-ascend 推理服务的工程知识（知识）。环境探测清单（npu-smi 型号→镜像 tag 后缀、docker runtime=ascend、die 与 ASCEND_RT_VISIBLE_DEVICES、A3 一 NPU 两 die）、镜像与版本配套、权重与量化格式一致性、起服务参数清单与寻优、健康检查与端到端验证、常见故障排查索引。用于基线起服务、实验起服务、以及"服务起不来/起来但不可用"的排障。被 baseline、prepare-experiment、develop-experiment 与 SE 分析使用。
source: 本 run 从 RSI skills package（C:\7daytmp\rsi-skills-package，2026-12-10 导入）的 local/vllm-ascend-deploy 提炼，并补入本 run（qwen4-35b-t2-r2）实测到的冲突与陷阱。原文正文见 references/ 与 scripts/。
---

# 昇腾 vllm-ascend 部署知识

## 0. 与契约的硬边界（先看，和外部原文冲突时以本 run 契约为准）

- **权重只读**：`environment.weights` 指向的共享目录**不得写入/覆盖**；需要另一份权重（如量化 checkpoint）时落**私有目录**并登记来源与 sha256。
- **镜像按 digest 锁定**：不许换 tag；装工具/量化用**同一 digest 的一次性容器或隔离 venv**，不改服务镜像。
- **端口由资源模块分配**（本 run 31000 段），**不许写死**；宿主机上还有别的 run（前 4 卡、30000 段），绝不复用其端口/容器。
- **不向人类提问**：缺信息时按契约默认值走并在 RESULT 记明默认值来源（外部原文的"缺信息就询问用户""缺权重就联网下载"两条**在本 run 一律禁用**）。
- **卡**：只用契约给的 die 列表（如 davinci8…15）；`--privileged` 容器能看到全部 16 个 die，**必须显式 pin**。

## 1. 环境探测清单（起服务前必做，可脚本化）

| 项 | 命令 / 判据 | 用途 |
|---|---|---|
| 芯片型号 | `npu-smi info` | 决定镜像 tag 后缀（`-a2` / `-a3` / `-310p` / `-a5`）与 CANN 配套 |
| NPU→die 映射 | `npu-smi info -t topo` | 判断哪些 die 同包（SIO）、哪些跨包（HCCS_SW）；**TP 组跨包会显著抬高集合通信延迟** |
| 架构 | `uname -m`（昇腾多为 aarch64） | 旁路压测/工具镜像必须同架构 |
| OS | Ubuntu / openEuler / Kylin | Kylin hugepages 粒度 512MB 会直接影响 Mooncake 内存池 |
| 驱动 | `/usr/local/Ascend/driver/version.info` | 与镜像内 CANN 对齐 |
| Docker runtime | `docker info --format '{{.DefaultRuntime}}'` **必须是 `ascend`** | 否则容器里看不到 NPU |
| 设备节点 | `/dev/davinci*` 齐全 | 缺节点 = 起服务必失败 |
| 显存现状 | `npu-smi info` 每 die 占用 | 起服务前确认目标 die 已回落到 ~3 GB（否则 `Free memory ... less than desired GPU memory utilization`） |
| die 可见性 | 容器内 `torch.npu.device_count()` 与 `ASCEND_RT_VISIBLE_DEVICES` 对照 | **A3 一个 NPU 对应两个 die，要写区间/列表**（如 `8,9` 或 `8-9`）；pin 错会落到别人卡上 |

脚本：`scripts/env_probe.sh`（原技能的环境探测脚本，逻辑可直接改用）。

## 2. 镜像与版本配套

- 镜像格式：`quay.io/ascend/vllm-ascend:v<版本>[-a3|-a2|-310p|-a5][-openeuler]`；国内可用前缀替换加速（`quay.nju.edu.cn/ascend/...`），**只换 registry 前缀、保留完整 tag**。
- 生产/回归一律**固定到 digest**，并把 P/D/Router/镜像版本一起写进发布或实验记录（本 run 契约即按 digest 锁死）。
- 版本配套（vllm / vllm-ascend / CANN / torch-npu / mooncake）见 `references/version-matrix.md`；**执行时仍以镜像内实际版本为准**（`pip show vllm vllm-ascend torch-npu`、`cat /usr/local/Ascend/ascend-toolkit/version.cfg`）。

## 3. 权重与量化格式

- 起动前核对三件事：路径在所有节点可见、`config.json` + tokenizer 完整、**量化格式与 `--quantization` 取值一致**（不一致会在模型加载阶段 fail-fast，见 §6）。
- Ascend 的量化由 **checkpoint 驱动**：`--quantization ascend`（ModelSlim）要求权重目录带 `quant_model_description.json`；bf16 权重只能走"离线量化出一份新 checkpoint"，镜像里**没有 bf16→int8/fp8 的在线转换**（本 run exp10/exp13 实测）。
- 存量权重细节见 `references/model-weights.md`（含下载渠道优先级：华为开源镜像仓 > ModelScope > HF 镜像；**本 run 禁用自动下载**）。

## 4. 起服务参数清单（逐项确认，不要凭记忆）

- **并行**：`--tensor-parallel-size`、`--data-parallel-size`、`--pipeline-parallel-size`；PD 分离用 vllm-ascend-mooncake 时要求 **decode TP ≤ prefill TP**（与 NVIDIA 的 vllm-nixl 相反）。
- **显存与上下文**：`--gpu-memory-utilization`、`--max-model-len`、`--max-num-batched-tokens`、`--max-num-seqs`。
- **专家并行**：`--enable-expert-parallel` —— **本 run 实测 EP off 显著更好**（TP2 上删掉该 flag：TTFT −40%、TPOT −13.6%），不要默认开。
- **前缀缓存**：`--enable-prefix-caching`；权重加载：`--safetensors-load-strategy lazy`。
- **昇腾环境变量**：`PYTORCH_NPU_ALLOC_CONF=expandable_segments:True`、`HCCL_BUFFSIZE`、`HCCL_OP_EXPANSION_MODE=AIV`、`VLLM_ENGINE_READY_TIMEOUT_S`（大模型 JIT 很慢，要放宽）。
- **graph/内核**：`--additional-config '{"ascend_compilation_config": {"enable_static_kernel": true, "enable_super_kernel": false}}'` —— 本 run 实测 static kernel 是单点最大收益（隐含延迟 −16.4%），**必须显式写 `enable_super_kernel: false`**（缺省会被 validator 复制成 true，而 super 叠加为负收益）；字段名是 `ascend_compilation_config`，不是 `compilation`。
- 生成骨架：`scripts/gen_launch.py`；生成后先 `bash -n` 语法校验再执行。
- 参数寻优方法与典型值见 `references/parameter-tuning.md`、`references/deployment-guide.md`。

## 5. 健康检查与端到端验证（不可跳过）

1. 容器内：`npu-smi info` + `python3 -c "import torch, vllm, vllm_ascend; assert torch.npu.is_available()"`。
2. `GET /health` == 200、`GET /v1/models` 返回预期 `id` 与 `max_model_len`。
3. **一次真实 completion 请求 200 且输出非空**（不要用 `--load-format dummy` 的输出当正确性证据）。
4. 观察 TTFT / ITL(TPOT) / 超时率 / OOM。
5. 脚本：`scripts/verify_deploy.sh`。

## 6. 故障排查索引（自 `references/troubleshooting.md`，本 run 补充见后）

| 现象 | 先查 |
|---|---|
| 容器里没有 NPU | `docker info` 的 runtime 是否 `ascend`、`/dev/davinci*` 是否挂进容器 |
| `Free memory ... less than desired GPU memory utilization` | 上一个服务的 worker 没退干净（进程名常是 `VLLM::Worker_TP*`），先 `pkill -9 -f 'VLLM::Worker'` 再 SIGTERM 主进程，等 die 回落 ~3 GB |
| 服务起着但首请求就崩（false-ready） | 当运行时失败处理，按 §7 的代码面隔离手段定位 |
| 起服务极慢（>15 min） | 大模型 JIT + graph capture 正常可达 10~20 min；static kernel 冷启可达 **19 min**（编译缓存命中才 ~2 min） |
| 集合通信慢/抖动 | `npu-smi info -t topo` 看 TP 组是否跨包（HCCS_SW） |
| 量化模型加载失败 | 缺 `quant_model_description.json`（ModelSlim）或镜像无对应 kernel 表（fp8 在线量化在 NPU 上无 kernel） |

## 7. 本 run 实测补丁（外部原文没有、但必须遵守）

- **短 prompt 会打死引擎**：`/v1/completions` 发 ~5 token 的请求会先乱码再触发 `aivec error 0x800000` 并退出引擎（EP on/off 都复现）⇒ 探针/对拍**一律 ≥200 token**。
- **bit-exact 不能要求 8/8**：同一服务同配置连跑两次 greedy 也只有 2/8 逐字一致 ⇒ 等价性判据是"改后 ≥ 同配置重跑的一致数"。
- **`torch_compile_cache` 会静默吞源码改动**：改 `vllm`/`vllm-ascend` 代码后必须 `rm -rf /root/.cache/vllm/torch_compile_cache`，并做"故意错"的扰动体检确认文件真在执行路径。
- **prof 取证**：`msprof.py import` 在 GB 级 raw 上几十秒可完成并产出 sqlite；`export summary` 只会在 host 段失败——不要据此断言"prof 不可用"。
- **压测口径**：本 run 用 aiperf（60s 窗口 + 10s grace），不是 AISBench；两者指标口径不同（见 se-knowledge 的计量纪律一节）。

## 8. 参考（本目录内已 vendor）

- `references/deployment-guide.md`、`references/parameter-tuning.md`、`references/version-matrix.md`、`references/model-weights.md`、`references/troubleshooting.md`
- `scripts/env_probe.sh`、`scripts/gen_launch.py`、`scripts/verify_deploy.sh`
- 未 vendor（本 run 不需要，仅保留来源指针）：原技能的 PD 分离（Mooncake connector 选型/多机）、route-server 路由两章——如后续要做 PD 分离再回源 `C:\7daytmp\rsi-skills-package\skills\local\vllm-ascend-deploy\references\`（该目录是临时包，**若已删除则按文件内记录的技能名从 RSI skills 仓重取**）。
