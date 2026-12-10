"""文件职责：执行与场景无关的评测动作（aiperf 性能、evalscope 精度、prof 采集、最终测试），并管理自己的测压环境配置与实验记录。

Fixed Python evaluation module (`eval`) — high-cohesion, scenario-agnostic executor.

职责范围（只做测试和采 prof，自己的数据自己管）：
- 管：自己的测压环境配置 `<workdir>/eval_env.yaml`（`eval.env_save` / `eval.env_get`）；
  按调用方显式传的参数执行一次测量并如实返回——`eval.perf`（aiperf）、`eval.accuracy`
  （evalscope）、`eval.prof`（prof）；最终测试 `eval.final`（每个并发点预热后正式测多次），
  记录存到 `<workdir>/eval_records/<exp_id>.json`；`eval.record_get` 给出某实验记录的统计视图。
- 不管：不读 `contract.yaml`，不知道约束与目标；不决定测哪些并发、何时停（由调用方传）；
  不做“是否采纳 / 是否达标”的判定（归 `compare` 与 workflow）；不启动、不停止被测服务。

Nothing here is measured cold. The first request after a service start has no APC and pays
the one-off start-up costs, so every measurement (`eval.perf`, `eval.final`, `eval.prof`)
runs discarded warm-up runs of the same scenario first. A prof is collected as
warm-up -> profiling on -> requests -> profiling off -> parse -> check the artifacts: the
profiler is switched on before any profiled request, and it spans `prof_steps` steps
(1 prefill + enough decode to fill about `prof_window_ms`), estimated from the average
ttft / tpot of the experiment's own final test.

`eval.perf` returns a fixed-shape `measured` record (concurrency / qps_total /
qps_per_card / ttft_ms / tpot_ms) and persists it as `measured.json`, so consumers get the
same structure without any agent retyping numbers. When a metric cannot be located the
record says so; no number is ever invented.

Replies for `eval.final` / `eval.record_get` carry a *view* of the record (per-run
statistics, no raw samples); the raw samples stay in the record file, which only `eval` reads.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from statistics import median, stdev
from typing import Any, Callable

from .. import simpleyaml as yaml
from ..handler import HandlerContext, HandlerResult, ModuleFailure, PermanentMessageError
from ..messages import MessageEnvelope, utc_now
from .common import atomic_write, deep_merge, eval_record_path, percentile, reply_envelope, require_non_empty
from .judge import spread

EVAL_ENV_FILENAME = "eval_env.yaml"

# Candidate keys (dotted paths) probed inside aiperf output when extracting the
# standardized measured record. Override via `eval_env.tools.perf_metrics_map`.
DEFAULT_PERF_METRIC_MAP: dict[str, list[str]] = {
    "qps_total": ["request_throughput", "requests_per_second", "qps", "throughput"],
    "ttft_ms": ["time_to_first_token", "ttft", "ttft_ms"],
    "tpot_ms": ["time_per_output_token", "tpot", "tpot_ms"],
}

# Parsed files a usable torch_npu profile always has; one that is nowhere under the prof or
# parse directory means the parse ran but produced nothing. Override via `eval_env.tools.prof_artifacts`.
DEFAULT_PROF_ARTIFACTS = ["kernel_details.csv", "op_statistic.csv", "trace_view.json"]

DEFAULT_EVAL_ENV: dict[str, Any] = {
    "schema_version": 1,
    "runner": {
        "mode": "local",          # local | ssh | docker
        "host": "",               # SSH host when mode=ssh
        "user": "",               # SSH user (optional)
        "container": "",          # Docker container name when mode=docker (or ssh+docker)
        "workdir": "",            # Working directory on the eval host/container
        "env_vars": {},           # Extra environment variables for eval commands
    },
    "tools": {
        "aiperf_cmd": "aiperf",
        "evalscope_cmd": "evalscope",
        "prof_start_cmd": "",     # Profiling on (service side) — required for `eval.prof`; may use {prof_steps}
        "prof_request_cmd": "",   # Requests sent while profiling is on; empty = aiperf with the perf scenario
        "prof_stop_cmd": "",      # Profiling off (service side); empty = the profiler stops by itself
        "prof_parse_cmd": "",     # Analyze the collected profile — required for `eval.prof`
        "prof_artifacts": DEFAULT_PROF_ARTIFACTS,  # Files the parse must produce; missing ones go to `warnings`
        "perf_metrics_map": DEFAULT_PERF_METRIC_MAP,
        "perf_profile_file": "profile_export.jsonl",  # Per-request export read for latency samples
        "perf_latency_scale": 1.0,  # Multiply extracted latencies to convert them to milliseconds
    },
    "datasets": {
        "root": "",               # Prepared dataset root directory
        "perf_dataset": "",       # Default dataset path/name for aiperf
        "accuracy_dataset": "",   # Default dataset path/name(s) for evalscope
    },
    "defaults": {
        "timeout_seconds": 1800,
        "final_measured_runs": 3,  # measured runs per concurrency point in a final test
        "final_warmup_runs": 1,  # discarded warm-up runs per concurrency point in a final test (>= 1)
        "warmup_runs": 1,  # discarded warm-up runs before an `eval.perf` run and before an `eval.prof` (>= 1)
        "prof_window_ms": 2000,  # about how long one profile is: 1 prefill step + enough decode steps
        "prof_steps": 21,  # steps per profile when no previous ttft / tpot is available to estimate them
    },
    "notes": "",
    "verified_at": "",
}

CommandRunner = Callable[[list[str], Path | None, dict[str, str] | None, float], subprocess.CompletedProcess[str]]


class EvalError(RuntimeError):
    """Raised when evaluation execution fails."""


# ----------------------------------------------------------------------
# eval_env.yaml management (owned exclusively by `eval`)
# ----------------------------------------------------------------------


def normalize_eval_env(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """把原始 eval_env 与默认值合并并做基础校验，返回规范化后的配置。
    深层合并默认值后依次校验 schema_version、runner.mode、两个命令模板、预热次数不小于 1、prof 窗口与步数。"""
    env = deep_merge(DEFAULT_EVAL_ENV, raw or {})
    if env["schema_version"] != 1:
        raise ValueError("only eval_env schema_version=1 is supported")
    mode = str(env["runner"].get("mode") or "local").lower()
    if mode not in {"local", "ssh", "docker"}:
        raise ValueError("eval_env.runner.mode must be local, ssh, or docker")
    env["runner"]["mode"] = mode
    if not str(env["tools"].get("aiperf_cmd") or "").strip():
        raise ValueError("eval_env.tools.aiperf_cmd must be non-empty")
    if not str(env["tools"].get("evalscope_cmd") or "").strip():
        raise ValueError("eval_env.tools.evalscope_cmd must be non-empty")
    for key in ("warmup_runs", "final_warmup_runs"):
        if int(env["defaults"].get(key) or 0) < 1:
            raise ValueError(f"eval_env.defaults.{key} must be >= 1: nothing is measured cold")
    if float(env["defaults"].get("prof_window_ms") or 0) <= 0:
        raise ValueError("eval_env.defaults.prof_window_ms must be > 0")
    if int(env["defaults"].get("prof_steps") or 0) < 2:
        raise ValueError("eval_env.defaults.prof_steps must be >= 2")
    return env


def validate_eval_env(raw: dict[str, Any]) -> dict[str, Any]:
    """在规范化之上再校验落盘前必填的项（ssh 主机 / docker 容器 / 数据集），并补上 verified_at。"""
    env = normalize_eval_env(raw)
    missing: list[str] = []
    mode = env["runner"]["mode"]
    if mode == "ssh" and not str(env["runner"].get("host") or "").strip():
        missing.append("runner.host")
    if mode == "docker" and not str(env["runner"].get("container") or "").strip():
        missing.append("runner.container")
    if not str(env["datasets"].get("root") or "").strip() and not str(env["datasets"].get("perf_dataset") or "").strip():
        missing.append("datasets.root (or datasets.perf_dataset)")
    if missing:
        raise ValueError(f"eval_env missing required fields: {', '.join(missing)}")
    if not env.get("verified_at"):
        env["verified_at"] = utc_now()
    return env


def eval_env_path(workdir: str | Path) -> Path:
    """给出 workdir 下 eval_env.yaml 的路径。"""
    return Path(workdir) / EVAL_ENV_FILENAME


def load_eval_env(workdir_or_file: str | Path) -> dict[str, Any]:
    """从目录或文件读 eval_env.yaml 并做规范化。
    路径是目录时拼上文件名，YAML 顶层必须是映射，再交给 normalize_eval_env。"""
    path = Path(workdir_or_file)
    if path.is_dir():
        path = path / EVAL_ENV_FILENAME
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("eval_env YAML root must be a mapping")
    return normalize_eval_env(raw)


def save_eval_env(eval_env: dict[str, Any], workdir_or_file: str | Path) -> Path:
    """校验并原子写入 eval_env.yaml，返回实际写入的路径。
    目标不是 .yaml/.yml 文件时当成 workdir 拼上文件名，校验后序列化再原子写。"""
    target = Path(workdir_or_file)
    if target.is_dir() or target.suffix not in {".yaml", ".yml"}:
        target = target / EVAL_ENV_FILENAME
    validated = validate_eval_env(eval_env)
    text = yaml.safe_dump(validated, allow_unicode=True, sort_keys=False)
    return atomic_write(target, text)


def ensure_experiment_layout(exp_dir: str | Path) -> Path:
    """在实验目录下建好 eval 自己用的 aiperf / prof / hostprof / parse / result 子目录并返回根目录。

    Create the directories `eval` itself owns.

    Service-side directories (`cmd/`, `log/`) belong to the executor that starts
    the inference service and are intentionally not created here.
    """
    root = Path(exp_dir)
    for sub in ("aiperf", "prof", "hostprof", "parse", "result"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


# ----------------------------------------------------------------------
# Command wrapping & execution
# ----------------------------------------------------------------------


def _default_runner(
    argv: list[str], cwd: Path | None, extra_env: dict[str, str] | None, timeout: float
) -> subprocess.CompletedProcess[str]:
    """默认命令执行器：在给定工作目录与环境变量下跑一条命令，抓取 stdout/stderr 且不因非零退出码抛异常。"""
    env = os.environ.copy()
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _wrap_command(inner_cmd: list[str], eval_env: dict[str, Any]) -> list[str]:
    """按 runner 配置把一条命令包成最终要执行的 argv。
    docker 时加 `docker exec [-w 工作目录] 容器` 前缀；ssh 时把整条命令转义进一条 shell 串（必要时先 cd），返回 ssh 目标加串。"""
    runner = eval_env["runner"]
    mode = runner["mode"]
    container = str(runner.get("container") or "").strip()
    host = str(runner.get("host") or "").strip()
    user = str(runner.get("user") or "").strip()
    remote_cwd = str(runner.get("workdir") or "").strip()

    cmd = list(inner_cmd)
    if container and mode in {"docker", "ssh"}:
        docker_prefix = ["docker", "exec"]
        if remote_cwd:
            docker_prefix.extend(["-w", remote_cwd])
        cmd = [*docker_prefix, container, *cmd]

    if mode == "ssh":
        target = f"{user}@{host}" if user else host
        shell_str = " ".join(shlex.quote(part) for part in cmd)
        if remote_cwd and not container:
            shell_str = f"cd {shlex.quote(remote_cwd)} && {shell_str}"
        return ["ssh", target, shell_str]

    return cmd


def _endpoint_url(endpoint: str) -> str:
    """把 endpoint 归一成完整 URL。
    空串报错，纯数字当作端口补 127.0.0.1，缺协议补 http://，其余去掉末尾斜杠。"""
    value = endpoint.strip()
    if not value:
        raise EvalError("endpoint must be non-empty (e.g. http://127.0.0.1:8000 or 8000)")
    if value.isdigit():
        return f"http://127.0.0.1:{value}"
    if "://" not in value:
        return f"http://{value}"
    return value.rstrip("/")


