"""文件职责：workflow 包的门面——把各模块的 handler 与常用函数汇总导出，并说明各文件的职责分工。

RSI flow package: contract, eval, compare, resource, experience, workflow engine and driver.

Each module has its own responsibility and talks to the others only through `msg`:

- `workflow`: flow control only — which step comes next, who does it (a subAgent or a Python module),
  when to stop. It does none of the work itself. It is a state machine: one class per state
  (`phases.py` for the run's stages, `experiment.py` for an experiment's steps) on top of
  `machine.py` and the wait registry `waits.py`; every message it sends is built strictly from a
  definition file in `schemas/messages/` (`steps.py`); `engine.py` is the shell that routes
  messages, decides what a failure means, and persists state.
- `eval`: runs the measurements (aiperf / evalscope / prof) and stores the final-test records.
- `compare`: judges a final test against its baseline from the data carried in the request.
- `resource`: owns the NPU cards and ports.
- `experience`: stores and lists experiences.
- `contract` / `judge` / `common`: the contract file schema, pure verdict math, shared helpers.
"""

from .compare import handle as compare_handle
from .common import (
    atomic_write,
    compare_result_path,
    deep_merge,
    eval_record_path,
    metric_value,
    percentile,
    reply_envelope,
    require_non_empty,
    safe_id,
)
from .contract import DEFAULT_CONTRACT, load_contract, normalize_contract, save_contract, validate_contract
from .driver import DRIVER_ACTOR, active_run_ids, drive, queued_run_ids, review_due_run_ids, wake
from .engine import (
    DEFAULT_CODE_PULLER,
    DEFAULT_COMPARE_MODULE,
    DEFAULT_EVAL_MODULE,
    DEFAULT_EXPERIMENTER,
    DEFAULT_EXPERIENCE_MODULE,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_RESOURCE_MODULE,
    DEFAULT_RUNS_ROOT,
    MODULE_ACTOR,
    FlowEngine,
)
from .eval import (
    DEFAULT_EVAL_ENV,
    DEFAULT_PERF_METRIC_MAP,
    collect_prof,
    ensure_experiment_layout,
    extract_measured,
    handle as eval_handle,
    load_eval_env,
    load_record,
    record_view,
    run_accuracy,
    run_final,
    run_perf,
    save_eval_env,
    validate_eval_env,
)
from .experience import (
    KINDS as EXPERIENCE_KINDS,
    PROJECT_VISIBLE_STATUSES,
    STATUSES as EXPERIENCE_STATUSES,
    UNREVIEWED_STATUSES,
    ExperienceStore,
    handle as experience_handle,
    submit_experience,
)
from .handler import handle
from .experience_judge import (
    DEFAULT_REVIEW_THRESHOLDS,
    entry_metrics,
    experience_metrics,
    retire_suggestion,
    review_thresholds,
)
from .judge import (
    best_prof_concurrency,
    compare_records,
    device_count,
    missing_profiles,
    point_stats,
    policy_from_contract,
    record_side,
    summarize_runs,
    summarize_view,
)
from .resource import handle as resource_handle

__all__ = [
    "DEFAULT_CODE_PULLER",
    "DEFAULT_COMPARE_MODULE",
    "DEFAULT_CONTRACT",
    "DEFAULT_EVAL_ENV",
    "DEFAULT_EVAL_MODULE",
    "DEFAULT_EXPERIMENTER",
    "DEFAULT_EXPERIENCE_MODULE",
    "DEFAULT_PERF_METRIC_MAP",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_RESOURCE_MODULE",
    "DEFAULT_REVIEW_THRESHOLDS",
    "DEFAULT_RUNS_ROOT",
    "DRIVER_ACTOR",
    "EXPERIENCE_KINDS",
    "EXPERIENCE_STATUSES",
    "ExperienceStore",
    "FlowEngine",
    "MODULE_ACTOR",
    "PROJECT_VISIBLE_STATUSES",
    "UNREVIEWED_STATUSES",
    "active_run_ids",
    "atomic_write",
    "best_prof_concurrency",
    "collect_prof",
    "compare_handle",
    "compare_records",
    "compare_result_path",
    "deep_merge",
    "device_count",
    "drive",
    "ensure_experiment_layout",
    "entry_metrics",
    "eval_handle",
    "eval_record_path",
    "experience_handle",
    "experience_metrics",
    "extract_measured",
    "handle",
    "load_contract",
    "load_eval_env",
    "load_record",
    "metric_value",
    "missing_profiles",
    "normalize_contract",
    "percentile",
    "point_stats",
    "policy_from_contract",
    "queued_run_ids",
    "record_side",
    "record_view",
    "reply_envelope",
    "require_non_empty",
    "resource_handle",
    "retire_suggestion",
    "review_due_run_ids",
    "review_thresholds",
    "run_accuracy",
    "run_final",
    "run_perf",
    "safe_id",
    "save_contract",
    "save_eval_env",
    "submit_experience",
    "summarize_runs",
    "summarize_view",
    "validate_contract",
    "validate_eval_env",
    "wake",
]
