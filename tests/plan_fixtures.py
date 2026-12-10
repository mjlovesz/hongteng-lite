"""What the fake SE hands back for a planning or review round, in one place.

Since the round's contract is structured, every card has to cite a diagnosis, name its change surface
and predict an interval; the reply has to point at a report and prof files that exist on disk. Tests
that break a fake reply on purpose override single fields of these builders.
"""

from __future__ import annotations

from pathlib import Path


def signature(**overrides) -> dict:
    data = {
        "stage": "decode",
        "concurrency": 4,
        "bottleneck_class": "comm_exposed",
        "primary_metric": "decode.tpot_ms",
        "primary_value": 18.5,
        "signature_gap": "只有一次采集，尾部窗口不可信",
    }
    data.update(overrides)
    return data


def diagnosis(diagnosis_id: str = "diag-r1-1", **overrides) -> dict:
    data = {
        "diagnosis_id": diagnosis_id,
        "bottleneck": "decode 侧通信暴露 + 稀疏 gather 延迟",
        "confidence": "medium",
        "evidence": ["prof/step_trace_time.csv", "prof/op_statistic.csv"],
        "analysis_summary": "计数对账后 free 时间集中在 AG，排除带宽受限",
        "alternatives": [
            {"hypothesis": "带宽不足", "status": "ruled_out", "evidence": "MBU 只有 41%，离上限很远"},
            {"hypothesis": "通信未与计算重叠", "status": "confirmed", "evidence": "comm_exposure 0.28"},
        ],
        "ruled_out": ["MBU 41% 说明离带宽上限还很远"],
    }
    data.update(overrides)
    return data


def card(title: str, *, cards: int = 1, diagnosis_id: str = "diag-r1-1", **overrides) -> dict:
    data = {
        "title": title,
        "cards": cards,
        "rationale": "针对 decode 的通信暴露，证据是 comm_exposure 0.28",
        "expected_gain": "+8~12% 单卡 QPS",
        "may_affect_accuracy": False,
        "diagnosis_id": diagnosis_id,
        "mechanism": "把 AG 与 GEMM 放到同一 stream，消掉暴露的等待",
        "change": {"surface": "engine", "scope": "model_runner.py 里的 stream 编排"},
        "prediction": {"metric": "qps_per_card", "direction": "up", "low": 8, "high": 12},
        "equivalence": {"level": "bit_exact", "evidence": "同 seed 输出逐比特比对"},
        "fallback": "把 model_runner.py 退回基线版本并重启服务",
        "probe_first": False,
        "confounds": [],
        "refs": [{"kind": "skill", "id": "OPT-04"}],
        "baseline_exp_id": "exp0",
    }
    data.update(overrides)
    return data


def merge_card(title: str = "merge adopted features", *, cards: int = 1, **overrides) -> dict:
    data = {
        "title": title,
        "cards": cards,
        "merged_exp_ids": ["exp1"],
        "branch_from": "main",
        "rationale": "两条改动落在同一模块，收益可能互相吃掉",
        "expected_gain": "联合收益待测",
        "may_affect_accuracy": False,
    }
    data.update(overrides)
    return data


def write_round_files(workdir: Path | str, round_number: int = 1) -> tuple[str, list[str]]:
    """Write the report and prof files a round points at; return their paths."""
    out = Path(workdir) / "cycles" / f"round_{round_number}"
    prof = out / "prof"
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "op_statistic.csv").write_text("op,ms\nAG,3.2\n", encoding="utf-8")
    report = out / "analysis_report.md"
    report.write_text("# 分析报告\n\n基准快照与差距、瓶颈拆解、候选清单。\n", encoding="utf-8")
    return str(report), [str(prof / "op_statistic.csv")]


def plan_reply(workdir: Path | str, cards, *, round_number: int = 1, **overrides) -> dict:
    """A well-formed `plan_round` reply: report and prof files are written, cards cite the diagnosis."""
    report, refs = write_round_files(workdir, round_number)
    data = {
        "analysis_report": report,
        "signature": signature(),
        "diagnosis": diagnosis(),
        "profile_refs": refs,
        "experiment_cards": list(cards),
    }
    data.update(overrides)
    return data


def review_reply(
    workdir: Path | str,
    *,
    round_number: int = 1,
    merged: list[str] | None = None,
    next_titles: list[str] = (),
    diagnosis_id: str = "diag-r2-1",
    **overrides,
) -> dict:
    """A well-formed `review_round` reply: cards for the next round come with this round's diagnosis."""
    report, refs = write_round_files(workdir, round_number)
    data: dict = {"merged_exp_ids": list(merged or []), "analysis_report": report}
    if next_titles:
        data.update(
            {
                "signature": signature(),
                "diagnosis": diagnosis(diagnosis_id),
                "profile_refs": refs,
                "next_cards": [card(title, diagnosis_id=diagnosis_id) for title in next_titles],
            }
        )
    data.update(overrides)
    return data
