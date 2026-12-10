"""文件职责：把「流程卡住之后怎么修」变成可记账、可回看的三件事——修复账本、每个 run 一条修复分支、以及唯一的 `state.json` 修改接口。

Repair bookkeeping for a stuck run: one journal per run, one git branch per run, and the only
supported way to change `state.json` (`repair state set`).

职责范围（只管记录与状态读写接口，不管流程）：
- 管：`<runs_root>/<run_id>/repairs.jsonl`（追加写，一次运行一份账本，多条修复按顺序累积）；
  每个 run 一条修复分支 `repair/<run_id>`（`begin` 幂等创建并切过去，后续修复都提交在上面）；
  `state.json` 的受控读写（`state get` / `state set`，每次修改自动落一条 L3 记录）。
- 不管：判定（`compare` / `judge`）、流程推进（`engine`）、事故分级（`reporting`）、该修什么
  （那是修复技能与人的判断）、修完怎么让流程继续（driver 叫醒，见 `flow/driver.py`）。

三条边界：
1. **只追加**：账本一次写一行，不修改已写下的记录；状态修改的证据（改前/改后）在记录里。
2. **状态只走接口**：`state set` 是唯一被支持的改法，手改 `state.json` 不在设计内。接口做三件事——
   工作流正在处理消息时拒写、改完核对确实变了、把改动落进修复账本。
3. **不动 `state_version`（除非显式要求）**：`state_version` 是消息关联用的，在途 agent 任务的
   `COMPLETION` 带着它；改了它这些回执会被判 `stale completion state_version`，等于把在途任务全废掉。
   所以默认不碰，只在"故意要放弃在途任务"时才 `--bump-state-version`。

命令行（`python -m rsi.flow repair ...`）：

    repair begin   --workdir WD --run-id R [--branch NAME] [--repo DIR]
    repair add     --workdir WD --run-id R --symptom S --blame hongteng|env [...]
    repair list    --workdir WD --run-id R [--format md|json]
    repair state get --workdir WD --run-id R [--path a.b.0.c]
    repair state set --workdir WD --run-id R --symptom S --blame hongteng|env --set a.b=1 [...]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..filelock import FileLock
from ..mailbox import FileMailbox
from ..messages import utc_now
from ..post_send import worker_is_active
from .common import atomic_write
from .engine import workspace_roots

__all__ = [
    "BLAME_LABELS",
    "LEVEL_LABELS",
    "STATUS_LABELS",
    "RepairError",
    "append_record",
    "branch_name",
    "change_state",
    "current_commit",
    "ensure_branch",
    "journal_path",
    "main",
    "read_journal",
    "repo_root",
]

# 归责：这个坑是谁的。只有 `hongteng` 才值得改代码；`env` 记录一笔就算完（不修）。
BLAME_LABELS = {"hongteng": "hongteng 代码", "env": "环境"}
# 修复手段的深浅：运维（不动代码不动状态）/ 代码（分支上改）/ 状态（走 `state set`）。
LEVEL_LABELS = {"L1": "运维", "L2": "代码", "L3": "状态"}
# 记录的生命周期。`skipped` 是"判断过、不是我们的问题、不修"。
STATUS_LABELS = {"open": "进行中", "fixed": "已修", "verified": "已验证", "skipped": "不修", "escalated": "需人决定"}

# 工作流的邮箱名（`handlers.json` 里注册的就是 `workflow`）。
WORKFLOW_RECIPIENT = "workflow"


class RepairError(RuntimeError):
    """修复账本或状态接口无法按要求完成时抛出的错误（参数/现场不允许，而不是程序缺陷）。"""


# ----------------------------------------------------------------------
# 修复账本
# ----------------------------------------------------------------------


def journal_path(runs_root: str | Path, run_id: str) -> Path:
    """返回某个 run 的修复账本路径（与 `state.json` 同级，跟着 run 走）。"""
    return Path(runs_root) / run_id / "repairs.jsonl"


def read_journal(runs_root: str | Path, run_id: str) -> list[dict[str, Any]]:
    """读出某个 run 的全部修复记录。做法：逐行解析 jsonl，坏行跳过（账本是人工/handler 写的，不能因为一行坏了整份读不出）。

    Every repair record of the run, oldest first; a broken line is skipped, never fatal."""
    path = journal_path(runs_root, run_id)
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return records
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def _next_id(records: Iterable[dict[str, Any]]) -> str:
    """下一个修复编号：`R1`、`R2`……（按已有记录里最大的数字 +1，不用条数，删不掉也不会重号）。"""
    biggest = 0
    for item in records:
        raw = str(item.get("repair_id") or "")
        if raw.startswith("R") and raw[1:].isdigit():
            biggest = max(biggest, int(raw[1:]))
    return f"R{biggest + 1}"


def append_record(runs_root: str | Path, run_id: str, record: dict[str, Any]) -> dict[str, Any]:
    """追加一条修复记录并返回落盘后的记录。做法：取锁、读现有记录算编号、补 `repair_id`/`at`，再追加一行并落盘。

    Append one repair record (adds `repair_id` and `at`) under an exclusive lock."""
    path = journal_path(runs_root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=10.0):
        records = read_journal(runs_root, run_id)
        item = dict(record)
        item["repair_id"] = _next_id(records)
        item["run_id"] = run_id
        item["at"] = utc_now()
        text = json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    return item


# ----------------------------------------------------------------------
# 修复分支
# ----------------------------------------------------------------------


def repo_root() -> Path:
    """hongteng 代码仓库根（`src/rsi/flow/repair.py` 往上四层）。修复分支建在这里，不是建在工作目录里。"""
    return Path(__file__).resolve().parents[3]


def branch_name(run_id: str) -> str:
    """一次运行一条分支：`repair/<run_id>`（run_id 里可能有分隔符，只保留字母数字与 `-`/`_`）。"""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in run_id).strip("-")
    if not safe:
        raise RepairError("run_id is empty: cannot name a repair branch")
    return f"repair/{safe}"


def _git(repo: Path, *args: str, check: bool = True) -> str:
    """在仓库里跑一条 git 命令，返回 stdout。失败时把 stderr 原样带进异常（修复时最需要看的就是它）。"""
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RepairError(f"git {' '.join(args)} failed ({result.returncode}): {detail}")
    return (result.stdout or "").strip()


def current_branch(repo: Path) -> str | None:
    """当前分支名；不在 git 仓库里或 detached 时返回 None。"""
    try:
        name = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    except RepairError:
        return None
    return None if name in ("", "HEAD") else name


def current_commit(repo: Path) -> str | None:
    """当前 HEAD 的短 sha；不在 git 仓库里返回 None。"""
    try:
        return _git(repo, "rev-parse", "--short", "HEAD") or None
    except RepairError:
        return None


def is_dirty(repo: Path) -> bool:
    """工作区有没有未提交的改动（含未跟踪文件）。"""
    try:
        return bool(_git(repo, "status", "--porcelain"))
    except RepairError:
        return False


def ensure_branch(repo: str | Path, run_id: str, *, name: str | None = None) -> dict[str, Any]:
    """确保这个 run 的修复分支存在并切过去（幂等）。做法：查 `git branch --list`，没有就 `switch -c`，有就 `switch`；返回分支名、是否新建、HEAD、工作区是否脏。

    Create-or-enter the one repair branch of this run; calling it twice is harmless."""
    root = Path(repo).expanduser().resolve()
    if not (root / ".git").exists():
        raise RepairError(f"not a git work tree: {root}")
    branch = name or branch_name(run_id)
    existing = _git(root, "branch", "--list", branch)
    created = not bool(existing.strip())
    if created:
        _git(root, "switch", "-c", branch)
    elif current_branch(root) != branch:
        _git(root, "switch", branch)
    dirty = is_dirty(root)
    result: dict[str, Any] = {
        "repo": str(root),
        "run_id": run_id,
        "branch": branch,
        "created": created,
        "head": current_commit(root),
        "dirty": dirty,
    }
    if dirty:
        result["warning"] = (
            "工作区有未提交的改动：先提交或 stash，别把无关改动带进修复提交"
            "（这条分支上的提交应当只包含本 run 的修复）"
        )
    return result


# ----------------------------------------------------------------------
# state.json 的受控读写
# ----------------------------------------------------------------------


def _split_path(path: str) -> list[str | int]:
    """把 `experiments.exp3.step` 拆成键与下标（纯数字段当下标）。空段直接报错，别悄悄改错地方。"""
    parts: list[str | int] = []
    for raw in str(path or "").split("."):
        piece = raw.strip()
        if not piece:
            raise RepairError(f"bad state path: {path!r}")
        parts.append(int(piece) if piece.isdigit() else piece)
    if not parts:
        raise RepairError("state path is required")
    return parts


def read_in(data: Any, path: str) -> Any:
    """按路径取值；中间或末段缺失抛 RepairError（带上是哪一段断的，不返回 None 冒充"没有"）。"""
    exists, value = read_optional(data, path)
    if not exists:
        raise RepairError(f"state path {path!r} not found")
    return value


def read_optional(data: Any, path: str) -> tuple[bool, Any]:
    """按路径取值，末段不存在时返回 `(False, None)`（补新字段要用它，而不是把"没有"当成错误）。

    `(exists, value)`; the *last* segment may be absent, an absent parent is still an error."""
    parts = _split_path(path)
    node = data
    walked: list[str] = []
    for index, part in enumerate(parts):
        walked.append(str(part))
        last = index == len(parts) - 1
        if isinstance(part, int):
            if not isinstance(node, list):
                raise RepairError(f"state path {path!r} expects a list at {'.'.join(walked[:-1]) or '<root>'}")
            if part >= len(node):
                if last:
                    return False, None
                raise RepairError(f"state path {path!r} is out of range at {'.'.join(walked)} (len={len(node)})")
            node = node[part]
        else:
            if not isinstance(node, dict):
                raise RepairError(f"state path {path!r} expects an object at {'.'.join(walked[:-1]) or '<root>'}")
            if part not in node:
                if last:
                    return False, None
                raise RepairError(f"state path {path!r} not found: {'.'.join(walked)}")
            node = node[part]
    return True, node


def write_in(data: Any, path: str, value: Any) -> None:
    """按路径写值（原地改）。末段可以是新键（补一个新字段），中间段必须已存在——不做"顺手创建整棵子树"。"""
    parts = _split_path(path)
    parent_path = parts[:-1]
    node = data
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if last:
            if isinstance(part, int):
                if not isinstance(node, list) or part >= len(node):
                    raise RepairError(f"state path {path!r} is out of range")
                node[part] = value
            else:
                if not isinstance(node, dict):
                    raise RepairError(f"state path {path!r} expects an object as parent")
                node[part] = value
            return
        try:
            node = read_in(node, str(part))
        except RepairError as error:
            raise RepairError(f"cannot write {path!r}: {error}") from error


def _parse_value(raw: str) -> Any:
    """命令行上的值：先按 JSON 解析（数字/布尔/null/数组/对象），解析不了就当字符串。"""
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _pending_waits(state: dict[str, Any]) -> list[dict[str, Any]]:
    """账本里还在等的条目（只取仍挂着、没被判过的），给状态修改后的提醒用。"""
    waits = state.get("waits") if isinstance(state.get("waits"), dict) else {}
    pending: list[dict[str, Any]] = []
    for wait_id, item in waits.items():
        if not isinstance(item, dict):
            continue
        if item.get("state") in (None, "pending", "sent", "waiting"):
            pending.append(
                {
                    "id": wait_id,
                    "owner": item.get("owner"),
                    "message_type": item.get("message_type"),
                    "to": item.get("to"),
                }
            )
    return pending


def change_state(
    runs_root: str | Path,
    mailbox_root: str | Path,
    run_id: str,
    sets: Sequence[tuple[str, str]],
    *,
    symptom: str,
    blame: str,
    reason: str,
    operator: str,
    force: bool = False,
    bump_state_version: bool = False,
) -> dict[str, Any]:
    """按 `path=value` 改 run 的 `state.json`，并把这次修改记进修复账本。

    做法：读状态 → 检查工作流此刻没在处理消息（否则拒写，除非 `--force`）→ 逐条改并记下改前/改后 →
    没有实际变化就报错 → （可选）自增 `state_version` → 原子落盘 → 追加一条 L3 记录。

    The supported way to change a run's state: guarded, recorded, and never silently a no-op."""
    if blame not in BLAME_LABELS:
        raise RepairError(f"unknown blame: {blame!r} (choose from {', '.join(BLAME_LABELS)})")
    if not sets:
        raise RepairError("state set needs at least one --set path=value")
    runs_root = Path(runs_root)
    state_file = runs_root / run_id / "state.json"
    if not state_file.exists():
        raise RepairError(f"no state.json for run {run_id!r}: {state_file}")

    mailbox = FileMailbox(Path(mailbox_root))
    if worker_is_active(mailbox, WORKFLOW_RECIPIENT) and not force:
        raise RepairError(
            "workflow 正在处理消息（邮箱锁被占着）：此刻改状态会被它下一次落盘盖掉。"
            "等这一步处理完再改；确认要抢改就加 --force"
        )

    try:
        state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise RepairError(f"state.json is unreadable: {type(error).__name__}: {error}") from error
    if not isinstance(state, dict):
        raise RepairError("state.json is not an object")

    changes: list[dict[str, Any]] = []
    for path, raw_value in sets:
        exists, before = read_optional(state, path)
        value = _parse_value(raw_value)
        if exists and before == value:
            continue
        write_in(state, path, value)
        change = {"path": path, "before": before if exists else None, "after": value}
        if not exists:
            change["created"] = True
        changes.append(change)
    if not changes:
        raise RepairError("nothing changed: every --set already has that value")

    warnings: list[str] = []
    pending = _pending_waits(state)
    if pending:
        warnings.append(
            f"这个 run 还有 {len(pending)} 条等待在途（{', '.join(str(item['id']) for item in pending[:5])}）。"
            "改的是路由/阶段类字段时，被留在旧状态上的等待可能再没人接；改完先看一眼等待簿"
        )
    if bump_state_version:
        state["state_version"] = int(state.get("state_version") or 0) + 1
        warnings.append("state_version 已自增：在途 agent 任务的 COMPLETION 会被判 stale，等于放弃它们")

    atomic_write(state_file, json.dumps(state, ensure_ascii=False, indent=2))

    record = append_record(
        runs_root,
        run_id,
        {
            "blame": blame,
            "level": "L3",
            "status": "fixed",
            "symptom": symptom,
            "cause": reason,
            "action": f"repair state set：{'；'.join(item['path'] for item in changes)}",
            "resumed": "状态已改，driver 叫醒后按新状态继续" if not bump_state_version else "状态已改（state_version 自增）",
            "state_changes": changes,
            "branch": current_branch(repo_root()),
            "commit": current_commit(repo_root()),
            "operator": operator,
            "warnings": warnings,
        },
    )
    return {"run_id": run_id, "state_file": str(state_file), "changes": changes, "warnings": warnings, "repair": record}


