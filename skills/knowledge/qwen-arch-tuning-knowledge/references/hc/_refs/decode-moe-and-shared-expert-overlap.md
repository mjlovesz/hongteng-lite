# Decode MoE 融合与 shared expert 重叠

## 优化原理

Decode 每步通常只有 1 个 target token 加少量 MTP draft token。dispatch、expert GEMM、SwiGLU、combine 各自 launch 时，固定启动和同步成本大于计算。`CloudMoeFusion` 将 EP 收发、INT8 专家 GEMM、SwiGLU、量化和加权合并压进一个 kernel；另一条方法把 shared expert 的 gate/up/down 计算填入 EP dispatch 窗口，利用通信与 HBM/Vector 资源正交性。

## 适用条件

- `CloudMoeFusion`：decode-only、MC2、W8A8、接口 shape 满足；
- shared expert overlap：已启用 multistream overlap，dispatch/compute event 窗口稳定；
- 不把两种方法与其它 MoE 结构变更同时作为收益归因。

## 实现位置与关键代码

- `ops/fused_moe/cloud_moe.py`、`moe_comm_method.py`；
- `fused_moe/shared_experts.py`；
- commit：`33a9c7229`、`c28b3b6bf`。

```text
decode-only + MC2 + W8A8
  -> CloudMoeFusion:
     route -> EP dispatch -> INT8 GEMM -> SwiGLU -> weighted combine
```

shared expert 不等待 `routed_gmm2_start`/`routed_combine_start` milestone，而是在 `gate_up` 后发射；需保留输入 gather 的默认流约束。

## 性能证据

- 1125：`CloudMoeFusion` 48 次/step、6.26 ms/step；
- 原 dispatch/combine 51→3 次，`GroupedMatmulSwigluQuant` 48→0；
- 1118 原链串行约 8.5 ms/step，EP dispatch 只有 6.9% 被重叠、约 3.1 ms 暴露；
- shared expert commit 自测 TPOT `24.268→23.619 ms`（−2.7%），需以端到端复采确认。

## 验证与回退

验证 EP rank、top-k、INT8 scale、MTP draft、通信失败和 stream 顺序。Cloud op 不满足 decode-only/MC2/W8A8 时回退原 dispatch/GEMM/combine；overlap event 异常时回退串行 shared expert。
