"""文件职责：提供流程各模块共用的底层小工具——原子写文件、深合并、回复信封构造、路径约定与延迟指标换算，不含任何业务判断。

Shared low-level helpers for the RSI flow modules (no business logic).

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
    """把 `text` 可靠地写到 `path`：先写临时文件并 fsync，再原子替换目标。做法：替换遇到 PermissionError（Windows 上目标被别的进程开着读）就指数退避重试，重试用尽改为原地覆写，最后清掉残留的临时文件。

    Write `text` to `path` durably: temp file + fsync + atomic replace.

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
    """把 `patch` 递归合并进 `base` 的一份拷贝并返回，冲突时 `patch` 优先。做法：逐键遍历 `patch`，两边都是字典就递归合并，否则整个值深拷贝覆盖。"""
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
    """取一个非空字符串字段（去掉首尾空白）；为空就按给定的异常类型报错。"""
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
    """为 `source` 构造回执。做法：先把它 payload 里的 `call_id` 带回（msg 核心会重写消息 id，只能靠它匹配），再按请求种类返回——带 task 与 state_version 的 ACTION 回 COMPLETION，其他回带 `reply_type` 的 EVENT，两者都发回 `source.actor` 并接上关联链。

    Build the reply for `source`.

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
    """返回一个可安全用作路径的标识符：空、带分隔符或含穿越片段的一律报错。"""
    text = str(value or "").strip()
    if not text or not _SAFE_ID.fullmatch(text):
        raise ValueError(f"invalid {label}: {value!r}")
    return text


def eval_record_path(workdir: str | Path, exp_id: str) -> Path:
    """一个实验最终测试记录的路径（只有 `eval` 读写它）：工作目录下 `eval_records/<exp_id>.json`。"""
    return Path(workdir) / "eval_records" / f"{safe_id(exp_id, 'exp_id')}.json"


def compare_result_path(workdir: str | Path, exp_id: str, baseline_exp_id: str) -> Path:
    """一个实验相对基线的判定结果路径：工作目录下 `compare_results/<exp_id>_vs_<baseline>.json`。"""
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
    """对样本列表取最近秩分位数。做法：先排序，p50 取中位数，p99 取 ceil(0.99*n)-1 位置的样本（夹在有效下标内），其他分位数报错。"""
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
    """把一个延迟/吞吐指标换算成单个数字：样本列表算分位数，标量原样用，预计算统计表按该分位数的候选键依次取值。做法：布尔先拒掉，再按类型分派；统计表里找第一个可用的数值键，找不到就报错。

    Resolve one latency/throughput metric to a single number.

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