def _read_json_if_exists(path: Path) -> Any:
    """文件存在就解析成 JSON 返回，不存在返回 None。"""
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _failure_detail(completed: subprocess.CompletedProcess[str]) -> str:
    """取失败命令输出（优先 stderr）的末尾 1000 字符作为错误详情。

    The tail of what a failed command printed, its errors first."""
    return (completed.stderr or completed.stdout or "").strip()[-1000:]


# ----------------------------------------------------------------------
# Standardized measured-record extraction (measurement only, no verdict)
# ----------------------------------------------------------------------


def _resolve_path(data: Any, path: str) -> Any:
    """按点分路径在嵌套字典里取值，任一层缺失就返回 None。"""
    current = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _pick_metric(data: Any, candidates: list[str]) -> Any:
    """按候选路径列表依次取值，返回第一个取到的值。"""
    for candidate in candidates:
        value = _resolve_path(data, candidate)
        if value is not None:
            return value
    return None


def _as_number(value: Any) -> float | None:
    """把值尽量转成 float。
    bool 不算数，数字直接转，字典按 avg / mean / p50 / value / total 递归找，其余返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        for key in ("avg", "mean", "p50", "value", "total"):
            number = _as_number(value.get(key))
            if number is not None:
                return number
    return None


def _read_profile_samples(path: Path, candidates: list[str]) -> list[float]:
    """从 aiperf 的逐请求导出文件里读出延迟样本列表。
    逐行解析 JSON，坏行跳过，按候选路径取数并转成数值。

    Read per-request latency samples from an aiperf profile export, if present."""
    if not path.exists():
        return []
    samples: list[float] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        number = _as_number(_pick_metric(record, candidates))
        if number is not None:
            samples.append(number)
    return samples


def _scaled(value: Any, scale: float) -> Any:
    """按比例缩放数值或数值字典并保留 4 位小数，非数值返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value) * scale, 4)
    if isinstance(value, dict):
        scaled = {k: round(float(v) * scale, 4) for k, v in value.items() if _as_number(v) is not None}
        return scaled or None
    return None


