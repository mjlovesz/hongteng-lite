#!/usr/bin/env python3
"""生成 vllm-ascend 启动脚本骨架（单机 / PD 分离 P 或 D）。

用法示例:
  python gen_launch.py --model /models/Qwen3-32B --tp 4 --port 8000
  python gen_launch.py --model /models/QwQ-32B --tp 4 --port 9000 \
      --pd-role producer --kv-connector MooncakeConnectorV1 --kv-port 20001

生成的脚本需经人工确认参数、bash -n 校验后再启动。
"""

import argparse
import json
import textwrap

TEMPLATE = """#!/usr/bin/env bash
# 由 vllm-ascend-deploy/gen_launch.py 生成，请核对参数后再执行
set -euo pipefail

export ASCEND_RT_VISIBLE_DEVICES={devices}
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export TASK_QUEUE_ENABLE=1
{extra_env}

vllm serve {model} \\
    --host 0.0.0.0 \\
    --port {port} \\
    --tensor-parallel-size {tp} \\
{dp_lines}    --max-model-len {max_model_len} \\
    --max-num-batched-tokens {max_batched} \\
    --max-num-seqs {max_seqs} \\
    --gpu-memory-utilization {gpu_mem} \\
    --trust-remote-code{quant_line}{pd_line}
"""


def build_dp_lines(args):
    lines = ""
    if args.dp and args.dp > 1:
        lines += f"    --data-parallel-size {args.dp} \\\n"
        if args.dp_local:
            lines += f"    --dp-size-local {args.dp_local} \\\n"
        if args.dp_rank_start is not None:
            lines += f"    --dp-rank-start {args.dp_rank_start} \\\n"
    if args.pp and args.pp > 1:
        lines += f"    --pipeline-parallel-size {args.pp} \\\n"
    return lines


def build_pd_line(args):
    if not args.pd_role:
        return ""
    role = "kv_producer" if args.pd_role == "producer" else "kv_consumer"
    cfg = {
        "kv_connector": args.kv_connector,
        "kv_role": role,
        "kv_port": str(args.kv_port),
    }
    if args.layerwise:
        cfg["kv_connector_extra_config"] = {"use_layerwise": True}
    if args.prefill_tp and args.decode_tp:
        cfg.setdefault("kv_connector_extra_config", {})["prefill"] = {
            "dp_size": args.dp or 1,
            "tp_size": args.prefill_tp,
        }
        cfg["kv_connector_extra_config"]["decode"] = {
            "dp_size": args.dp or 1,
            "tp_size": args.decode_tp,
        }
    return f" \\\n    --kv-transfer-config '{json.dumps(cfg, ensure_ascii=False)}'"


def main():
    p = argparse.ArgumentParser(description="生成 vllm-ascend 启动脚本骨架")
    p.add_argument("--model", required=True, help="模型路径或 ModelScope 模型名")
    p.add_argument("--tp", type=int, default=1, help="tensor-parallel-size")
    p.add_argument("--pp", type=int, default=1, help="pipeline-parallel-size")
    p.add_argument("--dp", type=int, default=1, help="data-parallel-size")
    p.add_argument("--dp-local", type=int, default=None, help="dp-size-local")
    p.add_argument("--dp-rank-start", type=int, default=None, help="dp-rank-start")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--devices", default="0", help="ASCEND_RT_VISIBLE_DEVICES，如 0,1,2,3 或 0-1")
    p.add_argument("--max-model-len", type=int, default=32768)
    p.add_argument("--max-batched", type=int, default=8192)
    p.add_argument("--max-seqs", type=int, default=16)
    p.add_argument("--gpu-mem", type=float, default=0.9)
    p.add_argument("--quantization", default=None, help="如 ascend（w8a8）")
    p.add_argument("--pd-role", choices=["producer", "consumer"], default=None)
    p.add_argument("--kv-connector", default="MooncakeConnectorV1")
    p.add_argument("--kv-port", type=int, default=20001)
    p.add_argument("--layerwise", action="store_true", help="MooncakeConnectorV2 逐层推送")
    p.add_argument("--prefill-tp", type=int, default=None)
    p.add_argument("--decode-tp", type=int, default=None)
    p.add_argument("--env", action="append", default=[], help="额外环境变量 KEY=VALUE，可重复")
    args = p.parse_args()

    extra_env = "\n".join(f"export {e}" for e in args.env)
    quant_line = f" --quantization {args.quantization}" if args.quantization else ""
    script = TEMPLATE.format(
        devices=args.devices,
        extra_env=extra_env,
        model=args.model,
        port=args.port,
        tp=args.tp,
        dp_lines=build_dp_lines(args),
        max_model_len=args.max_model_len,
        max_batched=args.max_batched,
        max_seqs=args.max_seqs,
        gpu_mem=args.gpu_mem,
        quant_line=quant_line,
        pd_line=build_pd_line(args),
    )
    print(textwrap.dedent(script).strip())
    print("\n# 生成后请执行 bash -n <脚本> 校验语法，并人工确认所有参数。")


if __name__ == "__main__":
    main()
