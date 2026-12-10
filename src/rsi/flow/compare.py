"""文件职责：接收候选与基线两份最终测试视图和门槛，判定结果并落盘到 compare_results。

Independent result-comparison module (`compare`).

职责范围（只做“最终测试对基线”的判定，自己的结果自己存）：
- 管：拿请求里传进来的两份最终测试视图（候选、基线）和门槛，按规则给出判定
  （PASS → ADOPT、FAIL → REJECT、INCONCLUSIVE / BLOCKED → 无决定），结果写到
  `<workdir>/compare_results/<exp>_vs_<基线exp>.json` 并回复。
- 不管：不测、不采 prof（`eval`）；不读契约文件，门槛由调用方传；不读别的模块的文件
  （两份视图由调用方随请求传入）；不决定流程下一步、不决定是否重测（workflow）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..handler import HandlerContext, HandlerResult, ModuleFailure, PermanentMessageError
from ..messages import MessageEnvelope, utc_now
from .common import atomic_write, compare_result_path, reply_envelope, require_non_empty
from .judge import compare_records

REQUIRED_POLICY_KEYS = (
    "percentile",
    "ttft_ms",
    "tpot_ms",
    "min_improvement_ratio",
    "max_cv",
    "accuracy_required",
    "accuracy_max_drop",
    "target_qps_per_card",
)


class CompareError(ValueError):
    """比较无法成立（exp 相同、缺视图、门槛不全）时抛出的错误。

    Raised when a comparison cannot be set up (missing views, bad thresholds).
    """


def run_comparison(
    *,
    workdir: str | Path,
    exp_id: str,
    baseline_exp_id: str,
    candidate: dict[str, Any],
    baseline: dict[str, Any],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """校验入参后比较两份最终测试视图，并把判定结果落盘。

    做法：先校验 exp 与基线不同、两份视图非空、门槛键齐全，调用 compare_records 后补上元信息，再把结果写入 compare_results。

    Compare two final-test views and persist the verdict next to them.
    """
    if exp_id == baseline_exp_id:
        raise CompareError("exp_id and baseline_exp_id must differ")
    if not isinstance(candidate, dict) or not candidate:
        raise CompareError("compare.run requires the candidate final-test view (payload.candidate)")
    if not isinstance(baseline, dict) or not baseline:
        raise CompareError("compare.run requires the baseline final-test view (payload.baseline)")
    if not isinstance(policy, dict):
        raise CompareError("compare.run requires the thresholds (payload.policy)")
    missing = [key for key in REQUIRED_POLICY_KEYS if key not in policy]
    if missing:
        raise CompareError(f"payload.policy is missing thresholds: {', '.join(missing)}")

    result = compare_records(candidate, baseline, policy)
    result.update(
        {
            "exp_id": exp_id,
            "baseline_exp_id": baseline_exp_id,
            "created_at": utc_now(),
            "policy": policy,
        }
    )
    result["result_file"] = str(
        atomic_write(compare_result_path(workdir, exp_id, baseline_exp_id), json.dumps(result, ensure_ascii=False, indent=2))
    )
    return result


# ----------------------------------------------------------------------
# Standard msg-core handler entrypoint (`rsi.flow.compare:handle`)
# ----------------------------------------------------------------------


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    """compare 信箱的标准 msg handler：只接受 compare.run，判定后回一条 compare.result。

    Standard msg handler for the `compare` mailbox (`handlers.json` -> `rsi.flow.compare:handle`).

    Accepted message_types:
      - `compare.run`: judge `{exp_id}` against `{baseline_exp_id}` from the two final-test
        views and the thresholds carried in the request (`candidate`, `baseline`, `policy`)
    """
    payload = message.payload
    msg_type = message.message_type
    workdir = require_non_empty(payload, "workdir", error=PermanentMessageError)

    if msg_type != "compare.run":
        raise PermanentMessageError(f"unsupported compare message_type: {msg_type}")

    try:
        result = run_comparison(
            workdir=workdir,
            exp_id=str(payload.get("exp_id") or "").strip(),
            baseline_exp_id=str(payload.get("baseline_exp_id") or "").strip(),
            candidate=payload.get("candidate"),
            baseline=payload.get("baseline"),
            policy=payload.get("policy"),
        )
    except (ValueError, OSError, TypeError, KeyError) as error:
        raise ModuleFailure(f"comparison failed: {error}") from error

    reply = reply_envelope(message, actor="compare", reply_type="compare.result", payload=result)
    return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])
