"""Local inner-loop evaluation execution and Wire Protocol v1 report assembly."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_EVEN
import inspect
import ipaddress
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import uuid

from .models import (
    DETERMINISTIC_ENGINE_VERSION,
    MAX_EXACT_NUMERIC,
    MAX_INT32,
    SDK_VERSION,
    STATUS_RANK,
    UNIT_6,
    DatasetSource,
    EvalCase,
    EvalSuiteResult,
    TaskOutput,
    nearest_rank_percentile,
    nonneg_int,
    normalize_tool_calls,
    resolve_local_cases,
    sha256_canonical,
    six_decimal,
    to_finite_decimal,
)
from .scorers import ScorerOutcome, ScorerSpec, default_scorers, scorer as make_scorer


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    clean = host.strip().lower().strip("[]")
    if clean == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def http_task(
    url: str,
    *,
    timeout: float = 30.0,
    headers: Mapping[str, str] | None = None,
    allow_remote: bool = False,
) -> Callable[[Any], TaskOutput]:
    """Create a task adapter calling a local HTTP JSON SUT endpoint (`127.0.0.1` enforced by default)."""
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("http_task url must be a valid http:// or https:// URL")
    if not allow_remote and not is_loopback_host(parsed.hostname):
        raise ValueError(
            "http_task restricts SUT URLs to loopback (127.0.0.1 / localhost / ::1) by default; pass allow_remote=True to opt in"
        )
    base_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        base_headers.update({str(k): str(v) for k, v in headers.items()})

    def _invoke(case_input: Any) -> TaskOutput:
        body = json.dumps({"input": case_input}, ensure_ascii=False).encode("utf-8")
        req = Request(url.strip(), data=body, headers=base_headers, method="POST")  # noqa: S310
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310
            doc = json.loads(resp.read().decode("utf-8"))
        if not isinstance(doc, Mapping):
            return TaskOutput(output=doc)
        usage = doc.get("usage") if isinstance(doc.get("usage"), Mapping) else {}
        return TaskOutput(
            output=doc.get("output", doc.get("actual_output", doc)),
            tools=doc.get("tools", doc.get("tool_calls")),
            contexts=doc.get("contexts", doc.get("retrieved_contexts")),
            prompt_tokens=doc.get("prompt_tokens", usage.get("prompt_tokens")),
            completion_tokens=doc.get("completion_tokens", usage.get("completion_tokens")),
            total_tokens=doc.get("total_tokens", usage.get("total_tokens")),
            cost_usd=doc.get("cost_usd"),
            external_trace_id=doc.get("trace_id", doc.get("external_trace_id")),
        )

    return _invoke


@dataclass
class Eval:
    name: str
    data: Iterable[EvalCase | Mapping[str, Any]] | DatasetSource | str | Path | Callable[[], Any]
    task: Callable[..., Any]
    scorers: Sequence[ScorerSpec | Callable[..., Any]] | None = None
    project: str | None = None
    prompt_version: str | None = None
    trials: int = 1
    max_concurrency: int = 4
    metadata: dict[str, Any] = field(default_factory=dict)


def _normalize_scorers(
    raw_scorers: Sequence[ScorerSpec | Callable[..., Any]] | None,
) -> list[ScorerSpec]:
    if raw_scorers is None:
        return default_scorers()
    out: list[ScorerSpec] = []
    for item in raw_scorers:
        if isinstance(item, ScorerSpec):
            out.append(item)
        elif callable(item):
            out.append(make_scorer(item))
        else:
            raise TypeError(f"Unsupported scorer item: {type(item).__name__}")
    return out


async def _invoke_task(task_fn: Callable[..., Any], case: EvalCase) -> dict[str, Any]:
    sig = inspect.signature(task_fn)
    params = list(sig.parameters.values())
    accepts_two = len(params) >= 2 or any(
        p.kind == inspect.Parameter.VAR_POSITIONAL for p in params
    )
    t0 = time.perf_counter()
    try:
        args = (case.input, case) if accepts_two else (case.input,)
        raw = task_fn(*args)
        if inspect.isawaitable(raw):
            raw = await raw
    except Exception as exc:
        elapsed = Decimal(str(max(0.0, (time.perf_counter() - t0) * 1000.0)))
        return {
            "error": f"TASK_EXCEPTION:{type(exc).__name__}",
            "latency_ms": elapsed,
        }
    elapsed = Decimal(str(max(0.0, (time.perf_counter() - t0) * 1000.0)))
    if isinstance(raw, TaskOutput):
        tools = normalize_tool_calls(raw.tools)
        p_tok = nonneg_int(raw.prompt_tokens)
        c_tok = nonneg_int(raw.completion_tokens)
        t_tok = nonneg_int(raw.total_tokens)
        if t_tok is None and p_tok is not None and c_tok is not None:
            t_tok = p_tok + c_tok if (p_tok + c_tok) <= MAX_INT32 else None
        lat = to_finite_decimal(raw.latency_ms)
        return {
            "actual_output": raw.output,
            "actual_tools": tools,
            "retrieved_contexts": list(raw.contexts) if raw.contexts is not None else None,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
            "cost_usd": to_finite_decimal(raw.cost_usd),
            "latency_ms": lat if lat is not None else elapsed,
            "external_trace_id": raw.external_trace_id,
        }
    return {
        "actual_output": raw,
        "actual_tools": None,
        "retrieved_contexts": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "latency_ms": elapsed,
        "external_trace_id": None,
    }


async def _score_single_case(
    case: EvalCase,
    obs: Mapping[str, Any],
    scorers: Sequence[ScorerSpec],
) -> tuple[str, dict[str, str | None], str | None, dict[str, Any] | None]:
    if obs.get("error"):
        return "ERROR", {}, str(obs["error"]), None
    merged_metrics: dict[str, str | None] = {}
    statuses: list[str] = []
    reasons: list[str] = []
    trajectory_meta: dict[str, Any] | None = None

    for spec in scorers:
        res = spec.fn(case, obs)
        if inspect.isawaitable(res):
            res = await res
        assert isinstance(res, ScorerOutcome)
        if res.status == "SKIPPED":
            continue
        statuses.append(res.status)
        if res.failure_reason:
            reasons.append(res.failure_reason)
        if res.trajectory is not None:
            trajectory_meta = res.trajectory
        for m_name, m_val in res.metrics.items():
            if m_name in merged_metrics:
                return (
                    "ERROR",
                    merged_metrics,
                    f"METRIC_OWNERSHIP_CONFLICT:{m_name}",
                    trajectory_meta,
                )
            merged_metrics[m_name] = m_val

    if not statuses and not merged_metrics:
        return "ERROR", {}, "NO_APPLICABLE_ASSERTIONS", None
    final_status = min(statuses, key=lambda s: STATUS_RANK.get(s, 0)) if statuses else "PASS"
    return (
        final_status,
        merged_metrics,
        None if final_status == "PASS" else ("; ".join(reasons) or final_status),
        trajectory_meta,
    )


def _assemble_single_trial_report(
    *,
    suite_name: str,
    cases: Sequence[EvalCase],
    case_outcomes: Sequence[tuple[EvalCase, dict[str, Any], str, dict[str, str | None], str | None, dict[str, Any] | None]],
    scorer_names: Sequence[str],
    pipeline_run_id: str,
    dataset_version_id: str,
    commit_sha: str | None,
    prompt_version: str | None,
    trial_index: int = 1,
) -> dict[str, Any]:
    config_sha = sha256_canonical(
        {
            "provider": "deterministic",
            "sdk": "aof-eval-sdk-python",
            "scorers": sorted(scorer_names),
        }
    )
    has_case_error = any(st == "ERROR" for _, _, st, _, _, _ in case_outcomes)
    engine_block = {
        "provider": "deterministic",
        "version": DETERMINISTIC_ENGINE_VERSION,
        "version_source": "pinned_default",
        "status": "ERROR" if has_case_error else "COMPLETED",
        "config_sha256": config_sha,
        "failure_reason": "DETERMINISTIC_CASE_ERROR" if has_case_error else None,
    }
    eval_config_hash = sha256_canonical(
        {
            "engines": [
                {
                    "provider": "deterministic",
                    "version": DETERMINISTIC_ENGINE_VERSION,
                    "config_sha256": config_sha,
                }
            ]
        }
    )

    wire_cases: list[dict[str, Any]] = []
    metric_buckets: dict[str, list[Decimal]] = {}
    all_metric_names: set[str] = set()
    latencies: list[Decimal] = []
    p_tokens: list[int] = []
    c_tokens: list[int] = []
    costs: list[Decimal] = []

    for case, obs, status, scores, reason, trajectory in case_outcomes:
        for m_name, m_val in scores.items():
            all_metric_names.add(m_name)
            if m_val is not None:
                metric_buckets.setdefault(m_name, []).append(Decimal(m_val))
        lat_dec = obs.get("latency_ms")
        if isinstance(lat_dec, Decimal):
            latencies.append(lat_dec)
        if obs.get("prompt_tokens") is not None:
            p_tokens.append(int(obs["prompt_tokens"]))
        if obs.get("completion_tokens") is not None:
            c_tokens.append(int(obs["completion_tokens"]))
        if isinstance(obs.get("cost_usd"), Decimal):
            costs.append(obs["cost_usd"])

        eng_res = {
            "deterministic": {
                "status": status,
                "metrics": scores,
                "failure_reason": reason if status != "PASS" else None,
            }
        }
        evidence_doc: dict[str, Any] = {"engines": eng_res}
        if "actual_output" in obs and not obs.get("error"):
            evidence_doc["aof_actual_output"] = obs["actual_output"]
        if trajectory is not None:
            evidence_doc["trajectory"] = trajectory
        if any(
            obs.get(k) is not None
            for k in ("prompt_tokens", "completion_tokens", "total_tokens", "cost_usd", "latency_ms")
        ):
            evidence_doc["telemetry"] = {
                "prompt_tokens": obs.get("prompt_tokens"),
                "completion_tokens": obs.get("completion_tokens"),
                "total_tokens": obs.get("total_tokens"),
                "cost_usd": six_decimal(obs.get("cost_usd")),
                "latency_ms": six_decimal(lat_dec),
            }
        wire_cases.append(
            {
                "case_key": case.case_key,
                "input_hash": sha256_canonical(case.input),
                "status": status,
                "actual_output_artifact_id": None,
                "metric_scores_json": scores,
                "actual_tools_json": obs.get("actual_tools"),
                "latency_ms": six_decimal(lat_dec),
                "tokens": obs.get("total_tokens"),
                "cost_usd": six_decimal(obs.get("cost_usd")),
                "failure_reason": reason if status != "PASS" else None,
                "evidence_json": evidence_doc,
                "engine_results": eng_res,
                "external_trace_id": obs.get("external_trace_id"),
            }
        )

    n = len(cases)
    run_status = "ERROR" if has_case_error else "COMPLETED"
    run_metrics = {
        m: (
            six_decimal(sum(metric_buckets[m], Decimal("0")) / Decimal(len(metric_buckets[m])))
            if metric_buckets.get(m)
            else None
        )
        for m in sorted(all_metric_names)
    }
    sum_p = sum(p_tokens) if (n > 0 and len(p_tokens) == n) else None
    sum_c = sum(c_tokens) if (n > 0 and len(c_tokens) == n) else None
    if sum_p is not None and sum_p > MAX_INT32:
        sum_p = None
    if sum_c is not None and sum_c > MAX_INT32:
        sum_c = None
    sum_cost = (
        sum(costs, Decimal("0")).quantize(UNIT_6, rounding=ROUND_HALF_EVEN)
        if (n > 0 and len(costs) == n)
        else None
    )
    if sum_cost is not None and sum_cost > MAX_EXACT_NUMERIC:
        sum_cost = None
    has_lat = n > 0 and len(latencies) == n

    run_doc = {
        "pipeline_run_id": pipeline_run_id,
        "commit_sha": commit_sha,
        "dataset_version_id": dataset_version_id,
        "prompt_version": prompt_version,
        "evaluator_type": "deterministic",
        "evaluator_version": DETERMINISTIC_ENGINE_VERSION,
        "eval_config_hash": eval_config_hash,
        "model_config_json": None,
        "env_fingerprint_json": {
            "aof_engines": [engine_block],
            "aof_local_sdk": {
                "language": "python",
                "sdk_version": SDK_VERSION,
                "suite_name": suite_name,
            },
        },
        "engines": [engine_block],
        "engine_versions": {"deterministic": DETERMINISTIC_ENGINE_VERSION},
        "trial_index": trial_index,
        "total_trials": 1,
        "metrics_json": run_metrics if run_status == "COMPLETED" else None,
        "p50_latency_ms": nearest_rank_percentile(latencies, 50) if has_lat else None,
        "p95_latency_ms": nearest_rank_percentile(latencies, 95) if has_lat else None,
        "prompt_tokens": sum_p,
        "completion_tokens": sum_c,
        "estimated_cost_usd": six_decimal(sum_cost),
        "status": run_status,
        "failure_reason": "One or more Eval Cases errored" if has_case_error else None,
    }
    return {"schema_version": 1, "run": run_doc, "cases": wire_cases}


def _merge_multitrial_reports(
    trial_reports: list[dict[str, Any]], *, max_concurrency: int
) -> dict[str, Any]:
    total_trials = len(trial_reports)
    if total_trials == 1:
        return trial_reports[0]
    base_run = dict(trial_reports[0]["run"])
    ordered_keys = [str(c["case_key"]) for c in trial_reports[0]["cases"]]
    by_key: dict[str, list[dict[str, Any]]] = {k: [] for k in ordered_keys}
    for rep in trial_reports:
        for row in rep["cases"]:
            by_key[str(row["case_key"])].append(row)

    merged_cases: list[dict[str, Any]] = []
    run_buckets: dict[str, list[Decimal]] = {}
    all_latencies: list[Decimal] = []

    for key in ordered_keys:
        samples = by_key[key]
        aof_trials: list[dict[str, Any]] = []
        statuses: set[str] = set()
        metric_names: set[str] = set()
        reasons: list[str] = []

        for idx, sample in enumerate(samples, 1):
            st = str(sample["status"])
            rsn = sample.get("failure_reason") or (f"TRIAL_{idx}_{st}" if st != "PASS" else None)
            statuses.add(st)
            if rsn:
                reasons.append(f"t{idx}:{rsn}")
            m_scores = dict(sample.get("metric_scores_json") or {})
            metric_names.update(m_scores.keys())
            ev = sample.get("evidence_json") or {}
            t_entry: dict[str, Any] = {
                "trial_index": idx,
                "status": st,
                "metric_scores_json": m_scores,
                "failure_reason": rsn,
            }
            if "aof_actual_output" in ev:
                t_entry["actual_output"] = ev["aof_actual_output"]
            aof_trials.append(t_entry)
            lat = to_finite_decimal(sample.get("latency_ms"))
            if lat is not None:
                all_latencies.append(lat)

        c_status = "ERROR" if "ERROR" in statuses else ("PASS" if statuses == {"PASS"} else "FAIL")
        c_scores: dict[str, str | None] = {}
        for m in sorted(metric_names):
            vals = [to_finite_decimal(t["metric_scores_json"].get(m)) for t in aof_trials]
            if any(v is None for v in vals):
                c_scores[m] = None
            else:
                mean_d = sum((v for v in vals if v is not None), Decimal("0")) / Decimal(total_trials)
                c_scores[m] = six_decimal(mean_d)
                run_buckets.setdefault(m, []).append(mean_d)

        last = samples[-1]
        eng_merged = {
            "deterministic": {
                "status": c_status,
                "metrics": c_scores,
                "failure_reason": "; ".join(reasons) or None if c_status != "PASS" else None,
            }
        }
        ev_doc = dict(last.get("evidence_json") or {})
        ev_doc["aof_trials"] = aof_trials
        ev_doc["engines"] = eng_merged

        lats = [to_finite_decimal(s.get("latency_ms")) for s in samples]
        toks = [nonneg_int(s.get("tokens")) for s in samples]
        csts = [to_finite_decimal(s.get("cost_usd")) for s in samples]
        c_lat = (
            six_decimal(sum((v for v in lats if v is not None), Decimal("0")) / Decimal(total_trials))
            if all(v is not None for v in lats)
            else None
        )
        c_tok = sum(v for v in toks if v is not None) if all(v is not None for v in toks) else None
        c_cost = (
            six_decimal(sum((v for v in csts if v is not None), Decimal("0")))
            if all(v is not None for v in csts)
            else None
        )
        merged_cases.append(
            {
                **last,
                "status": c_status,
                "metric_scores_json": c_scores,
                "latency_ms": c_lat,
                "tokens": c_tok if (c_tok is None or c_tok <= MAX_INT32) else None,
                "cost_usd": c_cost,
                "failure_reason": "; ".join(reasons) or None if c_status != "PASS" else None,
                "evidence_json": ev_doc,
                "engine_results": eng_merged,
            }
        )

    any_err = any(r["run"]["status"] == "ERROR" for r in trial_reports) or any(
        c["status"] == "ERROR" for c in merged_cases
    )
    run_status = "ERROR" if any_err else "COMPLETED"
    p_vals = [nonneg_int(r["run"].get("prompt_tokens")) for r in trial_reports]
    c_vals = [nonneg_int(r["run"].get("completion_tokens")) for r in trial_reports]
    cost_vals = [to_finite_decimal(r["run"].get("estimated_cost_usd")) for r in trial_reports]
    run_p = sum(v for v in p_vals if v is not None) if all(v is not None for v in p_vals) else None
    run_c = sum(v for v in c_vals if v is not None) if all(v is not None for v in c_vals) else None
    run_cost = (
        sum((v for v in cost_vals if v is not None), Decimal("0"))
        if all(v is not None for v in cost_vals)
        else None
    )
    expected_obs = len(ordered_keys) * total_trials
    has_lat = expected_obs > 0 and len(all_latencies) == expected_obs
    env_fp = dict(base_run.get("env_fingerprint_json") or {})
    env_fp["aof_sampling"] = {
        "version": 1,
        "aggregation_policy": "strict-v1",
        "total_trials": total_trials,
        "eval_concurrency": max(1, min(16, int(max_concurrency))),
    }
    base_run.update(
        {
            "env_fingerprint_json": env_fp,
            "trial_index": 1,
            "total_trials": total_trials,
            "metrics_json": (
                {
                    m: six_decimal(sum(vals, Decimal("0")) / Decimal(len(vals)))
                    for m, vals in sorted(run_buckets.items())
                    if vals
                }
                if run_status == "COMPLETED"
                else None
            ),
            "p50_latency_ms": nearest_rank_percentile(all_latencies, 50) if has_lat else None,
            "p95_latency_ms": nearest_rank_percentile(all_latencies, 95) if has_lat else None,
            "prompt_tokens": run_p if (run_p is None or run_p <= MAX_INT32) else None,
            "completion_tokens": run_c if (run_c is None or run_c <= MAX_INT32) else None,
            "estimated_cost_usd": (
                six_decimal(run_cost)
                if (run_cost is not None and run_cost <= MAX_EXACT_NUMERIC)
                else None
            ),
            "status": run_status,
            "failure_reason": "One or more multi-trial Eval Cases errored" if any_err else None,
        }
    )
    return {"schema_version": 1, "run": base_run, "cases": merged_cases}


async def run_eval_async(
    suite: Eval,
    *,
    client: Any = None,
    project: str | None = None,
    trials: int | None = None,
    max_concurrency: int | None = None,
    pipeline_run_id: str | None = None,
    dataset_version_id: str | None = None,
    commit_sha: str | None = None,
) -> EvalSuiteResult:
    eff_trials = int(trials if trials is not None else suite.trials)
    if not 1 <= eff_trials <= 5:
        raise ValueError("trials must be between 1 and 5")
    eff_conc = max(1, min(16, int(max_concurrency if max_concurrency is not None else suite.max_concurrency)))
    eff_project = project or suite.project

    if isinstance(suite.data, DatasetSource) and suite.data.cases is None and suite.data.path is None:
        if client is None:
            raise ValueError("ControlPlaneClient is required to pull a remote DatasetSource")
        cases, resolved_dvid, resolved_tag = client.fetch_dataset_cases(
            project_ref=eff_project,
            dataset_version_id=suite.data.dataset_version_id,
            dataset_ref=suite.data.dataset_ref,
            version_tag=suite.data.version_tag,
        )
    else:
        cases, resolved_dvid, resolved_tag = resolve_local_cases(suite.data)

    if not cases:
        raise ValueError("Evaluation suite must contain at least 1 EvalCase")
    ordered_cases = sorted(cases, key=lambda c: c.case_key)
    if len({c.case_key for c in ordered_cases}) != len(ordered_cases):
        raise ValueError("Duplicate case_key in evaluation suite")

    scorers = _normalize_scorers(suite.scorers)
    scorer_names = [s.name for s in scorers]
    p_id = pipeline_run_id or str(uuid.uuid4())
    d_id = dataset_version_id or resolved_dvid or str(uuid.uuid4())
    sem = asyncio.Semaphore(eff_conc)

    async def _eval_one(case: EvalCase):
        async with sem:
            obs = await _invoke_task(suite.task, case)
            st, scores, rsn, traj = await _score_single_case(case, obs, scorers)
            return (case, obs, st, scores, rsn, traj)

    trial_reports: list[dict[str, Any]] = []
    for t_idx in range(1, eff_trials + 1):
        outcomes = await asyncio.gather(*(_eval_one(c) for c in ordered_cases))
        trial_reports.append(
            _assemble_single_trial_report(
                suite_name=suite.name,
                cases=ordered_cases,
                case_outcomes=outcomes,
                scorer_names=scorer_names,
                pipeline_run_id=p_id,
                dataset_version_id=d_id,
                commit_sha=commit_sha,
                prompt_version=suite.prompt_version,
                trial_index=t_idx,
            )
        )

    final_report = _merge_multitrial_reports(trial_reports, max_concurrency=eff_conc)
    return EvalSuiteResult(
        suite_name=suite.name,
        project=eff_project,
        cases=ordered_cases,
        report=final_report,
        dataset_version_id=resolved_dvid or dataset_version_id,
        version_tag=resolved_tag,
    )


def run_eval(
    suite: Eval,
    *,
    client: Any = None,
    project: str | None = None,
    trials: int | None = None,
    max_concurrency: int | None = None,
    pipeline_run_id: str | None = None,
    dataset_version_id: str | None = None,
    commit_sha: str | None = None,
) -> EvalSuiteResult:
    """Execute an AgentOpsFlow `Eval` suite locally in seconds (sync or async tasks/scorers)."""
    return asyncio.run(
        run_eval_async(
            suite,
            client=client,
            project=project,
            trials=trials,
            max_concurrency=max_concurrency,
            pipeline_run_id=pipeline_run_id,
            dataset_version_id=dataset_version_id,
            commit_sha=commit_sha,
        )
    )
