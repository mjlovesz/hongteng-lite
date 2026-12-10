# 故障排查

## 启动前

| 现象 | 原因 | 处理 |
|---|---|---|
| 容器看不到 NPU | Docker 默认 runtime 是 runc | `docker info --format '{{.DefaultRuntime}}'` 应为 ascend；否则加 `--runtime ascend` 或设 default-runtime |
| A3 只看到部分卡 | A3 一个 NPU 对应两个 DIE | `ASCEND_VISIBLE_DEVICES` 用范围如 `0-1` 表示一个 NPU |
| aarch64 上旁路工具跑不起来 | 用了 x86 镜像 | 旁路工具镜像也按 aarch64 构建 |
| 模型加载 OOM | 显存参数过高 / 上下文过长 | 调小 `--gpu-memory-utilization`、`--max-model-len`；增大 TP |

## PD 分离

| 现象 | 原因 | 处理 |
|---|---|---|
| Prefill 完成后一直超时 | RDMA/NIXL/UCX 网卡选错、Pod IP 不可达、防火墙、端口冲突 | `ibv_devinfo`/`hccn_tool` 确认设备；检查 bootstrap 端口与 decode 端口错开；`VLLM_LOGGING_LEVEL=DEBUG` |
| KV 加载失败 | P/D 的 KV layout、block size、量化或版本不一致 | 两端用同一权重、同一 connector 版本；检查 `--kv-cache-dtype` 等一致性 |
| 代理返回 5xx | Service 混入不同 revision 的 P/D 实例 | 按 revision 成对选择，滚动更新不混版本 |
| D 节点 OOM | KV 缓存余量不足、并发过高 | 调小 D 的 gpu-memory-utilization，降低 max-num-seqs，或改用 MooncakeD2RHConnectorV1 |
| Mooncake 内存注册失败 | hugepages 设置错误 | 麒麟 OS 大页粒度 512MB，不能用 ÷2MB 的通用算法；重新计算 `vm.nr_hugepages` |
| 报 lib*.so 缺失 | Mooncake transfer engine 未正确编译/安装 | 从源码重新编译 mooncake-transfer-engine |
| HTTP 200 但效果不对 | 未真正走 PD 分离 | 同时查 P/D/代理日志和 KV 传输指标，不能只看状态码 |
| vllm-ascend-mooncake 配置 TP 后失败 | 误用了 NVIDIA 的 TP 规则 | vllm-ascend-mooncake 要求 decode TP ≤ prefill TP |

## 通用排查命令

```bash
# 设备与驱动
npu-smi info
cat /usr/local/Ascend/driver/version.info

# 容器与 runtime
docker info --format 'default={{.DefaultRuntime}}'

# 版本
python3 -c "import torch, vllm, vllm_ascend; print(torch.__version__, vllm.__version__, vllm_ascend.__version__)"

# 网络（RDMA/RoCE）
ibv_devinfo
hccn_tool -i 0 -ip -g

# 服务
curl http://127.0.0.1:8000/v1/models
curl http://127.0.0.1:8000/health

# 日志
docker logs -f vllm-ascend
# 或查看 P/D 各自的 serve.log
```

## 升级与回滚

- 升级前记录当前镜像 digest、模型版本、参数与 KV 配置。
- 回滚时恢复同一套组合，不要只回退单个组件。
- 版本配套表在 `version-matrix.md`，但升级时务必联网确认最新兼容矩阵。
