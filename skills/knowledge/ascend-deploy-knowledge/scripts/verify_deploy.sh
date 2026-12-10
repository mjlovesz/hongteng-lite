#!/usr/bin/env bash
# vLLM Ascend 部署后健康检查与端到端验证
# 用法: bash verify_deploy.sh <HOST> <PORT> <MODEL_NAME> [MODEL_PATH]
# 示例: bash verify_deploy.sh 127.0.0.1 8000 qwen3 /models/Qwen3-32B

set -u

HOST="${1:-127.0.0.1}"
PORT="${2:-8000}"
MODEL_NAME="${3:-}"
MODEL_PATH="${4:-}"

echo "========== vLLM Ascend 部署验证 =========="
echo "目标: http://${HOST}:${PORT}"
echo "模型: ${MODEL_NAME:-<未指定>}"
echo

echo "----- 1. 容器内环境（若在当前容器/宿主机执行） -----"
if command -v npu-smi >/dev/null 2>&1; then
    npu-smi info 2>&1 | head -15
else
    echo "npu-smi 不在 PATH，跳过"
fi
python3 - <<'PY' 2>/dev/null || echo "Python 组件校验失败（请确认在正确环境执行）"
import torch
import vllm
import vllm_ascend
assert torch.npu.is_available(), "No available Ascend NPU detected"
print(f"vLLM Ascend environment: OK (torch={torch.__version__}, vllm={vllm.__version__})")
PY
echo

echo "----- 2. /v1/models 接口 -----"
MODELS_RESP=$(curl -sS --max-time 15 "http://${HOST}:${PORT}/v1/models" 2>&1) || {
    echo "FAIL: /v1/models 请求失败: ${MODELS_RESP}"
    exit 1
}
echo "${MODELS_RESP}" | head -c 500
echo
echo "${MODELS_RESP}" | grep -q '"data"' && echo "PASS: /v1/models 返回模型列表" || echo "WARN: 返回内容异常"
echo

if [ -n "${MODEL_NAME}" ]; then
    echo "----- 3. 真实 completion 请求 -----"
    RESP=$(curl -sS --max-time 60 "http://${HOST}:${PORT}/v1/completions" \
        -H "Content-Type: application/json" \
        -d "{\"model\":\"${MODEL_NAME}\",\"prompt\":\"你好，请简短回复：1+1=\",\"max_tokens\":32}" 2>&1) || {
        echo "FAIL: completion 请求失败: ${RESP}"
        exit 1
    }
    echo "${RESP}" | head -c 800
    echo
    echo "${RESP}" | grep -q '"choices"' && echo "PASS: completion 返回 choices" || echo "FAIL: 无 choices 字段"
fi
echo

echo "----- 4. 健康检查端点（如启用） -----"
curl -sS --max-time 5 -o /dev/null -w "HTTP %{http_code}\n" "http://${HOST}:${PORT}/health" 2>&1 || echo "health 端点不可用（可能未启用）"
echo

echo "----- 5. PD 分离检查提示 -----"
echo "若为 PD 分离部署，请同时确认："
echo "  - P 节点日志有 prefill 完成记录"
echo "  - D 节点日志有 KV 加载成功记录（非 WAITING_FOR_REMOTE_KVS 卡住）"
echo "  - 代理日志有 kv_transfer_params 透传记录"
echo "  - KV 传输指标正常（HTTP 200 不代表 PD 生效）"
echo "  - 不要用 --load-format dummy 验证输出正确性，必须用真实权重"
echo "========== 验证结束 =========="
