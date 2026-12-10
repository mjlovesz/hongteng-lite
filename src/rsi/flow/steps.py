"""文件职责：加载 `schemas/messages/` 下的消息定义，并据此严格校验 workflow 发出与收到的消息。

消息定义：每条消息一份定义文件，这里只负责加载和校验。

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
        """把一条违规项转成 field / rule / message 三个键的字典。"""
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
        """把一个字段声明转成可序列化的字典。
        只写非默认值：required 总是写，其余字段仅在偏离默认值时才带上。"""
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
        """把一条消息定义完整序列化成可 JSON 落盘的字典。"""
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
    """判断一个值是否符合声明的类型名。
    先剥掉 list[...] 外壳逐个递归检查元素，再依次识别记录名与 int / bool / number / dict / list / 字符串类类型，其中 bool 不算 int。"""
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


def _record_of(type_name: str) -> tuple[Field, ...] | None:
    """字段类型对应的记录定义（`list[记录名]` 先剥掉外壳），不是记录类型就返回 None。"""
    name = type_name.strip()
    if name.startswith("list[") and name.endswith("]"):
        name = name[5:-1].strip()
    return RECORDS.get(name)


def _known_type(name: str) -> bool:
    """判断类型名是否是已声明的类型（标量、list[...] 或 RECORDS 里的记录名）。
    标量直接查表，list[...] 剥掉外壳递归判断内层，其余按记录名查 RECORDS。"""
    name = name.strip()
    if name in _SCALAR_TYPES:
        return True
    if name.startswith("list[") and name.endswith("]"):
        return _known_type(name[5:-1])
    return name in RECORDS


def _is_empty(value: Any) -> bool:
    """判断字符串、列表、字典或元组是否为空（长度为 0）。"""
    return isinstance(value, (str, list, dict, tuple)) and len(value) == 0


def check_fields(
    fields: Sequence[Field], payload: Mapping[str, Any], *, prefix: str = "", where: str = "payload"
) -> list[Violation]:
    """按声明的字段表检查一个平铺的 payload，返回全部违规项。
    先确认 payload 是映射，再逐字段查缺失、null、类型、枚举与非空，遇到 list[记录名] 时按下标前缀递归检查每个元素。

    Check one flat payload against a declared field table."""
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
        record = _record_of(spec.type)
        if record is not None:
            if spec.type.strip().startswith("list["):
                for index, entry in enumerate(value):
                    violations += check_fields(record, entry, prefix=f"{name}[{index}].")
            else:
                # 单个记录类型的字段也要往里查：只判 "是不是对象" 等于没校验。
                violations += check_fields(record, value, prefix=f"{name}.")
    return violations


def format_violations(message_id: str, violations: Sequence[Violation], *, where: str) -> str:
    """把违规项列表拼成一条带消息名和违规位置的报错文本。"""
    return f"{message_id} 的{where}不符合定义 {message_id}.json：" + "; ".join(
        f"{item.field}: {item.message}" for item in violations
    )


# ----------------------------------------------------------------------
# Conditional rules that a field table cannot express (named in the definition files)
# ----------------------------------------------------------------------


RULES: dict[str, Check] = {}


def _rule(check: Check) -> Check:
    """把检查函数按函数名登记进 RULES 并原样返回，供定义文件按名引用。"""
    RULES[check.__name__] = check
    return check


def _cards_must_match_round(output: Mapping[str, Any], context: Mapping[str, Any], key: str) -> list[Violation]:
    """检查一轮回执里的卡片数量是否正好等于契约要求的一轮实验数。
    从 context 取 experiments_per_round，卡片不是列表就放行，数量不符时报一条 card_count 违规。

    A round must come back with exactly the number of cards the contract asks for."""
    expected = context.get("experiments_per_round")
    cards = output.get(key)
    if not isinstance(cards, list):
        return []
    if expected is not None and len(cards) != int(expected):
        return [Violation(key, "card_count", f"{key} 必须正好 {int(expected)} 张，实际 {len(cards)} 张")]
    return []


@_rule
def contract_non_empty(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 output.contract 是非空对象。"""
    contract = output.get("contract")
    if not isinstance(contract, dict) or not contract:
        return [Violation("contract", "non_empty", "契约必须是非空对象")]
    return []


