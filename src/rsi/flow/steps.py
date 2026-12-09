"""Step input/output contracts owned by the flow engine.

职责范围（只声明结构，不做业务）：
- 管：流程每一步的输入字段表、输出字段表、输出落到哪个 state 键、超时与重试上限；按声明校验
  任务输入、任务回执、模块请求、模块回执、命令 payload；把声明渲染成可下发的 `io_spec`；
  只读导出（markdown / json）与 `spec_version` 指纹。
- 不管：任何业务判断（阶段推进、达标判定、卡怎么分、经验怎么算）——那些在 `engine` / `judge` /
  各模块里。这里是**流程结构**，由 engine 拥有并修改，运行时没有任何写入路径。

归属与修改（`DESIGN.md` §23.1）：
- 定义是代码级的：新增或修改某一步的输入输出，只能改本文件。
- 使用点通过三条路径获取同一份定义：任务 payload 的 `io_spec`（subAgent）、`REGISTRY`（模块
  handler）、`python -m rsi.flow steps`（人 / 主 Agent，只读）。
- 本文件不 import 任何业务模块（`eval` / `resource` / `compare` / `experience` / `engine`），
  与 `judge.py` / `common.py` 同级。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Callable, Mapping, Sequence

# Validation modes. `shadow` records what would have been rejected; `enforce` acts on it.
SHADOW = "shadow"
ENFORCE = "enforce"
MODES = (SHADOW, ENFORCE)

# Step kinds.
AGENT_TASK = "agent_task"
MODULE_CALL = "module_call"
OUTER_CALL = "outer_call"
COMMAND = "command"
HUMAN_INPUT = "human_input"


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
    """One declared field of a step's input or output."""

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
    """The contract of one step: what it is given, what it must hand back, where that lands."""

    step_id: str
    kind: str
    message_type: str
    operation: str = ""
    role_key: str = ""
    objective: str = ""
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "kind": self.kind,
            "message_type": self.message_type,
            "operation": self.operation,
            "role_key": self.role_key,
            "objective": self.objective,
            "inputs": [item.to_dict() for item in self.inputs],
            "outputs": [item.to_dict() for item in self.outputs],
            "writes": dict(self.writes),
            "deadline_seconds": self.deadline_seconds,
            "max_attempts": self.max_attempts,
            "resend_on_timeout": self.resend_on_timeout,
        }


# ----------------------------------------------------------------------
# Named record types (nested structures get their own declaration)
# ----------------------------------------------------------------------

RECORDS: dict[str, tuple[Field, ...]] = {
    "experiment_card": (
        Field("title", "str", required=True, allow_empty=False, description="实验标题"),
        Field("cards", "int", required=True, description="申请卡数（正整数，可多卡/跨机）"),
        Field("rationale", "str", required=True, allow_empty=False, description="前因后果：针对哪个瓶颈、证据、改动范围"),
        Field("expected_gain", "str", required=True, allow_empty=False, description="预期单卡 QPS 收益与风险"),
        Field("may_affect_accuracy", "bool", required=True, description="为 true 时最终测试必须带精度"),
        Field("baseline_exp_id", "str", description="缺省为当前 main 对应的实验"),
        Field("branch_from", "str", description="分支起点：main（默认）或被舍弃特性的标签/分支"),
        Field("card_file", "path", description="卡片正文：改动范围、验证口径、回滚方案"),
    ),
    "final_record": (
        Field("exp_id", "str"),
        Field("endpoint", "str"),
        Field("device_count", "int", nullable=True),
        Field("scenario", "dict"),
        Field("concurrencies", "list[int]"),
        Field("complete", "bool", description="false 表示记录有洞，engine 会转成 degraded 事件"),
        Field("problems", "list[str]"),
        Field("points", "list[dict]", description="每个并发点的 runs 与 qps_per_card"),
        Field("accuracy", "dict", nullable=True),
        Field("record_file", "path"),
    ),
    "allocation": (
        Field("alloc_id", "str", required=True, allow_empty=False),
        Field("cards", "dict", description="机器 → 卡号列表"),
        Field("ports", "dict", description="机器 → 端口列表"),
        Field("contiguous", "bool"),
        Field("split", "bool"),
        Field("card_count", "int"),
    ),
}


# ----------------------------------------------------------------------
# Field checking
# ----------------------------------------------------------------------


def _type_name(value: str) -> str:
    return value.strip()


def _type_ok(value: Any, type_name: str) -> bool:
    name = _type_name(type_name)
    if name in ("any", ""):
        return True
    if name.startswith("list[") and name.endswith("]"):
        if not isinstance(value, list):
            return False
        item = name[5:-1]
        return all(_type_ok(entry, item) for entry in value)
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
    if name in ("str", "path"):
        return isinstance(value, str)
    # An unknown type name must not start blocking the flow; the declaration is the bug.
    return True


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
            item_type = spec.type[5:-1]
            record = RECORDS.get(item_type)
            if record is not None:
                for index, entry in enumerate(value):
                    violations += check_fields(record, entry, prefix=f"{name}[{index}].")
    return violations


# ----------------------------------------------------------------------
# Conditional rules that need the run's context
# ----------------------------------------------------------------------


