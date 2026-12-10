# 部署流程详解

## 环境探测字段（Phase 0）

**前置条件：NPU 机器信息必须由用户输入**（IP/主机名、SSH 端口、用户名、认证方式；节点数与角色）。不要使用示例 IP、localhost 或假想拓扑。拿到用户提供的机器信息后，通过 SSH 连接目标机器执行下列探测；本地部署则在本机执行。

在宿主机执行，逐项记录：

```bash
cat /etc/os-release
uname -m
docker --version
npu-smi info
ls -1 /dev/davinci[0-9]* 2>/dev/null | sort -V
cat /usr/local/Ascend/driver/version.info 2>/dev/null
docker info --format 'default={{.DefaultRuntime}}'
```

关键判读：
- `npu-smi info` 能正常显示卡 → 驱动正常；A3 一个 NPU 显示为两个 DIE 设备。
- `DefaultRuntime` 必须是 `ascend`。若为 `runc`，在容器命令加 `--runtime ascend`，或在 `/etc/docker/daemon.json` 设置 `"default-runtime": "ascend"` 后重启 Docker。
- 麒麟（Kylin）OS 的大页默认粒度是 512MB 而非 2MB，照搬通用算法会把 `vm.nr_hugepages` 设大两个数量级，导致 Mooncake 内存注册失败。
- 整机是 `aarch64` 时，旁路工具（压测客户端等）的镜像也必须是 aarch64，x86 镜像跑不起来。

## Ascend Docker Runtime

宿主机需安装 Ascend Docker Runtime：

```bash
chmod u+x Ascend-docker-runtime_<version>_linux-<arch>.run
./Ascend-docker-runtime_<version>_linux-<arch>.run --install
systemctl daemon-reload && systemctl restart docker
```

## 容器启动命令

### A2 / A3 / 300I Duo（通用）

```bash
export IMAGE=quay.io/ascend/vllm-ascend:<TAG>
export MODEL_CACHE="${HOME}/.cache"
mkdir -p "$MODEL_CACHE"

docker run --rm \
    --name vllm-ascend \
    --shm-size=1g \
    -e ASCEND_VISIBLE_DEVICES=0 \
    -v "$MODEL_CACHE:/root/.cache" \
    -p 8000:8000 \
    -it "$IMAGE" bash
```

A3 注意：一个 NPU 对应两个 DIE，选择一个 NPU 要写 `ASCEND_VISIBLE_DEVICES=0-1`（而非 `0`）。

### 950DT Products

使用 host network 并挂载 `hccn_tool`：

```bash
docker run --rm --name vllm-ascend --net=host --shm-size=1g \
    -e ASCEND_VISIBLE_DEVICES=0 \
    -v /usr/local/Ascend/driver/tools/hccn_tool:/usr/local/Ascend/driver/tools/hccn_tool \
    -v "$MODEL_CACHE:/root/.cache" \
    -it "$IMAGE" bash
```

### Atlas 200I Pro

需额外挂载设备与库，`npu-smi` 位于 `/usr/local/sbin/npu-smi`（默认 runtime 查找 `/usr/local/bin/npu-smi`），必须显式挂载；openEuler 与 Ubuntu 的路径略有差异，参见官方文档 installation 页的 200I Pro 小节。

## 容器内环境验证

```bash
npu-smi info
python3 - <<'PY'
import torch
import vllm
import vllm_ascend
assert torch.npu.is_available(), "No available Ascend NPU detected in the container"
print("vLLM Ascend environment: OK")
PY
```

## 单机多卡服务启动

```bash
ASCEND_RT_VISIBLE_DEVICES=0,1,2,3 \
PYTORCH_NPU_ALLOC_CONF=expandable_segments:True \
TASK_QUEUE_ENABLE=1 \
vllm serve <MODEL_PATH> \
    --host 0.0.0.0 --port 8000 \
    --tensor-parallel-size 4 \
    --max-model-len 32768 \
    --gpu-memory-utilization 0.9 \
    --trust-remote-code
```

## 多机分布式启动

- 跨机实例：第一台是 leader（对外服务），其余是 follower；TP × PP 要平均分到各节点。
- 用 `--data-parallel-size`、`--dp-size-local`、`--dp-rank-start` 切分 DP 组，例如 2 机各 4 实例、dp-size 8：
  - 节点 A：`--dp-size 8 --tp-size 2 --dp-size-local 4 --dp-rank-start 0`
  - 节点 B：`--dp-size 8 --tp-size 2 --dp-size-local 4 --dp-rank-start 4`
- 平台/脚本需等模型与镜像在每台节点都就绪后再同时启动各 rank。
- 节点间网络必须可达；PD 分离依赖 HCCS 或 RoCE，虚拟机（VM）无法保证 NPU 网络通信，生产建议物理机（BMS）。

## 部署顺序建议

1. Phase 0 环境探测 → 环境表
2. Phase 1 需求确认 + 联网检索 → 事实表
3. Phase 2 镜像拉取 + 容器启动 + 容器内验证
4. Phase 3 权重准备（共享路径或分发到各节点）
5. Phase 4 生成并 `bash -n` 校验启动脚本
6. Phase 5 PD 分离部署（如需要）
7. Phase 6 路由层
8. Phase 7 端到端验证
