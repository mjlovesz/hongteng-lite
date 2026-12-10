"""文件职责：只读取证——把 `flow_runs/*/evidence/` 的追加写文件、`state.json`、`compare_results/` 与经验库读成结构化的记录。

Read-only access to what the tuning flow left behind.

职责范围（只管读，不管解释）：
- 管：容错读 JSON / JSONL；枚举 run 目录；按名字取某个证据流；解析时间戳。
- 不管：任何判断与汇总（在 `scan.py` / `findings.py`）；也不写任何文件。

一条约定：**坏行不抛异常**。证据是追加写的，进程被杀会留下半行；读到半行就跳过，继续读后面的
（跳过几条会在结果里记成 `bad_lines` 计数，不静默）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import layout


def read_json(path: str | Path) -> dict[str, Any] | None:
    """读一个 JSON 对象文件；不存在、读不了、不是对象都返回 None。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def read_jsonl(path: str | Path) -> tuple[list[dict[str, Any]], int]:
    """读一个 JSONL 文件，返回（记录列表, 坏行数）。文件不存在返回空。"""
    target = Path(path)
    if not target.exists():
        return [], 0
    records: list[dict[str, Any]] = []
    bad = 0
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if isinstance(value, dict):
                    records.append(value)
    except OSError:
        return records, bad
    return records, bad


def run_dirs(workdir: str | Path) -> list[Path]:
    """列出工作目录里所有 run 的目录（有 `evidence/` 或 `state.json` 的才算），按名字排序。"""
    root = layout.runs_root(workdir)
    if not root.is_dir():
        return []
    found = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        if layout.evidence_root(folder).is_dir() or (folder / "state.json").exists():
            found.append(folder)
    return found


def streams(run_dir: str | Path) -> dict[str, list[dict[str, Any]]]:
    """把一个 run 的全部证据流读出来：`{流名: 记录列表}`。

    另带一个键 `bad_lines`（`[{"count": n}]`，只在有坏行时出现），给页面提示"有半行没读进来"。
    其它流的键名与文件名一致（`step` / `reply` / `cost` / `outcome` / `round` / `version` / …）。
    """
    root = layout.evidence_root(run_dir)
    result: dict[str, list[dict[str, Any]]] = {}
    bad = 0
    if root.is_dir():
        for file in sorted(root.glob("*.jsonl")):
            records, skipped = read_jsonl(file)
            bad += skipped
            result[file.stem] = records
    result["bad_lines"] = [{"count": bad}] if bad else []
    return result


def at(value: Any) -> datetime | None:
    """把记录里的 `at` 解析成带时区的时间；解析不了返回 None。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def spans(records: Iterable[dict[str, Any]]) -> tuple[datetime | None, datetime | None]:
    """一批记录的起止时间（取 `at` 的最小与最大）。"""
    times = [moment for moment in (at(item.get("at")) for item in records) if moment is not None]
    if not times:
        return None, None
    return min(times), max(times)


def library_entries(workdir: str | Path) -> list[str]:
    """项目经验库里所有条目的 id（`experiences/<kind>/<id>.md` 的文件名）。"""
    root = Path(workdir).resolve() / "experiences"
    if not root.is_dir():
        return []
    entries = []
    for file in sorted(root.glob("*/*.md")):
        entries.append(file.stem)
    return entries


def compare_results(workdir: str | Path) -> list[dict[str, Any]]:
    """读 `compare_results/` 下的全部判定记录（每个文件是一次候选 vs 基线的判定）。"""
    root = Path(workdir).resolve() / "compare_results"
    if not root.is_dir():
        return []
    results = []
    for file in sorted(root.glob("*.json")):
        record = read_json(file)
        if record is not None:
            record.setdefault("_file", str(file))
            results.append(record)
    return results


__all__ = [
    "at",
    "compare_results",
    "library_entries",
    "read_json",
    "read_jsonl",
    "run_dirs",
    "spans",
    "streams",
]