# ----------------------------------------------------------------------
# 命令行
# ----------------------------------------------------------------------


def _common(parser: argparse.ArgumentParser) -> None:
    """给子命令挂上 `--workdir` / `--run-id`（账本与状态都在这两个值定下来的位置里）。"""
    parser.add_argument("--workdir", required=True, help="workspace directory (all run state lives under <workdir>/.rsi/)")
    parser.add_argument("--run-id", required=True)


def _build_parser() -> argparse.ArgumentParser:
    """拼出 `repair` 的子命令表：begin / add / list / state get / state set。"""
    parser = argparse.ArgumentParser(prog="python -m rsi.flow repair", description="修复账本、修复分支与 state 修改接口")
    sub = parser.add_subparsers(dest="command", required=True)

    begin = sub.add_parser("begin", help="ensure this run's repair branch exists and check it out")
    _common(begin)
    begin.add_argument("--branch", help="branch name (default: repair/<run_id>)")
    begin.add_argument("--repo", help="git work tree of hongteng (default: the checkout this code runs from)")

    add = sub.add_parser("add", help="append one repair record")
    _common(add)
    add.add_argument("--symptom", required=True, help="现象：什么卡住了/什么报错（人话，会显示在页面上）")
    add.add_argument("--blame", default="hongteng", choices=sorted(BLAME_LABELS), help="这个坑是谁的")
    add.add_argument(
        "--level",
        default=None,
        choices=sorted(LEVEL_LABELS),
        help="修复手段：L1 运维 / L2 代码 / L3 状态（默认：env 归责→L1，其余→L2）",
    )

    add.add_argument("--status", default=None, choices=sorted(STATUS_LABELS), help="默认：env 归责→skipped，其余→fixed")
    add.add_argument("--cause", default="", help="根因判断（为什么是这个原因，指向证据）")
    add.add_argument("--action", default="", help="做了什么")
    add.add_argument("--verification", default="", help="怎么验的：跑了哪些测试/哪一步重跑成功")
    add.add_argument("--resumed", default="", help="流程怎么续上的")
    add.add_argument("--stage", default="", help="出问题的阶段（run 的 stage）")
    add.add_argument("--exp-id", default="", help="出问题的实验")
    add.add_argument("--step", default="", help="出问题的步骤")
    add.add_argument("--message-type", default="", help="出问题的消息类型")
    add.add_argument("--call-id", default="", help="出问题的调用")
    add.add_argument("--incident-id", action="append", default=[], help="关联的事故编号（可多次）")
    add.add_argument("--file", action="append", default=[], help="改动文件（可多次）")
    add.add_argument("--branch", help="记录用的分支名（默认取当前 git 分支）")
    add.add_argument("--commit", help="记录用的提交（默认取当前 HEAD 短 sha）")
    add.add_argument("--operator", default="mainAgent", help="谁做的")

    listing = sub.add_parser("list", help="print this run's repair records")
    _common(listing)
    listing.add_argument("--format", choices=["md", "json"], default="md")

    state = sub.add_parser("state", help="read or change state.json through the supported interface")
    state_sub = state.add_subparsers(dest="state_command", required=True)
    getter = state_sub.add_parser("get", help="print the whole state or one path inside it")
    _common(getter)
    getter.add_argument("--path", help="only this path (e.g. experiments.exp3.step)")
    setter = state_sub.add_parser("set", help="change state.json (guarded + recorded as L3)")
    _common(setter)
    setter.add_argument("--set", action="append", default=[], metavar="PATH=VALUE", help="可多次；VALUE 按 JSON 解析")
    setter.add_argument("--symptom", required=True, help="为什么需要改状态（会记进修复账本）")
    setter.add_argument("--blame", required=True, choices=sorted(BLAME_LABELS), help="这个坑是谁的")
    setter.add_argument("--reason", required=True, help="根因与这次改动的依据")
    setter.add_argument("--operator", default="mainAgent")
    setter.add_argument("--force", action="store_true", help="工作流正在处理消息时也要改（危险）")
    setter.add_argument("--bump-state-version", action="store_true", help="同时自增 state_version（放弃在途任务）")
    return parser


