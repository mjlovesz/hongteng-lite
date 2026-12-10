#!/usr/bin/env bash
# vLLM Ascend 部署环境探测
# 用法: bash env_probe.sh
# 在宿主机执行（非容器内），收集硬件/OS/驱动/Docker/网络事实。

set -u

echo "========== vLLM Ascend 环境探测 =========="
echo "探测时间: $(date '+%Y-%m-%d %H:%M:%S')"
echo

section() { echo "----- $1 -----"; }

section "1. 操作系统 / 架构"
cat /etc/os-release 2>/dev/null | grep -E '^(NAME|VERSION|ID)=' || echo "无法读取 /etc/os-release"
echo "架构: $(uname -m)"
echo "内核: $(uname -r)"
echo

section "2. NPU 设备 / 驱动"
if command -v npu-smi >/dev/null 2>&1; then
    npu-smi info 2>&1 | head -40
else
    echo "npu-smi 不在 PATH，尝试 /usr/local/sbin/npu-smi"
    /usr/local/sbin/npu-smi info 2>&1 | head -40 || echo "npu-smi 不可用"
fi
echo "davinci 设备:"
ls -1 /dev/davinci[0-9]* 2>/dev/null | sort -V || echo "未发现 /dev/davinci*"
echo "驱动版本信息:"
cat /usr/local/Ascend/driver/version.info 2>/dev/null || echo "未找到 version.info"
echo

section "3. Docker / Runtime"
if command -v docker >/dev/null 2>&1; then
    docker --version
    echo -n "DefaultRuntime: "
    docker info --format '{{.DefaultRuntime}}' 2>/dev/null || echo "无法获取（docker daemon 可能未运行）"
else
    echo "docker 未安装"
fi
echo

section "4. Python / 组件版本（宿主机）"
python3 - <<'PY' 2>/dev/null || echo "python3 不可用"
import importlib
for mod in ("torch", "torch_npu", "vllm", "vllm_ascend"):
    try:
        m = importlib.import_module(mod)
        print(f"{mod}: {getattr(m, '__version__', 'unknown')}")
    except Exception as e:
        print(f"{mod}: 未安装 ({type(e).__name__})")
PY
echo

section "5. 网络 / RDMA（PD 分离相关）"
if command -v ibv_devinfo >/dev/null 2>&1; then
    ibv_devinfo 2>&1 | head -30
else
    echo "ibv_devinfo 不可用（若做 PD 分离需确认 RDMA 环境）"
fi
if command -v hccn_tool >/dev/null 2>&1; then
    echo "hccn_tool 可用"
else
    echo "hccn_tool 不可用（检查 /usr/local/Ascend/driver/tools/hccn_tool）"
fi
echo

section "6. 大页配置（Mooncake 内存池相关）"
cat /proc/meminfo 2>/dev/null | grep -i huge || echo "无法读取 huge pages 信息"
echo

section "7. 探测结论提示"
echo "1) 根据 npu-smi 输出确定芯片型号，选择镜像 tag 后缀（无后缀/-a3/-310p/-a5）"
echo "2) 根据 /etc/os-release 决定是否加 -openeuler 后缀"
echo "3) DefaultRuntime 必须是 ascend，否则容器无法访问 NPU"
echo "4) 麒麟 OS 大页粒度 512MB，Mooncake 内存池计算需注意"
echo "5) 多机 PD 分离需确认节点间 HCCS/RoCE 可达，建议物理机（BMS）"
echo "========== 探测完成 =========="
