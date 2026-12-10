"""消息定义：每条消息一份定义文件，这里只负责加载和校验。

职责范围（只管"每条消息长什么样"，不管流程怎么走）：
- 管：从 `schemas/messages/` 加载定义（一条消息一个文件）；发出前按定义组装并严格校验请求
  （多字段、缺字段、类型不对、枚举外的值一律报错）；收到回执后按定义核对已声明的字段；
  把定义渲染成 `io_spec` 随任务下发给 subAgent；只读导出（markdown / json）与 `spec_version`。
- 不管：任何业务判断（阶段推进、达标判定、卡怎么分、实验失败怎么办）——那些在状态类里。
  运行时没有任何写入路径：不设"注册消息"的命令，不接受 agent 提交定义。

定义文件（`schemas/messages/<id>.json`，改定义 = 改文件，走 Git）：

    id             定义名，与文件名相同；代码里用它引用这条消息
    kind           agent_task | module_call | outer_call | command | human_input | event | control | receipt
    message_type   线上信封里的 message_type
    reply_type     只有 module_call / outer_call 有：回执是什么类型的事件（eval.final 的回执是 eval.result）
    operation      只有 agent_task 有：subagent.task 的操作名
    role           只有 agent_task 有：从 state["roles"] 的哪个键取角色
    to             收件方在 state["roles"] 里的键（发给 workflow 的写 "workflow"）
    objective      这条消息是干什么的（一句话）
    output_type    只有 agent_task 有：随任务下发的产出类型名
    interruptible  只有 agent_task 有：false 表示这个任务不中止、一定让它做完（如收尾）
    deadline_seconds / max_attempts / resend_on_timeout
                   agent_task 的期限与重试
    inputs         请求的字段表（agent_task 指 payload.inputs；其余指 payload 本体）
    outputs        回执的字段表（agent_task 指 completion.payload.output；human_input 指 answers）
    writes         输出字段落到 state / work 的哪个键（只做说明，不驱动代码）
    rules          字段表表达不了的条件规则，按名字挂在下面的 RULES 里
    normalize      输出归一化钩子的名字（可选）

字段表里每个字段：type（str / int / bool / number / path / dict / list / any / enum / list[T] /
`_types.json` 里的记录名）、required、nullable、allow_empty、enum、description。

严格程度：发出的请求必须与定义完全一致，定义里没有的字段也报错——发送方是 workflow 自己，
不一致就是代码 bug。收到的回执只核对已声明的字段，多出来的字段不报错（模块和 agent 可能
带额外信息）。

本文件不 import 任何业务模块（eval / resource / compare / experience / 各状态类），与
`judge.py` / `common.py` 同级。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..messages import ProtocolError

# 只支持 enforce：不合规就报错。shadow（只记录不拦）已取消，名字留着只为给出清楚的报错。
ENFORCE = "enforce"
SHADOW = "shadow"
MODES = (ENFORCE,)

# 消息种类。前五种是流程步骤（workflow 发出请求并等回执，或收到命令）；后三种是通知与回执形态。
AGENT_TASK = "agent_task"
MODULE_CALL = "module_call"
OUTER_CALL = "outer_call"
COMMAND = "command"
HUMAN_INPUT = "human_input"
EVENT = "event"
CONTROL = "control"
RECEIPT = "receipt"
STEP_KINDS = (AGENT_TASK, MODULE_CALL, OUTER_CALL, COMMAND, HUMAN_INPUT)
NOTICE_KINDS = (EVENT, CONTROL, RECEIPT)
KINDS = STEP_KINDS + NOTICE_KINDS

# `src/rsi/flow/steps.py` -> repository root；定义是代码级的，和 `handlers.json` 一样留在仓库里。
DEFINITIONS_DIR = Path(__file__).resolve().parents[3] / "schemas" / "messages"

_SCALAR_TYPES = frozenset({"any", "str", "int", "bool", "number", "path", "dict", "list", "enum"})
_FIELD_KEYS = frozenset({"type", "required", "nullable", "allow_empty", "enum", "description", "source"})


class MessageFormatError(ProtocolError):
    """要发出的消息与它的定义不一致：workflow 自己的 bug，不发、直接报错。"""


@dataclass(frozen=True)
class Violation:
    """One thing that does not match the declared contract."""

    field: str
    rule: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "rule": self.rule, "message": self.message}


@dataclass(frozen=True)
class Field:
    """One declared field of a message."""

    name: str
    type: str = "any"
    required: bool = False
    allow_empty: bool = True
    nullable: bool = False
    enum: tuple[str, ...] = ()
    description: str = ""
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"name": self.name, "type": self.type, "required": self.required}
        if not self.allow_empty:
            data["allow_empty"] = False
        if self.nullable:
            data["nullable"] = True
        if self.enum:
            data["enum"] = list(self.enum)
        if self.description:
            data["description"] = self.description
        if self.source:
            data["source"] = self.source
        return data


Check = Callable[[Mapping[str, Any], Mapping[str, Any]], list[Violation]]


@dataclass(frozen=True)
class StepSpec:
    """One message: what it is given, what it hands back, who it goes to."""

    step_id: str
    kind: str
    message_type: str
    # 模块调用的回执是什么类型的事件（`eval.final` 的回执是 `eval.result`，不是从请求类型推的）。
    reply_type: str = ""
    operation: str = ""
    role_key: str = ""
    objective: str = ""
    to: str = ""
    output_type: str = ""
    interruptible: bool = True
    inputs: tuple[Field, ...] = ()
    outputs: tuple[Field, ...] = ()
    writes: Mapping[str, str] = dataclass_field(default_factory=dict)
    deadline_seconds: float | None = None
    max_attempts: int = 3
    # An agent task that mutates the workspace (starts a service, writes files) must not be
    # re-sent blindly: a resend could start a second service. Such steps only escalate.
    resend_on_timeout: bool = False
    normalize_output: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None
    check_output: Check | None = None
    check_request: Check | None = None
    check_reply: Check | None = None
    # Names of the conditional rules this message declares (the functions live in RULES).
    rule_names: Mapping[str, tuple[str, ...]] = dataclass_field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "kind": self.kind,
            "message_type": self.message_type,
            "reply_type": self.reply_type,
            "operation": self.operation,
            "role_key": self.role_key,
            "objective": self.objective,
            "to": self.to,
            "output_type": self.output_type,
            "interruptible": self.interruptible,
            "inputs": [item.to_dict() for item in self.inputs],
            "outputs": [item.to_dict() for item in self.outputs],
            "writes": dict(self.writes),
            "deadline_seconds": self.deadline_seconds,
            "max_attempts": self.max_attempts,
            "resend_on_timeout": self.resend_on_timeout,
            "rules": {key: list(value) for key, value in self.rule_names.items()},
        }


# ----------------------------------------------------------------------
# Named record types (nested structures get their own declaration)
# ----------------------------------------------------------------------

RECORDS: dict[str, tuple[Field, ...]] = {}


# ----------------------------------------------------------------------
# Field checking
# ----------------------------------------------------------------------


def _type_ok(value: Any, type_name: str) -> bool:
    name = type_name.strip()
    if name in ("any", ""):
        return True
    if name.startswith("list[") and name.endswith("]"):
        if not isinstance(value, list):
            return False
        return all(_type_ok(entry, name[5:-1]) for entry in value)
    if name in RECORDS:
        return isinstance(value, dict)
    if name == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "bool":
        return isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "dict":
        return isinstance(value, dict)
    if name == "list":
        return isinstance(value, list)
    if name in ("str", "path", "enum"):
        return isinstance(value, str)
    # An unknown type name is refused at load time; it can only get here through an old snapshot.
    return True


def _known_type(name: str) -> bool:
    name = name.strip()
    if name in _SCALAR_TYPES:
        return True
    if name.startswith("list[") and name.endswith("]"):
        return _known_type(name[5:-1])
    return name in RECORDS


def _is_empty(value: Any) -> bool:
    return isinstance(value, (str, list, dict, tuple)) and len(value) == 0


def check_fields(
    fields: Sequence[Field], payload: Mapping[str, Any], *, prefix: str = "", where: str = "payload"
) -> list[Violation]:
    """Check one flat payload against a declared field table."""
    violations: list[Violation] = []
    if not isinstance(payload, Mapping):
        return [Violation(prefix or where, "type", f"{prefix or where} 必须是对象")]
    for spec in fields:
        name = f"{prefix}{spec.name}"
        if spec.name not in payload:
            if spec.required:
                violations.append(Violation(name, "required", f"缺少必填字段 {name}"))
            continue
        value = payload[spec.name]
        if value is None:
            if not spec.nullable:
                violations.append(Violation(name, "null", f"{name} 不能为 null"))
            continue
        if not _type_ok(value, spec.type):
            violations.append(Violation(name, "type", f"{name} 的类型应为 {spec.type}"))
            continue
        if spec.enum and str(value) not in spec.enum:
            violations.append(Violation(name, "enum", f"{name} 必须是 {' / '.join(spec.enum)} 之一"))
        if not spec.allow_empty and _is_empty(value):
            violations.append(Violation(name, "non_empty", f"{name} 不能为空"))
        if spec.type.startswith("list[") and spec.type.endswith("]"):
            record = RECORDS.get(spec.type[5:-1])
            if record is not None:
                for index, entry in enumerate(value):
                    violations += check_fields(record, entry, prefix=f"{name}[{index}].")
    return violations


def format_violations(message_id: str, violations: Sequence[Violation], *, where: str) -> str:
    return f"{message_id} 的{where}不符合定义 {message_id}.json：" + "; ".join(
        f"{item.field}: {item.message}" for item in violations
    )


# ----------------------------------------------------------------------
# Conditional rules that a field table cannot express (named in the definition files)
# ----------------------------------------------------------------------


RULES: dict[str, Check] = {}


def _rule(check: Check) -> Check:
    RULES[check.__name__] = check
    return check


def _cards_must_match_round(output: Mapping[str, Any], context: Mapping[str, Any], key: str) -> list[Violation]:
    """A round must come back with exactly the number of cards the contract asks for."""
    expected = context.get("experiments_per_round")
    cards = output.get(key)
    if not isinstance(cards, list):
        return []
    if expected is not None and len(cards) != int(expected):
        return [Violation(key, "card_count", f"{key} 必须正好 {int(expected)} 张，实际 {len(cards)} 张")]
    return []


@_rule
def contract_non_empty(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    contract = output.get("contract")
    if not isinstance(contract, dict) or not contract:
        return [Violation("contract", "non_empty", "契约必须是非空对象")]
    return []


@_rule
def ready_must_be_true(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if output.get("ready") is not True:
        return [Violation("ready", "must_be_true", "ready 必须为 true（先把测压环境存给 eval 模块）")]
    return []


@_rule
def code_repo_path_required(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    repo = output.get("code_repo")
    if not isinstance(repo, dict) or not str(repo.get("path") or "").strip():
        return [Violation("code_repo.path", "required", "code_repo.path 必须是非空路径")]
    return []


@_rule
def analysis_report_non_empty(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    report = output.get("analysis_report")
    if not isinstance(report, str) or not report.strip():
        return [Violation("analysis_report", "non_empty", "analysis_report 必须是非空路径")]
    return []


@_rule
def experiment_card_count_matches_round(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    return _cards_must_match_round(output, context, "experiment_cards")


@_rule
def next_card_count_matches_round(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """SE gives the next round's cards only when the run goes on; then it must be a full round."""
    if output.get("next_cards") is None:
        if context.get("require_next_cards"):
            return [Violation("next_cards", "required", "缺少必填字段 next_cards")]
        return []
    if not isinstance(output.get("next_cards"), list):
        return [Violation("next_cards", "type", "next_cards 必须是数组")]
    return _cards_must_match_round(output, context, "next_cards")