@_rule
def ready_must_be_true(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 output.ready 严格为 true。"""
    if output.get("ready") is not True:
        return [Violation("ready", "must_be_true", "ready 必须为 true（先把测压环境存给 eval 模块）")]
    return []


@_rule
def code_repo_path_required(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 output.code_repo.path 是非空路径。"""
    repo = output.get("code_repo")
    if not isinstance(repo, dict) or not str(repo.get("path") or "").strip():
        return [Violation("code_repo.path", "required", "code_repo.path 必须是非空路径")]
    return []


@_rule
def analysis_report_non_empty(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 output.analysis_report 是非空路径字符串。"""
    report = output.get("analysis_report")
    if not isinstance(report, str) or not report.strip():
        return [Violation("analysis_report", "non_empty", "analysis_report 必须是非空路径")]
    return []


@_rule
def experiment_card_count_matches_round(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 experiment_cards 的张数与契约规定的一轮实验数一致。"""
    return _cards_must_match_round(output, context, "experiment_cards")


@_rule
def next_card_count_matches_round(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求继续跑时给出的下一轮卡片是一整轮。
    next_cards 为 None 时按 context.require_next_cards 决定是否算缺失，有值时先查是不是数组，再按一轮的张数校验。

    SE gives the next round's cards only when the run goes on; then it must be a full round."""
    if output.get("next_cards") is None:
        if context.get("require_next_cards"):
            return [Violation("next_cards", "required", "缺少必填字段 next_cards")]
        return []
    if not isinstance(output.get("next_cards"), list):
        return [Violation("next_cards", "type", "next_cards 必须是数组")]
    return _cards_must_match_round(output, context, "next_cards")


@_rule
def merge_experiment_is_card(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 merge_experiment（若给出）是实验卡对象。"""
    merge = output.get("merge_experiment")
    if merge is not None and not isinstance(merge, dict):
        return [Violation("merge_experiment", "type", "merge_experiment 必须是实验卡对象")]
    return []


@_rule
def exp_id_matches_task(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求回执里的 exp_id 与任务下发的 exp_id 一致。"""
    expected = context.get("exp_id")
    reported = output.get("exp_id")
    if expected and reported is not None and str(reported) != str(expected):
        return [Violation("exp_id", "mismatch", f"exp_id 必须与任务一致（期望 {expected}，实际 {reported}）")]
    return []


@_rule
def release_exactly_one_target(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 resource.release 的 alloc_id 与 request_id 恰好给一个。"""
    has_alloc = bool(str(payload.get("alloc_id") or "").strip())
    has_request = bool(str(payload.get("request_id") or "").strip())
    if has_alloc == has_request:
        return [Violation("alloc_id", "exactly_one", "resource.release 必须且只能给 alloc_id 或 request_id 之一")]
    return []


@_rule
def granted_needs_alloc_id(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """status=granted 时必须带 allocation.alloc_id。"""
    if str(payload.get("status") or "") != "granted":
        return []
    allocation = payload.get("allocation")
    if not isinstance(allocation, dict) or not str(allocation.get("alloc_id") or "").strip():
        return [Violation("allocation.alloc_id", "required", "granted 必须带 allocation.alloc_id")]
    return []


@_rule
def queued_needs_request_id(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """status=queued 时必须带 request_id。"""
    if str(payload.get("status") or "") == "queued" and not str(payload.get("request_id") or "").strip():
        return [Violation("request_id", "required", "queued 必须带 request_id")]
    return []


@_rule
def denied_needs_reason(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """status=denied 时必须带 reason。"""
    if str(payload.get("status") or "") == "denied" and not str(payload.get("reason") or "").strip():
        return [Violation("reason", "required", "denied 必须带 reason")]
    return []


@_rule
def exp_ids_non_empty(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 exp_ids 是非空数组。"""
    exp_ids = payload.get("exp_ids")
    if not isinstance(exp_ids, list) or not exp_ids:
        return [Violation("exp_ids", "non_empty", "exp_ids 必须是非空数组")]
    return []


@_rule
def machines_non_empty(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 machines 是非空数组。"""
    machines = payload.get("machines")
    if not isinstance(machines, list) or not machines:
        return [Violation("machines", "non_empty", "machines 必须是非空数组")]
    return []


@_rule
def incident_ids_or_all(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 incident_ids 非空，或显式给 all=true。"""
    if payload.get("all") is True:
        return []
    ids = payload.get("incident_ids")
    if not isinstance(ids, list) or not ids:
        return [Violation("incident_ids", "non_empty", "incident_ids 必须是非空数组，或给 all=true")]
    return []


@_rule
def review_decision_valid(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """校验评审命令的 decision 取值，以及 edit 时必须带 patch。
    把 decision 归一成小写后要求属于 accept / reject / retire / edit，decision=edit 时再要求 patch 是对象。"""
    decision = str(payload.get("decision") or "").strip().lower()
    if decision not in {"accept", "reject", "retire", "edit", "skip"}:
        return [Violation("decision", "enum", "decision 必须是 accept / reject / retire / edit / skip 之一")]
    if decision == "edit" and not isinstance(payload.get("patch"), dict):
        return [Violation("patch", "required", "decision=edit 必须带 patch 对象")]
    return []


@_rule
def workdir_non_empty(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 output.workdir 是非空路径。"""
    if not str(output.get("workdir") or "").strip():
        return [Violation("workdir", "non_empty", "workdir 必须是非空路径")]
    return []


@_rule
def mode_in_existing_new(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求 mode（若给出）只能是 existing 或 new。"""
    mode = str(output.get("mode") or "").strip().lower()
    if mode and mode not in {"existing", "new"}:
        return [Violation("mode", "enum", "mode 必须是 existing 或 new")]
    return []


def _resolve(workdir: str, reported: str) -> Path:
    """把 agent 报的路径解析成真实路径：绝对路径原样，相对路径按工作目录解析。"""
    path = Path(reported)
    return path if path.is_absolute() else Path(workdir) / path


@_rule
def reported_paths_exist(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """要求回报里指到的文件真的在工作目录里存在。

    做法：取 context 的 workdir（没有就不查），逐个核对 analysis_report 与 profile_refs，
    相对路径按 workdir 解析，找不到就报 not_found。

    路径是唯一能核的硬证据：只校验"非空字符串"的话，agent 随便写个路径就能过。"""
    workdir = str(context.get("workdir") or "").strip()
    if not workdir:
        return []
    violations: list[Violation] = []
    report = output.get("analysis_report")
    if isinstance(report, str) and report.strip() and not _resolve(workdir, report.strip()).exists():
        violations.append(
            Violation("analysis_report", "not_found", f"分析报告不存在：{report}（相对路径按工作目录解析）")
        )
    refs = output.get("profile_refs")
    if isinstance(refs, list):
        for index, ref in enumerate(refs):
            if isinstance(ref, str) and ref.strip() and not _resolve(workdir, ref.strip()).exists():
                violations.append(Violation(f"profile_refs[{index}]", "not_found", f"引用的 prof 文件不存在：{ref}"))
    return violations


@_rule
def diagnosis_is_complete(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """诊断要么不给（可选步骤不给就是没诊断），要么给足：至少两个备选解释，且每个被排除的都写了理由。

    做法：没 diagnosis 就直接放行；给了就查 alternatives 至少两项、ruled_out 的条数与
    status=ruled_out 的备选一一对应。"""
    diagnosis = output.get("diagnosis")
    if not isinstance(diagnosis, dict) or not diagnosis:
        return []
    alternatives = diagnosis.get("alternatives")
    if not isinstance(alternatives, list):
        return []  # 缺字段由字段表报 required / type
    violations: list[Violation] = []
    if len(alternatives) < 2:
        violations.append(
            Violation("diagnosis.alternatives", "min_items", f"诊断至少要给两个备选解释，实际 {len(alternatives)} 个")
        )
    ruled = [
        item for item in alternatives if isinstance(item, dict) and str(item.get("status") or "") == "ruled_out"
    ]
    reasons = diagnosis.get("ruled_out")
    if isinstance(reasons, list) and len(reasons) != len(ruled):
        violations.append(
            Violation(
                "diagnosis.ruled_out",
                "count_mismatch",
                f"ruled_out 要给 {len(ruled)} 条理由（与 status=ruled_out 的备选一一对应），实际 {len(reasons)} 条",
            )
        )
    return violations


@_rule
def next_cards_need_diagnosis(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """复盘给出下一轮卡时，必须一并交本轮的增量诊断（signature / diagnosis / profile_refs）。

    做法：没有 next_cards 就放行；有就要求这三样都在。"""
    cards = output.get("next_cards")
    if not isinstance(cards, list) or not cards:
        return []
    violations: list[Violation] = []
    for name in ("signature", "diagnosis"):
        if not isinstance(output.get(name), dict) or not output.get(name):
            violations.append(Violation(name, "required", f"给下一轮卡时必须一并给 {name}（卡要引用诊断）"))
    refs = output.get("profile_refs")
    if not isinstance(refs, list) or not refs:
        violations.append(Violation("profile_refs", "required", "给下一轮卡时必须给 profile_refs（诊断依据的 prof 文件）"))
    return violations


@_rule
def cards_match_diagnosis_and_contract(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    """每张卡都要对得上诊断和契约：diagnosis_id 必须是已知诊断、改动面在 allowlist 内、预测区间不倒挂。

    做法：已知诊断 = context 里的历史诊断 + 本次回报里的 diagnosis；改动面取 context 的
    allowed_surfaces（没有就不查）；再查 prediction.low 不大于 prediction.high。"""
    known = {str(item) for item in (context.get("known_diagnosis_ids") or [])}
    diagnosis = output.get("diagnosis")
    if isinstance(diagnosis, dict):
        current = str(diagnosis.get("diagnosis_id") or "").strip()
        if current:
            known.add(current)
    surfaces = context.get("allowed_surfaces")
    violations: list[Violation] = []
    for key in ("experiment_cards", "next_cards"):
        cards = output.get(key)
        if not isinstance(cards, list):
            continue
        for index, card in enumerate(cards):
            if not isinstance(card, dict):
                continue
            where = f"{key}[{index}]"
            diagnosis_id = str(card.get("diagnosis_id") or "").strip()
            if known and diagnosis_id and diagnosis_id not in known:
                violations.append(
                    Violation(
                        f"{where}.diagnosis_id",
                        "unknown_ref",
                        f"diagnosis_id {diagnosis_id!r} 不是本次或本轮之前的诊断（已知：{sorted(known)}）",
                    )
                )
            change = card.get("change")
            surface = str((change or {}).get("surface") or "") if isinstance(change, dict) else ""
            if isinstance(surfaces, list) and surfaces and surface and surface not in surfaces:
                violations.append(
                    Violation(
                        f"{where}.change.surface",
                        "not_allowed",
                        f"改动面 {surface!r} 不在契约 optimization.allowed_surfaces {list(surfaces)} 内",
                    )
                )
            prediction = card.get("prediction")
            if isinstance(prediction, dict):
                low, high = prediction.get("low"), prediction.get("high")
                numeric = (int, float)
                if (
                    isinstance(low, numeric)
                    and isinstance(high, numeric)
                    and not isinstance(low, bool)
                    and not isinstance(high, bool)
                    and float(low) > float(high)
                ):
                    violations.append(
                        Violation(f"{where}.prediction", "range_order", "prediction.low 不能大于 prediction.high")
                    )
    return violations


NORMALIZERS: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {}


def _normalize(func: Callable[[Mapping[str, Any]], dict[str, Any]]) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """把归一化函数按函数名登记进 NORMALIZERS 并原样返回。"""
    NORMALIZERS[func.__name__] = func
    return func


@_normalize
def contract_unwrapped(output: Mapping[str, Any]) -> dict[str, Any]:
    """统一 agent 回执里的契约写法：外面已包了 contract 就原样用，否则把整个 output 当成 contract。

    The agent may return the contract itself or wrap it in `contract`; both are accepted."""
    if isinstance(output.get("contract"), dict):
        return dict(output)
    return {**dict(output), "contract": dict(output)}


def _combine(rules: Sequence[Check]) -> Check | None:
    """把多条规则合成一条依次执行的检查函数，没有规则时返回 None。"""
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
    """从序列化形式（定义文件或任务快照）还原一个字段声明。

    Rebuild a field from its serialized form (a definition file or an in-flight snapshot)."""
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
    """抛出一条带位置的 ProtocolError，表示消息定义文件有误。"""
    raise ProtocolError(f"消息定义文件有误（{where}）：{problem}")


def _read_json(path: Path) -> dict[str, Any]:
    """读一个 JSON 定义文件并确认顶层是对象。
    读文件或解析失败都转成带文件名的定义错误，顶层不是对象同样报错。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        _bad(path.name, f"读不出来：{error}")
    if not isinstance(data, dict):
        _bad(path.name, "顶层必须是对象")
    return data


def _load_fields(table: Any, where: str) -> tuple[Field, ...]:
    """把一份字段名到定义的映射加载成 Field 元组，并校验字段键、类型名与 enum 用法。
    逐字段检查有没有不认识的键，还原 Field 后要求类型名已知、type=enum 必须给取值、不是 enum 则不许给取值。"""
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
    """加载 `_types.json`，把里面的每个记录类型登记进 RECORDS。
    先给每个记录名占位再逐个解析字段，这样记录之间的互相引用不依赖书写顺序（`experiment_card` 可以引用写在它后面的 `change`）。"""
    types = _read_json(DEFINITIONS_DIR / "_types.json")
    if not isinstance(types, dict):
        _bad("_types.json", "顶层必须是对象")
    for name in types:
        RECORDS[str(name)] = ()
    for name, table in types.items():
        RECORDS[str(name)] = _load_fields(table, f"_types.json/{name}")


def _rule_names(section: Any, where: str) -> tuple[str, ...]:
    """读定义文件里的规则名数组，并确认每个名字都在 RULES 里。"""
    if section is None:
        return ()
    if not isinstance(section, list):
        _bad(where, "rules 的每一项必须是规则名的数组")
    for item in section:
        if item not in RULES:
            _bad(where, f"规则 {item!r} 不存在（steps.py 的 RULES 里没有）")
    return tuple(str(item) for item in section)


def _spec_from_file(name: str, data: dict[str, Any]) -> StepSpec:
    """把一个定义文件解析成 StepSpec，并完成全部结构校验。
    先查未知键、id 与文件名是否一致、kind、message_type 以及按 kind 必填的键，再校验 rules 分节、归一化钩子与超时字段，最后按字段表组装 StepSpec 并绑上组合好的规则。"""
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
    """加载目录下全部定义文件，返回（全部定义，只有流程步骤的定义）。
    先加载记录类型，再逐个读不以 `_` 开头的 json，按渠道检查 message_type 或 operation 不重名。"""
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
    """按消息 id（定义文件名去掉 .json）取一条定义，找不到就报错。

    The definition of one message, by its id (the file name without `.json`)."""
    spec = DEFINITIONS.get(str(name or ""))
    if spec is None:
        raise ProtocolError(f"没有这条消息的定义：schemas/messages/{name}.json")
    return spec


def agent_spec(operation: str) -> StepSpec | None:
    """按 subagent 任务的操作名取 agent_task 定义。"""
    return _BY_AGENT_OPERATION.get(str(operation or ""))


def module_spec(message_type: str) -> StepSpec | None:
    """按 message_type 取模块调用或外部调用的定义。"""
    return _BY_MODULE_TYPE.get(str(message_type or ""))


def command_spec(message_type: str) -> StepSpec | None:
    """按 message_type 取命令类消息定义。"""
    return _BY_COMMAND_TYPE.get(str(message_type or ""))


def human_spec(message_type: str) -> StepSpec | None:
    """按 message_type 取人工输入类消息定义。"""
    return _BY_HUMAN_TYPE.get(str(message_type or ""))


def spec_for_action(message_type: str, operation: str = "") -> StepSpec | None:
    """取一条外发动作消息的定义：subagent.task 按操作名找，其余按人工消息类型找。

    The spec of an outbound ACTION (a subAgent task or a human interaction)."""
    if message_type == "subagent.task":
        return agent_spec(operation)
    return human_spec(message_type)


def all_step_ids() -> list[str]:
    """返回全部流程步骤 id 的排序列表。"""
    return sorted(REGISTRY)


# ----------------------------------------------------------------------
# Validation entry points
# ----------------------------------------------------------------------


def build_request(spec: StepSpec, fields: Mapping[str, Any], *, where: str = "请求") -> dict[str, Any]:
    """按定义组装并严格校验 workflow 即将发出的一条消息的 payload。
    先拒绝定义里没有的字段，再逐字段检查类型与条件规则，有任何违规就抛 MessageFormatError、不发出。

    Build the payload of a message the workflow is about to send, strictly by its definition.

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
    """检查引擎即将交给 subAgent 的 inputs 是否符合定义。

    Check what the engine is about to hand to a subAgent."""
    inputs = payload.get("inputs") if isinstance(payload, Mapping) else None
    if not isinstance(inputs, Mapping):
        return [Violation("inputs", "type", "inputs 必须是对象")]
    return check_fields(spec.inputs, inputs, where="inputs")


def check_agent_output(spec: StepSpec, output: Any, context: Mapping[str, Any] | None = None) -> list[Violation]:
    """检查 subAgent 交回的输出是否符合定义。
    先按归一化钩子整理输出，再按 outputs 字段表与条件规则检查。

    Check what a subAgent handed back."""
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
    """按定义检查发给模块的请求。"""
    violations = check_fields(spec.inputs, payload, where="request")
    if spec.check_request is not None:
        violations += spec.check_request(payload, dict(context or {}))
    return violations


def check_module_reply(spec: StepSpec, payload: Mapping[str, Any], context: Mapping[str, Any] | None = None) -> list[Violation]:
    """按定义检查模块回来的回执。"""
    violations = check_fields(spec.outputs, payload, where="reply")
    if spec.check_reply is not None:
        violations += spec.check_reply(payload, dict(context or {}))
    return violations


def check_command_payload(spec: StepSpec, payload: Mapping[str, Any], context: Mapping[str, Any] | None = None) -> list[Violation]:
    """按定义检查一条命令消息的 payload。"""
    violations = check_fields(spec.inputs, payload, where="payload")
    if spec.check_request is not None:
        violations += spec.check_request(payload, dict(context or {}))
    return violations


# ----------------------------------------------------------------------
# Snapshots: an in-flight task is checked against the definition it was issued with
# ----------------------------------------------------------------------


def spec_from_dict(data: Mapping[str, Any], *, hooks: StepSpec | None = None) -> StepSpec:
    """从任务快照还原任务发出时的定义，让在途任务不受定义变更影响。
    字段表、落键与期限全部取自快照，只有条件规则和归一化钩子取自当前定义（hooks）。

    Rebuild a spec from its serialized form.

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
    """为一个字段生成随任务下发的骨架值。
    枚举取第一个取值，list[...] 给空列表，记录类型展开成它自己的必填字段骨架，数值给 0、bool 给 False、
    对象给空 dict、字符串给空串，其余给 None。"""
    if spec.enum:
        return spec.enum[0]
    name = spec.type
    if name.startswith("list["):
        return []
    if name in RECORDS:
        # 记录类型要展开：只给 {} 的话，agent 照抄空对象就能过校验，等于没声明。
        return {item.name: _skeleton_value(item) for item in RECORDS[name] if item.required}
    if name in ("int", "number"):
        return 0
    if name == "bool":
        return False
    if name == "dict":
        return {}
    if name in ("str", "path"):
        return ""
    return None


def referenced_records(fields: Sequence[Field]) -> dict[str, tuple[Field, ...]]:
    """列出这些字段（含嵌套）用到的记录类型定义，键按第一次出现的顺序。
    记录里又引用记录时一并挖出来（防自引用造成的死循环）。"""
    found: dict[str, tuple[Field, ...]] = {}

    def walk(items: Sequence[Field]) -> None:
        for item in items:
            record = _record_of(item.type)
            if record is None:
                continue
            name = item.type.strip()
            if name.startswith("list[") and name.endswith("]"):
                name = name[5:-1].strip()
            if name in found:
                continue
            found[name] = record
            walk(record)

    walk(fields)
    return found


def io_spec(spec: StepSpec) -> dict[str, Any]:
    """把定义渲染成随任务一起交给 agent 的 io_spec。

    The definition handed to the agent together with its task."""
    return {
        "step_id": spec.step_id,
        "kind": spec.kind,
        "operation": spec.operation,
        "objective": spec.objective,
        "inputs": [item.to_dict() for item in spec.inputs],
        "outputs": [item.to_dict() for item in spec.outputs],
        # 嵌套记录的字段表也要给：只给记录名的话，agent 知道有个 diagnosis 字段、却不知道里面要写什么。
        "records": {
            name: [item.to_dict() for item in fields]
            for name, fields in referenced_records(tuple(spec.outputs) + tuple(spec.inputs)).items()
        },
        "writes": dict(spec.writes),
        "skeleton": {item.name: _skeleton_value(item) for item in spec.outputs if item.required},
        "max_attempts": spec.max_attempts,
        "note": "按 outputs 逐字段回报；缺字段会收到 subagent.task.failed 回执，按 violations 修正后用同一 task_id 重传。",
    }


def _canonical(data: Any) -> str:
    """把任意对象序列化成键排序、保留非 ASCII 的规范 JSON 文本，供计算指纹。"""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def io_spec_hash(value: StepSpec | Mapping[str, Any]) -> str:
    """计算一条定义（或其字典形式）的 12 位 SHA-256 指纹。"""
    data = value.to_dict() if isinstance(value, StepSpec) else dict(value)
    return hashlib.sha256(_canonical(data).encode("utf-8")).hexdigest()[:12]


_SPEC_VERSION: str | None = None


def spec_version() -> str:
    """计算整套定义的 12 位指纹，记进运行状态以便追溯。
    首次调用时把全部定义规范化后取 SHA-256，之后用模块级缓存直接返回。

    Fingerprint of the whole definition set; recorded in the run state for traceability."""
    global _SPEC_VERSION
    if _SPEC_VERSION is None:
        _SPEC_VERSION = hashlib.sha256(
            _canonical({step_id: spec.to_dict() for step_id, spec in sorted(DEFINITIONS.items())}).encode("utf-8")
        ).hexdigest()[:12]
    return _SPEC_VERSION


def export(step_id: str | None = None) -> dict[str, Any]:
    """只读导出定义：给 step_id 就导出一条，否则导出全部步骤与 spec_version。

    Read-only export for people and the main agent."""
    if step_id:
        spec = REGISTRY.get(step_id)
        if spec is None:
            raise KeyError(f"unknown step_id: {step_id}")
        return spec.to_dict()
    return {"spec_version": spec_version(), "steps": [REGISTRY[key].to_dict() for key in all_step_ids()]}


def _field_table(fields: Sequence[Field]) -> list[str]:
    """把一份字段表渲染成 markdown 表格的行（含取值、不能为空、可为 null 的注记）。"""
    lines = ["| 字段 | 类型 | 必填 | 说明 |", "|---|---|---|---|"]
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
    return lines


def render_markdown(step_id: str | None = None) -> str:
    """把定义渲染成只读 markdown。
    给 step_id 时只渲染那一步，否则带标题和导出说明列出全部步骤的输入输出表与落键。

    Read-only markdown rendering of the definitions."""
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
            lines += _field_table(fields)
        records = referenced_records(tuple(spec.outputs) + tuple(spec.inputs))
        if records:
            lines.append("### 嵌套记录")
            lines.append("")
            for name, fields in records.items():
                lines.append(f"#### `{name}`")
                lines.append("")
                lines += _field_table(fields)
        if spec.writes:
            lines.append("### 落键")
            lines.append("")
            for source, target in spec.writes.items():
                lines.append(f"- `{source}` → `{target}`")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