def _render_markdown(records: Sequence[dict[str, Any]], run_id: str) -> str:
    """把修复记录渲染成一张 Markdown 表（人读；机器请用 `--format json`）。"""
    if not records:
        return f"# run {run_id} 的修复记录\n\n还没有记录。\n"
    lines = [f"# run {run_id} 的修复记录", ""]
    branches = sorted({str(item.get("branch")) for item in records if item.get("branch")})
    lines.append(f"分支：{', '.join(branches) if branches else '—'}")
    lines.append("")
    lines.append("| 编号 | 时间 | 归责 | 手段 | 状态 | 现象 | 分支/提交 |")
    lines.append("|---|---|---|---|---|---|---|")
    for item in records:
        where = f'{item.get("branch") or "—"} @ {item.get("commit") or "—"}'
        lines.append(
            "| {id} | {at} | {blame} | {level} | {status} | {symptom} | {where} |".format(
                id=item.get("repair_id") or "—",
                at=item.get("at") or "—",
                blame=BLAME_LABELS.get(str(item.get("blame")), item.get("blame") or "—"),
                level=LEVEL_LABELS.get(str(item.get("level")), item.get("level") or "—"),
                status=STATUS_LABELS.get(str(item.get("status")), item.get("status") or "—"),
                symptom=(item.get("symptom") or "—").replace("|", "\\|"),
                where=where,
            )
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """`repair` 子命令入口。做法：解析参数、按子命令读账本/建分支/读写状态，结果以 JSON（`list --format md` 除外）打到 stdout。

    Entry point for `python -m rsi.flow repair <begin|add|list|state>`."""
    args = _build_parser().parse_args(argv)
    workdir = Path(args.workdir).expanduser()
    if not workdir.is_dir():
        print(json.dumps({"ok": False, "error": f"--workdir does not exist: {workdir}"}, ensure_ascii=False))
        return 2
    runs_root, mailbox_root = workspace_roots(workdir.resolve())

    try:
        if args.command == "begin":
            repo = Path(args.repo).expanduser() if args.repo else repo_root()
            result = ensure_branch(repo, args.run_id, name=args.branch)
            result["journal"] = str(journal_path(runs_root, args.run_id))
            print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "add":
            repo = repo_root()
            branch = args.branch or current_branch(repo)
            commit = args.commit or current_commit(repo)
            status = args.status or ("skipped" if args.blame == "env" else "fixed")
            level = args.level or ("L1" if args.blame == "env" else "L2")
            where = {
                key: value
                for key, value in (
                    ("stage", args.stage),
                    ("exp_id", args.exp_id),
                    ("step", args.step),
                    ("message_type", args.message_type),
                    ("call_id", args.call_id),
                )
                if value
            }
            incident_ids = [str(item).strip() for item in args.incident_id if str(item).strip()]
            if incident_ids:
                where["incident_ids"] = incident_ids
            warnings: list[str] = []
            if args.blame == "hongteng" and level == "L2" and branch and not branch.startswith("repair/"):
                warnings.append(
                    f"当前在 {branch} 上，不是修复分支。代码类修复应先跑 `repair begin` 拿到 repair/<run_id>，"
                    "否则这次提交落在主线分支上"
                )
            record = append_record(
                runs_root,
                args.run_id,
                {
                    "blame": args.blame,
                    "level": level,
                    "status": status,
                    "symptom": args.symptom,
                    "where": where,
                    "cause": args.cause,
                    "action": args.action,
                    "verification": args.verification,
                    "resumed": args.resumed,
                    "files": [str(item) for item in args.file],
                    "branch": branch,
                    "commit": commit,
                    "operator": args.operator,
                    "warnings": warnings,
                },
            )
            print(json.dumps({"ok": True, "repair": record, "journal": str(journal_path(runs_root, args.run_id))}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "list":
            records = read_journal(runs_root, args.run_id)
            if args.format == "json":
                print(json.dumps({"ok": True, "run_id": args.run_id, "count": len(records), "repairs": records}, ensure_ascii=False, indent=2))
            else:
                print(_render_markdown(records, args.run_id), end="")
            return 0

        if args.command == "state":
            state_file = runs_root / args.run_id / "state.json"
            if not state_file.exists():
                raise RepairError(f"no state.json for run {args.run_id!r}: {state_file}")
            if args.state_command == "get":
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError) as error:
                    raise RepairError(f"state.json is unreadable: {type(error).__name__}: {error}") from error
                payload = read_in(state, args.path) if args.path else state
                print(json.dumps({"ok": True, "run_id": args.run_id, "path": args.path, "value": payload}, ensure_ascii=False, indent=2))
                return 0
            sets: list[tuple[str, str]] = []
            for item in args.set:
                if "=" not in item:
                    raise RepairError(f"--set needs PATH=VALUE, got {item!r}")
                path, _, value = item.partition("=")
                sets.append((path.strip(), value))
            result = change_state(
                runs_root,
                mailbox_root,
                args.run_id,
                sets,
                symptom=args.symptom,
                blame=args.blame,
                reason=args.reason,
                operator=args.operator,
                force=args.force,
                bump_state_version=args.bump_state_version,
            )
            print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
            return 0
    except RepairError as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False, indent=2))
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