def _check_cards(output: Mapping[str, Any], context: Mapping[str, Any], *, key: str, required: bool) -> list[Violation]:
    """A round must come back with exactly the number of cards the contract asks for."""
    expected = context.get("experiments_per_round")
    cards = output.get(key)
    if cards is None:
        if required:
            return [Violation(key, "required", f"缺少必填字段 {key}")]
        return []
    if not isinstance(cards, list):
        return [Violation(key, "type", f"{key} 必须是数组")]
    if expected is not None and len(cards) != int(expected):
        return [Violation(key, "card_count", f"{key} 必须正好 {int(expected)} 张，实际 {len(cards)} 张")]
    return []


def _normalize_align_contract(output: Mapping[str, Any]) -> dict[str, Any]:
    """The agent may return the contract itself or wrap it in `contract`; both are accepted."""
    if isinstance(output.get("contract"), dict):
        return dict(output)
    return {**dict(output), "contract": dict(output)}


def _check_align_contract(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    contract = output.get("contract")
    if not isinstance(contract, dict) or not contract:
        return [Violation("contract", "non_empty", "契约必须是非空对象")]
    return []


def _check_eval_init(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if output.get("ready") is not True:
        return [Violation("ready", "must_be_true", "ready 必须为 true（先把测压环境存给 eval 模块）")]
    return []


def _check_pull_code(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    repo = output.get("code_repo")
    if not isinstance(repo, dict) or not str(repo.get("path") or "").strip():
        return [Violation("code_repo.path", "required", "code_repo.path 必须是非空路径")]
    return []


def _check_plan_round(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    violations: list[Violation] = []
    report = output.get("analysis_report")
    if not isinstance(report, str) or not report.strip():
        violations.append(Violation("analysis_report", "non_empty", "analysis_report 必须是非空路径"))
    violations += _check_cards(output, context, key="experiment_cards", required=True)
    return violations


def _check_review_round(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    violations = _check_cards(output, context, key="next_cards", required=bool(context.get("require_next_cards")))
    merge = output.get("merge_experiment")
    if merge is not None and not isinstance(merge, dict):
        violations.append(Violation("merge_experiment", "type", "merge_experiment 必须是实验卡对象"))
    return violations


def _check_exp_id(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    expected = context.get("exp_id")
    reported = output.get("exp_id")
    if expected and reported is not None and str(reported) != str(expected):
        return [Violation("exp_id", "mismatch", f"exp_id 必须与任务一致（期望 {expected}，实际 {reported}）")]
    return []


def _check_release_request(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    has_alloc = bool(str(payload.get("alloc_id") or "").strip())
    has_request = bool(str(payload.get("request_id") or "").strip())
    if has_alloc == has_request:
        return [Violation("alloc_id", "exactly_one", "resource.release 必须且只能给 alloc_id 或 request_id 之一")]
    return []


def _check_apply_reply(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    status = str(payload.get("status") or "")
    violations: list[Violation] = []
    if status == "granted":
        allocation = payload.get("allocation")
        if not isinstance(allocation, dict) or not str(allocation.get("alloc_id") or "").strip():
            violations.append(Violation("allocation.alloc_id", "required", "granted 必须带 allocation.alloc_id"))
    elif status == "queued":
        if not str(payload.get("request_id") or "").strip():
            violations.append(Violation("request_id", "required", "queued 必须带 request_id"))
    elif status == "denied":
        if not str(payload.get("reason") or "").strip():
            violations.append(Violation("reason", "required", "denied 必须带 reason"))
    return violations


def _check_experiments_abort(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    exp_ids = payload.get("exp_ids")
    if not isinstance(exp_ids, list) or not exp_ids:
        return [Violation("exp_ids", "non_empty", "exp_ids 必须是非空数组")]
    return []


def _check_resource_changed(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    machines = payload.get("machines")
    if not isinstance(machines, list) or not machines:
        return [Violation("machines", "non_empty", "machines 必须是非空数组")]
    return []


def _check_incident_ack(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    if payload.get("all") is True:
        return []
    ids = payload.get("incident_ids")
    if not isinstance(ids, list) or not ids:
        return [Violation("incident_ids", "non_empty", "incident_ids 必须是非空数组，或给 all=true")]
    return []


def _check_experience_review(payload: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    ids = payload.get("experience_ids")
    if not isinstance(ids, list) or not ids:
        return [Violation("experience_ids", "non_empty", "experience_ids 必须是非空数组")]
    decision = str(payload.get("decision") or "").strip().lower()
    if decision not in {"accept", "reject", "retire", "edit"}:
        return [Violation("decision", "enum", "decision 必须是 accept / reject / retire / edit 之一")]
    if decision == "edit" and not isinstance(payload.get("patch"), dict):
        return [Violation("patch", "required", "decision=edit 必须带 patch 对象")]
    return []


def _check_workspace_select(output: Mapping[str, Any], context: Mapping[str, Any]) -> list[Violation]:
    violations: list[Violation] = []
    workdir = str(output.get("workdir") or "").strip()
    if not workdir:
        violations.append(Violation("workdir", "non_empty", "workdir 必须是非空路径"))
    mode = str(output.get("mode") or "").strip().lower()
    if mode and mode not in {"existing", "new"}:
        violations.append(Violation("mode", "enum", "mode 必须是 existing 或 new"))
    return violations


# ----------------------------------------------------------------------
# The registry: every step of the flow, declared once
# ----------------------------------------------------------------------

F = Field

_CITATION = F("citation", "dict", description="引用声明要求：cited_experiences / failure_tags")
_CITED = F("cited_experiences", "list[str]", description="本步实际依据的经验 id；一条没用就给 []（缺失不阻塞流程）")
_FAILURE_TAGS = F("failure_tags", "list[str]", description="本步踩到的坑，复用经验条目的 tag")
_KEEP_ALIVE = F("keep_agent_alive", "bool", description="完成后是否保留实例")
_WORKDIR = F("workdir", "path", required=True, description="工作目录，run 的全部状态在 <workdir>/.rsi/ 下")
_MAILBOX = F("experience_mailbox", "str", description="经验模块邮箱名")
_EVAL_MAILBOX = F("eval_mailbox", "str", description="测试模块邮箱名")
_CONTRACT = F("contract", "dict", description="立项契约")

REGISTRY: dict[str, StepSpec] = {}
_BY_AGENT_OPERATION: dict[str, StepSpec] = {}
_BY_MODULE_TYPE: dict[str, StepSpec] = {}
_BY_COMMAND_TYPE: dict[str, StepSpec] = {}
_BY_HUMAN_TYPE: dict[str, StepSpec] = {}


def _register(spec: StepSpec) -> StepSpec:
    if spec.step_id in REGISTRY:
        raise ValueError(f"duplicate step_id: {spec.step_id}")
    REGISTRY[spec.step_id] = spec
    if spec.kind == AGENT_TASK:
        _BY_AGENT_OPERATION[spec.operation] = spec
    elif spec.kind in (MODULE_CALL, OUTER_CALL):
        _BY_MODULE_TYPE[spec.message_type] = spec
    elif spec.kind == COMMAND:
        _BY_COMMAND_TYPE[spec.message_type] = spec
    elif spec.kind == HUMAN_INPUT:
        _BY_HUMAN_TYPE[spec.message_type] = spec
    return spec


# --- A. subAgent transactions -------------------------------------------------

_register(
    StepSpec(
        step_id="se.align_contract",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="align_contract",
        role_key="optimizer",
        objective="与人类对齐立项信息并返回契约",
        inputs=(
            _WORKDIR,
            F("workspace_mode", "enum", required=True, enum=("existing", "new"), description="已有目录还是新建"),
            F("existing_files", "list[str]", required=True, description="工作目录现有内容（不含 .rsi）"),
            F("existing_contract", "dict", nullable=True, description="已读出的 contract.yaml，读不出为 null"),
            F("existing_contract_error", "str", nullable=True, description="contract.yaml 读不出时的原因"),
            F("contract_template", "dict", required=True, description="契约模板"),
        ),
        outputs=(F("contract", "dict", required=True, allow_empty=False, description="完整立项契约"),),
        writes={"contract": "state.contract", "contract_path": "state.contract_path"},
        deadline_seconds=3600.0,
        max_attempts=3,
        normalize_output=_normalize_align_contract,
        check_output=_check_align_contract,
    )
)

_register(
    StepSpec(
        step_id="eval_init.init_eval_env",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="init_eval_env",
        role_key="eval_initializer",
        objective="检查或准备测压端环境，并通过 msg 保存到 eval 模块",
        inputs=(_WORKDIR, _CONTRACT, _EVAL_MAILBOX, _MAILBOX, _CITATION),
        outputs=(
            F("ready", "bool", required=True, description="环境已保存到 eval 模块后为 true"),
            F("eval_env_file", "path", description="eval 模块落盘的环境文件"),
        ),
        writes={"ready": "state.eval_env_ready", "eval_env_file": "state.eval_env_file"},
        deadline_seconds=3600.0,
        max_attempts=3,
        check_output=_check_eval_init,
    )
)

_register(
    StepSpec(
        step_id="code.pull_code",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="pull_code",
        role_key="code_puller",
        objective="把被测框架源码拉到本地并用 git 管起来，main 分支即 exp0 基线",
        inputs=(
            _WORKDIR,
            _CONTRACT,
            F("framework", "str", required=True, description="被测推理框架名"),
            F("target_dir", "path", required=True, description="代码落盘目录"),
        ),
        outputs=(
            F(
                "code_repo",
                "dict",
                required=True,
                description="代码仓信息，必须含 path；可选 branch / main_tag / remote",
            ),
        ),
        writes={"code_repo": "state.code_repo"},
        deadline_seconds=3600.0,
        max_attempts=3,
        check_output=_check_pull_code,
    )
)

_register(
    StepSpec(
        step_id="se.plan_round",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="plan_round",
        role_key="optimizer",
        objective="分析模型 / prof / host→device，产出分析报告与一轮实验卡",
        inputs=(
            F("round", "int", required=True, description="第几轮"),
            _WORKDIR,
            _CONTRACT,
            F("baseline", "dict", nullable=True, description="事务基线记录"),
            F("current_main", "dict", nullable=True, description="当前 main 对应的实验"),
            F("code_repo", "dict", nullable=True, description="代码仓信息"),
            F("pool", "dict", nullable=True, description="资源池快照"),
            F("previous_analysis_report", "str", nullable=True, description="上一轮分析报告路径"),
            F("history", "list[dict]", required=True, description="已完成实验的历史"),
            F("experiments_per_round", "int", required=True, description="本轮必须给出的卡片数"),
            F("output_dir", "path", required=True, description="本轮产物目录"),
            F("resource_mailbox", "str", description="资源模块邮箱名"),
            _MAILBOX,
            _CITATION,
            _KEEP_ALIVE,
        ),
        outputs=(
            F("analysis_report", "path", required=True, allow_empty=False, description="分析报告路径"),
            F(
                "experiment_cards",
                "list[experiment_card]",
                required=True,
                allow_empty=False,
                description="实验卡，数量必须正好等于 experiments_per_round",
            ),
            F("code_repo", "dict", description="本轮更正后的代码仓信息"),
            _CITED,
            _FAILURE_TAGS,
        ),
        writes={"analysis_report": "state.analysis_report", "code_repo": "state.code_repo?"},
        deadline_seconds=3600.0,
        max_attempts=3,
        check_output=_check_plan_round,
    )
)

_register(
    StepSpec(
        step_id="se.review_round",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="review_round",
        role_key="optimizer",
        objective="复盘本轮全部结果，合入 main，按需安排特性合并实验，并给出下一轮实验卡",
        inputs=(
            F("round", "int", required=True),
            _WORKDIR,
            _CONTRACT,
            F("code_repo", "dict", nullable=True),
            F("current_main", "dict", nullable=True),
            F("pool", "dict", nullable=True),
            F("batch", "dict", required=True, description="本轮批次：kind 与 exp_ids"),
            F("results", "list[dict]", required=True, description="本轮每个实验的结果报告"),
            F("history", "list[dict]", required=True),
            F("previous_analysis_report", "str", nullable=True),
            F("experiments_per_round", "int", required=True),
            F("output_dir", "path", required=True),
            _MAILBOX,
            _CITATION,
            F("citation_report", "dict", required=True, description="未声明引用的实验统计"),
            _KEEP_ALIVE,
        ),
        outputs=(
            F("merged_exp_ids", "list[str]", description="已合入 main 的实验"),
            F("analysis_report", "str", description="本轮复盘报告路径"),
            F("code_repo", "dict", description="合入后的代码仓信息"),
            F("merge_experiment", "experiment_card", description="需要单独验证的特性合并实验"),
            F("next_cards", "list[experiment_card]", description="下一轮实验卡（数量须等于 experiments_per_round）"),
            _CITED,
            _FAILURE_TAGS,
        ),
        writes={
            "merged_exp_ids": "state.last_review.merged_exp_ids",
            "analysis_report": "state.analysis_report?",
            "code_repo": "state.code_repo?",
        },
        deadline_seconds=3600.0,
        max_attempts=3,
        check_output=_check_review_round,
    )
)

_register(
    StepSpec(
        step_id="exp.prepare_experiment",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="prepare_experiment",
        role_key="baseline_executor | experimenter",
        objective="按实验目录规范准备好实验目录与分支",
        inputs=(
            _WORKDIR,
            F("exp_id", "str", required=True),
            F("kind", "enum", required=True, enum=("baseline", "cards", "merge")),
            F("title", "str", required=True),
            F("card", "dict", nullable=True, description="实验卡（基线为 null）"),
            F("baseline", "dict", nullable=True, description="基线实验信息"),
            F("code_repo", "dict", nullable=True, description="基线不拉分支时为 null"),
            F("suggested_exp_dir", "path", required=True),
            F("allocation", "dict", nullable=True, description="分到的卡与端口"),
            _KEEP_ALIVE,
            _CITATION,
        ),
        outputs=(
            F("exp_id", "str", required=True, description="必须与任务里的 exp_id 一致"),
            F("exp_dir", "path", required=True, allow_empty=False, description="实验目录"),
            F("branch", "str", description="代码分支（基线不拉分支）"),
            F("worktree", "str", description="worktree 路径"),
            F("notes", "str", description="准备过程备注"),
            _CITED,
            _FAILURE_TAGS,
        ),
        writes={
            "exp_dir": "work.exp_dir",
            "branch": "work.branch",
            "worktree": "work.worktree",
            "notes": "work.prepare_notes",
        },
        deadline_seconds=1800.0,
        max_attempts=3,
        check_output=_check_exp_id,
    )
)

_register(
    StepSpec(
        step_id="exp.baseline",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="baseline",
        role_key="baseline_executor",
        objective="基线探并发：起服务、逐级探到首次超约束，回报全部已测并发点",
        inputs=(
            _WORKDIR,
            F("exp_id", "str", required=True),
            F("kind", "enum", required=True, enum=("baseline", "cards", "merge")),
            _CONTRACT,
            F("exp_dir", "path", required=True),
            F("allocation", "dict", nullable=True),
            _EVAL_MAILBOX,
            _MAILBOX,
            _KEEP_ALIVE,
            _CITATION,
        ),
        outputs=(
            F("exp_id", "str", required=True, description="必须与任务里的 exp_id 一致"),
            F("endpoint", "str", required=True, allow_empty=False, description="被测服务地址"),
            F("concurrencies", "list[int]", required=True, allow_empty=False, description="已测的全部并发点"),
            F("accuracy", "any", nullable=True, description="按契约可选测的精度结果"),
            F("accuracy_datasets", "list[str]", description="精度数据集"),
            _CITED,
            _FAILURE_TAGS,
        ),
        writes={
            "endpoint": "work.endpoint",
            "concurrencies": "work.concurrencies",
            "accuracy": "work.accuracy",
            "accuracy_datasets": "work.accuracy_datasets",
        },
        deadline_seconds=7200.0,
        max_attempts=3,
        check_output=_check_exp_id,
    )
)

_register(
    StepSpec(
        step_id="exp.develop_experiment",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="develop_experiment",
        role_key="experimenter",
        objective="按实验卡开发并调试到可交付，回报就绪",
        inputs=(
            _WORKDIR,
            F("exp_id", "str", required=True),
            F("kind", "enum", required=True, enum=("baseline", "cards", "merge")),
            _CONTRACT,
            F("round", "int", required=True),
            F("title", "str", required=True),
            F("card", "dict", nullable=True),
            F("baseline", "dict", nullable=True),
            F("code_repo", "dict", nullable=True),
            F("exp_dir", "path", required=True),
            F("branch", "str", nullable=True),
            F("worktree", "str", nullable=True),
            F("allocation", "dict", nullable=True),
            _EVAL_MAILBOX,
            _MAILBOX,
            _KEEP_ALIVE,
            _CITATION,
        ),
        outputs=(
            F("exp_id", "str", required=True, description="必须与任务里的 exp_id 一致"),
            F("endpoint", "str", required=True, allow_empty=False, description="被测服务地址"),
            F("extra_concurrencies", "list[int]", description="基线之外额外要测的并发点"),
            F("notes", "str", description="开发过程备注"),
            _CITED,
            _FAILURE_TAGS,
        ),
        writes={
            "endpoint": "work.endpoint",
            "extra_concurrencies": "work.extra_concurrencies",
            "notes": "work.develop_notes",
        },
        deadline_seconds=14400.0,
        max_attempts=3,
        check_output=_check_exp_id,
    )
)

_register(
    StepSpec(
        step_id="exp.wrap_up",
        kind=AGENT_TASK,
        message_type="subagent.task",
        operation="wrap_up",
        role_key="baseline_executor | experimenter",
        objective="把给到的最终测试与比较结果原样写进 RESULT.md、提交经验、停掉被测服务",
        inputs=(
            _WORKDIR,
            F("exp_id", "str", required=True),
            F("kind", "enum", required=True, enum=("baseline", "cards", "merge")),
            F("title", "str", required=True),
            F("exp_dir", "path", required=True),
            F("endpoint", "str", nullable=True),
            F("branch", "str", nullable=True),
            F("worktree", "str", nullable=True),
            F("allocation", "dict", nullable=True),
            F("final_record", "final_record", nullable=True, description="最终测试记录视图（原样抄写，不重算）"),
            F("compare", "dict", nullable=True, description="判定结果（基线为 null）"),
            F("profiles", "dict", description="prof 产物路径"),
            F("aborted", "bool", required=True),
            F("abort_reason", "str", nullable=True),
            F("error", "str", nullable=True),
            _MAILBOX,
            F("keep_agent_alive", "bool", description="收尾后关闭实例"),
            _CITATION,
        ),
        outputs=(
            F("exp_id", "str", required=True, description="必须与任务里的 exp_id 一致"),
            F("result_md", "path", required=True, allow_empty=False, description="<exp_dir>/RESULT.md"),
            F("service_stopped", "bool", required=True, description="服务停不掉就如实给 false 并写进 notes"),
            F("experiences", "list[dict]", description="本步提交的经验条目"),
            F("notes", "str"),
            _CITED,
            _FAILURE_TAGS,
        ),
        writes={"*": "work.result", "result_md": "work.result.result_md"},
        deadline_seconds=3600.0,
        max_attempts=3,
        check_output=_check_exp_id,
    )
)

# --- B. engine -> module calls ------------------------------------------------

_register(
    StepSpec(
        step_id="resource.update",
        kind=MODULE_CALL,
        message_type="resource.update",
        objective="初始化或替换资源池",
        inputs=(
            _WORKDIR,
            F("machines", "list[dict]", required=True, allow_empty=False, description="机器与可用卡"),
            F("ports", "dict", nullable=True, description="端口范围 {start, end}"),
        ),
        outputs=(
            F("machines", "list[dict]", required=True),
            F("capacity", "int", required=True, description="资源池总卡数"),
            F("revoked", "list[dict]", description="被回收的分配"),
            F("denied_requests", "list[dict]", description="已不可能满足的排队申请"),
            F("warnings", "list[str]"),
        ),
        writes={"machines": "state.pool.machines", "capacity": "state.pool.capacity"},
    )
)

_register(
    StepSpec(
        step_id="resource.apply",
        kind=MODULE_CALL,
        message_type="resource.apply",
        objective="为一个实验申请卡",
        inputs=(
            _WORKDIR,
            F("requester", "str", required=True),
            F("exp_id", "str", required=True),
            F("purpose", "str", required=True),
            F("cards", "int", required=True),
            F("wait", "bool", required=True, description="true 时排队等待而不是立即拒绝"),
        ),
        outputs=(
            F("status", "enum", required=True, enum=("granted", "queued", "denied")),
            F("allocation", "allocation", description="granted 时必带"),
            F("request_id", "str", description="queued 时必带"),
            F("position", "int", description="排队位置"),
            F("reason", "str", description="denied 原因"),
            F("warnings", "list[str]"),
        ),
        writes={"allocation": "work.allocation", "request_id": "work.request_id", "position": "work.queue_position"},
        check_reply=_check_apply_reply,
    )
)

_register(
    StepSpec(
        step_id="resource.query",
        kind=MODULE_CALL,
        message_type="resource.query",
        objective="轮询排队中的申请",
        inputs=(_WORKDIR, F("request_id", "str", required=True)),
        outputs=(
            F(
                "status",
                "enum",
                required=True,
                enum=("granted", "queued", "denied", "revoked", "released", "active", "not_found"),
                description="轮询结果；已不在队列且已分配时回 allocation 的状态",
            ),
            F("allocation", "allocation"),
            F("request_id", "str"),
            F("position", "int"),
            F("reason", "str"),
            F("warnings", "list[str]"),
        ),
        writes={"allocation": "work.allocation", "position": "work.queue_position"},
    )
)

_register(
    StepSpec(
        step_id="resource.release",
        kind=MODULE_CALL,
        message_type="resource.release",
        objective="归还卡（排队中则取消申请）",
        inputs=(
            _WORKDIR,
            F("alloc_id", "str", description="释放已分配的卡"),
            F("request_id", "str", description="取消排队中的申请"),
        ),
        outputs=(
            F("released", "list[dict]", description="已释放的分配"),
            F("cancelled_requests", "list[dict]", description="已取消的排队申请"),
            F("warnings", "list[str]"),
        ),
        writes={"released": "work.allocation.state"},
        check_request=_check_release_request,
    )
)

_register(
    StepSpec(
        step_id="eval.final",
        kind=MODULE_CALL,
        message_type="eval.final",
        objective="最终测试：产出固定字段的记录视图（只由 workflow 调）",
        inputs=(
            _WORKDIR,
            F("exp_id", "str", required=True),
            F("endpoint", "str", required=True),
            F("exp_dir", "path", required=True),
            F("device_count", "int", nullable=True),
            F("concurrencies", "list[int]", description="要测的并发点"),
            F("sweep_from", "str", description="非基线：沿用哪个实验的并发点"),
            F("isl", "int", nullable=True),
            F("osl", "int", nullable=True),
            F("apc", "number", nullable=True),
            F("dataset", "str", nullable=True),
            F("accuracy_datasets", "list[str]", nullable=True),
            F("dry_run", "bool", description="演练开关，不跑真实压测"),
        ),
        outputs=(
            F("exp_id", "str", required=True),
            F("endpoint", "str"),
            F("device_count", "int", nullable=True),
            F("scenario", "dict", required=True, description="isl / osl / apc / dataset"),
            F("concurrencies", "list[int]", required=True, allow_empty=False),
            F("complete", "bool", required=True, description="false 表示记录有洞"),
            F("problems", "list[str]", description="缺了什么"),
            F("points", "list[dict]", required=True, description="每个并发点的 runs 与 qps_per_card"),
            F("accuracy", "dict", nullable=True),
            F("record_file", "path", required=True),
            F("warnings", "list[str]"),
        ),
        writes={"*": "work.final_record", "complete": "work.final_record.complete"},
    )
)

_register(
    StepSpec(
        step_id="eval.prof",
        kind=MODULE_CALL,
        message_type="eval.prof",
        objective="采集 prof（single / multi）",
        inputs=(
            _WORKDIR,
            F("endpoint", "str", required=True),
            F("exp_dir", "path", required=True),
            F("concurrency", "int", required=True),
            F("isl", "int", nullable=True),
            F("osl", "int", nullable=True),
            F("apc", "number", nullable=True),
            F("label", "enum", required=True, enum=("single", "multi")),
            F("dry_run", "bool"),
        ),
        outputs=(
            F("concurrency", "str", required=True, description="实际采集的并发（模块回执为字符串）"),
            F("prof_dir", "path", required=True),
            F("hostprof_dir", "path", required=True),
            F("parse_dir", "path", required=True),
            F("warnings", "list[str]"),
        ),
        writes={"prof_dir": "work.profiles[label].prof_dir", "hostprof_dir": "work.profiles[label].hostprof_dir"},
    )
)

_register(
    StepSpec(
        step_id="compare.run",
        kind=MODULE_CALL,
        message_type="compare.run",
        objective="最终测试对基线的判定（只由 workflow 调）",
        inputs=(
            _WORKDIR,
            F("exp_id", "str", required=True),
            F("baseline_exp_id", "str", required=True),
            F("candidate", "final_record", required=True, description="候选记录视图"),
            F("baseline", "final_record", required=True, description="基线记录视图"),
            F("policy", "dict", required=True, description="门槛：percentile / ttft_ms / tpot_ms / min_improvement_ratio / max_cv / accuracy_required / accuracy_max_drop / target_qps_per_card"),
        ),
        outputs=(
            F("verdict", "enum", required=True, enum=("PASS", "FAIL", "INCONCLUSIVE", "BLOCKED")),
            F("decision", "str", nullable=True, description="ADOPT / REJECT / null"),
            F("reasons", "list[str]", required=True),
            F("notes", "list[str]"),
            F("candidate", "dict", required=True, description="候选每轮单卡 QPS 的 values / median / min / max / cv"),
            F("baseline", "dict", required=True),
            F("threshold_qps_per_card", "number", nullable=True),
            F("accuracy", "dict", nullable=True),
            F("target_reached", "bool", required=True),
            F("result_file", "path", required=True),
            F("warnings", "list[str]"),
        ),
        writes={"verdict": "work.verdict", "decision": "work.decision", "*": "work.compare"},
    )
)

# --- C. outer loop (experience governance; never blocks the inner loop) --------

_register(
    StepSpec(
        step_id="experience.cite",
        kind=OUTER_CALL,
        message_type="experience.cite",
        objective="登记这一步实际引用了哪些经验",
        inputs=(
            _WORKDIR,
            F("run_id", "str", required=True),
            F("exp_id", "str", required=True, description="SE 级引用为空串"),
            F("role", "str", required=True),
            F("round", "int", required=True),
            F("experience_ids", "list[str]", required=True, description="可为空数组"),
            F("declared", "bool", required=True, description="agent 是否声明过引用"),
            F("decision", "str", nullable=True),
            F("failure_tags", "list[str]", required=True),
            F("kind", "str", description="实验级引用才有"),
            F("status", "str", description="实验级引用才有"),
        ),
        outputs=(
            F("event_id", "str", required=True),
            F("declared", "bool", required=True),
            F("duplicate", "bool", required=True),
            F("warnings", "list[str]"),
        ),
    )
)

_register(
    StepSpec(
        step_id="experience.preprocess",
        kind=OUTER_CALL,
        message_type="experience.preprocess",
        objective="生成人评评审包（监控与退休建议）",
        inputs=(
            _WORKDIR,
            F("scope", "enum", required=True, enum=("experiment", "all")),
            _CONTRACT,
            F("trigger", "dict", required=True, description="触发来源：experiment / human"),
        ),
        outputs=(
            F("review_id", "str", required=True),
            F("summary", "dict", required=True),
            F("entry_ids", "list[str]", required=True, description="待人评条目；为空则不开人评窗口"),
            F("retire_suggestions", "list[dict]", required=True),
            F("duplicates", "list[dict]", required=True),
            F("conflicts", "list[dict]", required=True),
            F("metrics", "dict", required=True),
            F("library", "dict", required=True),
            F("detail_path", "path", required=True, description="完整评审包落盘路径"),
            F("trigger", "dict"),
            F("warnings", "list[str]"),
        ),
        writes={"review_id": "state.experience_reviews[].review_id", "entry_ids": "state.experience_reviews[].exp_ids"},
    )
)

_register(
    StepSpec(
        step_id="experience.review",
        kind=OUTER_CALL,
        message_type="experience.review",
        objective="应用人评裁决",
        inputs=(
            _WORKDIR,
            F("experience_ids", "list[str]", required=True, allow_empty=False),
            F("decision", "enum", required=True, enum=("accept", "reject", "retire", "edit")),
            F("reviewer", "str", required=True),
            F("review_id", "str", nullable=True),
            F("patch", "dict", nullable=True, description="decision=edit 时必填"),
            F("note", "str"),
        ),
        outputs=(
            F("review_id", "str", required=True),
            F("decision", "str", required=True),
            F("updated", "list[dict]", required=True),
            F("promoted", "list[str]", required=True, description="提升到共享库的条目"),
            F("withdrawn", "list[str]", required=True),
            F("promotion_skipped", "list[dict]", required=True, description="该提升却没提升的原因"),
            F("warnings", "list[str]"),
        ),
    )
)

_register(
    StepSpec(
        step_id="experience.review.timeout",
        kind=OUTER_CALL,
        message_type="experience.review.timeout",
        objective="人评超时：条目只在项目内可用，永不提升",
        inputs=(
            _WORKDIR,
            F("review_id", "str", required=True),
            F("experience_ids", "list[str]", required=True),
            F("auto_project_accept", "bool", required=True),
        ),
        outputs=(
            F("expired", "list[dict]", required=True, description="超时条目：experience_id / status / project_visible / shared_status"),
            F("auto_project_accept", "bool"),
            F("review_id", "str"),
            F("warnings", "list[str]"),
        ),
    )
)

# --- D. human / main agent -> workflow ----------------------------------------

_register(
    StepSpec(
        step_id="cmd.run.stop",
        kind=COMMAND,
        message_type="run.stop",
        objective="人要求停止整个 run",
        inputs=(F("reason", "str", description="停止原因"),),
        writes={"reason": "state.stop_reason"},
    )
)

_register(
    StepSpec(
        step_id="cmd.experiments.abort",
        kind=COMMAND,
        message_type="experiments.abort",
        objective="人要求中止指定实验",
        inputs=(F("exp_ids", "list[str]", required=True, allow_empty=False), F("reason", "str")),
        check_request=_check_experiments_abort,
    )
)

_register(
    StepSpec(
        step_id="cmd.resource.changed",
        kind=COMMAND,
        message_type="resource.changed",
        objective="人告知卡池变化",
        inputs=(F("machines", "list[dict]", required=True, allow_empty=False), F("ports", "dict", nullable=True)),
        check_request=_check_resource_changed,
    )
)

_register(
    StepSpec(
        step_id="cmd.workflow.wake",
        kind=COMMAND,
        message_type="workflow.wake",
        objective="driver 的心跳：只跑正常推进",
        inputs=(),
    )
)

_register(
    StepSpec(
        step_id="cmd.incident.ack",
        kind=COMMAND,
        message_type="incident.ack",
        objective="用户已看到异常",
        inputs=(F("incident_ids", "list[str]"), F("all", "bool")),
        check_request=_check_incident_ack,
    )
)

_register(
    StepSpec(
        step_id="cmd.experience.review.request",
        kind=COMMAND,
        message_type="experience.review.request",
        objective="人要求加载全部未评经验",
        inputs=(),
    )
)

_register(
    StepSpec(
        step_id="cmd.experience.review",
        kind=COMMAND,
        message_type="experience.review",
        objective="人给出经验裁决（经 mainAgent）",
        inputs=(
            F("experience_ids", "list[str]", required=True, allow_empty=False),
            F("decision", "enum", required=True, enum=("accept", "reject", "retire", "edit")),
            F("reviewer", "str"),
            F("review_id", "str"),
            F("patch", "dict", nullable=True),
            F("note", "str"),
        ),
        check_request=_check_experience_review,
    )
)

_register(
    StepSpec(
        step_id="human.workspace.select",
        kind=HUMAN_INPUT,
        message_type="user.interaction",
        operation="workspace.select",
        objective="确定工作目录（仅在调用方拿不到工作目录时使用）",
        inputs=(
            F("interaction_kind", "str", required=True),
            F("title", "str", required=True),
            F("questions", "list[dict]", required=True, allow_empty=False),
            F("response_type", "str", required=True),
        ),
        outputs=(
            F("workdir", "path", required=True, allow_empty=False),
            F("mode", "enum", enum=("existing", "new"), description="缺省按 existing_files 推断"),
            F("existing_files", "list[str]"),
            F("existing_contract", "dict", nullable=True),
        ),
        writes={"workdir": "state.workdir", "mode": "state.workspace_mode"},
        check_output=_check_workspace_select,
    )
)


# ----------------------------------------------------------------------
# Lookups
# ----------------------------------------------------------------------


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


def field_from_dict(data: Mapping[str, Any]) -> Field:
    """Rebuild a field from its serialized form (used for the snapshot an in-flight task holds)."""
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


def spec_from_dict(data: Mapping[str, Any], *, hooks: StepSpec | None = None) -> StepSpec:
    """Rebuild a spec from its serialized form.

    The field tables and the write map come from the snapshot, so a definition change never
    turns an in-flight task into a violation. The conditional rules are code and therefore
    come from the current definition (`hooks`) when the step still exists.
    """
    return StepSpec(
        step_id=str(data.get("step_id") or ""),
        kind=str(data.get("kind") or ""),
        message_type=str(data.get("message_type") or ""),
        operation=str(data.get("operation") or ""),
        role_key=str(data.get("role_key") or ""),
        objective=str(data.get("objective") or ""),
        inputs=tuple(field_from_dict(item) for item in (data.get("inputs") or [])),
        outputs=tuple(field_from_dict(item) for item in (data.get("outputs") or [])),
        writes=dict(data.get("writes") or {}),
        deadline_seconds=data.get("deadline_seconds"),
        max_attempts=int(data.get("max_attempts") or 3),
        resend_on_timeout=bool(data.get("resend_on_timeout")),
        normalize_output=hooks.normalize_output if hooks else None,
        check_output=hooks.check_output if hooks else None,
        check_request=hooks.check_request if hooks else None,
        check_reply=hooks.check_reply if hooks else None,
    )


# ----------------------------------------------------------------------
# Validation entry points
# ----------------------------------------------------------------------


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
    if name in ("dict",) or name in RECORDS:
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
            _canonical({step_id: spec.to_dict() for step_id, spec in sorted(REGISTRY.items())}).encode("utf-8")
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
        lines.append("本文件由 `python -m rsi.flow steps` 从 `src/rsi/flow/steps.py` 只读导出，请勿手改。")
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
