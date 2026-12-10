# 脚本、环境变量与 profile 一致性

## 方法标识

- `PRIMARY_METHOD`: `CONFIG_PROFILE_CONSISTENCY`
- Worklog：§1.4.5、§1.4.6、#54–#71、#80

## 优化原理

把“代码支持”“默认值”“启动脚本导出”“运行时环境”“profile 实际命中”分成五个
状态，不把任一状态冒充另一个。以 profile 的 kernel 名、调用次数、shape 和 stream
反推开关是否真正生效，并将脚本和集中 env 登记补齐。

Worklog 发现 `CloudMoeFusion`、GDN fused norm/outproj、QSA gate、masked embedding
等算子在 profile 中出现，但仓库 `scripts/{p,d}.sh` 未导出对应 env；`F4/F5` 虽由
脚本设置，因命中条件过窄几乎未生效。

## 适用条件

- 代码中存在大量 `VLLM_*` 门控；
- profile kernel 集合与启动脚本预期不一致；
- 不同镜像/特性分支 profile 无法复现；
- 性能收益或回退无法确认由哪个开关造成。

## 实现位置

- `scripts/p.sh`、`scripts/d.sh`
- `envs.py`
- `model_runner_v1.py`、`moe_comm_method.py`、`gdn.py`、`qsa.py`
- profile 的 `kernel_details.csv`、`op_statistic.csv`、`step_trace`

## 关键代码/检查

```python
enabled = envs.VLLM_ASCEND_CLOUD_MOE_FUSION
if enabled and is_decode_only and comm_type == MC2 and quant_type == W8A8:
    return run_cloud_moe(...)
return original_path(...)
```

建立矩阵：

| 开关 | 源码默认 | 脚本值 | 进程值 | profile 证据 | 结论 |
|---|---:|---:|---:|---|---|
| `VLLM_ASCEND_CLOUD_MOE_FUSION` | 0 | 1/缺失 | | `CloudMoeFusion` 次数 | |
| `VLLM_ASCEND_ENABLE_GDN_FUSED_NORMOUT` | 0 | 1/缺失 | | `GdnStridedNormOutproj` | |
| `VLLM_ASCEND_QSA_GATE_FUSED` | 0 | 1/缺失 | | gate kernel | |
| `VLLM_ASCEND_QWEN4EXP_HC_JOIN_FUSE` | 0 | 1 | | `sum2`/`Cast` 次数 | |

## 性能/稳定性证据

- Worklog §1.4.5：脚本缺失开关会使仓库脚本无法复现 profile 结构；
  `VLLM_ASCEND_QWEN4EXP_HC_JOIN_FUSE` 预期 `sum2≈48/step`、`Cast` 下降，但实际
  只有 `sum2=3/step`、`Cast=128/step`，证明不能以 env 值代替命中证据。
- 1125：配置补齐和 profile 命中后，D 步墙钟 `28.6→22.05 ms`，但该数字包含多个
  变更，只有 kernel/调用次数和 A/B 才能拆分收益。

## 验证与回退

1. 开关逐项 A/B，不同时打开多个主优化；
2. profile 出现预期 kernel 且次数/shape 符合才算命中；
3. 不命中时记录 fallback 原因，不把“未生效”写成“回退性能”；
4. 将缺失 env 登记到 `envs.py` 并由脚本统一导出；
5. CI 检查：profile 中新 kernel 若无对应登记，阻止发布。
