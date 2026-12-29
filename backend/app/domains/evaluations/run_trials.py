"""Multi-trial run metric aggregation, resource accounting, and short-circuit bounds."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from app.core.db import scoped
from app.core.statistics import nearest_rank_percentile
from app.models import EvalCase, EvalCaseResult, EvalRun

from .metric_registry import (
    BACKEND_DERIVED_ONLY_METRICS,
    METRIC_REGISTRY_VERSION,
    applicable_case_results,
    metric_owner_engine,
    recompute_run_resources,
    resolve_metric_definition,
)
from .run_evidence import (
    _aggregate_case_trials,
    _complete_sum,
    _derive_case_evidence,
    _parse_finite_decimal,
    _six,
    _stats,
    _valid_hex64,
)


def applicable_results(key, results, members, *, strict_protected: bool = False):
    return applicable_case_results(
        key, results, members, strict_protected=strict_protected
    )


def results_query(ctx, identifier):
    return (
        scoped(ctx, EvalCaseResult)
        .add_columns(EvalCase)
        .join(EvalCase, EvalCase.id == EvalCaseResult.case_id)
        .where(
            EvalCase.workspace_id == ctx.workspace_id,
            EvalCaseResult.eval_run_id == identifier,
        )
    )


def _obs_outputs_by_case_trial(observations) -> dict[str, dict[int, Any]]:
    """Index independently observed actual outputs per (case_key, trial_index)."""
    by_case_trial: dict[str, dict[int, Any]] = {}
    for obs in observations or ():
        if hasattr(obs, "actual_output"):
            trial_idx = int(getattr(obs, "trial_index", 1) or 1)
            by_case_trial.setdefault(obs.case_key, {})[trial_idx] = obs.actual_output
    return by_case_trial


def _recompute_observed_latencies(data: dict[str, Any], observations) -> None:
    if not observations:
        return
    latencies = [obs.observed_latency_ms for obs in observations]
    data["p50_latency_ms"] = nearest_rank_percentile(latencies, 50)
    data["p95_latency_ms"] = nearest_rank_percentile(latencies, 95)


def _invalidate_errored_engine_metrics(
    metrics: dict[str, Any], data: dict[str, Any], results: list[dict[str, Any]]
) -> None:
    """Mark metrics owned by any errored engine unavailable (Fail-Closed)."""
    errored_providers: set[str] = set()
    for block in data.get("engines_json") or ():
        if isinstance(block, Mapping) and block.get("status") == "ERROR" and block.get("provider"):
            errored_providers.add(str(block["provider"]))
    for res in results:
        ev = res.get("evidence_json")
        raw = (
            (ev.get("engine_results") or ev.get("engines"))
            if isinstance(ev, Mapping)
            else None
        )
        if not isinstance(raw, Mapping):
            continue
        for provider, entry in raw.items():
            if isinstance(entry, Mapping) and entry.get("status") == "ERROR":
                errored_providers.add(str(provider))
    if not errored_providers:
        return
    for name in list(metrics):
        if metric_owner_engine(name) in errored_providers:
            metrics[name] = None


def _required_target_call_pairs(
    data: dict[str, Any],
    observations,
    call_records,
) -> set[tuple[str, int]] | None:
    """Compute required (case_key, trial_index) coverage sets for TARGET calls."""
    obs_pairs = {
        (obs.case_key, int(getattr(obs, "trial_index", 1)))
        for obs in (observations or ())
        if getattr(obs, "case_key", None)
    }
    if not obs_pairs:
        return None
    mcfg = data.get("model_config_json")
    mcfg = mcfg if isinstance(mcfg, dict) else {}
    live_mode = mcfg.get("mode") == "live"
    has_target_call = any(
        (c.get("call_role") if isinstance(c, dict) else getattr(c, "call_role", None)) == "TARGET"
        for c in (call_records or ())
    )
    if (live_mode and ("target" in mcfg or bool(mcfg.get("target_profile_id")))) or has_target_call:
        return obs_pairs
    return None


def _recompute_strict_resources(
    data: dict[str, Any],
    call_records,
    observations,
    *,
    strict_protected: bool,
) -> None:
    """Recompute resource totals; clear worker self-reports on strict runs."""
    if strict_protected:
        for field in (
            "p50_latency_ms",
            "p95_latency_ms",
            "prompt_tokens",
            "completion_tokens",
            "estimated_cost_usd",
        ):
            data[field] = None
    if call_records or (strict_protected and observations):
        req_target = (
            _required_target_call_pairs(data, observations, call_records)
            if strict_protected
            else None
        )
        recomputed = recompute_run_resources(
            [asdict(c) if not isinstance(c, dict) else c for c in call_records],
            observations,
            required_target_pairs=req_target,
        )
        for field_name, val in recomputed.items():
            data[field_name] = val
    elif observations:
        _recompute_observed_latencies(data, observations)


def _extract_env_and_engine_fingerprints(data: dict[str, Any]) -> None:
    env_fp = data.get("env_fingerprint_json")
    if isinstance(env_fp, dict):
        data["sut_artifact_sha256"] = _valid_hex64(env_fp.get("sut_artifact_sha256"))
    else:
        data.setdefault("sut_artifact_sha256", None)

    raw_engines = data.pop("engines", None)
    if isinstance(raw_engines, list) and raw_engines:
        data["engines_json"] = raw_engines
    else:
        data.setdefault("engines_json", None)

    raw_versions = data.pop("engine_versions", None)
    if isinstance(raw_versions, Mapping) and raw_versions:
        data["engine_versions_json"] = {str(k): str(v) for k, v in raw_versions.items()}
    elif isinstance(data.get("engines_json"), list) and data["engines_json"]:
        data["engine_versions_json"] = {
            str(b["provider"]): str(b["version"])
            for b in data["engines_json"]
            if isinstance(b, Mapping) and b.get("provider") and b.get("version")
        }
    elif data.get("evaluator_type") and data.get("evaluator_version"):
        data["engine_versions_json"] = {
            str(data["evaluator_type"]): str(data["evaluator_version"])
        }
    else:
        data.setdefault("engine_versions_json", None)


def _register_derived_metric_keys(metrics: dict[str, Any], result: dict[str, Any]) -> None:
    """Ensure server-derived structured metrics appear in aggregated run metrics."""
    trials_list = (
        result["evidence_json"].get("aof_trials")
        if isinstance(result.get("evidence_json"), dict)
        else None
    )
    for derived_m in (
        "StructuredAssertionPass",
        "AuthoritativeCorrectness",
        "AuthoritativeSemanticCorrectness",
        "BinaryRubricPassRate",
    ):
        in_case = derived_m in (result.get("metric_scores_json") or {})
        in_trials = isinstance(trials_list, list) and any(
            isinstance(s, dict) and derived_m in (s.get("metric_scores_json") or {})
            for s in trials_list
        )
        if (in_case or in_trials) and derived_m not in metrics:
            metrics[derived_m] = None


def _compute_run_metrics(
    metrics: dict[str, Any],
    results: list[dict[str, Any]],
    members: dict[str, Any],
    total: int,
    *,
    strict_protected: bool,
) -> dict[str, Any]:
    """Compute run-level metric averages and multi-trial statistics from applicable case results."""
    run_stats: dict[str, Any] = {}
    for key in list(metrics):
        applicable = applicable_results(
            key, results, members, strict_protected=strict_protected
        )
        if not applicable:
            metrics[key] = None
            continue
        if total > 1:
            values = [
                _complete_sum([
                    c["evidence_json"]["aof_trials"][index]["metric_scores_json"].get(key)
                    for c in applicable
                ])
                for index in range(total)
            ]
            run_stats[key] = _stats(values, len(applicable))
            metrics[key] = run_stats[key]["mean"] if None not in values else None
        else:
            value = _complete_sum([c["metric_scores_json"].get(key) for c in applicable])
            metrics[key] = _six(value / len(applicable)) if value is not None else None
    return run_stats


def aggregate(
    data: dict[str, Any],
    results: list[dict[str, Any]],
    members: dict[str, Any],
    version,
    *,
    strict_protected: bool = False,
    attested_authoritative: bool | None = None,
    call_records=(),
    observations=(),
    knowledge_binding: dict[str, Any] | None = None,
    ref_sources: dict[str, str] | None = None,
) -> None:
    total = data["total_trials"]
    metrics = {
        k: v
        for k, v in (data["metrics_json"] or {}).items()
        if k not in BACKEND_DERIVED_ONLY_METRICS
    }
    data["metric_registry_version"] = METRIC_REGISTRY_VERSION
    _extract_env_and_engine_fingerprints(data)
    _aggregate_case_trials(results, total)
    obs_output_trial_map = _obs_outputs_by_case_trial(observations)

    for result in results:
        ck = str(result.get("case_key") or "")
        member = members.get(ck)
        _derive_case_evidence(
            result,
            member=member,
            obs_outputs_by_trial=obs_output_trial_map.get(ck),
            strict_protected=strict_protected,
            attested_authoritative=attested_authoritative,
            ref_sources=ref_sources,
            knowledge_binding=knowledge_binding,
        )
        _register_derived_metric_keys(metrics, result)

    # A run sample is a dataset mean for one trial, not a pooled case score.
    run_stats = _compute_run_metrics(
        metrics, results, members, total, strict_protected=strict_protected
    )
    _invalidate_errored_engine_metrics(metrics, data, results)

    critical = [c for c in results if members[c["case_key"]].is_critical]
    count = version.critical_case_count
    passed = sum(c.get("derived_status") == "PASS" for c in critical)
    metrics["CriticalCasePassRate"] = _six(Decimal(passed) / count) if count else None
    if total > 1:
        def _trial_derived_pass(case_row: dict[str, Any], idx: int) -> bool:
            sample = case_row["evidence_json"]["aof_trials"][idx]
            return sample.get("derived_status") == "PASS"

        run_stats["CriticalCasePassRate"] = _stats(
            (sum(_trial_derived_pass(c, i) for c in critical) for i in range(total)),
            count,
        )
        data["trial_stats_json"] = dict(total_trials=total, metrics=run_stats)
    data["metrics_json"] = metrics

    _recompute_strict_resources(
        data,
        call_records,
        observations,
        strict_protected=strict_protected,
    )


def _classify_metric_trial_slot(
    slot: Mapping[str, Any],
    metric_name: str,
    defn: Any,
    *,
    case_evidence: Mapping[str, Any] | None = None,
) -> tuple[str, Decimal | None]:
    """Classify one post-reconciliation (case, trial) slot into VERIFIED, SHORT_CIRCUIT, UNKNOWN, or ERROR."""
    eff_status = slot.get("derived_status") or slot.get("status")
    stages = slot.get("verification_stages")
    if not isinstance(stages, Mapping) and isinstance(case_evidence, Mapping):
        stages = case_evidence.get("aof_verification_stages")
    det_stage = stages.get("deterministic") if isinstance(stages, Mapping) else None
    sem_stage = stages.get("semantic") if isinstance(stages, Mapping) else None

    if eff_status == "ERROR" or det_stage == "ERROR" or sem_stage in ("ERROR", "SKIPPED_ERROR"):
        return "ERROR", None

    scores = slot.get("metric_scores_json")
    raw_val = scores.get(metric_name) if isinstance(scores, Mapping) else None
    if raw_val is not None:
        dec = _parse_finite_decimal(raw_val)
        if dec is None or dec < defn.min_value or dec > defn.max_value:
            return "ERROR", None
        if eff_status == "UNKNOWN" or sem_stage == "UNKNOWN":
            return "UNKNOWN", None
        return "VERIFIED", dec

    if (
        eff_status == "FAIL"
        and det_stage == "FAIL"
        and sem_stage == "SKIPPED_DETERMINISTIC_FAIL"
    ):
        return "SHORT_CIRCUIT", None

    if eff_status == "UNKNOWN" or sem_stage in ("UNKNOWN", "HUMAN_REQUIRED", "PENDING"):
        return "UNKNOWN", None
    return "ERROR", None


def _aggregate_trial_grid(grid: list[list[Decimal]], total_trials: int) -> str | None:
    case_count = len(grid)
    if case_count == 0 or total_trials < 1:
        return None
    if total_trials > 1:
        trial_sums = [
            sum((grid[c][t] for c in range(case_count)), Decimal("0"))
            for t in range(total_trials)
        ]
        mean_val = _stats(trial_sums, case_count)["mean"]
        return str(mean_val) if mean_val is not None else None
    total_sum = sum((grid[c][0] for c in range(case_count)), Decimal("0"))
    return _six(total_sum / Decimal(case_count))


def _extract_case_trial_slots(
    applicable: list[dict[str, Any]],
    total_trials: int,
) -> list[list[tuple[Mapping[str, Any], Mapping[str, Any] | None]]] | None:
    per_case: list[list[tuple[Mapping[str, Any], Mapping[str, Any] | None]]] = []
    for item in applicable:
        ev = item.get("evidence_json")
        ev_map = ev if isinstance(ev, Mapping) else {}
        raw_trials = ev_map.get("aof_trials")
        if isinstance(raw_trials, list) and len(raw_trials) > 0:
            t_list = [s for s in raw_trials if isinstance(s, Mapping)]
            if len(t_list) != total_trials:
                return None
            per_case.append([(t_slot, None) for t_slot in t_list])
        else:
            if total_trials != 1:
                return None
            per_case.append([(item, ev_map)])
    return per_case


def _directional_short_circuit_bounds_for_metric(
    metric_name: str,
    results_dicts: list[dict[str, Any]],
    members: dict[str, Any],
    *,
    total_trials: int,
    strict_protected: bool,
    allow_optimistic_unknown: bool = False,
) -> tuple[str, str] | None:
    """Return `(bound_for_ge_rules, bound_for_le_rules)` from trusted per-trial states."""
    defn = resolve_metric_definition(metric_name)
    if defn is None or not defn.requires_llm or total_trials < 1:
        return None
    applicable = applicable_case_results(
        metric_name, results_dicts, members, strict_protected=strict_protected
    )
    if not applicable:
        return None
    slot_grid = _extract_case_trial_slots(applicable, total_trials)
    if slot_grid is None:
        return None

    verified_count = 0
    sc_count = 0
    unknown_count = 0
    ge_grid: list[list[Decimal]] = []
    le_grid: list[list[Decimal]] = []
    for case_slots in slot_grid:
        ge_row: list[Decimal] = []
        le_row: list[Decimal] = []
        for slot_dict, case_ev in case_slots:
            kind, dec = _classify_metric_trial_slot(
                slot_dict, metric_name, defn, case_evidence=case_ev
            )
            if kind == "ERROR":
                return None
            if kind == "VERIFIED":
                if dec is None:
                    return None
                verified_count += 1
                ge_row.append(dec)
                le_row.append(dec)
            elif kind == "SHORT_CIRCUIT":
                sc_count += 1
                if allow_optimistic_unknown:
                    ge_row.append(defn.min_value if defn.higher_is_better else defn.max_value)
                    le_row.append(defn.max_value if not defn.higher_is_better else defn.min_value)
                else:
                    ge_row.append(defn.min_value)
                    le_row.append(defn.max_value)
            else:
                if not allow_optimistic_unknown:
                    return None
                unknown_count += 1
                ge_row.append(defn.max_value)
                le_row.append(defn.min_value)
        ge_grid.append(ge_row)
        le_grid.append(le_row)

    if not allow_optimistic_unknown and (verified_count == 0 or sc_count == 0 or unknown_count > 0):
        return None
    if allow_optimistic_unknown and (sc_count + unknown_count) == 0:
        return None
    ge_bound = _aggregate_trial_grid(ge_grid, total_trials)
    le_bound = _aggregate_trial_grid(le_grid, total_trials)
    if ge_bound is None or le_bound is None:
        return None
    return ge_bound, le_bound


def compute_deterministic_short_circuit_bounds(
    db,
    ctx,
    eval_run: EvalRun | None,
    metric_names: list[str] | tuple[str, ...],
    *,
    allow_optimistic_unknown: bool = False,
) -> dict[str, tuple[str, str]]:
    """Compute read-only directional `(bound_for_ge, bound_for_le)` per-trial bounds."""
    if eval_run is None or eval_run.status != "COMPLETED" or not metric_names:
        return {}
    run_metrics = eval_run.metrics_json if isinstance(eval_run.metrics_json, dict) else {}
    missing_metrics = [m for m in dict.fromkeys(metric_names) if run_metrics.get(m) is None]
    if not missing_metrics:
        return {}
    rows = db.execute(results_query(ctx, eval_run.id)).all()
    if not rows:
        return {}
    members: dict[str, Any] = {}
    results_dicts: list[dict[str, Any]] = []
    for res_row, case_row in rows:
        if (res_row.derived_status or res_row.status) == "ERROR":
            return {}
        members[case_row.case_key] = case_row
        results_dicts.append(
            {
                "case_key": case_row.case_key,
                "status": res_row.status,
                "derived_status": res_row.derived_status,
                "metric_scores_json": res_row.metric_scores_json or {},
                "evidence_json": res_row.evidence_json or {},
            }
        )
    strict_protected = getattr(eval_run, "wire_version", 1) == 2
    total_trials = int(getattr(eval_run, "total_trials", 1) or 1)
    bounds: dict[str, tuple[str, str]] = {}
    for metric in missing_metrics:
        pair = _directional_short_circuit_bounds_for_metric(
            metric,
            results_dicts,
            members,
            total_trials=total_trials,
            strict_protected=strict_protected,
            allow_optimistic_unknown=allow_optimistic_unknown,
        )
        if pair is not None:
            bounds[metric] = pair
    return bounds
