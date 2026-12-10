"""文件职责：历史重判——拿同一批已录样本，用"配对 + 区间"的严格判法重算一遍，看宽松判会不会改主意。

Re-judge recorded comparisons with a paired, interval-based rule.

职责范围（只管算，不管结论怎么用）：
- 管：两侧逐 run 的单卡 QPS 取对数比 → 中位数 → 固定 seed 的 bootstrap 区间；按严格规则给
  一个 verdict；和文件里记录的 verdict 对齐后统计"有多少次会改主意"。
- 不管：改历史结论、改 `compare`、改门槛。**这是离线复算，产物只放在 `rsi.evolve` 里。**

三个必须写在脸上的局限（报告里也照抄）：
1. 样本是 n=3 对（我们每并发点 1 warmup + 3 正式），区间很宽 → 只标 `low_n`，不当定论；
2. 它比较的是**同一批样本**在两种判法下的结论，不等于"真实假采纳率"（真实率要靠哨兵/交替）；
3. 判据方向：严格判只认"配对改善的下界 > 0"，不认"最差一次跨过中位数 ×1.03"那种极值规则。
"""

from __future__ import annotations

import math
import random
from statistics import median
from typing import Any

SEED = 20261210
RESAMPLES = 2000
ALPHA = 0.05


def paired_interval(
    candidate: list[float],
    baseline: list[float],
    *,
    seed: int = SEED,
    resamples: int = RESAMPLES,
    alpha: float = ALPHA,
) -> dict[str, Any] | None:
    """逐对取对数比，返回（中位改善比例, 区间下界, 区间上界, 对数对）；算不出来返回 None。

    对数比的好处：同一对里两侧同时被漂移压低时，比值不受影响，配对才是"把漂移消掉"的那一步。
    """
    pairs = []
    for left, right in zip(candidate, baseline):
        if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
            return None
        if left <= 0 or right <= 0:
            continue
        pairs.append(math.log(float(left) / float(right)))
    if not pairs:
        return None
    point = median(pairs)
    rng = random.Random(seed)
    boot = []
    for _ in range(max(1, int(resamples))):
        sample = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        boot.append(median(sample))
    boot.sort()
    low_index = max(0, int((alpha / 2.0) * len(boot)) - 1)
    high_index = min(len(boot) - 1, int((1 - alpha / 2.0) * len(boot)))
    return {
        "pairs": len(pairs),
        "median_ratio": round(math.exp(point) - 1.0, 6),
        "low": round(math.exp(boot[low_index]) - 1.0, 6),
        "high": round(math.exp(boot[high_index]) - 1.0, 6),
    }


def strict_verdict(record: dict[str, Any]) -> dict[str, Any]:
    """对一条已录的 compare 结果做一次严格判：区间下界 > 0 且两侧 CV 不超阈值才算 PASS。"""
    policy = record.get("policy") if isinstance(record.get("policy"), dict) else {}
    max_cv = float(policy.get("max_cv") or 0.05)
    candidate = record.get("candidate") if isinstance(record.get("candidate"), dict) else {}
    baseline = record.get("baseline") if isinstance(record.get("baseline"), dict) else {}
    values_candidate = candidate.get("values") or []
    values_baseline = baseline.get("values") or []
    interval = paired_interval(values_candidate, values_baseline)
    if interval is None:
        return {"verdict": "SKIP", "reason": "no_usable_values", "interval": None}
    noisy = float(candidate.get("cv") or 0.0) > max_cv or float(baseline.get("cv") or 0.0) > max_cv
    if interval["low"] > 0.0 and not noisy:
        verdict = "PASS"
    elif interval["high"] < 0.0:
        verdict = "FAIL"
    else:
        verdict = "INCONCLUSIVE"
    return {
        "verdict": verdict,
        "noisy": noisy,
        "interval": interval,
        "low_n": int(interval["pairs"]) < 6,
    }


def rejudge(results: list[dict[str, Any]], *, limit: int = 50) -> dict[str, Any]:
    """把一批已录判定重算一遍，统计"和记录里的 verdict 不一致"的分布，并留若干明细。"""
    total = 0
    agree = 0
    loose_pass_only = 0
    strict_pass_only = 0
    skipped = 0
    details: list[dict[str, Any]] = []
    for record in results:
        recorded = str(record.get("verdict") or "")
        if not recorded:
            continue
        computed = strict_verdict(record)
        if computed["verdict"] == "SKIP":
            skipped += 1
            continue
        total += 1
        strict = computed["verdict"]
        if strict == recorded:
            agree += 1
        elif recorded == "PASS":
            loose_pass_only += 1
        elif strict == "PASS":
            strict_pass_only += 1
        if len(details) < limit and strict != recorded:
            details.append(
                {
                    "exp_id": record.get("exp_id"),
                    "baseline_exp_id": record.get("baseline_exp_id"),
                    "recorded": recorded,
                    "strict": strict,
                    "interval": computed["interval"],
                    "low_n": computed.get("low_n"),
                    "noisy": computed.get("noisy"),
                }
            )
    return {
        "total": total,
        "agree": agree,
        "loose_pass_only": loose_pass_only,
        "strict_pass_only": strict_pass_only,
        "skipped": skipped,
        "details": details,
        "note": "同一样本两种判法；n<6 标 low_n，只当嫌疑不当定论",
    }


__all__ = ["paired_interval", "rejudge", "strict_verdict"]