def extract_measured(
    *,
    raw_metrics: Any,
    profile_file: Path,
    concurrency: int,
    device_count: int | None,
    metric_map: dict[str, list[str]],
    latency_scale: float,
    raw_file: str | None,
) -> dict[str, Any]:
    """组装 workflow 消费的定形 measured 记录，只报测量值、不给判定。
    先取 qps_total 并按卡数算 qps_per_card，再对 ttft / tpot 优先用逐请求样本、退而用聚合值，取不到的指标记进 extract_error 并把 extracted 置 false。

    Build the fixed-shape measured record consumed by the workflow.

    `eval` only reports measured values — it never applies SLO limits or decides
    whether a run is valid. When a metric cannot be located the record stays
    `extracted=False` with the reason, and `raw_metrics` is preserved by the
    caller; no number is ever invented.
    """
    measured: dict[str, Any] = {
        "concurrency": concurrency,
        "device_count": device_count,
        "qps_total": None,
        "qps_per_card": None,
        "ttft_ms": None,
        "tpot_ms": None,
        "ttft_source": None,
        "tpot_source": None,
        "raw_file": raw_file,
        "extracted": False,
        "extract_error": None,
    }
    problems: list[str] = []

    qps_total = _as_number(_pick_metric(raw_metrics, metric_map.get("qps_total", [])))
    if qps_total is None:
        problems.append("qps_total")
    else:
        measured["qps_total"] = round(qps_total, 6)
        if device_count:
            measured["qps_per_card"] = round(qps_total / int(device_count), 6)

    for field, source_key in (("ttft_ms", "ttft_source"), ("tpot_ms", "tpot_source")):
        candidates = metric_map.get(field, [])
        samples = _read_profile_samples(profile_file, candidates)
        if samples:
            measured[field] = [round(value * latency_scale, 4) for value in samples]
            measured[source_key] = "samples"
            continue
        aggregate = _scaled(_pick_metric(raw_metrics, candidates), latency_scale)
        if aggregate is None:
            problems.append(field)
            continue
        measured[field] = aggregate
        measured[source_key] = "aggregate"

    if problems:
        measured["extract_error"] = f"missing metrics in aiperf output: {', '.join(problems)}"
    else:
        measured["extracted"] = True
    return measured


# ----------------------------------------------------------------------
# Scenario-agnostic atomic eval primitives
# ----------------------------------------------------------------------