@_rule
def merge_experiment_is_card(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    merge = output.get("merge_experiment")
    if merge is not None and not isinstance(merge, dict):
        return [Violation("merge_experiment", "type", "merge_experiment 必须是实验卡对象")]
    return []


@_rule
def exp_id_matches_task(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    expected = context.get("exp_id")
    reported = output.get("exp_id")
    if expected and reported is not None and str(reported) != str(expected):
        return [Violation("exp_id", "mismatch", f"exp_id 必须与任务一致（期望 {expected}，实际 {reported}）")]
    return []


@_rule
def release_exactly_one_target(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    has_alloc = bool(str(payload.get("alloc_id") or "").strip())
    has_request = bool(str(payload.get("request_id") or "").strip())
    if has_alloc == has_request:
        return [Violation("alloc_id", "exactly_one", "resource.release 必须且只能给 alloc_id 或 request_id 之一")]
    return []


@_rule
def granted_needs_alloc_id(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if str(payload.get("status") or "") != "granted":
        return []
    allocation = payload.get("allocation")
    if not isinstance(allocation, dict) or not str(allocation.get("alloc_id") or "").strip():
        return [Violation("allocation.alloc_id", "required", "granted 必须带 allocation.alloc_id")]
    return []


@_rule
def queued_needs_request_id(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if str(payload.get("status") or "") == "queued" and not str(payload.get("request_id") or "").strip():
        return [Violation("request_id", "required", "queued 必须带 request_id")]
    return []


@_rule
def denied_needs_reason(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if str(payload.get("status") or "") == "denied" and not str(payload.get("reason") or "").strip():
        return [Violation("reason", "required", "denied 必须带 reason")]
    return []


@_rule
def exp_ids_non_empty(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    exp_ids = payload.get("exp_ids")
    if not isinstance(exp_ids, list) or not exp_ids:
        return [Violation("exp_ids", "non_empty", "exp_ids 必须是非空数组")]
    return []


@_rule
def machines_non_empty(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    machines = payload.get("machines")
    if not isinstance(machines, list) or not machines:
        return [Violation("machines", "non_empty", "machines 必须是非空数组")]
    return []


@_rule
def incident_ids_or_all(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if payload.get("all") is True:
        return []
    ids = payload.get("incident_ids")
    if not isinstance(ids, list) or not ids:
        return [Violation("incident_ids", "non_empty", "incident_ids 必须是非空数组，或给 all=true")]
    return []


@_rule
def review_decision_valid(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    decision = str(payload.get("decision") or "").strip().lower()
    if decision not in {"accept", "reject", "retire", "edit"}:
        return [Violation("decision", "enum", "decision 必须是 accept / reject / retire / edit 之一")]
    if decision == "edit" and not isinstance(payload.get("patch"), dict):
        return [Violation("patch", "required", "decision=edit 必须带 patch 对象")]
    return []


@_rule
def workdir_non_empty(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if not str(output.get("workdir") or "").strip():
        return [Violation("workdir", "non_empty", "workdir 必须是非空路径")]
    return []


@_rule
def mode_in_existing_new(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    mode = str(output.get("mode") or "").strip().lower()
    if mode and mode not in {"existing", "new"}:
        return [Violation("mode", "enum", "mode 必须是 existing 或 new")]
    return []


NORMALIZERS: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {}


def _normalize(func: Callable[[Mapping[str, Any]], dict[str, Any]]) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    NORMALIZERS[func.__name__] = func
    return func


@_normalize
def contract_unwrapped(output: Mapping[str, Any]) -> dict[str, Any]:
    """The agent may return the contract itself or wrap it in `contract`; both are accepted."""
    if isinstance(output.get("contract"), dict):
        return dict(output)
    return {**dict(output), "contract": dict(output)}


def _combine(rules: Sequence[Check]) -> Check | None:
    if not rules:
        return None
    return lambda payload, context: [item for rule in rules for item in rule(payload, dict(context or {}))]


# ----------------------------------------------------------------------
# Loading the definition files
# ----------------------------------------------------------------------

_REQUIRED_BY_KIND = {
    AGENT_TASK: ("operation", "role", "to", "output_type"),
    MODULE_CALL: ("to", "reply_type"),
    OUTER_CALL: ("to", "reply_type"),
    EVENT: ("to",),
    CONTROL: ("to",),
    RECEIPT: (),
    COMMAND: ("to",),
    HUMAN_INPUT: ("to",),
}
_DOCUMENT_KEYS = frozenset(
    {
        "id", "kind", "message_type", "reply_type", "operation", "role", "to", "objective", "output_type",
        "interruptible", "inputs", "outputs", "writes", "deadline_seconds", "max_attempts",
        "resend_on_timeout", "rules", "normalize",
    }
)


def field_from_dict(data: Mapping[str, Any]) -> Field:
    """Rebuild a field from its serialized form (a definition file or an in-flight snapshot)."""
    return Field(
        name=str(data.get("name") or ""),
        type=str(data.get("type") or "any"),
        required=bool(data.get("required")),
        allow_empty=bool(data.get("allow_empty", True)),
        nullable=bool(data.get("nullable", False)),
        enum=tuple(str(item) for item in (data.get("enum") or ())),
        description=str(data.get("description") or ""),
        source=str(data.get("source") or ""),
    )


def _bad(where: str, problem: str) -> None:
    raise ProtocolError(f"消息定义文件有误（{where}）：{problem}")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        _bad(path.name, f"读不出来：{error}")
    if not isinstance(data, dict):
        _bad(path.name, "顶层必须是对象")
    return data


def _load_fields(table: Any, where: str) -> tuple[Field, ...]:
    if not isinstance(table, dict):
        _bad(where, "字段表必须是对象")
    fields: list[Field] = []
    for name, raw in table.items():
        if not isinstance(raw, dict):
            _bad(where, f"字段 {name} 的定义必须是对象")
        unknown = sorted(str(key) for key in raw if key not in _FIELD_KEYS)
        if unknown:
            _bad(where, f"字段 {name} 有不认识的键：{', '.join(unknown)}")
        spec = field_from_dict({**raw, "name": name})
        if not _known_type(spec.type):
            _bad(where, f"字段 {name} 的类型不认识：{spec.type}")
        if spec.type == "enum" and not spec.enum:
            _bad(where, f"字段 {name} 是 enum，必须给 enum 取值")
        if spec.type != "enum" and spec.enum:
            _bad(where, f"字段 {name} 不是 enum，不该有 enum 取值")
        fields.append(spec)
    return tuple(fields)


def _load_types() -> None:
    types = _read_json(DEFINITIONS_DIR / "_types.json")
    for name, table in types.items():
        RECORDS[str(name)] = _load_fields(table, f"_types.json/{name}")


def _rule_names(section: Any, where: str) -> tuple[str, ...]:
    if section is None:
        return ()
    if not isinstance(section, list):
        _bad(where, "rules 的每一项必须是规则名的数组")
    for item in section:
        if item not in RULES:
            _bad(where, f"规则 {item!r} 不存在（steps.py 的 RULES 里没有）")
    return tuple(str(item) for item in section)


def _spec_from_file(name: str, data: dict[str, Any]) -> StepSpec:
    where = f"{name}.json"
    unknown = sorted(str(key) for key in data if key not in _DOCUMENT_KEYS)
    if unknown:
        _bad(where, f"有不认识的键：{', '.join(unknown)}")
    if data.get("id") != name:
        _bad(where, f"id 必须是 {name!r}（与文件名相同）")
    kind = str(data.get("kind") or "")
    if kind not in KINDS:
        _bad(where, f"kind 必须是 {' / '.join(KINDS)} 之一")
    if not str(data.get("message_type") or ""):
        _bad(where, "缺 message_type")
    for key in _REQUIRED_BY_KIND[kind]:
        if not str(data.get(key) or ""):
            _bad(where, f"{kind} 必须有 {key}")
    rules = data.get("rules") or {}
    if not isinstance(rules, dict) or set(rules) - {"request", "reply", "output"}:
        _bad(where, "rules 只能有 request / reply / output 三节")
    normalize = data.get("normalize")
    if normalize is not None and normalize not in NORMALIZERS:
        _bad(where, f"归一化钩子 {normalize!r} 不存在")
    deadline = data.get("deadline_seconds")
    if kind == AGENT_TASK and not deadline:
        _bad(where, "agent_task 必须有 deadline_seconds")
    if deadline is not None and not (isinstance(deadline, (int, float)) and deadline > 0):
        _bad(where, "deadline_seconds 必须是正数")
    rule_names = {key: _rule_names(rules.get(key), f"{where}/rules.{key}") for key in ("request", "reply", "output")}
    return StepSpec(
        step_id=name,
        kind=kind,
        message_type=str(data["message_type"]),
        reply_type=str(data.get("reply_type") or ""),
        operation=str(data.get("operation") or ""),
        role_key=str(data.get("role") or ""),
        objective=str(data.get("objective") or ""),
        to=str(data.get("to") or ""),
        output_type=str(data.get("output_type") or ""),
        interruptible=bool(data.get("interruptible", True)),
        inputs=_load_fields(data.get("inputs") or {}, where),
        outputs=_load_fields(data.get("outputs") or {}, where),
        writes={str(key): str(value) for key, value in (data.get("writes") or {}).items()},
        deadline_seconds=float(deadline) if deadline is not None else None,
        max_attempts=int(data.get("max_attempts") or 3),
        resend_on_timeout=bool(data.get("resend_on_timeout")),
        normalize_output=NORMALIZERS[str(normalize)] if normalize else None,
        check_request=_combine([RULES[item] for item in rule_names["request"]]),
        check_reply=_combine([RULES[item] for item in rule_names["reply"]]),
        check_output=_combine([RULES[item] for item in rule_names["output"]]),
        rule_names=rule_names,
    )


def _load() -> tuple[dict[str, StepSpec], dict[str, StepSpec]]:
    if not DEFINITIONS_DIR.is_dir():
        raise ProtocolError(f"找不到消息定义目录：{DEFINITIONS_DIR}")
    _load_types()
    definitions: dict[str, StepSpec] = {}
    seen: dict[str, set[str]] = {}
    for path in sorted(DEFINITIONS_DIR.glob("*.json")):
        if path.name.startswith("_"):
            continue
        spec = _spec_from_file(path.stem, _read_json(path))
        # The same message_type may travel on two channels (the human's `experience.review`
        # command and the workflow's `experience.review` call), so names must be unique
        # per channel only. Receipts are told apart by shape, not by name.
        channel = "module" if spec.kind in (MODULE_CALL, OUTER_CALL) else spec.kind
        key = spec.operation if spec.kind == AGENT_TASK else spec.message_type
        if spec.kind != RECEIPT and key in seen.setdefault(channel, set()):
            _bad(path.name, f"与同一渠道里的另一条定义重名：{channel}/{key}")
        seen.setdefault(channel, set()).add(key)
        definitions[spec.step_id] = spec
    steps_only = {name: spec for name, spec in definitions.items() if spec.kind in STEP_KINDS}
    return definitions, steps_only


DEFINITIONS: dict[str, StepSpec] = {}
# The messages that are steps of the flow (what `python -m rsi.flow steps` exports).
REGISTRY: dict[str, StepSpec] = {}
DEFINITIONS, REGISTRY = _load()

_BY_AGENT_OPERATION: dict[str, StepSpec] = {spec.operation: spec for spec in DEFINITIONS.values() if spec.kind == AGENT_TASK}
_BY_MODULE_TYPE: dict[str, StepSpec] = {
    spec.message_type: spec for spec in DEFINITIONS.values() if spec.kind in (MODULE_CALL, OUTER_CALL)
}
_BY_COMMAND_TYPE: dict[str, StepSpec] = {spec.message_type: spec for spec in DEFINITIONS.values() if spec.kind == COMMAND}
_BY_HUMAN_TYPE: dict[str, StepSpec] = {spec.message_type: spec for spec in DEFINITIONS.values() if spec.kind == HUMAN_INPUT}


# ----------------------------------------------------------------------
# Lookups
# ----------------------------------------------------------------------


def definition(name: str) -> StepSpec:
    """The definition of one message, by its id (the file name without `.json`)."""
    spec = DEFINITIONS.get(str(name or ""))
    if spec is None:
        raise ProtocolError(f"没有这条消息的定义：schemas/messages/{name}.json")
    return spec


def agent_spec(operation: str) -> StepSpec | None:
    return _BY_AGENT_OPERATION.get(str(operation or ""))


def module_spec(message_type: str) -> StepSpec | None:
    return _BY_MODULE_TYPE.get(str(message_type or ""))


def command_spec(message_type: str) -> StepSpec | None:
    return _BY_COMMAND_TYPE.get(str(message_type or ""))


def human_spec(message_type: str) -> StepSpec | None:
    return _BY_HUMAN_TYPE.get(str(message_type or ""))


def spec_for_action(message_type: str, operation: str = "") -> StepSpec | None:
    """The spec of an outbound ACTION (a subAgent task or a human interaction)."""
    if message_type == "subagent.task":
        return agent_spec(operation)
    return human_spec(message_type)


def all_step_ids() -> list[str]:
    return sorted(REGISTRY)


# ----------------------------------------------------------------------
# Validation entry points
# ----------------------------------------------------------------------


def build_request(spec: StepSpec, fields: Mapping[str, Any], *, where: str = "请求") -> dict[str, Any]:
    """Build the payload of a message the workflow is about to send, strictly by its definition.

    The sender is the workflow itself, so anything that does not match the definition — a field
    the definition does not have, a missing or mistyped field, a value outside the enum — is a
    bug: it raises `MessageFormatError` and nothing is sent.
    """
    if not isinstance(fields, Mapping):
        raise MessageFormatError(f"{spec.step_id} 的{where}必须是对象")
    unknown = sorted(str(key) for key in fields if key not in {item.name for item in spec.inputs})
    if unknown:
        raise MessageFormatError(format_violations(spec.step_id, [Violation(key, "undeclared", "定义里没有这个字段") for key in unknown], where=where))
    violations = check_fields(spec.inputs, fields, where=where)
    if spec.check_request is not None:
        violations += spec.check_request(fields, {})
    if violations:
        raise MessageFormatError(format_violations(spec.step_id, violations, where=where))
    return dict(fields)


def check_agent_inputs(spec: StepSpec, payload: Mapping[str, Any]) -> list[Violation]:
    """Check what the engine is about to hand to a subAgent."""
    inputs = payload.get("inputs") if isinstance(payload, Mapping) else None
    if not isinstance(inputs, Mapping):
        return [Violation("inputs", "type", "inputs 必须是对象")]
    return check_fields(spec.inputs, inputs, where="inputs")


def check_agent_output(spec: StepSpec, output: Any, context: Mapping[str, Any] | None = None) -> list[Violation]:
    """Check what a subAgent handed back."""
    ctx = dict(context or {})
    if not isinstance(output, Mapping):
        return [Violation("output", "type", "payload.output 必须是对象")]
    data: Mapping[str, Any] = output
    if spec.normalize_output is not None:
        data = spec.normalize_output(output)
    violations = check_fields(spec.outputs, data, where="output")
    if spec.check_output is not None:
        violations += spec.check_output(data, ctx)
    return violations


def check_module_request(spec: StepSpec, payload: Mapping[str, Any], context: Mapping[str, Any] | None = None) -> list[Violation]:
    violations = check_fields(spec.inputs, payload, where="request")
    if spec.check_request is not None:
        violations += spec.check_request(payload, dict(context or {}))
    return violations


def check_module_reply(spec: StepSpec, payload: Mapping[str, Any], context: Mapping[str, Any] | None = None) -> list[Violation]:
    violations = check_fields(spec.outputs, payload, where="reply")
    if spec.check_reply is not None:
        violations += spec.check_reply(payload, dict(context or {}))
    return violations


def check_command_payload(spec: StepSpec, payload: Mapping[str, Any], context: Mapping[str, Any] | None = None) -> list[Violation]:
    violations = check_fields(spec.inputs, payload, where="payload")
    if spec.check_request is not None:
        violations += spec.check_request(payload, dict(context or {}))
    return violations


# ----------------------------------------------------------------------
# Snapshots: an in-flight task is checked against the definition it was issued with
# ----------------------------------------------------------------------


def spec_from_dict(data: Mapping[str, Any], *, hooks: StepSpec | None = None) -> StepSpec:
    """Rebuild a spec from its serialized form.

    The field tables and the write map come from the snapshot, so a definition change never
    turns an in-flight task into a violation. The conditional rules are code and therefore
    come from the current definition (`hooks`) when the message still exists.
    """
    return StepSpec(
        step_id=str(data.get("step_id") or ""),
        kind=str(data.get("kind") or ""),
        message_type=str(data.get("message_type") or ""),
        reply_type=str(data.get("reply_type") or ""),
        operation=str(data.get("operation") or ""),
        role_key=str(data.get("role_key") or ""),
        objective=str(data.get("objective") or ""),
        to=str(data.get("to") or ""),
        output_type=str(data.get("output_type") or ""),
        interruptible=bool(data.get("interruptible", True)),
        inputs=tuple(field_from_dict(item) for item in (data.get("inputs") or [])),
        outputs=tuple(field_from_dict(item) for item in (data.get("outputs") or [])),
        writes=dict(data.get("writes") or {}),
        deadline_seconds=data.get("deadline_seconds"),
        max_attempts=int(data.get("max_attempts") or 3),
        resend_on_timeout=bool(data.get("resend_on_timeout")),
        normalize_output=hooks.normalize_output if hooks else None,
        check_request=hooks.check_request if hooks else None,
        check_reply=hooks.check_reply if hooks else None,
        check_output=hooks.check_output if hooks else None,
        rule_names={str(key): tuple(str(item) for item in value) for key, value in (data.get("rules") or {}).items()},
    )


# ----------------------------------------------------------------------
# Rendering: what a user of the definition gets
# ----------------------------------------------------------------------


def _skeleton_value(spec: Field) -> Any:
    if spec.enum:
        return spec.enum[0]
    name = spec.type
    if name.startswith("list["):
        return []
    if name in ("int", "number"):
        return 0
    if name == "bool":
        return False
    if name == "dict" or name in RECORDS:
        return {}
    if name in ("str", "path"):
        return ""
    return None


def io_spec(spec: StepSpec) -> dict[str, Any]:
    """The definition handed to the agent together with its task."""
    return {
        "step_id": spec.step_id,
        "kind": spec.kind,
        "operation": spec.operation,
        "objective": spec.objective,
        "inputs": [item.to_dict() for item in spec.inputs],
        "outputs": [item.to_dict() for item in spec.outputs],
        "writes": dict(spec.writes),
        "skeleton": {item.name: _skeleton_value(item) for item in spec.outputs if item.required},
        "max_attempts": spec.max_attempts,
        "note": "按 outputs 逐字段回报；缺字段会收到 subagent.task.failed 回执，按 violations 修正后用同一 task_id 重传。",
    }


def _canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def io_spec_hash(value: StepSpec | Mapping[str, Any]) -> str:
    data = value.to_dict() if isinstance(value, StepSpec) else dict(value)
    return hashlib.sha256(_canonical(data).encode("utf-8")).hexdigest()[:12]


_SPEC_VERSION: str | None = None


def spec_version() -> str:
    """Fingerprint of the whole definition set; recorded in the run state for traceability."""
    global _SPEC_VERSION
    if _SPEC_VERSION is None:
        _SPEC_VERSION = hashlib.sha256(
            _canonical({step_id: spec.to_dict() for step_id, spec in sorted(DEFINITIONS.items())}).encode("utf-8")
        ).hexdigest()[:12]
    return _SPEC_VERSION


def export(step_id: str | None = None) -> dict[str, Any]:
    """Read-only export for people and the main agent."""
    if step_id:
        spec = REGISTRY.get(step_id)
        if spec is None:
            raise KeyError(f"unknown step_id: {step_id}")
        return spec.to_dict()
    return {"spec_version": spec_version(), "steps": [REGISTRY[key].to_dict() for key in all_step_ids()]}


def render_markdown(step_id: str | None = None) -> str:
    """Read-only markdown rendering of the definitions."""
    step_ids = [step_id] if step_id else all_step_ids()
    if step_id and step_id not in REGISTRY:
        raise KeyError(f"unknown step_id: {step_id}")
    lines: list[str] = []
    if not step_id:
        lines.append(f"# 流程步骤输入输出定义（spec_version {spec_version()}，共 {len(REGISTRY)} 步）")
        lines.append("")
        lines.append("本文件由 `python -m rsi.flow steps` 从 `schemas/messages/*.json` 只读导出，请勿手改。")
        lines.append("")
    for key in step_ids:
        spec = REGISTRY[key]
        lines.append(f"## {spec.step_id}")
        lines.append("")
        lines.append(f"- 类型：`{spec.kind}`　消息：`{spec.message_type}`" + (f"　operation：`{spec.operation}`" if spec.operation else ""))
        if spec.role_key:
            lines.append(f"- 执行角色：`{spec.role_key}`")
        if spec.objective:
            lines.append(f"- 目标：{spec.objective}")
        lines.append(f"- 定义文件：`schemas/messages/{spec.step_id}.json`")
        if spec.deadline_seconds:
            lines.append(f"- 超时：{int(spec.deadline_seconds)}s；最多 {spec.max_attempts} 次")
        lines.append("")
        for title, fields in (("输入", spec.inputs), ("输出", spec.outputs)):
            lines.append(f"### {title}")
            lines.append("")
            if not fields:
                lines.append("（无）")
                lines.append("")
                continue
            lines.append("| 字段 | 类型 | 必填 | 说明 |")
            lines.append("|---|---|---|---|")
            for item in fields:
                notes = item.description
                if item.enum:
                    notes = f"{notes}（取值：{' / '.join(item.enum)}）".strip()
                if not item.allow_empty:
                    notes = f"{notes}（不能为空）".strip()
                if item.nullable:
                    notes = f"{notes}（可为 null）".strip()
                lines.append(f"| `{item.name}` | `{item.type}` | {'是' if item.required else '否'} | {notes} |")
            lines.append("")
        if spec.writes:
            lines.append("### 落键")
            lines.append("")
            for source, target in spec.writes.items():
                lines.append(f"- `{source}` → `{target}`")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
