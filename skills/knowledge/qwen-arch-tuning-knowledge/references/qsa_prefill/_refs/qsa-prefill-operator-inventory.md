# QSA Prefill 算子结构分析

## 1. 分析目标

确认用户所称 FIA、GBSA、LightningIndexerV2 在当前容器中的真实实现，
并把逻辑算子映射到实际 profile kernel。Worklog 没有给出 FIA/GBSA
名称到具体 kernel 的唯一映射，因此必须现场解析，禁止按名称推断。

## 2. 推荐分析顺序

1. 找到 Qwen3.8 模型 Python 实现；
2. 搜索 `QSA`、`FIA`、`GBSA`、`LightningIndexer`、`qsa_prefill`；
3. 找到 Prefill 和 Decode 分支条件；
4. 沿调用链进入 vllm-ascend / TorchNPU / 自定义 op wrapper；
5. 对照 CANN 算子名、kernel 名和 profile；
6. 记录 eligibility、环境开关和 fallback；
7. 用固定输入执行一次最小 Prefill，确认调用计数。

## 3. 输出表

| 逻辑算子 | 实际实现 | 源码函数 | 输入 shape | 输出 shape | dtype/layout | 每 fw 次数 | 证据 |
|---|---|---|---|---|---|---:|---|
| FIA | 待现场确认 | 待现场确认 | 待测 | 待测 | 待测 | 待测 | 调用链 + profile |
| GBSA | 待现场确认 | 待现场确认 | 待测 | 待测 | 待测 | 待测 | 调用链 + profile |
| LightningIndexerV2 | `CloudLightningIndexerV2` 或实际名称 | `lightning_indexer.py` / wrapper | 待测 | 待测 | 待测 | Worklog 1125 为 12 次/fw | profile |
| QSA cube | `QsaCubeAttention` 或实际名称 | `csrc/attention/qsa_cube_attention/` | 待测 | 待测 | 待测 | Worklog 1125 为 12 次/fw | profile |
| QSA Prolog | `CloudQsaProlog` | `qsa.py` / `main_prolog.py` | 待测 | 待测 | 待测 | Worklog 1125 为 12 次/fw | profile |
| QSA compress | `CloudQsaCompressGemmaNormMrope` | `qsa.py` | 待测 | 待测 | 待测 | Worklog 1125 为 13 次/fw | profile |

## 4. 算子分类规则

- 自定义 Ascend C：有独立 tiling、kernel、注册或 `csrc` 实现；
- CANN 原生：由框架直接调用的原生算子；
- TorchNPU：`torch_npu.*` 或 aclnn 封装；
- Triton：Python kernel / Triton 编译路径；
- 通信：HCCL、AICPU 壳、AG、RS、AR、A2A；
- 调度：stream、event、graph capture、D2H、host sync。

## 5. 必查源码位置

```text
qsa.py
qsa_patch.py
csrc/attention/qsa_cube_attention/
qsa_cube_attention_tiling.cpp
lightning_indexer.py
mooncake_connector.py
model_runner_v1.py
attention_v1.py
```

如果仓库路径不同，应记录实际路径，不要沿用不存在的路径。
