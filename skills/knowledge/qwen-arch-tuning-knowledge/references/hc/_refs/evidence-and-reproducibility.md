# HC 优化证据、复现与归因

## 优化原理

HC 优化容易被三个因素误导：AICPU 通信壳被 Host 调度放大、profile 聚合口径不同、代码开关与实际 profile 不一致。先统一测量和构建证据，才能判断特征混合或信息传递方法是否真正生效。

## 适用条件

所有 HC 优化轮次均适用，尤其是：

- 1118/1125 跨版本比较；
- 出现“kernel 下降但墙钟不变”；
- 出现 profile 有算子但启动脚本未导出 env；
- 增量编译后收益无法解释。

## 实现位置与关键代码

- profile：`kernel_details.csv`、`op_statistic.csv`、`step_trace`；
- 构建：`csrc/cmake/func.cmake`；
- 运行脚本：`scripts/p.sh`、`scripts/d.sh`、`envs.py`；
- commit：`0162f7fe0` 的 `CONFIGURE_DEPENDS`/`DEPENDS` 修复；
- HC 开关示例：`VLLM_ASCEND_QWEN4EXP_HC_JOIN_FUSE`、`VLLM_ASCEND_DECODE_SP`、`VLLM_ASCEND_CLOUD_MOE_FUSION`。

## 性能证据

- P 必须拆成计算、AICPU 通信壳、HCCL、AivKernel；
- D 必须以 `sample_recovered_tokens_kernel` 相邻间隔中位数作为步墙钟；
- 1125 D：kernel 累计 `28.59 ms`，步墙钟 `22.05 ms`，重叠度 `1.30×`；
- `allgatherAicpuKernel`/`reduce_scatterAicpuKernel` 的耗时不能直接当通信量；
- 1125 发现若干 profile 生效开关未登记在脚本，必须反向补齐并做 CI 检查；
- `0162f7fe0` 可能解释四个 P 算子变快，但在 clean build/incremental build 对照前只能标为未归因。

## 验证与回退

每轮保留 baseline/candidate 原始 profile、配置快照、commit 和 build log；只改一个主方法。若出现未归因收益，做固定 shape micro-benchmark、报文 shape 对比和 clean build 对照。任何精度、hang 或 profile 不命中都回退原路径，并从收益表中删除该项。
