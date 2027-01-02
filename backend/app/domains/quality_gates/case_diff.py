"""Deep module for case-by-case evaluation comparison, diff drill-down, and gate-rule attribution."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
import json
from types import SimpleNamespace
from typing import Any

from app.core.db import one, scoped
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.evaluations.metric_registry import (
    RESOURCE_METRICS,
    resolve_metric_definition,
)
from app.domains.evaluations.runs import (
    bound_case_payload,
    extract_actual_output,
    results_query,
)
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalRun,
    PipelineRun,
    QualityGateDecision,
    QualityGatePolicy,
)
from .engine import Evidence, GateEngine, comparability
from .policy import evidence

_SIX = Decimal("0.000001")
_DEFAULT_REDACTOR = Redactor()

_TRANSITION_PRIORITY: dict[str, int] = {
    "PASS_TO_FAIL": 0,
    "PASS_TO_ERROR": 1,
    "PASS_TO_UNKNOWN": 2,
    "ADDED_IN_TARGET": 3,
    "OTHER_CHANGED": 4,
    "REMOVED_IN_TARGET": 5,
    "UNCHANGED_NON_PASS": 6,
    "FAIL_TO_PASS": 7,
    "UNKNOWN_TO_PASS": 8,
    "UNCHANGED_PASS": 9,
}

_TRANSITION_FILTERS: dict[str, frozenset[str]] = {
    "REGRESSED": frozenset({"PASS_TO_FAIL", "PASS_TO_ERROR", "PASS_TO_UNKNOWN"}),
    "PASS_TO_FAIL": frozenset({"PASS_TO_FAIL"}),
    "PASS_TO_ERROR": frozenset({"PASS_TO_ERROR"}),
    "PASS_TO_UNKNOWN": frozenset({"PASS_TO_UNKNOWN"}),
    "IMPROVED": frozenset({"FAIL_TO_PASS", "UNKNOWN_TO_PASS"}),
    "FAIL_TO_PASS": frozenset({"FAIL_TO_PASS"}),
    "UNKNOWN_TO_PASS": frozenset({"UNKNOWN_TO_PASS"}),
    "CHANGED": frozenset(
        {
            "PASS_TO_FAIL",
            "PASS_TO_ERROR",
            "PASS_TO_UNKNOWN",
            "FAIL_TO_PASS",
            "UNKNOWN_TO_PASS",
            "OTHER_CHANGED",
            "ADDED_IN_TARGET",
            "REMOVED_IN_TARGET",
        }
    ),
    "UNCHANGED": frozenset({"UNCHANGED_PASS", "UNCHANGED_NON_PASS"}),
    "ADDED_OR_REMOVED": frozenset({"ADDED_IN_TARGET", "REMOVED_IN_TARGET"}),
}


@dataclass(frozen=True)
class _PairedCaseRecord:
    case_key: str
    primary_case: EvalCase
    base_case: EvalCase | None
    target_case: EvalCase | None
    base_result: EvalCaseResult | None
    target_result: EvalCaseResult | None
    pairing_status: str
    transition_kind: str
    base_status: str | None
    target_status: str | None
    metrics: list[dict[str, Any]]
    metric_deltas_by_name: dict[str, Decimal | None]
    latency_delta: Decimal | None
    tokens_delta: int | None
    cost_delta: Decimal | None
    resources: dict[str, Any]
    gate_attributions: list[dict[str, Any]]


def _parse_dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _fmt_six(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return str(value.quantize(_SIX, rounding=ROUND_HALF_EVEN))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def build_metric_metadata(metric_names: Sequence[str]) -> dict[str, dict[str, Any]]:
    meta: dict[str, dict[str, Any]] = {}
    for name in sorted(set(metric_names)):
        defn = resolve_metric_definition(name)
        if defn is not None:
            meta[name] = {
                "higher_is_better": defn.higher_is_better,
                "owner_engine": defn.owner_engine,
                "binary": defn.binary,
            }
        else:
            is_res = name in RESOURCE_METRICS or name.endswith(("_ms", "_tokens", "_usd"))
            meta[name] = {
                "higher_is_better": not is_res,
                "owner_engine": "resource" if is_res else None,
                "binary": False,
            }
    return meta


def _latest_project_policy(db, ctx, project_id: str) -> QualityGatePolicy | None:
    return db.scalar(
        scoped(ctx, QualityGatePolicy)
        .where(QualityGatePolicy.project_id == project_id)
        .order_by(QualityGatePolicy.revision.desc())
        .limit(1)
    )


def _project_eval_gate_rules(
    rules_json: Any, rule_outcomes_by_id: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for raw in rules_json if isinstance(rules_json, list) else ():
        if not isinstance(raw, Mapping) or raw.get("source") not in ("EVAL", "BASELINE_DELTA"):
            continue
        rid = str(raw.get("id", ""))
        out = rule_outcomes_by_id.get(rid) or {}
        thresh_dec = _parse_dec(raw.get("threshold"))
        obs_dec = _parse_dec(out.get("observed"))
        projected.append(
            {
                "id": rid,
                "source": str(raw["source"]),
                "metric": str(raw.get("metric", "")),
                "comparison": str(raw.get("comparison", "GE")),
                "threshold": _fmt_six(thresh_dec) if thresh_dec is not None else str(raw.get("threshold", "")),
                "delta_mode": str(raw.get("delta_mode", "ABSOLUTE")),
                "severity": str(raw.get("severity", "BLOCK")),
                "observed": _fmt_six(obs_dec) if obs_dec is not None else None,
                "outcome": str(out.get("outcome", "SKIPPED")),
                "reason": out.get("reason"),
            }
        )
    return projected


def build_gate_attribution(
    db,
    ctx,
    project_id: str,
    base_run: EvalRun,
    target_run: EvalRun,
    base_ev: Evidence,
    target_ev: Evidence,
) -> dict[str, Any]:
    recorded = db.scalar(
        scoped(ctx, QualityGateDecision).where(
            QualityGateDecision.pipeline_run_id == target_run.pipeline_run_id,
            QualityGateDecision.eval_run_id == target_run.id,
            QualityGateDecision.baseline_eval_run_id == base_run.id,
        )
    )
    if recorded is not None:
        pol = db.scalar(
            scoped(ctx, QualityGatePolicy).where(QualityGatePolicy.id == recorded.policy_id)
        )
        outcomes_map = {
            str(item["id"]): item
            for item in (recorded.rule_results_json or [])
            if isinstance(item, Mapping) and "id" in item
        }
        return {
            "policy_id": recorded.policy_id,
            "policy_revision": pol.revision if pol is not None else None,
            "policy_enabled": bool(pol.enabled) if pol is not None else True,
            "risk_tier": pol.risk_tier if pol is not None else None,
            "source": "RECORDED_DECISION",
            "verdict": recorded.verdict,
            "error_classification": recorded.error_classification,
            "rules": _project_eval_gate_rules(pol.rules_json if pol is not None else [], outcomes_map),
        }

    pol = _latest_project_policy(db, ctx, project_id)
    if pol is None:
        return {
            "policy_id": None,
            "policy_revision": None,
            "policy_enabled": False,
            "risk_tier": None,
            "source": "NONE",
            "verdict": None,
            "error_classification": None,
            "rules": [],
        }
    target_pipe = db.scalar(
        scoped(ctx, PipelineRun).where(PipelineRun.id == target_run.pipeline_run_id)
    )
    tests = target_pipe.test_summary_json if target_pipe is not None else None
    preview_policy: Any = pol
    if tests is None and isinstance(pol.rules_json, list):
        eval_only_rules = [
            r
            for r in pol.rules_json
            if isinstance(r, Mapping) and r.get("source") in ("EVAL", "BASELINE_DELTA")
        ]
        if eval_only_rules:
            preview_policy = SimpleNamespace(
                enabled=pol.enabled,
                block_warning=pol.block_warning,
                allow_skipped_eval=pol.allow_skipped_eval,
                rules_json=eval_only_rules,
            )
    sim = GateEngine.evaluate(preview_policy, tests=tests, target=target_ev, base=base_ev)
    outcomes_map = {
        str(item["id"]): item
        for item in (sim.results or [])
        if isinstance(item, Mapping) and "id" in item
    }
    return {
        "policy_id": pol.id,
        "policy_revision": pol.revision,
        "policy_enabled": bool(pol.enabled),
        "risk_tier": pol.risk_tier,
        "source": "POLICY_PREVIEW",
        "verdict": sim.verdict,
        "error_classification": sim.classification,
        "rules": _project_eval_gate_rules(pol.rules_json, outcomes_map),
    }


def preview_local_eval_gate(
    db,
    ctx,
    project_id: str,
    target_run: EvalRun,
    base_run: EvalRun | None = None,
) -> tuple[str, dict[str, Any]]:
    """Deterministic POLICY_PREVIEW over EVAL & BASELINE_DELTA rules for a LOCAL_SDK run."""
    target_ev = evidence(db, ctx, target_run)
    assert target_ev is not None
    if base_run is not None:
        base_ev = evidence(db, ctx, base_run)
        assert base_ev is not None
        comp = comparability(target_ev, base_ev)
        return comp, build_gate_attribution(
            db, ctx, project_id, base_run, target_run, base_ev, target_ev
        )

    pol = _latest_project_policy(db, ctx, project_id)
    if pol is None:
        return "NO_BASELINE", {
            "policy_id": None,
            "policy_revision": None,
            "policy_enabled": False,
            "risk_tier": None,
            "source": "NONE",
            "verdict": None,
            "error_classification": None,
            "rules": [],
        }
    eval_only_rules = [
        r
        for r in (pol.rules_json if isinstance(pol.rules_json, list) else ())
        if isinstance(r, Mapping) and r.get("source") in ("EVAL", "BASELINE_DELTA")
    ]
    preview_policy: Any = (
        SimpleNamespace(
            enabled=pol.enabled,
            block_warning=pol.block_warning,
            allow_skipped_eval=pol.allow_skipped_eval,
            rules_json=eval_only_rules,
        )
        if eval_only_rules
        else SimpleNamespace(
            enabled=False,
            block_warning=pol.block_warning,
            allow_skipped_eval=pol.allow_skipped_eval,
            rules_json=[],
        )
    )
    sim = GateEngine.evaluate(preview_policy, tests=None, target=target_ev, base=None)
    outcomes_map = {
        str(item["id"]): item
        for item in (sim.results or [])
        if isinstance(item, Mapping) and "id" in item
    }
    return "NO_BASELINE", {
        "policy_id": pol.id,
        "policy_revision": pol.revision,
        "policy_enabled": bool(pol.enabled),
        "risk_tier": pol.risk_tier,
        "source": "POLICY_PREVIEW",
        "verdict": sim.verdict,
        "error_classification": sim.classification,
        "rules": _project_eval_gate_rules(pol.rules_json, outcomes_map),
    }


def _classify_pairing(
    base_pair: tuple[EvalCaseResult, EvalCase] | None,
    target_pair: tuple[EvalCaseResult, EvalCase] | None,
) -> str:
    if base_pair is None:
        return "TARGET_ONLY"
    if target_pair is None:
        return "BASE_ONLY"
    b_res, b_case = base_pair
    t_res, t_case = target_pair
    if b_case.id == t_case.id:
        return "MATCHED"
    same_spec = (
        b_res.input_hash == t_res.input_hash
        and _canonical_json(b_case.expected_output_json) == _canonical_json(t_case.expected_output_json)
        and _canonical_json(b_case.expected_tools_json) == _canonical_json(t_case.expected_tools_json)
        and _canonical_json(b_case.expected_contexts_json) == _canonical_json(t_case.expected_contexts_json)
        and b_case.evaluation_mode == t_case.evaluation_mode
    )
    return "MATCHED" if same_spec else "MODIFIED_CASE"


def _classify_transition(base_st: str | None, target_st: str | None) -> str:
    if base_st is None:
        return "ADDED_IN_TARGET"
    if target_st is None:
        return "REMOVED_IN_TARGET"
    if base_st == target_st:
        return "UNCHANGED_PASS" if base_st == "PASS" else "UNCHANGED_NON_PASS"
    if base_st == "PASS" and target_st in ("FAIL", "ERROR", "UNKNOWN"):
        return f"PASS_TO_{target_st}"
    if target_st == "PASS" and base_st in ("FAIL", "ERROR"):
        return "FAIL_TO_PASS"
    if target_st == "PASS" and base_st == "UNKNOWN":
        return "UNKNOWN_TO_PASS"
    return "OTHER_CHANGED"


def _meets_bound(value: Decimal, comparison: str, threshold: Decimal) -> bool:
    if comparison in ("GE", "GTE"):
        return value >= threshold
    if comparison == "GT":
        return value > threshold
    if comparison in ("LE", "LTE"):
        return value <= threshold
    if comparison == "LT":
        return value < threshold
    return True


def _case_is_required_for_unknown_gate(case: EvalCase) -> bool:
    return bool(
        case.requires_authoritative_verification
        or case.is_critical
        or case.evaluation_mode in ("HYBRID", "SEMANTIC_OR_HUMAN")
    )


def _attribute_single_rule_to_case(
    rule: Mapping[str, Any],
    *,
    allow_deltas: bool,
    primary_case: EvalCase,
    base_status: str | None,
    target_status: str | None,
    target_result: EvalCaseResult | None,
    base_scores: Mapping[str, Decimal | None],
    target_scores: Mapping[str, Decimal | None],
) -> dict[str, Any] | None:
    if target_result is None:
        return None
    source = str(rule["source"])
    metric = str(rule["metric"])
    cmp_op = str(rule["comparison"])
    threshold = _parse_dec(rule.get("threshold"))
    if threshold is None:
        return None

    if metric == "CriticalCasePassRate":
        if not primary_case.is_critical:
            return None
        breached = (
            target_status != "PASS"
            if source == "EVAL"
            else (allow_deltas and base_status == "PASS" and target_status != "PASS")
        )
        if not breached:
            return None
        return _format_rule_attribution(
            rule,
            case_value="0.000000" if source == "EVAL" else "-1.000000",
            reason="CRITICAL_CASE_NOT_PASSED",
        )

    if source == "EVAL":
        val = (
            _parse_dec(target_result.latency_ms)
            if metric in ("p50_latency_ms", "p95_latency_ms")
            else target_scores.get(metric)
        )
        if val is None or _meets_bound(val, cmp_op, threshold):
            return None
        return _format_rule_attribution(
            rule, case_value=_fmt_six(val), reason="CASE_THRESHOLD_BREACH"
        )

    if source == "BASELINE_DELTA" and allow_deltas:
        b_val = base_scores.get(metric)
        t_val = target_scores.get(metric)
        if b_val is None or t_val is None:
            return None
        delta = t_val - b_val
        if rule.get("delta_mode", "ABSOLUTE") == "RELATIVE":
            if b_val == 0:
                return None
            delta = (delta / abs(b_val)).quantize(_SIX, rounding=ROUND_HALF_EVEN)
        if _meets_bound(delta, cmp_op, threshold):
            return None
        return _format_rule_attribution(
            rule, case_value=_fmt_six(delta), reason="CASE_DELTA_BREACH"
        )
    return None


def _format_rule_attribution(
    rule: Mapping[str, Any], *, case_value: str | None, reason: str
) -> dict[str, Any]:
    return {
        "rule_id": str(rule["id"]),
        "source": str(rule["source"]),
        "metric": str(rule["metric"]),
        "comparison": str(rule["comparison"]),
        "threshold": str(rule["threshold"]),
        "severity": "WARN" if rule.get("severity") == "WARN" else "BLOCK",
        "rule_outcome": str(rule.get("outcome", "FAIL")),
        "case_value": case_value,
        "attribution_reason": reason,
    }


def _compute_case_gate_attributions(
    gate_attr: Mapping[str, Any],
    *,
    allow_deltas: bool,
    primary_case: EvalCase,
    base_status: str | None,
    target_status: str | None,
    target_result: EvalCaseResult | None,
    base_scores: Mapping[str, Decimal | None],
    target_scores: Mapping[str, Decimal | None],
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for rule in gate_attr.get("rules") or ():
        if not isinstance(rule, Mapping):
            continue
        hit = _attribute_single_rule_to_case(
            rule,
            allow_deltas=allow_deltas,
            primary_case=primary_case,
            base_status=base_status,
            target_status=target_status,
            target_result=target_result,
            base_scores=base_scores,
            target_scores=target_scores,
        )
        if hit is not None:
            items.append(hit)
    if (
        gate_attr.get("policy_enabled")
        and target_status == "UNKNOWN"
        and _case_is_required_for_unknown_gate(primary_case)
    ):
        items.append(
            {
                "rule_id": "__unknown_required__",
                "source": "POLICY_INVARIANT",
                "metric": "derived_status",
                "comparison": "NE",
                "threshold": "UNKNOWN",
                "severity": "BLOCK",
                "rule_outcome": "ERROR",
                "case_value": "UNKNOWN",
                "attribution_reason": "UNKNOWN_REQUIRED_CASE",
            }
        )
    return items


def _build_case_metrics_and_resources(
    base_res: EvalCaseResult | None,
    target_res: EvalCaseResult | None,
    *,
    allow_deltas: bool,
) -> tuple[
    list[dict[str, Any]],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    dict[str, Decimal | None],
    Decimal | None,
    int | None,
    Decimal | None,
    dict[str, Any],
]:
    b_raw = (base_res.metric_scores_json if base_res is not None else None) or {}
    t_raw = (target_res.metric_scores_json if target_res is not None else None) or {}
    names = sorted(
        (set(b_raw.keys()) if isinstance(b_raw, Mapping) else set())
        | (set(t_raw.keys()) if isinstance(t_raw, Mapping) else set())
    )
    polarity_map = build_metric_metadata(names)
    b_scores: dict[str, Decimal | None] = {}
    t_scores: dict[str, Decimal | None] = {}
    deltas_by_name: dict[str, Decimal | None] = {}
    metrics_out: list[dict[str, Any]] = []

    for name in names:
        b_dec = _parse_dec(b_raw.get(name) if isinstance(b_raw, Mapping) else None)
        t_dec = _parse_dec(t_raw.get(name) if isinstance(t_raw, Mapping) else None)
        b_scores[name] = b_dec
        t_scores[name] = t_dec
        d_dec = (t_dec - b_dec) if (allow_deltas and b_dec is not None and t_dec is not None) else None
        deltas_by_name[name] = d_dec
        pinfo = polarity_map[name]
        metrics_out.append(
            {
                "name": name,
                "base": _fmt_six(b_dec),
                "target": _fmt_six(t_dec),
                "delta": _fmt_six(d_dec),
                "higher_is_better": pinfo["higher_is_better"],
                "owner_engine": pinfo["owner_engine"],
            }
        )

    b_lat = _parse_dec(base_res.latency_ms if base_res is not None else None)
    t_lat = _parse_dec(target_res.latency_ms if target_res is not None else None)
    lat_delta = (t_lat - b_lat) if (allow_deltas and b_lat is not None and t_lat is not None) else None

    b_tok = base_res.tokens if (base_res is not None and base_res.tokens is not None) else None
    t_tok = target_res.tokens if (target_res is not None and target_res.tokens is not None) else None
    tok_delta = (int(t_tok) - int(b_tok)) if (allow_deltas and b_tok is not None and t_tok is not None) else None

    b_cost = _parse_dec(base_res.cost_usd if base_res is not None else None)
    t_cost = _parse_dec(target_res.cost_usd if target_res is not None else None)
    cost_delta = (t_cost - b_cost) if (allow_deltas and b_cost is not None and t_cost is not None) else None

    resources = {
        "latency_ms": {"base": _fmt_six(b_lat), "target": _fmt_six(t_lat), "delta": _fmt_six(lat_delta)},
        "tokens": {"base": b_tok, "target": t_tok, "delta": tok_delta},
        "cost_usd": {"base": _fmt_six(b_cost), "target": _fmt_six(t_cost), "delta": _fmt_six(cost_delta)},
    }
    return metrics_out, b_scores, t_scores, deltas_by_name, lat_delta, tok_delta, cost_delta, resources


def _pair_all_cases(
    db,
    ctx,
    *,
    base_id: str,
    target_id: str,
    level: str,
    gate_attr: Mapping[str, Any],
) -> list[_PairedCaseRecord]:
    base_rows = {c.case_key: (r, c) for r, c in db.execute(results_query(ctx, base_id))}
    target_rows = {c.case_key: (r, c) for r, c in db.execute(results_query(ctx, target_id))}
    paired: list[_PairedCaseRecord] = []

    for key in sorted(base_rows.keys() | target_rows.keys()):
        b_pair = base_rows.get(key)
        t_pair = target_rows.get(key)
        b_res, b_case = b_pair if b_pair is not None else (None, None)
        t_res, t_case = t_pair if t_pair is not None else (None, None)
        primary_case = t_case if t_case is not None else b_case
        assert primary_case is not None

        pairing_status = _classify_pairing(b_pair, t_pair)
        allow_deltas = level == "DIRECT" and pairing_status == "MATCHED"
        b_eff = (b_res.derived_status or b_res.status) if b_res is not None else None
        t_eff = (t_res.derived_status or t_res.status) if t_res is not None else None
        transition_kind = _classify_transition(b_eff, t_eff)

        (
            metrics_out,
            b_scores,
            t_scores,
            deltas_by_name,
            lat_delta,
            tok_delta,
            cost_delta,
            resources,
        ) = _build_case_metrics_and_resources(b_res, t_res, allow_deltas=allow_deltas)

        attributions = _compute_case_gate_attributions(
            gate_attr,
            allow_deltas=allow_deltas,
            primary_case=primary_case,
            base_status=b_eff,
            target_status=t_eff,
            target_result=t_res,
            base_scores=b_scores,
            target_scores=t_scores,
        )
        paired.append(
            _PairedCaseRecord(
                case_key=key,
                primary_case=primary_case,
                base_case=b_case,
                target_case=t_case,
                base_result=b_res,
                target_result=t_res,
                pairing_status=pairing_status,
                transition_kind=transition_kind,
                base_status=b_eff,
                target_status=t_eff,
                metrics=metrics_out,
                metric_deltas_by_name=deltas_by_name,
                latency_delta=lat_delta,
                tokens_delta=tok_delta,
                cost_delta=cost_delta,
                resources=resources,
                gate_attributions=attributions,
            )
        )
    return paired


def compute_transition_counts(paired: Sequence[_PairedCaseRecord]) -> dict[str, int]:
    counts = {
        "total_cases": len(paired),
        "pass_to_fail": 0,
        "pass_to_error": 0,
        "pass_to_unknown": 0,
        "fail_to_pass": 0,
        "unknown_to_pass": 0,
        "unchanged_pass": 0,
        "unchanged_non_pass": 0,
        "other_changed": 0,
        "added_in_target": 0,
        "removed_in_target": 0,
        "modified_case_spec": 0,
        "critical_regressions": 0,
    }
    bucket_map = {
        "PASS_TO_FAIL": "pass_to_fail",
        "PASS_TO_ERROR": "pass_to_error",
        "PASS_TO_UNKNOWN": "pass_to_unknown",
        "FAIL_TO_PASS": "fail_to_pass",
        "UNKNOWN_TO_PASS": "unknown_to_pass",
        "UNCHANGED_PASS": "unchanged_pass",
        "UNCHANGED_NON_PASS": "unchanged_non_pass",
        "OTHER_CHANGED": "other_changed",
        "ADDED_IN_TARGET": "added_in_target",
        "REMOVED_IN_TARGET": "removed_in_target",
    }
    for row in paired:
        bkey = bucket_map.get(row.transition_kind)
        if bkey:
            counts[bkey] += 1
        if row.pairing_status == "MODIFIED_CASE":
            counts["modified_case_spec"] += 1
        if row.primary_case.is_critical and row.transition_kind in (
            "PASS_TO_FAIL",
            "PASS_TO_ERROR",
            "PASS_TO_UNKNOWN",
        ):
            counts["critical_regressions"] += 1
    return counts


def summarize_comparison_details(
    db,
    ctx,
    project_id: str,
    base_run: EvalRun,
    target_run: EvalRun,
    base_ev: Evidence,
    target_ev: Evidence,
    level: str,
    metric_names: Sequence[str],
) -> dict[str, Any]:
    gate_attr = build_gate_attribution(db, ctx, project_id, base_run, target_run, base_ev, target_ev)
    paired = _pair_all_cases(
        db,
        ctx,
        base_id=base_run.id,
        target_id=target_run.id,
        level=level,
        gate_attr=gate_attr,
    )
    return {
        "metric_metadata": build_metric_metadata(metric_names),
        "transition_counts": compute_transition_counts(paired),
        "gate_attribution": gate_attr,
    }


def _extract_rubric_map(result: EvalCaseResult | None) -> dict[str, dict[str, Any]]:
    ev = result.evidence_json if result is not None else None
    raw = ev.get("rubric_results") if isinstance(ev, Mapping) else None
    if not isinstance(raw, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in raw:
        if isinstance(item, Mapping) and isinstance(item.get("id"), str):
            out[item["id"]] = dict(item)
    return out


def _classify_rubric_flip(b_pass: bool | None, t_pass: bool | None) -> str:
    if b_pass is None:
        return "ADDED_IN_TARGET"
    if t_pass is None:
        return "REMOVED_IN_TARGET"
    if b_pass and not t_pass:
        return "PASS_TO_FAIL"
    if not b_pass and t_pass:
        return "FAIL_TO_PASS"
    return "UNCHANGED_PASS" if t_pass else "UNCHANGED_FAIL"


def _build_rubric_diffs(
    rec: _PairedCaseRecord, redactor: Redactor
) -> list[dict[str, Any]]:
    b_map = _extract_rubric_map(rec.base_result)
    t_map = _extract_rubric_map(rec.target_result)
    if not b_map and not t_map:
        return []
    spec = rec.primary_case.case_verification_spec_json
    spec_rubrics = spec.get("binary_rubrics") if isinstance(spec, Mapping) else None
    spec_by_id: dict[str, Mapping[str, Any]] = {}
    ordered_ids: list[str] = []
    for item in spec_rubrics if isinstance(spec_rubrics, list) else ():
        if isinstance(item, Mapping) and isinstance(item.get("id"), str):
            rid = item["id"]
            spec_by_id[rid] = item
            if rid in b_map or rid in t_map:
                ordered_ids.append(rid)
    for extra_id in sorted((b_map.keys() | t_map.keys()) - set(ordered_ids)):
        ordered_ids.append(extra_id)

    diffs: list[dict[str, Any]] = []
    for rid in ordered_ids:
        b_item = b_map.get(rid)
        t_item = t_map.get(rid)
        s_item = spec_by_id.get(rid) or {}
        b_pass = b_item.get("passed") if (b_item and isinstance(b_item.get("passed"), bool)) else None
        t_pass = t_item.get("passed") if (t_item and isinstance(t_item.get("passed"), bool)) else None
        stmt = (
            (t_item or {}).get("statement")
            or (b_item or {}).get("statement")
            or s_item.get("statement")
            or rid
        )
        anchor = (
            (t_item or {}).get("evidence_anchor")
            or (b_item or {}).get("evidence_anchor")
            or s_item.get("evidence_anchor")
        )
        req = bool(
            (t_item or {}).get("required")
            if (t_item and "required" in t_item)
            else ((b_item or {}).get("required") if (b_item and "required" in b_item) else s_item.get("required", False))
        )
        weight_raw = (t_item or {}).get("weight") or (b_item or {}).get("weight") or s_item.get("weight")
        b_reason = b_item.get("reason") if b_item else None
        t_reason = t_item.get("reason") if t_item else None
        diffs.append(
            {
                "id": rid,
                "statement": redactor.redact(str(stmt)),
                "evidence_anchor": redactor.redact(str(anchor)) if isinstance(anchor, str) else None,
                "required": req,
                "weight": str(weight_raw) if weight_raw is not None else None,
                "base_passed": b_pass,
                "target_passed": t_pass,
                "flip_kind": _classify_rubric_flip(b_pass, t_pass),
                "base_reason": redactor.redact(str(b_reason)) if isinstance(b_reason, str) else None,
                "target_reason": redactor.redact(str(t_reason)) if isinstance(t_reason, str) else None,
            }
        )
    return diffs


def _extract_trajectory(result: EvalCaseResult | None, redactor: Redactor) -> dict[str, Any] | None:
    ev = result.evidence_json if result is not None else None
    raw = ev.get("trajectory") if isinstance(ev, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    bounded, _ = bound_case_payload(dict(raw), redactor)
    return bounded if isinstance(bounded, dict) else None


def _bound_tools_list(value: Any, redactor: Redactor) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    bounded, _ = bound_case_payload(value, redactor)
    if not isinstance(bounded, list):
        return None
    return [item for item in bounded if isinstance(item, dict)]


def _build_tools_diff(rec: _PairedCaseRecord, redactor: Redactor) -> dict[str, Any]:
    raw_base_tools = rec.base_result.actual_tools_json if rec.base_result is not None else None
    raw_target_tools = rec.target_result.actual_tools_json if rec.target_result is not None else None
    changed = (
        rec.base_result is not None
        and rec.target_result is not None
        and _canonical_json(raw_base_tools) != _canonical_json(raw_target_tools)
    )
    b_traj = _extract_trajectory(rec.base_result, redactor)
    t_traj = _extract_trajectory(rec.target_result, redactor)
    b_steps = (
        int(b_traj["total_steps"])
        if (b_traj and isinstance(b_traj.get("total_steps"), int))
        else (len(raw_base_tools) if isinstance(raw_base_tools, list) else None)
    )
    t_steps = (
        int(t_traj["total_steps"])
        if (t_traj and isinstance(t_traj.get("total_steps"), int))
        else (len(raw_target_tools) if isinstance(raw_target_tools, list) else None)
    )
    steps_delta = (t_steps - b_steps) if (b_steps is not None and t_steps is not None) else None
    return {
        "changed": bool(changed),
        "expected_tools": _bound_tools_list(rec.primary_case.expected_tools_json, redactor),
        "base_tools": _bound_tools_list(raw_base_tools, redactor),
        "target_tools": _bound_tools_list(raw_target_tools, redactor),
        "base_trajectory": b_traj,
        "target_trajectory": t_traj,
        "steps_delta": steps_delta,
    }


def _build_side_view(
    result: EvalCaseResult | None, redactor: Redactor
) -> tuple[dict[str, Any] | None, Any, bool]:
    if result is None:
        return None, None, False
    raw_out = extract_actual_output(result)
    bounded_out, trunc = bound_case_payload(raw_out, redactor)
    ev = result.evidence_json if isinstance(result.evidence_json, Mapping) else {}
    raw_reasons = ev.get("aof_derived_reasons")
    reasons = (
        [redactor.redact(str(r)) for r in raw_reasons if isinstance(r, str)]
        if isinstance(raw_reasons, list)
        else []
    )
    raw_stages = ev.get("aof_verification_stages")
    stages_bounded, _ = (
        bound_case_payload(dict(raw_stages), redactor)
        if isinstance(raw_stages, Mapping)
        else (None, False)
    )
    eff = result.derived_status or result.status
    side = {
        "case_result_id": result.id,
        "case_id": result.case_id,
        "status": result.status,
        "derived_status": result.derived_status,
        "effective_status": eff,
        "review_status": result.review_status,
        "actual_output": bounded_out,
        "failure_reason": redactor.redact(result.failure_reason) if result.failure_reason else None,
        "derived_reasons": reasons,
        "verification_stages": stages_bounded if isinstance(stages_bounded, dict) else None,
        "external_trace_url": redactor.redact(result.external_trace_url) if result.external_trace_url else None,
        "output_truncated": trunc,
    }
    return side, raw_out, trunc


def _serialize_page_row(rec: _PairedCaseRecord, redactor: Redactor) -> dict[str, Any]:
    inp, t_in = bound_case_payload(rec.primary_case.input_json, redactor)
    exp_out, t_exp = bound_case_payload(rec.primary_case.expected_output_json, redactor)
    base_side, raw_base_out, t_b = _build_side_view(rec.base_result, redactor)
    target_side, raw_target_out, t_t = _build_side_view(rec.target_result, redactor)
    output_changed = (
        _canonical_json(raw_base_out) != _canonical_json(raw_target_out)
        if (rec.base_result is not None and rec.target_result is not None)
        else None
    )
    spec = rec.primary_case.case_verification_spec_json
    rule_stmt = (
        redactor.redact(spec["rule_statement"])
        if isinstance(spec, Mapping) and isinstance(spec.get("rule_statement"), str)
        else None
    )
    return {
        "case_key": redactor.redact(rec.case_key),
        "category": redactor.redact(rec.primary_case.category),
        "is_critical": rec.primary_case.is_critical,
        "requires_authoritative_verification": rec.primary_case.requires_authoritative_verification,
        "evaluation_mode": rec.primary_case.evaluation_mode,
        "rule_statement": rule_stmt,
        "pairing_status": rec.pairing_status,
        "transition_kind": rec.transition_kind,
        "base_status": rec.base_status,
        "target_status": rec.target_status,
        "output_changed": output_changed,
        "metrics": rec.metrics,
        "resources": rec.resources,
        "rubric_diffs": _build_rubric_diffs(rec, redactor),
        "tools_diff": _build_tools_diff(rec, redactor),
        "gate_attributions": rec.gate_attributions,
        "input": inp,
        "expected_output": exp_out,
        "output_truncated": bool(t_in or t_exp or t_b or t_t),
        "base_side": base_side,
        "target_side": target_side,
    }


def _resolve_case_delta_for_filter_or_sort(
    rec: _PairedCaseRecord, metric: str | None, sort_by: str
) -> Decimal | None:
    if sort_by == "latency_delta" or metric in ("latency_ms", "p50_latency_ms", "p95_latency_ms"):
        return rec.latency_delta
    if sort_by == "tokens_delta" or metric == "tokens":
        return Decimal(rec.tokens_delta) if rec.tokens_delta is not None else None
    if sort_by == "cost_delta" or metric in ("cost_usd", "estimated_cost_usd"):
        return rec.cost_delta
    if metric:
        return rec.metric_deltas_by_name.get(metric)
    return None


def _matches_case_filters(
    rec: _PairedCaseRecord,
    *,
    transition: str,
    critical_only: bool,
    gate_rule_id: str | None,
    metric: str | None,
    min_delta: Decimal | None,
    max_delta: Decimal | None,
    search_lower: str | None,
) -> bool:
    if transition != "ALL":
        allowed = _TRANSITION_FILTERS.get(transition)
        if allowed is not None and rec.transition_kind not in allowed:
            return False
    if critical_only and not rec.primary_case.is_critical:
        return False
    if gate_rule_id:
        if gate_rule_id == "__ANY__":
            if not rec.gate_attributions:
                return False
        elif not any(a["rule_id"] == gate_rule_id for a in rec.gate_attributions):
            return False
    if min_delta is not None or max_delta is not None:
        d_val = _resolve_case_delta_for_filter_or_sort(rec, metric, "metric_delta")
        if d_val is None:
            return False
        if min_delta is not None and d_val < min_delta:
            return False
        if max_delta is not None and d_val > max_delta:
            return False
    if search_lower:
        haystack = f"{rec.case_key} {rec.primary_case.category}".lower()
        if search_lower not in haystack:
            return False
    return True


def _sort_paired_cases(
    rows: list[_PairedCaseRecord],
    *,
    sort_by: str,
    sort_dir: str,
    metric: str | None,
) -> list[_PairedCaseRecord]:
    reverse = sort_dir == "desc"
    if sort_by == "case_key":
        return sorted(rows, key=lambda r: r.case_key, reverse=reverse)
    if sort_by == "regression_first":
        return sorted(
            rows,
            key=lambda r: (
                0
                if (
                    r.primary_case.is_critical
                    and r.transition_kind in ("PASS_TO_FAIL", "PASS_TO_ERROR", "PASS_TO_UNKNOWN")
                )
                else 1,
                _TRANSITION_PRIORITY.get(r.transition_kind, 5),
                0 if r.gate_attributions else 1,
                r.case_key,
            ),
            reverse=reverse,
        )
    # Numeric delta sort: always place non-null measured deltas ahead of null deltas.
    measured: list[tuple[Decimal, _PairedCaseRecord]] = []
    missing: list[_PairedCaseRecord] = []
    for rec in rows:
        val = _resolve_case_delta_for_filter_or_sort(
            rec, metric if sort_by == "metric_delta" else None, sort_by
        )
        if val is None:
            missing.append(rec)
        else:
            measured.append((val, rec))
    measured.sort(key=lambda pair: (pair[0], pair[1].case_key))
    if reverse:
        measured.sort(key=lambda pair: pair[1].case_key)
        measured.sort(key=lambda pair: pair[0], reverse=True)
    missing.sort(key=lambda r: r.case_key)
    return [pair[1] for pair in measured] + missing


def compare_cases(
    db,
    ctx,
    project_id: str,
    base_id: str,
    target_id: str,
    *,
    transition: str = "ALL",
    critical_only: bool = False,
    gate_rule_id: str | None = None,
    metric: str | None = None,
    min_delta: Decimal | None = None,
    max_delta: Decimal | None = None,
    search: str | None = None,
    sort_by: str = "regression_first",
    sort_dir: str = "asc",
    page: int = 1,
    page_size: int = 50,
    redactor: Redactor | None = None,
) -> dict[str, Any]:
    query = scoped(ctx, EvalRun).where(EvalRun.project_id == project_id)
    base_run = one(db, query.where(EvalRun.id == base_id))
    target_run = one(db, query.where(EvalRun.id == target_id))
    base_ev = evidence(db, ctx, base_run)
    target_ev = evidence(db, ctx, target_run)
    assert base_ev is not None and target_ev is not None
    level = comparability(target_ev, base_ev)

    if (min_delta is not None or max_delta is not None) and level != "DIRECT":
        raise ServiceError(
            422,
            "COMPARABILITY_NOT_DIRECT",
            "Numeric metric delta filtering requires DIRECT comparability between Base and Target runs",
            details={"comparability": level},
        )
    if (min_delta is not None or max_delta is not None) and not metric:
        raise ServiceError(
            422,
            "METRIC_REQUIRED_FOR_DELTA_FILTER",
            "Specify a metric parameter when filtering by min_delta or max_delta",
        )
    if sort_by == "metric_delta" and not (metric and metric.strip()):
        raise ServiceError(
            422,
            "METRIC_REQUIRED_FOR_DELTA_SORT",
            "Specify a metric parameter when sorting by metric_delta",
        )

    gate_attr = build_gate_attribution(db, ctx, project_id, base_run, target_run, base_ev, target_ev)
    paired = _pair_all_cases(
        db,
        ctx,
        base_id=base_id,
        target_id=target_id,
        level=level,
        gate_attr=gate_attr,
    )
    search_lower = search.strip().lower() if (search and search.strip()) else None
    filtered = [
        rec
        for rec in paired
        if _matches_case_filters(
            rec,
            transition=transition,
            critical_only=critical_only,
            gate_rule_id=gate_rule_id.strip() if gate_rule_id else None,
            metric=metric.strip() if metric else None,
            min_delta=min_delta,
            max_delta=max_delta,
            search_lower=search_lower,
        )
    ]
    ordered = _sort_paired_cases(
        filtered,
        sort_by=sort_by,
        sort_dir=sort_dir,
        metric=metric.strip() if metric else None,
    )
    total = len(ordered)
    start = (page - 1) * page_size
    page_slice = ordered[start : start + page_size]
    active_redactor = redactor or _DEFAULT_REDACTOR
    return {
        "items": [_serialize_page_row(rec, active_redactor) for rec in page_slice],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