def run_perf(
    *,
    endpoint: str,
    concurrency: int,
    exp_dir: str | Path,
    eval_env: dict[str, Any],
    isl: int | None = None,
    osl: int | None = None,
    apc: float | None = None,
    dataset: str | None = None,
    extra_args: list[str] | None = None,
    device_count: int | None = None,
    run_tag: str | None = None,
    dry_run: bool = False,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """用调用方给定的参数跑一次 aiperf 并返回定形的测量记录。
    先建输出目录、拼 aiperf 参数（并发、isl/osl/apc、数据集、额外参数）并按 runner 包装，非 dry_run 时执行并落 stdout/stderr 日志，成功则读 metrics.json 抽出 measured 并原子写 measured.json。

    Run `aiperf` once for the exact parameters supplied by caller.

    The returned record carries a fixed-shape `measured` block (measured values
    only, no SLO verdict) that the workflow consumes verbatim. It is also
    persisted as `<out_dir>/measured.json` so the numbers never have to be
    retyped by an agent.
    """
    if concurrency <= 0:
        raise EvalError("concurrency must be a positive integer")
    exp_root = ensure_experiment_layout(exp_dir)
    url = _endpoint_url(endpoint)
    dataset_ref = dataset or eval_env["datasets"].get("perf_dataset") or ""
    aiperf_bin = shlex.split(str(eval_env["tools"]["aiperf_cmd"]))
    timeout = float(eval_env["defaults"].get("timeout_seconds", 1800))
    extra_env = eval_env["runner"].get("env_vars") or {}

    out_dir = exp_root / "aiperf" / (run_tag or f"c{concurrency}")
    out_dir.mkdir(parents=True, exist_ok=True)
    result_json = out_dir / "metrics.json"
    measured_json = out_dir / "measured.json"

    inner = [*aiperf_bin, "--url", url, "--concurrency", str(concurrency), "--output-dir", str(out_dir)]
    if isl is not None:
        inner.extend(["--isl", str(int(isl))])
    if osl is not None:
        inner.extend(["--osl", str(int(osl))])
    if apc is not None:
        inner.extend(["--apc", str(float(apc))])
    if dataset_ref:
        inner.extend(["--dataset", str(dataset_ref)])
    if extra_args:
        inner.extend(str(a) for a in extra_args)
    wrapped = _wrap_command(inner, eval_env)

    record: dict[str, Any] = {
        "endpoint": url,
        "concurrency": concurrency,
        "isl": isl,
        "osl": osl,
        "apc": apc,
        "dataset": dataset_ref,
        "output_dir": str(out_dir),
        "command": wrapped,
        "dry_run": dry_run,
        "raw_metrics": None,
        "raw_file": str(result_json) if result_json.exists() else None,
        "measured": None,
        "measured_file": None,
    }
    if not dry_run:
        completed = runner(wrapped, exp_root, extra_env, timeout)
        record["returncode"] = completed.returncode
        (out_dir / "stdout.log").write_text(completed.stdout or "", encoding="utf-8")
        (out_dir / "stderr.log").write_text(completed.stderr or "", encoding="utf-8")
        if completed.returncode != 0:
            record["error"] = (completed.stderr or completed.stdout).strip()[-1000:]
        else:
            raw = _read_json_if_exists(result_json)
            if raw is not None:
                record["raw_metrics"] = raw
                record["raw_file"] = str(result_json)
            tools = eval_env["tools"]
            record["measured"] = extract_measured(
                raw_metrics=raw if raw is not None else {},
                profile_file=out_dir / str(tools.get("perf_profile_file") or "profile_export.jsonl"),
                concurrency=concurrency,
                device_count=device_count,
                metric_map=tools.get("perf_metrics_map") or DEFAULT_PERF_METRIC_MAP,
                latency_scale=float(tools.get("perf_latency_scale", 1.0)),
                raw_file=record["raw_file"],
            )
            record["measured_file"] = str(atomic_write(measured_json, json.dumps(record["measured"], ensure_ascii=False, indent=2)))
    return record


def run_warmups(count: int, *, prefix: str, **perf_kwargs: Any) -> list[dict[str, Any]]:
    """跑 count 次同一场景的预热，结果留在磁盘上但不参与测量。
    逐次以 `前缀_warmupN` 为 tag 调 run_perf，其余参数原样透传。

    Run `count` warm-up runs of one scenario. They are kept on disk and never measured.

    Same endpoint, concurrency and scenario as the run that follows, so the prefix cache
    (APC) and the service are already warm when the measured run starts.
    """
    return [run_perf(**perf_kwargs, run_tag=f"{prefix}_warmup{index}") for index in range(1, count + 1)]


def warmup_failures(prefix: str, results: list[dict[str, Any]]) -> list[str]:
    """找出没产出测量的预热，返回给调用方的告警文本。
    跳过 dry_run，逐条看退出码与 measured.extracted，不合格的拼成带序号的告警。

    Warm-up runs that produced no measurement; the run after them may still be cold."""
    gaps: list[str] = []
    for index, result in enumerate(results, start=1):
        if result.get("dry_run"):
            continue
        measured = result.get("measured") or {}
        if result.get("returncode", 0) == 0 and measured.get("extracted") is True:
            continue
        detail = result.get("error") or measured.get("extract_error") or "no metrics"
        gaps.append(f"{prefix} 的 warmup{index} 没跑成，随后的测量可能含冷启动数据：{detail}")
    return gaps


def _warmup_count(raw: Any, eval_env: dict[str, Any], key: str) -> int:
    """决定一次测量前跑几次预热：优先调用方给的数，其次 eval_env 默认值，且不得为零。

    Warm-up runs before a measurement: the caller's number, else the `eval_env` default; never zero."""
    count = int(raw if raw is not None else eval_env["defaults"].get(key, 1))
    if count < 1:
        raise EvalError(f"{key} must be >= 1: nothing is measured cold")
    return count


def run_accuracy(
    *,
    endpoint: str,
    datasets: list[str],
    exp_dir: str | Path,
    eval_env: dict[str, Any],
    extra_args: list[str] | None = None,
    dry_run: bool = False,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """用调用方给定的数据集跑一次 evalscope 并返回分数记录。
    拼 evalscope 参数并按 runner 包装，非 dry_run 时执行并落日志，成功则读 score.json 取出 score 与明细。

    Run `evalscope` once for the exact datasets supplied by caller."""
    if not datasets:
        raise EvalError("datasets must be a non-empty list")
    exp_root = ensure_experiment_layout(exp_dir)
    url = _endpoint_url(endpoint)
    evalscope_bin = shlex.split(str(eval_env["tools"]["evalscope_cmd"]))
    out_dir = exp_root / "result" / "accuracy"
    out_dir.mkdir(parents=True, exist_ok=True)
    result_file = out_dir / "score.json"

    inner = [*evalscope_bin, "--api-url", url, "--work-dir", str(out_dir), "--datasets", *datasets]
    if extra_args:
        inner.extend(str(a) for a in extra_args)
    wrapped = _wrap_command(inner, eval_env)

    record: dict[str, Any] = {
        "endpoint": url,
        "datasets": list(datasets),
        "command": wrapped,
        "output_dir": str(out_dir),
        "dry_run": dry_run,
        "score": None,
        "details": None,
    }
    if not dry_run:
        timeout = float(eval_env["defaults"].get("timeout_seconds", 1800))
        completed = runner(wrapped, exp_root, eval_env["runner"].get("env_vars") or {}, timeout)
        record["returncode"] = completed.returncode
        (out_dir / "stdout.log").write_text(completed.stdout or "", encoding="utf-8")
        (out_dir / "stderr.log").write_text(completed.stderr or "", encoding="utf-8")
        if completed.returncode != 0:
            record["error"] = (completed.stderr or completed.stdout).strip()[-1000:]
        else:
            data = _read_json_if_exists(result_file)
            if isinstance(data, dict):
                record["score"] = data.get("score")
                record["details"] = data
    return record


# ----------------------------------------------------------------------
# Profiling window: how many steps, and what a parsed profile must contain
# ----------------------------------------------------------------------


def _same_path(value: Any) -> str | None:
    """把路径字符串归一（绝对化，并按平台决定大小写）后用于比较。

    Compare two path strings for equality whatever way they are spelled."""
    text = str(value or "").strip()
    return os.path.normcase(os.path.abspath(text)) if text else None


def _run_mean(measured: Any, field: str) -> float | None:
    """算一次测量的平均延迟：有逐请求样本就取样本均值，否则用 aiperf 报的聚合值。

    Mean latency of one run: the average of its per-request samples, else the aggregate aiperf reported."""
    value = measured.get(field) if isinstance(measured, dict) else None
    if isinstance(value, list) and value:
        samples = [item for item in value if isinstance(item, (int, float)) and not isinstance(item, bool)]
        return sum(samples) / len(samples) if samples else None
    return _as_number(value)


def _point_mean(point: dict[str, Any], field: str) -> float | None:
    """算一个并发点上某项延迟在全部 run 上的平均值。
    逐 run 取均值，忽略取不到的 run，最后对有效值求平均。

    Average of one latency over every run of one concurrency point of a final test."""
    values: list[float] = []
    for run in point.get("runs") or []:
        mean = _run_mean(run.get("measured"), field)
        if mean is not None:
            values.append(mean)
    return sum(values) / len(values) if values else None


def _final_record_for(workdir: str | Path, exp_dir: str | Path) -> dict[str, Any] | None:
    """在 eval_records 里找 exp_dir 对应的最新一份最终测试记录。
    逐个读记录文件，跳过解析失败或 exp_dir 不匹配的，按 created_at 留下最新的一份。

    The newest final-test record measured in `exp_dir`.

    Records are stored by `exp_id`; an experiment directory is the one thing every call
    about that experiment already carries, so it is what the record is found by.
    """
    target = _same_path(exp_dir)
    newest: dict[str, Any] | None = None
    for path in sorted((Path(workdir) / "eval_records").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or target is None or _same_path(data.get("exp_dir")) != target:
            continue
        if newest is None or str(data.get("created_at") or "") > str(newest.get("created_at") or ""):
            newest = data
    return newest


def _closest_point(record: dict[str, Any], concurrency: int) -> dict[str, Any] | None:
    """取最终测试记录里与给定并发数最接近的并发点。

    The concurrency point of a final test nearest to `concurrency`."""
    points = [
        point
        for point in record.get("points") or []
        if isinstance(point, dict) and isinstance(point.get("concurrency"), int)
    ]
    return min(points, key=lambda point: abs(point["concurrency"] - concurrency)) if points else None


def _positive_or_none(value: Any) -> float | None:
    """把值转成正数，非正数或非数值返回 None。"""
    number = _as_number(value)
    return number if number is not None and number > 0 else None


def estimate_prof_steps(ttft_ms: float | None, tpot_ms: float | None, *, window_ms: float, fallback: int) -> int:
    """估算一次 prof 覆盖多少步：1 个 prefill 步加上填满窗口所需的 decode 步。
    ttft 与 tpot 缺一或不为正就退回 fallback，否则 decode 步数取 max(1, round((窗口 - ttft) / tpot))。

    Steps one profile spans: 1 prefill step + the decode steps that fill `window_ms`.

    ttft 1s and tpot 50ms in a 2s window give 1 + 20. The window is a rule of thumb: a
    prefill slower than the window still leaves one decode step, and without both
    latencies the fallback is used rather than skipping the profile.
    """
    if not ttft_ms or not tpot_ms or ttft_ms <= 0 or tpot_ms <= 0:
        return int(fallback)
    decode = max(1, round((window_ms - ttft_ms) / tpot_ms))
    return 1 + int(decode)


def prof_step_plan(
    *,
    workdir: str | Path,
    exp_dir: str | Path,
    concurrency: int,
    window_ms: float,
    fallback: int,
    prof_steps: Any = None,
    ttft_ms: Any = None,
    tpot_ms: Any = None,
) -> dict[str, Any]:
    """给出本次 prof 的步数、这个估计的来源以及缺了什么。
    给定 prof_steps 就直接用；给定 ttft / tpot 就用它们估算；否则从本实验最终测试最接近的并发点取均值；都不行则用 fallback 并记一条 warning。

    How many steps this profile spans, where that estimate comes from, and what was missing.

    Order: `prof_steps` as given -> `ttft_ms` / `tpot_ms` as given -> the averages of this
    experiment's own final test at the closest concurrency -> the fallback, which is
    reported so it never passes for an estimate.
    """
    plan: dict[str, Any] = {
        "prof_steps": int(fallback),
        "ttft_ms": None,
        "tpot_ms": None,
        "prof_window_ms": window_ms,
        "steps_source": "default",
        "latency_exp_id": None,
        "latency_concurrency": None,
        "warnings": [],
    }
    ttft: float | None = None
    tpot: float | None = None
    if prof_steps is not None:
        plan["prof_steps"] = int(prof_steps)
        if plan["prof_steps"] < 2:
            raise EvalError("prof_steps must be >= 2: 1 prefill step + at least 1 decode step")
        plan["steps_source"] = "given"
        return plan
    if ttft_ms is not None or tpot_ms is not None:
        ttft, tpot = _positive_or_none(ttft_ms), _positive_or_none(tpot_ms)
        if ttft is None or tpot is None:
            raise EvalError("ttft_ms and tpot_ms are both needed to estimate prof_steps (both > 0)")
        plan.update(steps_source="given", latency_concurrency=concurrency)
    else:
        record = _final_record_for(workdir, exp_dir)
        point = _closest_point(record, concurrency) if record else None
        ttft = _point_mean(point, "ttft_ms") if point else None
        tpot = _point_mean(point, "tpot_ms") if point else None
        if record and point and ttft and tpot:
            plan.update(
                steps_source="final_record",
                latency_exp_id=record.get("exp_id"),
                latency_concurrency=point["concurrency"],
            )
        else:
            where = (
                f"最终测试记录 {record.get('exp_id')} 里没有可用的 ttft/tpot"
                if record
                else f"{exp_dir} 下没有最终测试记录"
            )
            plan["warnings"].append(f"没有可用的前一次测试数据（{where}），step 用默认值 {fallback}")
    plan.update(ttft_ms=ttft, tpot_ms=tpot)
    plan["prof_steps"] = estimate_prof_steps(ttft, tpot, window_ms=window_ms, fallback=fallback)
    return plan


def missing_artifacts(patterns: list[str], roots: tuple[Path, ...]) -> list[str]:
    """找出在若干目录下（任意深度）都不存在的产物文件名。

    Declared parse artifacts that are nowhere under `roots`, at any depth."""
    missing: list[str] = []
    for pattern in patterns:
        first = next((match for root in roots for match in root.rglob(pattern)), None)
        if first is None:
            missing.append(pattern)
    return missing


def _from_template(template: str, subst: dict[str, str]) -> list[str]:
    """把命令模板按 token 填充成 argv，含分隔符的路径仍是一个参数。

    Fill a command template token by token: a path stays one argument, separators included."""
    return [token.format(**subst) for token in shlex.split(template)]


def collect_prof(
    *,
    endpoint: str,
    concurrency: int,
    exp_dir: str | Path,
    eval_env: dict[str, Any],
    prof_steps: int,
    label: str = "",
    isl: int | None = None,
    osl: int | None = None,
    apc: float | None = None,
    dataset: str | None = None,
    warmup_runs: int = 1,
    extra_args: list[str] | None = None,
    dry_run: bool = False,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """按可用顺序采集一次 prof：预热、开 prof、发请求、关 prof、解析、检查产物。
    先建三个输出目录并填好模板变量，dry_run 直接返回；否则跑预热并检查，再逐步执行 start / request / stop / parse，任一步失败记 error、缺产物记 warning。

    Collect prof once, in the order that makes the profile usable.

    warm-up (same scenario, discarded) -> profiling on -> requests -> profiling off ->
    parse -> check the parsed artifacts. Profiling is switched on before any profiled
    request is sent, and the profile spans `prof_steps` steps (1 prefill + decode). The
    commands come from the `eval_env.tools` templates; `prof_start_cmd` and
    `prof_parse_cmd` are required, because a profile that was never switched on or never
    parsed is not a usable result.
    """
    if concurrency <= 0:
        raise EvalError("concurrency must be a positive integer")
    if prof_steps < 2:
        raise EvalError("prof_steps must be >= 2: 1 prefill step + at least 1 decode step")
    if warmup_runs < 1:
        raise EvalError("warmup_runs must be >= 1: nothing is measured cold")
    exp_root = ensure_experiment_layout(exp_dir)
    url = _endpoint_url(endpoint)
    tag = f"{label}_c{concurrency}" if label else f"c{concurrency}"
    prof_out = exp_root / "prof" / tag
    hostprof_out = exp_root / "hostprof" / tag
    parse_out = exp_root / "parse" / tag
    prof_out.mkdir(parents=True, exist_ok=True)
    hostprof_out.mkdir(parents=True, exist_ok=True)
    parse_out.mkdir(parents=True, exist_ok=True)

    tools = eval_env["tools"]
    start_tpl = str(tools.get("prof_start_cmd") or "").strip()
    request_tpl = str(tools.get("prof_request_cmd") or "").strip()
    stop_tpl = str(tools.get("prof_stop_cmd") or "").strip()
    parse_tpl = str(tools.get("prof_parse_cmd") or "").strip()
    missing = [name for name, template in (("prof_start_cmd", start_tpl), ("prof_parse_cmd", parse_tpl)) if not template]
    if missing:
        raise EvalError("eval_env.tools is missing the prof command templates: " + ", ".join(missing))
    timeout = float(eval_env["defaults"].get("timeout_seconds", 1800))
    extra_env = eval_env["runner"].get("env_vars") or {}

    subst = {
        "endpoint": url,
        "concurrency": str(concurrency),
        "label": label or f"c{concurrency}",
        "prof_dir": str(prof_out),
        "hostprof_dir": str(hostprof_out),
        "parse_dir": str(parse_out),
        "exp_dir": str(exp_root),
        "isl": "" if isl is None else str(int(isl)),
        "osl": "" if osl is None else str(int(osl)),
        "apc": "" if apc is None else str(float(apc)),
        "prof_steps": str(prof_steps),
    }

    if request_tpl:
        request = _from_template(request_tpl, subst)
    else:
        aiperf_bin = shlex.split(str(tools["aiperf_cmd"]))
        request = [*aiperf_bin, "--url", url, "--concurrency", str(concurrency), "--output-dir", str(prof_out)]
        if isl is not None:
            request.extend(["--isl", str(int(isl))])
        if osl is not None:
            request.extend(["--osl", str(int(osl))])
        if apc is not None:
            request.extend(["--apc", str(float(apc))])
        dataset_ref = dataset or eval_env["datasets"].get("perf_dataset") or ""
        if dataset_ref:
            request.extend(["--dataset", str(dataset_ref)])
    if extra_args:
        request.extend(str(a) for a in extra_args)
    commands = {
        "start": _wrap_command(_from_template(start_tpl, subst), eval_env),
        "request": _wrap_command(request, eval_env),
        "stop": _wrap_command(_from_template(stop_tpl, subst), eval_env) if stop_tpl else [],
        "parse": _wrap_command(_from_template(parse_tpl, subst), eval_env),
    }

    record: dict[str, Any] = {
        "endpoint": url,
        "concurrency": concurrency,
        "label": label,
        "prof_dir": str(prof_out),
        "hostprof_dir": str(hostprof_out),
        "parse_dir": str(parse_out),
        "prof_steps": prof_steps,
        "warmup_runs": warmup_runs,
        "commands": commands,
        "command": commands["request"],
        "dry_run": dry_run,
        "parse_ok": None,
        "warnings": [],
    }
    if dry_run:
        return record

    warnings: list[str] = []
    errors: list[str] = []

    def run_step(name: str, log_name: str = "") -> subprocess.CompletedProcess[str]:
        """跑序列里的一条命令，落日志并记下退出码。
        用 runner 执行后把 stdout/stderr 写成带步骤前缀的日志，request 步同时记总 returncode。

        Run one command of the sequence and keep its logs and exit code."""
        completed = runner(commands[name], exp_root, extra_env, timeout)
        stem = f"{log_name}." if log_name else ""
        (prof_out / f"{stem}stdout.log").write_text(completed.stdout or "", encoding="utf-8")
        (prof_out / f"{stem}stderr.log").write_text(completed.stderr or "", encoding="utf-8")
        record[f"{name}_returncode"] = completed.returncode
        if name == "request":
            record["returncode"] = completed.returncode
        return completed

    warnings += warmup_failures(
        tag,
        run_warmups(
            warmup_runs,
            prefix=tag,
            endpoint=url,
            concurrency=concurrency,
            exp_dir=exp_root,
            eval_env=eval_env,
            isl=isl,
            osl=osl,
            apc=apc,
            dataset=dataset,
            runner=runner,
        ),
    )
    if osl is not None and osl < prof_steps - 1:
        # One request at a time is 1 prefill + `osl` decode steps; a longer window runs into
        # the next request's prefill instead of staying on decode.
        warnings.append(f"osl={osl} 小于窗口里的 decode 步数 {prof_steps - 1}，单并发的 prof 会跨到下一个请求的 prefill")
    started = run_step("start", "start")
    if started.returncode != 0:
        errors.append(f"profiling 没开起来：{_failure_detail(started)}")
    else:
        sent = run_step("request")
        if sent.returncode != 0:
            errors.append(f"开着 profiling 的请求没跑成：{_failure_detail(sent)}")
        if commands["stop"]:
            stopped = run_step("stop", "stop")
            if stopped.returncode != 0:
                warnings.append(f"profiling 可能没停掉：{_failure_detail(stopped)}")
        if not errors:
            parsed = run_step("parse", "parse")
            if parsed.returncode != 0:
                errors.append(f"prof 没解析出来：{_failure_detail(parsed)}")
            else:
                absent = missing_artifacts(list(tools.get("prof_artifacts") or []), (prof_out, parse_out))
                record["parse_ok"] = not absent
                if absent:
                    warnings.append("prof 解析后缺产物：" + ", ".join(absent))
    record["warnings"] = warnings
    if errors:
        record["error"] = "; ".join(errors)
    return record


# ----------------------------------------------------------------------
# Final test and per-experiment record (measurement only, no verdict)
# ----------------------------------------------------------------------


def load_record(workdir: str | Path, exp_id: str) -> dict[str, Any]:
    """读某个实验已存的最终测试记录，不存在或格式不对报 EvalError。

    Load the stored final-test record of one experiment."""
    path = eval_record_path(workdir, exp_id)
    if not path.exists():
        raise EvalError(f"eval record not found: {exp_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise EvalError(f"invalid eval record: {path}")
    return data


def _latency_stats(raw: Any) -> Any:
    """把一次测量的延迟压成统计视图：样本列表给 p50 / p99 / 样本数，聚合值原样返回。

    Compact latency statistics of one run: percentiles of the sample list, or the aggregate as is."""
    if isinstance(raw, list):
        return {"p50": percentile(raw, "p50"), "p99": percentile(raw, "p99"), "n": len(raw)} if raw else None
    return raw


def record_view(record: dict[str, Any]) -> dict[str, Any]:
    """把最终测试记录压成回执大小的视图：只给每个 run 的统计，不带原始样本。
    逐并发点逐 run 取出并发、退出码、是否成功、qps_per_card 与延迟统计，再带上记录级字段与精度摘要。

    Reply-sized view of a final-test record: per-run statistics only, no raw samples.

    `compare` and the workflow judge from this view; the raw samples stay in the
    record file, which only `eval` reads.
    """
    points = []
    for point in record.get("points") or []:
        runs = []
        for run in point.get("runs") or []:
            measured = run.get("measured") or {}
            runs.append(
                {
                    "run_tag": run.get("run_tag"),
                    "returncode": run.get("returncode"),
                    "ok": bool(run.get("ok")),
                    "qps_per_card": measured.get("qps_per_card"),
                    "ttft_ms": _latency_stats(measured.get("ttft_ms")),
                    "tpot_ms": _latency_stats(measured.get("tpot_ms")),
                }
            )
        points.append(
            {"concurrency": point.get("concurrency"), "runs": runs, "qps_per_card": dict(point.get("qps_per_card") or {})}
        )
    accuracy = record.get("accuracy")
    return {
        "exp_id": record.get("exp_id"),
        "created_at": record.get("created_at"),
        "endpoint": record.get("endpoint"),
        "device_count": record.get("device_count"),
        "scenario": record.get("scenario"),
        "concurrencies": record.get("concurrencies"),
        "measured_runs": record.get("measured_runs"),
        "warmup_runs": record.get("warmup_runs"),
        "warmup_failures": record.get("warmup_failures") or [],
        "exp_dir": record.get("exp_dir"),
        "complete": record.get("complete"),
        "problems": record.get("problems") or [],
        "points": points,
        "accuracy": (
            {"datasets": accuracy.get("datasets"), "score": accuracy.get("score")} if isinstance(accuracy, dict) else None
        ),
        "record_file": record.get("record_file"),
    }


def run_final(
    *,
    workdir: str | Path,
    exp_id: str,
    endpoint: str,
    exp_dir: str | Path,
    eval_env: dict[str, Any],
    device_count: int | None = None,
    concurrencies: list[int] | None = None,
    isl: int | None = None,
    osl: int | None = None,
    apc: float | None = None,
    dataset: str | None = None,
    accuracy_datasets: list[str] | None = None,
    measured_runs: int | None = None,
    warmup_runs: int | None = None,
    retry_failed_runs: int | None = None,
    dry_run: bool = False,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """跑一个实验的最终测试并存成 `<workdir>/eval_records/<exp_id>.json`。
    每个并发点先跑若干次预热（至少一次）再跑若干次正式测量，逐 run 判定是否取到指标、失败的记进 problems，按点汇总 qps_per_card 的 spread，可选再跑精度，最后落盘整份记录。

    Run the final test of one experiment and store it as `<workdir>/eval_records/<exp_id>.json`.

    Every concurrency point gets `warmup_runs` discarded runs (at least one: nothing is
    measured cold) followed by `measured_runs` measured runs. Raw per-request samples stay
    in the record file; replies carry `record_summary` only. No SLO or improvement verdict
    is produced here.
    """
    defaults = eval_env.get("defaults") or {}
    runs_total = int(measured_runs or defaults.get("final_measured_runs") or 3)
    warmups = int(defaults.get("final_warmup_runs", 1) if warmup_runs is None else warmup_runs)
    # 单轮跑空（aiperf 偶发整轮无产物 / in-flight 不返回）在本机是常见故障，默认原地重跑一次，
    # 让记录自愈；重跑用新 run_tag，避免 eval_bridge 命中上一轮的远端目录。
    retry_failed_runs = int(
        defaults.get("final_retry_failed_runs", 1) if retry_failed_runs is None else retry_failed_runs
    )
    if retry_failed_runs < 0:
        retry_failed_runs = 0
    if runs_total < 1:
        raise EvalError("measured_runs must be >= 1")
    if warmups < 1:
        raise EvalError("warmup_runs must be >= 1: nothing is measured cold")
    if not concurrencies:
        raise EvalError("concurrencies must be a non-empty list")

    exp_root = ensure_experiment_layout(exp_dir)
    url = _endpoint_url(endpoint)
    points: list[dict[str, Any]] = []
    problems: list[str] = []
    warmup_gaps: list[str] = []
    retried = 0
    for raw_concurrency in concurrencies:
        concurrency = int(raw_concurrency)
        common = {
            "endpoint": url,
            "concurrency": concurrency,
            "exp_dir": exp_root,
            "eval_env": eval_env,
            "isl": isl,
            "osl": osl,
            "apc": apc,
            "dataset": dataset,
            "device_count": device_count,
            "dry_run": dry_run,
            "runner": runner,
        }
        warmup_gaps += warmup_failures(f"c{concurrency}", run_warmups(warmups, prefix=f"final_c{concurrency}", **common))
        runs: list[dict[str, Any]] = []
        for index in range(1, runs_total + 1):
            tag = f"final_c{concurrency}_run{index}"
            attempt = 0
            while True:
                # 重跑用新 tag：eval_bridge 的远端目录按 output-dir 绝对路径哈希，新 tag 才会真跑。
                run_tag = tag if attempt == 0 else f"{tag}_retry{attempt}"
                result = run_perf(**common, run_tag=run_tag)
                measured = result.get("measured")
                ok = bool(measured) and measured.get("extracted") is True and result.get("returncode", 0) == 0
                if ok or attempt >= retry_failed_runs:
                    break
                attempt += 1
                retried += 1
            if not ok:
                detail = result.get("error") or (measured or {}).get("extract_error") or "metrics not extracted"
                problems.append(f"c{concurrency}/{run_tag}: {detail}")
            runs.append(
                {
                    "run_tag": run_tag,
                    "attempts": attempt + 1,
                    "returncode": result.get("returncode"),
                    "ok": ok,
                    "measured_file": result.get("measured_file"),
                    "measured": measured,
                }
            )
        values = [
            float(run["measured"]["qps_per_card"])
            for run in runs
            if run["ok"] and (run["measured"] or {}).get("qps_per_card") is not None
        ]
        points.append({"concurrency": concurrency, "runs": runs, "qps_per_card": spread(values)})

    accuracy: dict[str, Any] | None = None
    if accuracy_datasets:
        accuracy = run_accuracy(
            endpoint=url,
            datasets=list(accuracy_datasets),
            exp_dir=exp_root,
            eval_env=eval_env,
            dry_run=dry_run,
            runner=runner,
        )
        if accuracy.get("score") is None:
            problems.append(f"accuracy: {accuracy.get('error') or 'no score returned'}")

    record = {
        "schema_version": 1,
        "exp_id": exp_id,
        "created_at": utc_now(),
        "endpoint": url,
        "device_count": device_count,
        "scenario": {"isl": isl, "osl": osl, "apc": apc, "dataset": dataset},
        "concurrencies": [int(item) for item in concurrencies],
        "measured_runs": runs_total,
        "warmup_runs": warmups,
        "retried_runs": retried,
        "warmup_failures": warmup_gaps,
        "exp_dir": str(exp_root),
        "points": points,
        "accuracy": accuracy,
        "problems": problems,
        "complete": not problems,
    }
    record["record_file"] = str(
        atomic_write(eval_record_path(workdir, exp_id), json.dumps(record, ensure_ascii=False, indent=2))
    )
    return record


# ----------------------------------------------------------------------
# Standard msg-core handler entrypoint (`rsi.flow.eval:handle`)
# ----------------------------------------------------------------------


def _require_str(payload: dict[str, Any], key: str) -> str:
    """读取 payload 里的必填非空字符串，缺失或为空抛 PermanentMessageError。"""
    return require_non_empty(payload, key, error=PermanentMessageError)


def _parse_datasets(raw: Any) -> list[str]:
    """把数据集参数归一成字符串列表：列表逐项 strip，字符串按逗号切分。"""
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return [part.strip() for part in raw.split(",") if part.strip()]
    return []


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    """eval 邮箱的标准消息入口：按 message_type 分发到环境存取、perf、accuracy、prof、final、record_get。
    先取 workdir，逐类消息做参数校验与执行，执行失败包成 ModuleFailure，成功则用 reply_envelope 组装回执并把降级情况放进 warnings。

    Standard msg handler for the `eval` mailbox (`handlers.json` -> `rsi.flow.eval:handle`).

    Accepted message_types:
      - `eval.env_save`: validate and persist `<workdir>/eval_env.yaml`
      - `eval.env_get`:  check whether `<workdir>/eval_env.yaml` exists and return it
      - `eval.perf`:     warm up, then run `aiperf` for caller-specified concurrency & scenario parameters
      - `eval.accuracy`: run `evalscope` for caller-specified datasets
      - `eval.prof`:     warm up, profiling on, requests, profiling off, parse, check the artifacts
                         — for caller-specified concurrency & scenario parameters
      - `eval.final`:    final test (warm-up + N measured runs per point), stored by `exp_id`
      - `eval.record_get`: return the view (per-run statistics) of an experiment's stored record
    """
    payload = message.payload
    msg_type = message.message_type
    workdir = Path(_require_str(payload, "workdir"))

    if msg_type == "eval.env_save":
        raw_env = payload.get("eval_env")
        if not isinstance(raw_env, dict):
            raise PermanentMessageError("eval.env_save requires payload.eval_env object")
        try:
            saved_path = save_eval_env(raw_env, workdir)
            loaded = load_eval_env(saved_path)
        except (ValueError, OSError) as error:
            raise ModuleFailure(f"eval_env could not be saved: {error}") from error
        reply = reply_envelope(
            message,
            actor="eval",
            reply_type="eval.env_saved",
            payload={"workdir": str(workdir), "eval_env_file": str(saved_path), "eval_env": loaded},
        )
        return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])

    if msg_type == "eval.env_get":
        env_file = eval_env_path(workdir)
        if env_file.exists():
            try:
                loaded = load_eval_env(env_file)
                reply_payload: dict[str, Any] = {
                    "initialized": True,
                    "eval_env_file": str(env_file),
                    "eval_env": loaded,
                }
            except ValueError as error:
                reply_payload = {
                    "initialized": False,
                    "eval_env_file": str(env_file),
                    "error": str(error),
                    "eval_env_template": DEFAULT_EVAL_ENV,
                }
        else:
            reply_payload = {
                "initialized": False,
                "eval_env_file": str(env_file),
                "eval_env_template": DEFAULT_EVAL_ENV,
            }
        reply = reply_envelope(message, actor="eval", reply_type="eval.env_info", payload=reply_payload)
        return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])

    if msg_type == "eval.record_get":
        exp_id = _require_str(payload, "exp_id")
        try:
            view = record_view(load_record(workdir, exp_id))
        except (ValueError, EvalError, OSError) as error:
            raise ModuleFailure(f"final-test record unavailable: {error}") from error
        reply = reply_envelope(message, actor="eval", reply_type="eval.record", payload=view)
        return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])

    if msg_type == "eval.final":
        exp_id = _require_str(payload, "exp_id")
        endpoint = _require_str(payload, "endpoint")
        exp_dir = _require_str(payload, "exp_dir")
        concurrencies = payload.get("concurrencies")
        scenario = {
            "isl": payload.get("isl"),
            "osl": payload.get("osl"),
            "apc": payload.get("apc"),
            "dataset": payload.get("dataset"),
        }
        accuracy_datasets = _parse_datasets(payload.get("accuracy_datasets"))
        sweep_from = str(payload.get("sweep_from") or "").strip()
        if sweep_from:
            # Replay the sweep of an existing record so both sides measure the same thing.
            try:
                source = load_record(workdir, sweep_from)
            except (ValueError, EvalError, OSError) as error:
                raise ModuleFailure(f"sweep_from record unavailable: {error}") from error
            if not concurrencies:
                concurrencies = source.get("concurrencies")
            for key in ("isl", "osl", "apc", "dataset"):
                if scenario[key] is None:
                    scenario[key] = (source.get("scenario") or {}).get(key)
            if not accuracy_datasets:
                accuracy_datasets = _parse_datasets((source.get("accuracy") or {}).get("datasets"))
        try:
            record = run_final(
                workdir=workdir,
                exp_id=exp_id,
                endpoint=endpoint,
                exp_dir=exp_dir,
                eval_env=load_eval_env(workdir),
                device_count=int(payload["device_count"]) if payload.get("device_count") else None,
                concurrencies=[int(item) for item in concurrencies] if concurrencies else None,
                accuracy_datasets=accuracy_datasets or None,
                measured_runs=int(payload["measured_runs"]) if payload.get("measured_runs") else None,
                warmup_runs=int(payload["warmup_runs"]) if payload.get("warmup_runs") is not None else None,
                dry_run=bool(payload.get("dry_run", False)),
                **scenario,
            )
        except (ValueError, EvalError, OSError, TypeError) as error:
            raise ModuleFailure(f"final test failed: {error}") from error
        view = record_view(record)
        # A record with holes in it must not look like a clean one: say what is missing.
        warnings = [f"最终测试未完成：{item}" for item in (record.get("problems") or [])]
        warnings += list(view.get("warmup_failures") or [])
        reply = reply_envelope(
            message,
            actor="eval",
            reply_type="eval.result",
            payload={"operation": "final", **view, **({"warnings": warnings} if warnings else {})},
        )
        return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])

    if msg_type not in {"eval.perf", "eval.accuracy", "eval.prof"}:
        raise PermanentMessageError(f"unsupported eval message_type: {msg_type}")

    endpoint = _require_str(payload, "endpoint")
    exp_dir = _require_str(payload, "exp_dir")
    dry_run = bool(payload.get("dry_run", False))
    extra_args = payload.get("extra_args") if isinstance(payload.get("extra_args"), list) else None

    try:
        eval_env = load_eval_env(workdir)
    except (OSError, ValueError) as error:
        raise ModuleFailure(f"eval_env.yaml not ready under {workdir}: {error}") from error

    warmup_notes: list[str] = []
    try:
        if msg_type == "eval.perf":
            if "concurrency" in payload:
                concs = [int(payload["concurrency"])]
            elif isinstance(payload.get("concurrencies"), list) and payload["concurrencies"]:
                concs = [int(c) for c in payload["concurrencies"]]
            else:
                raise PermanentMessageError("eval.perf requires payload.concurrency (int) or payload.concurrencies (list[int])")
            isl = int(payload["isl"]) if payload.get("isl") is not None else None
            osl = int(payload["osl"]) if payload.get("osl") is not None else None
            apc = float(payload["apc"]) if payload.get("apc") is not None else None
            device_count = int(payload["device_count"]) if payload.get("device_count") else None
            warmups = _warmup_count(payload.get("warmup_runs"), eval_env, "warmup_runs")
            results = []
            for conc in concs:
                common = {
                    "endpoint": endpoint,
                    "concurrency": conc,
                    "exp_dir": exp_dir,
                    "eval_env": eval_env,
                    "isl": isl,
                    "osl": osl,
                    "apc": apc,
                    "dataset": payload.get("dataset"),
                    "extra_args": extra_args,
                    "device_count": device_count,
                    "dry_run": dry_run,
                }
                warmup_notes += warmup_failures(f"c{conc}", run_warmups(warmups, prefix=f"c{conc}", **common))
                results.append(run_perf(**common))
            reply_payload = {
                "operation": "perf",
                "exp_dir": exp_dir,
                "endpoint": _endpoint_url(endpoint),
                "device_count": device_count,
                "results": results,
            }
        elif msg_type == "eval.accuracy":
            datasets = _parse_datasets(payload.get("datasets") or payload.get("dataset") or eval_env["datasets"].get("accuracy_dataset"))
            if not datasets:
                raise PermanentMessageError("eval.accuracy requires non-empty payload.datasets")
            res = run_accuracy(
                endpoint=endpoint,
                datasets=datasets,
                exp_dir=exp_dir,
                eval_env=eval_env,
                extra_args=extra_args,
                dry_run=dry_run,
            )
            reply_payload = {"operation": "accuracy", "exp_dir": exp_dir, **res}
        else:
            if "concurrency" not in payload:
                raise PermanentMessageError("eval.prof requires payload.concurrency (positive int)")
            concurrency = int(payload["concurrency"])
            isl = int(payload["isl"]) if payload.get("isl") is not None else None
            osl = int(payload["osl"]) if payload.get("osl") is not None else None
            apc = float(payload["apc"]) if payload.get("apc") is not None else None
            plan = prof_step_plan(
                workdir=workdir,
                exp_dir=exp_dir,
                concurrency=concurrency,
                window_ms=float(eval_env["defaults"].get("prof_window_ms") or 2000),
                fallback=int(eval_env["defaults"].get("prof_steps") or 21),
                prof_steps=payload.get("prof_steps"),
                ttft_ms=payload.get("ttft_ms"),
                tpot_ms=payload.get("tpot_ms"),
            )
            res = collect_prof(
                endpoint=endpoint,
                concurrency=concurrency,
                exp_dir=exp_dir,
                eval_env=eval_env,
                prof_steps=plan["prof_steps"],
                label=str(payload.get("label") or ""),
                isl=isl,
                osl=osl,
                apc=apc,
                warmup_runs=_warmup_count(payload.get("warmup_runs"), eval_env, "warmup_runs"),
                extra_args=extra_args,
                dry_run=dry_run,
            )
            # What the estimate was based on travels with the profile, so nobody has to re-derive it.
            reply_payload = {"operation": "prof", "exp_dir": exp_dir, **plan, **res}
            reply_payload["warnings"] = [*plan["warnings"], *(res.get("warnings") or [])]
    except (ValueError, EvalError, OSError, TypeError) as error:
        raise ModuleFailure(f"{msg_type} failed: {error}") from error

    # Degraded results (a run that produced no metrics, an accuracy run without a score)
    # are reported instead of being passed off as a clean answer.
    warnings: list[str] = list(warmup_notes)
    if msg_type == "eval.perf":
        for item in reply_payload.get("results") or []:
            measured = (item or {}).get("measured") or {}
            if measured.get("extracted") is not True:
                warnings.append(
                    f"c{item.get('concurrency')} 没取到指标：{measured.get('extract_error') or item.get('error') or 'metrics not extracted'}"
                )
    elif msg_type == "eval.accuracy" and reply_payload.get("score") is None:
        warnings.append(f"精度测试没有分数：{reply_payload.get('error') or 'no score returned'}")
    elif msg_type == "eval.prof":
        warnings = list(reply_payload.pop("warnings", None) or [])
    if warnings:
        reply_payload = {**reply_payload, "warnings": warnings}

    reply = reply_envelope(message, actor="eval", reply_type="eval.result", payload=reply_payload)
    return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])
