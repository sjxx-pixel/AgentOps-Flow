"""Wire v1 single-trial composite and multi-trial strict evaluation report assembly."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN
from typing import Any, Mapping

from .common import (
    UNIT,
    _MAX_EXACT_NUMERIC,
    _MAX_INT32,
    _STATUS_RANK,
    _extract_nonneg_decimal,
    _extract_nonneg_int,
    _nearest_rank_percentile,
    _normalize_tool_calls,
    sha256_canonical,
    six_decimal,
)



def compose_composite_report(
    *,
    pipeline_run_id: str,
    dataset_version_id: str,
    commit_sha: str | None,
    cases: list[dict[str, Any]],
    engine_blocks: list[dict[str, Any]],
    per_engine_case_results: dict[str, dict[str, dict[str, Any]]],
    sut_observations: Mapping[str, dict[str, Any]],
    trial_index: int = 1,
    total_trials: int = 1,
) -> dict[str, Any]:
    """Merge sequential engine outputs into ONE canonical Wire v1 composite eval_report.json."""
    if total_trials > 1:
        raise ValueError("total_trials > 1 requires compose_multitrial_report with complete per-trial runs")
    enabled_providers = [b["provider"] for b in engine_blocks]
    engine_versions = {b["provider"]: b["version"] for b in engine_blocks}
    merged_cases: list[dict[str, Any]] = []
    metric_buckets: dict[str, list[Decimal]] = {}
    all_metric_names: set[str] = set()
    conflict_reason: str | None = None
    observed_latencies: list[Decimal] = []
    prompt_token_samples: list[int] = []
    completion_token_samples: list[int] = []
    cost_samples: list[Decimal] = []

    for case in cases:
        key = str(case["case_key"])
        input_hash = sha256_canonical(case["input_json"])
        merged_scores: dict[str, str | None] = {}
        engine_results: dict[str, dict[str, Any]] = {}
        statuses: list[str] = []
        reasons: list[str] = []
        rubric_results: list[dict[str, Any]] | None = None
        rubric_summary: dict[str, Any] | None = None
        trajectory_summary: dict[str, Any] | None = None

        for provider in enabled_providers:
            raw_entry = (per_engine_case_results.get(provider) or {}).get(key)
            if raw_entry is None:
                statuses.append("ERROR")
                reasons.append(f"MISSING_ENGINE_CASE:{provider}")
                engine_results[provider] = {
                    "status": "ERROR",
                    "metrics": {},
                    "failure_reason": f"MISSING_ENGINE_CASE:{provider}",
                }
                continue
            entry = dict(raw_entry)
            if "_rubric_results" in entry:
                rubric_results = entry.pop("_rubric_results")
            if "_rubric_summary" in entry:
                rubric_summary = entry.pop("_rubric_summary")
            if "_trajectory" in entry:
                trajectory_summary = entry.pop("_trajectory")
            engine_results[provider] = entry
            statuses.append(str(entry["status"]))
            if entry.get("failure_reason"):
                reasons.append(f"{provider}:{entry['failure_reason']}")
            for m_name, m_val in (entry.get("metrics") or {}).items():
                if m_name in merged_scores:
                    conflict_reason = f"METRIC_OWNERSHIP_CONFLICT:{m_name}"
                    statuses.append("ERROR")
                    reasons.append(conflict_reason)
                else:
                    merged_scores[m_name] = m_val
                    all_metric_names.add(m_name)
                    if m_val is not None:
                        metric_buckets.setdefault(m_name, []).append(Decimal(m_val))

        case_status = min(statuses, key=lambda s: _STATUS_RANK.get(s, 0)) if statuses else "ERROR"
        if case_status == "PASS":
            reasons = []
        obs = sut_observations.get(key) or {}
        lat_dec = _extract_nonneg_decimal(obs.get("latency_ms"))
        if lat_dec is not None:
            observed_latencies.append(lat_dec)
        p_tok = _extract_nonneg_int(obs.get("prompt_tokens"))
        c_tok = _extract_nonneg_int(obs.get("completion_tokens"))
        t_tok = _extract_nonneg_int(obs.get("total_tokens"))
        cost_dec = _extract_nonneg_decimal(obs.get("cost_usd"))
        if p_tok is not None:
            prompt_token_samples.append(p_tok)
        if c_tok is not None:
            completion_token_samples.append(c_tok)
        if cost_dec is not None:
            cost_samples.append(cost_dec)

        evidence_doc: dict[str, Any] = {"engines": engine_results}
        if "actual_output" in obs and not obs.get("error"):
            evidence_doc["aof_actual_output"] = obs["actual_output"]
        if rubric_results is not None:
            evidence_doc["rubric_results"] = rubric_results
        if rubric_summary is not None:
            evidence_doc["rubric_summary"] = rubric_summary
        if trajectory_summary is not None:
            evidence_doc["trajectory"] = trajectory_summary
        if isinstance(obs.get("turn_transcript"), list) and obs["turn_transcript"]:
            evidence_doc["multiturn"] = {
                "session_id": obs.get("session_id"),
                "turn_count": len(obs["turn_transcript"]),
                "turns": obs["turn_transcript"],
            }
        ttft_dec = _extract_nonneg_decimal(obs.get("ttft_ms"))
        if any(v is not None for v in (p_tok, c_tok, t_tok, cost_dec, lat_dec, ttft_dec)):
            tel_doc: dict[str, Any] = {
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "total_tokens": t_tok,
                "cost_usd": six_decimal(cost_dec),
                "latency_ms": six_decimal(lat_dec),
            }
            if ttft_dec is not None:
                tel_doc["ttft_ms"] = six_decimal(ttft_dec)
            evidence_doc["telemetry"] = tel_doc

        norm_tools, tool_err = _normalize_tool_calls(obs.get("actual_tools"))
        if tool_err:
            norm_tools = None
        merged_cases.append(
            {
                "case_key": key,
                "input_hash": input_hash,
                "status": case_status,
                "actual_output_artifact_id": None,
                "metric_scores_json": merged_scores,
                "actual_tools_json": norm_tools,
                "latency_ms": six_decimal(lat_dec),
                "tokens": t_tok,
                "cost_usd": six_decimal(cost_dec),
                "failure_reason": "; ".join(reasons) or None,
                "evidence_json": evidence_doc,
                "engine_results": engine_results,
                "external_trace_id": obs.get("external_trace_id"),
            }
        )

    run_metrics: dict[str, str | None] = {}
    for m_name in sorted(all_metric_names):
        vals = metric_buckets.get(m_name) or []
        run_metrics[m_name] = (
            six_decimal(sum(vals, Decimal("0")) / Decimal(len(vals)))
            if vals
            else None
        )

    engine_errors = [b for b in engine_blocks if b["status"] == "ERROR"]
    case_errors = [c for c in merged_cases if c["status"] == "ERROR"]
    run_status = "ERROR" if (engine_errors or case_errors or conflict_reason) else "COMPLETED"
    run_failure = (
        conflict_reason
        or (engine_errors[0]["failure_reason"] if engine_errors else None)
        or ("One or more Eval Cases errored" if case_errors else None)
    )
    eval_config_hash = sha256_canonical(
        {
            "engines": [
                {"provider": b["provider"], "version": b["version"], "config_sha256": b["config_sha256"]}
                for b in sorted(engine_blocks, key=lambda x: x["provider"])
            ]
        }
    )

    n_cases = len(cases)
    has_complete_latency = n_cases > 0 and len(observed_latencies) == n_cases
    run_prompt_tokens = (
        sum(prompt_token_samples)
        if n_cases > 0 and len(prompt_token_samples) == n_cases
        else None
    )
    run_completion_tokens = (
        sum(completion_token_samples)
        if n_cases > 0 and len(completion_token_samples) == n_cases
        else None
    )
    if run_prompt_tokens is not None and run_prompt_tokens > _MAX_INT32:
        run_prompt_tokens = None
    if run_completion_tokens is not None and run_completion_tokens > _MAX_INT32:
        run_completion_tokens = None
    run_cost_dec = (
        sum(cost_samples, Decimal("0")).quantize(UNIT, rounding=ROUND_HALF_EVEN)
        if n_cases > 0 and len(cost_samples) == n_cases
        else None
    )
    if run_cost_dec is not None and run_cost_dec > _MAX_EXACT_NUMERIC:
        run_cost_dec = None

    run_doc: dict[str, Any] = {
        "pipeline_run_id": pipeline_run_id,
        "commit_sha": commit_sha,
        "dataset_version_id": dataset_version_id,
        "prompt_version": None,
        "evaluator_type": "+".join(enabled_providers) or "deterministic",
        "evaluator_version": engine_versions.get("deterministic")
        or next(iter(engine_versions.values()), "1.0.0"),
        "eval_config_hash": eval_config_hash,
        "model_config_json": None,
        "env_fingerprint_json": {"aof_engines": engine_blocks},
        "engines": engine_blocks,
        "engine_versions": engine_versions,
        "trial_index": trial_index,
        "total_trials": total_trials,
        "metrics_json": run_metrics if run_status == "COMPLETED" else None,
        "p50_latency_ms": _nearest_rank_percentile(observed_latencies, 50) if has_complete_latency else None,
        "p95_latency_ms": _nearest_rank_percentile(observed_latencies, 95) if has_complete_latency else None,
        "prompt_tokens": run_prompt_tokens,
        "completion_tokens": run_completion_tokens,
        "estimated_cost_usd": six_decimal(run_cost_dec),
        "status": run_status,
        "failure_reason": run_failure,
    }
    return {"schema_version": 1, "run": run_doc, "cases": merged_cases}


def _merge_multitrial_engine_results(
    samples: list[dict[str, Any]], case_scores: Mapping[str, str | None]
) -> dict[str, dict[str, Any]]:
    """Aggregate per-engine case results across trials so metrics align with flat case_scores."""
    providers: list[str] = []
    for sample in samples:
        for provider in (sample.get("engine_results") or {}):
            if provider not in providers:
                providers.append(str(provider))
    merged: dict[str, dict[str, Any]] = {}
    for provider in providers:
        p_statuses: list[str] = []
        p_metric_names: set[str] = set()
        p_findings: list[dict[str, Any]] = []
        p_reasons: list[str] = []
        for idx, sample in enumerate(samples, 1):
            entry = (sample.get("engine_results") or {}).get(provider)
            if not isinstance(entry, Mapping):
                continue
            p_statuses.append(str(entry.get("status") or "ERROR"))
            p_metric_names.update((entry.get("metrics") or {}).keys())
            for f in entry.get("findings") or ():
                if isinstance(f, Mapping) and len(p_findings) < 50:
                    p_findings.append(dict(f))
            if entry.get("failure_reason"):
                p_reasons.append(f"t{idx}:{entry['failure_reason']}")
        p_status = (
            min(p_statuses, key=lambda s: _STATUS_RANK.get(s, 0)) if p_statuses else "ERROR"
        )
        merged[provider] = {
            "status": p_status,
            "metrics": {m_name: case_scores.get(m_name) for m_name in sorted(p_metric_names)},
            "findings": p_findings,
            "failure_reason": "; ".join(p_reasons) or None if p_status != "PASS" else None,
        }
    return merged


def compose_multitrial_report(
    trial_reports: list[dict[str, Any]],
    *,
    eval_concurrency: int = 1,
) -> dict[str, Any]:
    """Combine N single-trial composite reports into one valid Wire v1 multi-trial report (P2-02)."""
    if not trial_reports:
        raise ValueError("trial_reports must be non-empty")
    total_trials = len(trial_reports)
    if total_trials == 1:
        return trial_reports[0]
    if total_trials > 5:
        raise ValueError("total_trials must be between 1 and 5")
    concurrency = max(1, min(16, int(eval_concurrency)))

    base_run = dict(trial_reports[0]["run"])
    cases_by_key_trials: dict[str, list[dict[str, Any]]] = {}
    ordered_keys: list[str] = []
    for rep in trial_reports:
        for case_row in rep["cases"]:
            key = str(case_row["case_key"])
            if key not in cases_by_key_trials:
                ordered_keys.append(key)
                cases_by_key_trials[key] = []
            cases_by_key_trials[key].append(case_row)

    merged_cases: list[dict[str, Any]] = []
    run_metric_buckets: dict[str, list[Decimal]] = {}
    all_latencies: list[Decimal] = []
    expected_obs_count = len(ordered_keys) * total_trials
    for key in ordered_keys:
        samples = cases_by_key_trials[key]
        if len(samples) != total_trials:
            raise ValueError(f"Incomplete trial coverage for case {key}")
        aof_trials: list[dict[str, Any]] = []
        statuses: set[str] = set()
        metric_names: set[str] = set()
        reasons: list[str] = []
        for idx, sample in enumerate(samples, 1):
            t_status = str(sample["status"])
            t_reason = sample.get("failure_reason")
            if t_status != "PASS" and not t_reason:
                t_reason = f"TRIAL_{idx}_{t_status}"
            statuses.add(t_status)
            if t_reason:
                reasons.append(f"t{idx}:{t_reason}")
            t_scores = dict(sample.get("metric_scores_json") or {})
            metric_names.update(t_scores.keys())
            t_ev = sample.get("evidence_json")
            trial_entry: dict[str, Any] = {
                "trial_index": idx,
                "status": t_status,
                "metric_scores_json": t_scores,
                "failure_reason": t_reason,
            }
            if isinstance(t_ev, Mapping) and "aof_actual_output" in t_ev:
                trial_entry["actual_output"] = t_ev["aof_actual_output"]
            aof_trials.append(trial_entry)
            lat = _extract_nonneg_decimal(sample.get("latency_ms"))
            if lat is not None:
                all_latencies.append(lat)

        case_status = (
            "ERROR" if "ERROR" in statuses else ("PASS" if statuses == {"PASS"} else "FAIL")
        )
        case_scores: dict[str, str | None] = {}
        for m_name in sorted(metric_names):
            vals = [
                _extract_nonneg_decimal(t["metric_scores_json"].get(m_name))
                for t in aof_trials
            ]
            if any(v is None for v in vals):
                case_scores[m_name] = None
            else:
                mean_dec = sum((v for v in vals if v is not None), Decimal("0")) / Decimal(len(vals))
                case_scores[m_name] = six_decimal(mean_dec)
                run_metric_buckets.setdefault(m_name, []).append(mean_dec)

        last_sample = samples[-1]
        merged_engine_results = _merge_multitrial_engine_results(samples, case_scores)
        evidence_doc = dict(last_sample.get("evidence_json") or {})
        evidence_doc["aof_trials"] = aof_trials
        if merged_engine_results:
            evidence_doc["engines"] = merged_engine_results
        lat_vals = [_extract_nonneg_decimal(s.get("latency_ms")) for s in samples]
        tok_vals = [_extract_nonneg_int(s.get("tokens")) for s in samples]
        cost_vals = [_extract_nonneg_decimal(s.get("cost_usd")) for s in samples]
        case_lat = (
            six_decimal(sum((v for v in lat_vals if v is not None), Decimal("0")) / Decimal(total_trials))
            if all(v is not None for v in lat_vals)
            else None
        )
        case_tok = (
            sum(v for v in tok_vals if v is not None)
            if all(v is not None for v in tok_vals)
            else None
        )
        if case_tok is not None and case_tok > _MAX_INT32:
            case_tok = None
        case_cost_dec = (
            sum((v for v in cost_vals if v is not None), Decimal("0"))
            if all(v is not None for v in cost_vals)
            else None
        )
        if case_cost_dec is not None and case_cost_dec > _MAX_EXACT_NUMERIC:
            case_cost_dec = None

        merged_cases.append(
            {
                **last_sample,
                "status": case_status,
                "metric_scores_json": case_scores,
                "latency_ms": case_lat,
                "tokens": case_tok,
                "cost_usd": six_decimal(case_cost_dec),
                "failure_reason": "; ".join(reasons) or None if case_status != "PASS" else None,
                "evidence_json": evidence_doc,
                "engine_results": merged_engine_results or last_sample.get("engine_results"),
            }
        )

    any_run_error = any(r["run"]["status"] == "ERROR" for r in trial_reports) or any(
        c["status"] == "ERROR" for c in merged_cases
    )
    run_status = "ERROR" if any_run_error else "COMPLETED"
    run_failure = next(
        (r["run"]["failure_reason"] for r in trial_reports if r["run"].get("failure_reason")),
        "One or more multi-trial Eval Cases errored" if any_run_error else None,
    )
    run_metrics = {
        m: six_decimal(sum(vals, Decimal("0")) / Decimal(len(vals)))
        for m, vals in sorted(run_metric_buckets.items())
        if vals
    }
    p_vals = [_extract_nonneg_int(r["run"].get("prompt_tokens")) for r in trial_reports]
    c_vals = [_extract_nonneg_int(r["run"].get("completion_tokens")) for r in trial_reports]
    cost_run_vals = [_extract_nonneg_decimal(r["run"].get("estimated_cost_usd")) for r in trial_reports]
    run_p = sum(v for v in p_vals if v is not None) if all(v is not None for v in p_vals) else None
    run_c = sum(v for v in c_vals if v is not None) if all(v is not None for v in c_vals) else None
    run_cost = (
        sum((v for v in cost_run_vals if v is not None), Decimal("0"))
        if all(v is not None for v in cost_run_vals)
        else None
    )
    if run_p is not None and run_p > _MAX_INT32:
        run_p = None
    if run_c is not None and run_c > _MAX_INT32:
        run_c = None
    if run_cost is not None and run_cost > _MAX_EXACT_NUMERIC:
        run_cost = None
    has_complete_latency = expected_obs_count > 0 and len(all_latencies) == expected_obs_count

    env_fp = dict(base_run.get("env_fingerprint_json") or {})
    env_fp["aof_sampling"] = {
        "version": 1,
        "aggregation_policy": "strict-v1",
        "total_trials": total_trials,
        "eval_concurrency": concurrency,
    }
    base_run.update(
        {
            "env_fingerprint_json": env_fp,
            "trial_index": 1,
            "total_trials": total_trials,
            "metrics_json": run_metrics if run_status == "COMPLETED" else None,
            "p50_latency_ms": _nearest_rank_percentile(all_latencies, 50) if has_complete_latency else None,
            "p95_latency_ms": _nearest_rank_percentile(all_latencies, 95) if has_complete_latency else None,
            "prompt_tokens": run_p,
            "completion_tokens": run_c,
            "estimated_cost_usd": six_decimal(run_cost),
            "status": run_status,
            "failure_reason": run_failure,
        }
    )
    return {"schema_version": 1, "run": base_run, "cases": merged_cases}

