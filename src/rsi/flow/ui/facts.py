"""事实层：把 `<workdir>/.rsi/` 下已经存在的文件读成数据——不加锁、不写入、不推进游标。

职责范围（只管"磁盘上现在有什么"）：
- 管：run 账本（`state.json`）与事故日志（`incidents.jsonl`）的读；某个 workspace 里有哪些 run；
  各角色邮箱的 append-only 增量读（`inbox.jsonl`）、未读游标、重试记录、死信、handler 日志；
  "关注集合"的文件指纹（给 SSE 判断变没变）；`handlers.json` 的注册表（哪个角色由谁处理、多久超时）。
- 不管：显示成什么样（`view.py`）、HTTP（`server.py`）、状态怎么流转（`engine.py` 那一套）。

三条纪律（它们是"观察台不会干扰正在跑的 run"的全部理由）：
1. **不取锁**：不碰 `.lock`、也不碰 `.mailbox.lock`。`state.json` 是 `atomic_write`（temp + `os.replace`）
   写出来的，读到的永远是完整的一版；`inbox.jsonl` 只追加，末尾半行留到下一轮。
2. **不写**：这里没有一处写操作，连"顺手修一下游标"都没有。
3. **不解析别人的业务文件**：`eval_env.yaml`、`experiences/`、`exp<N>_*/` 只列条目给路径，
   内容归各自模块；要看得走它们自己的 msg 接口。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ... import simpleyaml

# 一个 workspace 的状态全在这里；与 `engine.workspace_roots` 的约定一致（这里不 import engine）。
STATE_DIRNAME = ".rsi"
RUNS_DIRNAME = "flow_runs"
MAILBOX_DIRNAME = "mailbox"
# 项目经验库（`experience` 模块的数据）：<workdir>/experiences/<kind>/<id>.md
EXPERIENCE_DIRNAME = "experiences"
EXPERIENCE_KINDS = ("execution", "optimization", "process")
# 经验模块自己留的事件流（检索命中、引用）与评审包。
EXPERIENCE_EVENTS = ("citations", "retrievals")

# 文档类产物：SE 的每轮分析/复盘报告、它出的实验卡、轮次里的 prof 摘要、实验自己的
# 理论分析（ANALYSIS.md）、根因分析（RCA.md）与收尾的 RESULT.md。
# 只认这几种模式——观察台不接受任意路径，列表由服务端自己扫出来。
REPORT_PATTERNS = (
    ("report", "cycles/round_*/analysis_report.md"),
    ("prof", "cycles/round_*/prof/*.md"),
    ("card", "cycles/round_*/cards/*.md"),
    ("theory", "exp*/ANALYSIS.md"),
    ("rca", "exp*/RCA.md"),
    ("result", "exp*/RESULT.md"),
)
REPORT_LABELS = {
    "report": "SE 分析报告",
    "prof": "prof 摘要",
    "card": "实验卡",
    "theory": "实验理论分析",
    "rca": "实验根因分析",
    "result": "实验 RESULT",
}

# 每个角色目录下会被观察的文件（有限枚举，不递归全盘）。
ROLE_FILES = ("inbox.jsonl", "read_cursor.json", "attempts.json", "dead_letter.jsonl", "handler.log")
# mailbox 根目录下不属于任何角色的观察项。
MAILBOX_FILES = ("incidents.jsonl",)

# 账本里不参与投影的"重档案"：`command_responses` / `message_responses` 会随每次唤醒增长，
# 全量吐给页面只会把浏览器拖死。条数与字节数照报，原文走 `raw/state` 下载。
HEAVY_STATE_KEYS = ("message_responses", "command_responses")


class FactsError(RuntimeError):
    """工作目录不可用（不存在 / 不是目录）。"""


_ROUND_IN_PATH = re.compile(r"round_(\d+)")


def _round_of(rel_path: str) -> int | None:
    """`cycles/round_2/...` -> 2；不在轮次目录里就 None。"""
    match = _ROUND_IN_PATH.search(rel_path)
    return int(match.group(1)) if match else None


def read_bytes_quickly(path: str | Path) -> bytes:
    """把文件读完就立刻关掉，**解析放在关掉之后**。

    为什么在乎这一下：`state.json` / `read_cursor.json` / `attempts.json` 都是
    `temp + os.replace` 原子写出来的，而 Windows 上 `os.replace` 无法覆盖一个正被打开的
    文件（本仓库 `src/rsi/filelock.py` 的文件头也写了同一条）。实测更糟：在这台机器上
    即使 `CreateFileW` 带上 `FILE_SHARE_DELETE`，`MoveFileExW` 仍然报 `WinError 5`，
    只有关掉句柄才成功。所以这里能做的最好的事就是**把句柄开着的窗口压到最短**：
    一次顺序读、马上关，`json.loads` 在关掉之后再跑（4 MB 的账本，解析比读慢得多）。

    真正的消除办法在写端（读者不参与写），观察台不做：它不该为此去抢 workflow 的锁，
    也不该为读一个文件而在别处留下 `.lock` 之类的痕迹。
    """
    with Path(path).open("rb") as handle:
        return handle.read()


def _read_json(path: Path, default: Any = None) -> Any:
    """读一个 JSON 文件；读不出来返回 default（观察台不因为一个坏文件整页失败）。"""
    try:
        return json.loads(read_bytes_quickly(path).decode("utf-8"))
    except (OSError, ValueError):
        return default


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """逐行读 JSONL，坏行跳过（与 `IncidentLog.read` 同语义）。"""
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                text = raw.strip()
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except ValueError:
                    continue
                if isinstance(data, dict):
                    records.append(data)
    except OSError:
        return []
    return records


# ----------------------------------------------------------------------
# workspace
# ----------------------------------------------------------------------


@dataclass(slots=True)
class Workspace:
    """一个 workspace 的只读视图：所有路径都从 `--workdir` 推出来，绝不回到代码仓库里找。"""

    root: Path
    runs_root: Path
    mailbox_root: Path
    handlers_file: Path
    inbox: "InboxReader" = field(default_factory=lambda: InboxReader())
    _state_cache: dict[str, tuple[tuple[int, int], dict[str, Any] | None, str | None]] = field(default_factory=dict)
    _cache: dict[tuple[str, str], tuple[tuple[int, int], Any]] = field(default_factory=dict)

    @classmethod
    def open(cls, workdir: str | Path, *, handlers_file: str | Path | None = None) -> "Workspace":
        root = Path(workdir).expanduser()
        if not root.is_dir():
            raise FactsError(f"workdir does not exist: {root}")
        root = root.resolve()
        base = root / STATE_DIRNAME
        return cls(
            root=root,
            runs_root=base / RUNS_DIRNAME,
            mailbox_root=base / MAILBOX_DIRNAME,
            handlers_file=Path(handlers_file) if handlers_file else default_handlers_file(),
        )

    # ---------------------------------------------------------------- runs

    def run_ids(self) -> list[str]:
        """有账本的 run（按目录名排序；`state.json` 读不出来的也算，因为"读不出来"本身要报）。"""
        if not self.runs_root.is_dir():
            return []
        return sorted(
            item.name
            for item in self.runs_root.iterdir()
            if item.is_dir() and (item / "state.json").exists()
        )

    def run_dir(self, run_id: str) -> Path:
        return self.runs_root / run_id

    def read_state(self, run_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """`(state, error)`：读不出来时 state 为 None 并说明原因，不抛异常。

        真实 run 的账本会长到几 MB（`waits` / `*_responses` 都攒在里面），所以按 `(mtime, size)`
        缓存一份解析结果：文件没变就不重复解析，变了才重读（`atomic_write` 保证读到完整的一版）。
        """
        path = self.run_dir(run_id) / "state.json"
        try:
            info = path.stat()
        except OSError:
            return None, f"no state.json under {path.parent.name}"
        mark = (info.st_mtime_ns, info.st_size)
        cached = self._state_cache.get(str(path))
        if cached is not None and cached[0] == mark:
            return cached[1], cached[2]
        try:
            data = json.loads(read_bytes_quickly(path).decode("utf-8"))
        except (OSError, ValueError) as error:
            result: tuple[dict[str, Any] | None, str | None] = (None, f"{type(error).__name__}: {error}")
        else:
            result = (data, None) if isinstance(data, dict) else (None, "state.json is not an object")
        self._state_cache[str(path)] = (mark, result[0], result[1])
        return result

    def read_incidents(self, run_id: str) -> list[dict[str, Any]]:
        """完整的事故时间线（`state.incidents` 只留最近 200 条，磁盘上的是全量）。"""
        return _read_jsonl(self.run_dir(run_id) / "incidents.jsonl")

    def read_repairs(self, run_id: str) -> list[dict[str, Any]]:
        """本 run 的修复账本（`repairs.jsonl`，由 `python -m rsi.flow repair add` 追加）。

        它和 `state.json` / `incidents.jsonl` 一样是 run 账本的一部分：观察台只读，不改、不判。
        """
        return _read_jsonl(self.run_dir(run_id) / "repairs.jsonl")

    def contracts(self, run_id: str) -> dict[str, Any]:
        """run 账本里记的 `contract`（已冻结的那份）；不另外去读 `contract.yaml`。"""
        state, _error = self.read_state(run_id)
        contract = (state or {}).get("contract")
        return contract if isinstance(contract, dict) else {}

    # ------------------------------------------------------------- mailbox

    def roles(self) -> list[str]:
        """真实存在的角色邮箱目录（`driver` 的游标那种点开头的文件不算）。"""
        if not self.mailbox_root.is_dir():
            return []
        return sorted(
            item.name for item in self.mailbox_root.iterdir() if item.is_dir() and not item.name.startswith(".")
        )

    def role_dir(self, role: str) -> Path:
        return self.mailbox_root / role

    def read_cursor(self, role: str) -> dict[str, Any]:
        data = _read_json(self.role_dir(role) / "read_cursor.json", {})
        return data if isinstance(data, dict) else {}

    def read_attempts(self, role: str) -> dict[str, Any]:
        data = _read_json(self.role_dir(role) / "attempts.json", {})
        return data if isinstance(data, dict) else {}

    def read_dead_letters(self, role: str) -> list[dict[str, Any]]:
        return _read_jsonl(self.role_dir(role) / "dead_letter.jsonl")

    def worker_incidents(self) -> list[dict[str, Any]]:
        """worker 顶层写下的崩溃记录（driver 会把它们转发给协调者，这里直接给人看）。"""
        return _read_jsonl(self.mailbox_root / "incidents.jsonl")

    def read_inbox(self, role: str) -> list[dict[str, Any]]:
        """一个角色邮箱里的全部信封（append-only 增量读，见 `InboxReader`）。"""
        return self.inbox.read(self.role_dir(role) / "inbox.jsonl")

    def tail_log(self, role: str, lines: int = 200) -> list[str]:
        return tail_text(self.role_dir(role) / "handler.log", lines)

    def registered(self) -> dict[str, dict[str, Any]]:
        """`handlers.json` 里注册的接收方（只取展示要用的几项；坏了就是空表）。"""
        data = _read_json(self.handlers_file, {})
        handlers = data.get("handlers") if isinstance(data, dict) else None
        if not isinstance(handlers, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for name, item in handlers.items():
            if not isinstance(item, dict):
                continue
            out[str(name)] = {
                "entrypoint": item.get("entrypoint"),
                "mode": item.get("mode") or "sync",
                "timeout": item.get("timeout"),
                "max_attempts": item.get("max_attempts"),
            }
        return out

    # -------------------------------------------------------- 产物与目录

    def artifact_dirs(self, run_id: str, state: dict[str, Any] | None) -> list[dict[str, Any]]:
        """run 关联到的产物目录，只报条目与路径，不解析内容。"""
        rows: list[dict[str, Any]] = []
        workdir = Path(str((state or {}).get("workdir") or self.root))
        candidates = [("workdir", workdir)]
        for exp in ((state or {}).get("experiments") or {}).values():
            if isinstance(exp, dict) and exp.get("exp_dir"):
                candidates.append((f"exp:{exp.get('exp_id')}", Path(str(exp["exp_dir"]))))
        for label, path in candidates:
            rows.append(
                {
                    "label": label,
                    "path": str(path),
                    "exists": path.is_dir(),
                    "entries": list_dir(path)[:12],
                }
            )
        return rows

    # -------------------------------------------------------- 经验库（只读）

    def experiences_root(self) -> Path:
        return self.root / EXPERIENCE_DIRNAME

    def experience_files(self) -> list[Path]:
        """项目经验库里的条目文件：`<kind>/<experience_id>.md`。"""
        root = self.experiences_root()
        if not root.is_dir():
            return []
        files: list[Path] = []
        for kind in EXPERIENCE_KINDS:
            files.extend(sorted((root / kind).glob("*.md")))
        files.extend(sorted(root.glob("*.md")))  # 兼容按别的目录约定放的条目
        return files

    def read_experience(self, path: Path) -> dict[str, Any]:
        """一条经验：front matter（`---` 之间那段 YAML）+ 正文。解析不了就只给正文。"""
        text = read_bytes_quickly(path).decode("utf-8", "replace")
        meta, body = split_front_matter(text)
        entry = dict(meta)
        entry["_path"] = str(path)
        entry["_name"] = path.stem
        entry["_kind_dir"] = path.parent.name
        entry["_body"] = body
        entry["_bytes"] = len(text.encode("utf-8"))
        return entry

    def experiences(self) -> list[dict[str, Any]]:
        entries = []
        for path in self.experience_files():
            entry = self._cached(path, self.read_experience, bucket="experience")
            if isinstance(entry, dict):
                entries.append(entry)
        entries.sort(key=lambda item: str(item.get("created_at") or ""))
        return entries

    def review_packages(self) -> dict[str, dict[str, Any]]:
        """`experiences/.reviews/<review_id>.json` 的评审包（键是 review_id）。"""
        directory = self.experiences_root() / ".reviews"
        out: dict[str, dict[str, Any]] = {}
        if not directory.is_dir():
            return out
        for path in sorted(directory.glob("*.json")):
            data = self._cached(path, lambda item: _read_json(item), bucket="review")
            if isinstance(data, dict):
                out[str(data.get("review_id") or path.stem)] = data
        return out

    def experience_events(self, name: str) -> list[dict[str, Any]]:
        """`experiences/.events/<citations|retrievals>.jsonl`（append-only）。"""
        return _read_jsonl(self.experiences_root() / ".events" / f"{name}.jsonl")

    # ---------------------------------------------------------------- 文档

    def report_files(self) -> list[dict[str, Any]]:
        """`cycles/round_*/analysis_report.md`、`cycles/round_*/cards/*.md`、`exp*/ANALYSIS.md`、
        `exp*/RCA.md`、`exp*/RESULT.md`。

        `id` 就是相对 workdir 的路径（`cycles/round_2/analysis_report.md`）——页面靠它选文档，
        而它只能来自这里扫出来的清单，不接受客户端传任意路径。
        """
        rows: list[dict[str, Any]] = []
        for kind, pattern in REPORT_PATTERNS:
            for path in sorted(self.root.glob(pattern)):
                if not path.is_file():
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                rel = path.relative_to(self.root).as_posix()
                rows.append(
                    {
                        "id": rel,
                        "kind": kind,
                        "kind_label": REPORT_LABELS.get(kind, kind),
                        "rel": rel,
                        "name": path.name,
                        "round": _round_of(rel),
                        "bytes": info.st_size,
                        "mtime": info.st_mtime,
                        "path": str(path),
                    }
                )
        return rows

    def read_report(self, rel_path: str) -> str:
        """读一份文档（只允许 `report_files()` 里出现过的 id）。"""
        known = {row["id"] for row in self.report_files()}
        if rel_path not in known:
            raise FactsError(f"不认识的文档：{rel_path}")
        path = self.root / rel_path
        return self._cached(path, lambda item: read_bytes_quickly(item).decode("utf-8", "replace"), bucket="report") or ""

    # ---------------------------------------------------------------- 缓存

    def _cached(self, path: Path, loader: Any, *, bucket: str) -> Any:
        """按 `(mtime_ns, size)` 缓存一次解析结果；文件没变就不重复解析。

        真实项目里经验正文 + 评审包能有几 MB（14 个评审包、每个 100–200 KB），
        每次打开页面都重读重解析没有意义。
        """
        try:
            info = path.stat()
        except OSError:
            return None
        mark = (info.st_mtime_ns, info.st_size)
        key = (bucket, str(path))
        hit = self._cache.get(key)
        if hit is not None and hit[0] == mark:
            return hit[1]
        value = loader(path)
        self._cache[key] = (mark, value)
        return value

    # ---------------------------------------------------------------- 指纹

    def watch_paths(self, run_id: str | None) -> list[Path]:
        """SSE 要盯的文件（有限枚举：一两个账本文件 + 每角色 5 个文件 + 经验库）。"""
        paths: list[Path] = []
        if run_id:
            paths.append(self.run_dir(run_id) / "state.json")
            paths.append(self.run_dir(run_id) / "incidents.jsonl")
            paths.append(self.run_dir(run_id) / "repairs.jsonl")
        paths.extend(self.mailbox_root / name for name in MAILBOX_FILES)
        for role in self.roles():
            paths.extend(self.role_dir(role) / name for name in ROLE_FILES)
        return paths

    def experience_watch_paths(self) -> list[Path]:
        """经验库要盯的文件：条目 md + 评审包 + 两个事件流（都是追加或新增，数量有界）。"""
        root = self.experiences_root()
        if not root.is_dir():
            return []
        paths: list[Path] = []
        for kind in EXPERIENCE_KINDS:
            paths.extend((root / kind).glob("*.md"))
        paths.extend((root / ".reviews").glob("*.json"))
        paths.extend((root / ".events" / f"{name}.jsonl") for name in EXPERIENCE_EVENTS)
        return paths

    def fingerprint(self, run_id: str | None, *, experiences: bool = False) -> dict[str, tuple[int, int]]:
        """`path -> (mtime_ns, size)`：变了就说明该重画（不读内容，只 stat）。"""
        marks: dict[str, tuple[int, int]] = {}
        paths = self.watch_paths(run_id)
        if experiences:
            paths = paths + self.experience_watch_paths()
        for path in paths:
            try:
                info = path.stat()
            except OSError:
                continue
            marks[str(path)] = (info.st_mtime_ns, info.st_size)
        return marks


def default_handlers_file() -> Path:
    """仓库根的 `handlers.json`（代码级配置，不复制到 workspace）。

    `src/rsi/flow/ui/facts.py` -> 上溯 4 层是仓库根。读不到就返回该路径，`registered()` 自会返回空表。
    """
    return Path(__file__).resolve().parents[4] / "handlers.json"


# ----------------------------------------------------------------------
# 只读辅助
# ----------------------------------------------------------------------


class InboxReader:
    """append-only 邮箱的增量读：只解析新增的字节，末尾半行留到下一轮。

    每个文件记住 `(offset, records)`；文件变短（被截断/重建）就重头再来。
    没有锁，因为 `inbox.jsonl` 只追加，读到一半的行不会被别人改写。
    """

    def __init__(self) -> None:
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._offset: dict[str, int] = {}
        self._bad_lines = 0

    @property
    def bad_lines(self) -> int:
        return self._bad_lines

    def read(self, path: Path) -> list[dict[str, Any]]:
        key = str(path)
        records = self._records.setdefault(key, [])
        try:
            size = path.stat().st_size
        except OSError:
            return records
        offset = self._offset.get(key, 0)
        if size < offset:  # 被截断或重建：从头来过
            records.clear()
            offset = 0
        if size == offset:
            return records
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read(size - offset)
        except OSError:
            return records
        cut = chunk.rfind(b"\n")
        if cut < 0:  # 只有半行：等下一轮
            return records
        body = chunk[: cut + 1]
        self._offset[key] = offset + len(body)
        for raw in body.splitlines():
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except ValueError:
                self._bad_lines += 1
                continue
            if isinstance(data, dict):
                records.append(data)
        return records


def tail_text(path: Path, lines: int) -> list[str]:
    """读文本文件末尾 N 行（整读后切片：观察台不用为一行日志去实现 seek 逻辑）。"""
    if lines <= 0:
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return []
    rows = content.splitlines()
    return rows[-lines:]


def list_dir(path: Path, *, limit: int = 40) -> list[dict[str, Any]]:
    """列一层目录（名字、是否目录、大小、改动时间），不递归。"""
    try:
        items = sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name))
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for item in items[:limit]:
        try:
            info = item.stat()
            size = None if item.is_dir() else info.st_size
            mtime = info.st_mtime
        except OSError:
            size, mtime = None, None
        rows.append({"name": item.name, "dir": item.is_dir(), "size": size, "mtime": mtime})
    return rows


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def json_bytes(value: Any) -> int:
    """一个对象序列化后的字节数（给"这只大块有多少"报个数，不展开它）。"""
    try:
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def count_lines(path: Path) -> int:
    total = 0
    try:
        with path.open("rb") as handle:
            for _line in handle:
                total += 1
    except OSError:
        return 0
    return total


def iter_envelopes(workspace: Workspace, roles: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """所有角色邮箱里的信封，各带一个 `_role` 标记（同一条消息只会在一个邮箱里出现一次）。"""
    rows: list[dict[str, Any]] = []
    for role in roles if roles is not None else workspace.roles():
        for envelope in workspace.read_inbox(role):
            item = dict(envelope)
            item["_role"] = role
            rows.append(item)
    return rows


def env_str(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    return str(value) if isinstance(value, str) else ""


def env_payload(record: dict[str, Any]) -> dict[str, Any]:
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else {}


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """把 `---` 包起来的那段 YAML 头和正文分开。读不出头就返回 `({}, 全文)`。

    经验条目是 `experience` 模块写的 Markdown，头里是结论/适用条件/评审状态这些结构化字段。
    这里只解析、不判断——状态与提升资格以 `experience` 模块为准。
    """
    stripped = text.lstrip("\ufeff")
    if not stripped.startswith("---"):
        return {}, stripped
    body = stripped[3:]
    end = body.find("\n---")
    if end < 0:
        return {}, stripped
    head = body[:end]
    tail = body[end + 4 :]
    try:
        meta = simpleyaml.safe_load(head)
    except Exception:  # noqa: BLE001 - 头坏了也要能把正文显示出来
        return {}, stripped
    return (meta if isinstance(meta, dict) else {}), tail.lstrip("\n")


__all__ = [
    "FactsError",
    "InboxReader",
    "Workspace",
    "default_handlers_file",
    "env_payload",
    "env_str",
    "file_size",
    "count_lines",
    "iter_envelopes",
    "json_bytes",
    "list_dir",
    "read_bytes_quickly",
    "read_report",
    "REPORT_LABELS",
    "REPORT_PATTERNS",
    "split_front_matter",
    "tail_text",
    "EXPERIENCE_DIRNAME",
    "EXPERIENCE_EVENTS",
    "EXPERIENCE_KINDS",
    "HEAVY_STATE_KEYS",
    "MAILBOX_FILES",
    "ROLE_FILES",
]
