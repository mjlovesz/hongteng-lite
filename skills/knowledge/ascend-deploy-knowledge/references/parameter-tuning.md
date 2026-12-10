# 启动参数寻优

## 并行度参数

| 参数 | 含义 | 寻优要点 |
|---|---|---|
| `--tensor-parallel-size` (TP) | 张量并行，切分单层权重到多卡 | 模型放不下时优先增大；跨节点需高速互联 |
| `--pipeline-parallel-size` (PP) | 流水线并行，按层切分 | TP 受限于单机卡数时叠加 |
| `--data-parallel-size` (DP) | 数据并行，多份模型副本 | 高并发吞吐场景；配合 `--dp-size-local`、`--dp-rank-start` 跨机 |
| `--no-enable-expert-parallel` | 关闭 MoE 专家并行 | 特定 MoE 模型在昇腾上需要显式关闭 |

**PD 分离 TP 规则（重要）**：
- vllm-ascend-mooncake：**decode TP ≤ prefill TP**（与 NVIDIA 的 vllm-nixl 要求 decode TP ≥ prefill TP 相反）。
- 一个实例跨多台节点时，TP × PP 必须能平均分到各节点。

## 显存与上下文

| 参数 | 含义 | 典型值/要点 |
|---|---|---|
| `--gpu-memory-utilization` | 显存利用比例 | 0.9 左右；OOM 时调小，给 KV 传输留余量 |
| `--max-model-len` | 最大上下文 | 按业务长度设置，过长会挤占 KV 空间 |
| `--max-num-batched-tokens` | 单步最大 token 数 | 影响 prefill 吞吐，如 8000 |
| `--max-num-seqs` | 最大并发序列数 | Decode 节点按活跃序列调整 |
| `--enable-prefix-caching` | 前缀缓存 | 长重复 prompt 场景可开启 |

## 量化

- w8a8 模型：`--quantization ascend`。
- FP8 KV cache：`--kv-cache-dtype fp8`（P/D 两端必须一致）。
- SFA/MLA 模型的 KV 传输：可能需要 `--attention_config.indexer_kv_dtype fp8`，且 main cache 与 indexer 要共享一个 KV cache group、block-size scale 相同。

## 昇腾环境变量

```bash
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export TASK_QUEUE_ENABLE=1
export ASCEND_RT_VISIBLE_DEVICES=0,1,2,3
export VLLM_USE_MODELSCOPE=True        # 使用 ModelScope 权重时
export VLLM_LOGGING_LEVEL=DEBUG        # 排查 KV 传输问题时
export HCCL_INTRA_PCIE_ENABLE=1        # 按网络拓扑选择
export HCCL_INTRA_ROCE_ENABLE=1
```

A3 的 FabricMem / RoCE 选择见 `epd_disaggregation.md` 官方文档，注意区分 HCCS 与 RoCE 路径。

## 编译与执行模式

- `--compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY"}'` 可优化 decode 阶段的图执行。
- 排障时可加 `--enforce-eager` 关闭图模式定位问题。

## 寻优流程

1. 先用小并发 + 默认参数跑通功能。
2. 观察 `/metrics` 或日志中的 TTFT、ITL/TPOT、KV cache 利用率、OOM。
3. Prefill 节点按输入 token 队列和 TTFT 扩缩；Decode 节点按活跃序列、KV 占用和 ITL 扩缩。
4. 调整并行度与显存参数，每次只改一个变量，记录benchmark 结果。
5. 用 `vllm bench serve` 做压测，记录 `--num-prompts`、`--random-input-len`、`--random-output-len` 与结果。

## 网络与内存池

- Mooncake 内存池大小与 `vm.nr_hugepages` 相关。麒麟 OS 大页粒度 512MB，不能用通用的"内存池 ÷ 2MB"算法。
- OOM 时：调小 `--gpu-memory-utilization` 或增大 KV buffer 池。
-  RDMA 网卡选择错误会导致 KV 传输卡住/超时，用 `ibv_devinfo`、`hccn_tool` 确认设备与 IP 可达。
