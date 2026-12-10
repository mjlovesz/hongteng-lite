"""Shared low-level helpers for the RSI flow modules (no business logic).

职责范围（公共件，谁都能用，不产生模块耦合）：
- 管：原子写、深合并、回复信封的构造、路径约定、延迟样本换算成单个分位数。
- 不管：任何业务判断；也不 import 任何业务模块。
"""

from __future__ import annotations

import math
import os
import re
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from statistics import median
from typing import Any, Mapping

from ..messages import MessageEnvelope, MessageKind, MessageStatus


def atomic_write(path: str | Path, text: str, *, attempts: int = 12) -> Path:
    """Write `text` to `path` durably: temp file + fsync + atomic replace.

    Windows 上 `os.replace` 会被"另一个进程正开着目标文件读"顶掉（PermissionError WinError 5/13），
    而 read 端（状态查询、别的 handler）本来就允许并发，所以 replace 失败不能等于写失败：
    退避重试几次再放弃。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        delay = 0.02
        for attempt in range(1, attempts + 1):
            try:
                os.replace(temporary, target)
                break
            except PermissionError:
                if attempt == attempts:
                    # 兜底：目标一直被读者开着（Windows 上 replace 需要 DELETE 共享），
                    # 改为原地覆写——写端本来就被 filelock 串行化，丢掉原子性但不会丢更新。
                    with open(target, "w", encoding="utf-8") as handle:
                        handle.write(text)
                        handle.flush()
                        os.fsync(handle.fileno())
                    break
                time.sleep(delay)
                delay = min(delay * 2, 0.5)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge `patch` into a copy of `base`; patch wins on conflicts."""
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def require_non_empty(
    payload: Mapping[str, Any],
    key: str,
    *,
    error: type[Exception] = ValueError,
) -> str:
    """Return a stripped, non-empty string field or raise `error`."""
    value = str(payload.get(key) or "").strip()
    if not value:
        raise error(f"payload requires non-empty {key}")
    return value


def reply_envelope(
    source: MessageEnvelope,
    *,
    actor: str,
    reply_type: str,
    payload: dict[str, Any],
) -> MessageEnvelope:
    """Build the reply for `source`.

    An ACTION with a task is answered with a COMPLETION; anything else is answered
    with an EVENT carrying `reply_type`. Both reply to `source.actor` and keep the
    correlation/causation chain intact. A caller-supplied `call_id` in the request
    payload is echoed back, so the caller can match the reply even though the msg core
    rewrites outbound message ids (`call_id`, not `request_id`: modules use the latter
    for their own request numbers, e.g. a queue slot).
    """
    token = source.payload.get("call_id") if isinstance(source.payload, dict) else None
    if isinstance(token, str) and token:
        payload = {"call_id": token, **payload}
    if source.kind == MessageKind.ACTION and source.task_id and source.state_version is not None:
        return MessageEnvelope.completion(
            source,
            actor=actor,
            status=MessageStatus.SUCCEEDED,
            payload={"output": payload},
        )
    return MessageEnvelope(
        kind=MessageKind.EVENT,
        message_type=reply_type,
        run_id=source.run_id,
        task_id=source.task_id,
        session_id=source.session_id,
        correlation_id=source.message_id,
        causation_id=source.message_id,
        actor=actor,
        recipient=source.actor,
        payload=payload,
    )


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def safe_id(value: Any, label: str = "id") -> str:
    """Return a path-safe identifier; ids become file names, so no separators or traversal."""
    text = str(value or "").strip()
    if not text or not _SAFE_ID.fullmatch(text):
        raise ValueError(f"invalid {label}: {value!r}")
    return text


def eval_record_path(workdir: str | Path, exp_id: str) -> Path:
    """Where `eval` stores the final-test record of one experiment (only `eval` reads and writes it)."""
    return Path(workdir) / "eval_records" / f"{safe_id(exp_id, 'exp_id')}.json"


def compare_result_path(workdir: str | Path, exp_id: str, baseline_exp_id: str) -> Path:
    """Where `compare` stores the verdict of one experiment against its baseline."""
    return (
        Path(workdir)
        / "compare_results"
        / f"{safe_id(exp_id, 'exp_id')}_vs_{safe_id(baseline_exp_id, 'baseline_exp_id')}.json"
    )


# ----------------------------------------------------------------------
# Latency arithmetic (a sample list or a statistics mapping -> one number)
# ----------------------------------------------------------------------

SUPPORTED_PERCENTILES = ("p50", "p99")

# Percentile name -> candidate keys inside a precomputed metric mapping.
_PERCENTILE_KEYS = {
    "p50": ("p50", "P50", "median", "avg", "mean"),
    "p99": ("p99", "P99", "p999", "max"),
}


def percentile(values: list[float], pct: str) -> float:
    """Nearest-rank percentile over a sample list."""
    nums = sorted(float(v) for v in values)
    if not nums:
        raise ValueError("percentile requires at least one value")
    if pct == "p50":
        return float(median(nums))
    if pct == "p99":
        index = max(0, min(len(nums) - 1, math.ceil(0.99 * len(nums)) - 1))
        return float(nums[index])
    raise ValueError(f"unsupported percentile: {pct}")


def metric_value(raw: Any, pct: str) -> float:
    """Resolve one latency/throughput metric to a single number.

    Accepts a per-request sample list (percentile is computed), a scalar (used as
    is), or a mapping of precomputed statistics (the requested percentile wins,
    then the average).
    """
    if isinstance(raw, bool):
        raise ValueError("metric must not be boolean")
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, dict):
        for key in _PERCENTILE_KEYS.get(pct, (pct, "avg", "mean")):
            value = raw.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        raise ValueError(f"metric mapping has no usable {pct}/avg entry")
    if isinstance(raw, (list, tuple)):
        return percentile(list(raw), pct)
    raise ValueError("metric must be a number, a sample list, or a statistics mapping")
