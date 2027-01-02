"""Authoritative Quality Gate policy compilation, evaluation, and delivery eligibility."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from app.core.db import one, scoped
from app.core.errors import ServiceError
from app.schemas.quality_gates import SUPPORTED_TEST_METRICS as SUPPORTED_TEST_METRICS
from app.domains.evaluations.baseline import (
    is_baseline_eligible,
    validate_baseline_eligibility,
)
from app.domains.evaluations.metric_registry import (
    BACKEND_DERIVED_ONLY_METRICS,
    RESOURCE_METRICS,
    policy_has_deterministic_hard_gate,
    policy_uses_llm_metrics,
)
from app.domains.evaluations.runs import (
    compute_deterministic_short_circuit_bounds,
    count_unknown_required_cases,
)
from app.domains.projects import load_project
from app.models import (
    EvalDatasetVersion,
    EvalRun,
    GateHumanReview,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
)
from .engine import Evidence, GateEngine, Outcome

_UNSET = object()

_MAX_TRIAL_STDDEV_BY_TIER: dict[str, Decimal | None] = {
    "HIGH_RISK_PRODUCTION": Decimal("0.100000"),
    "STANDARD_PRODUCTION": Decimal("0.150000"),
    "DEV_EXPLORATORY": None,
}


@dataclass(frozen=True)
class CompiledGatePolicy:
    """Single authoritative interpretation of a QualityGatePolicy revision."""

    policy_id: str
    enabled: bool
    block_warning: bool
    allow_skipped_eval: bool
    risk_tier: str
    rules: tuple[Any, ...]
    uses_llm_metrics: bool
    uses_citations: bool
    requires_deterministic_hard_gate: bool
    has_deterministic_hard_gate: bool
    requires_mandatory_human_review: bool
    allows_protected_release: bool
    max_trial_stddev: Decimal | None
    human_review_timeout_minutes: int
    test_rule_ids: frozenset[Any]
    baseline_delta_rule_ids: frozenset[Any]

    def has_active_baseline_delta(self, decision: QualityGateDecision | None) -> bool:
        if not self.enabled or decision is None or decision.verdict == "SKIPPED":
            return False
        skipped_ids = {
            item.get("id")
            for item in (decision.rule_results_json or [])
            if isinstance(item, dict) and item.get("outcome") == "SKIPPED"
        }
        return bool(self.baseline_delta_rule_ids - skipped_ids)


def validate_policy_rules(rules: Sequence[Any]) -> None:
    """Validate QualityGatePolicy rules before persistence (e.g. canonical JUnit TEST metrics)."""
    supported_text = ", ".join(SUPPORTED_TEST_METRICS)
    for rule in rules:
        source = rule.get("source") if isinstance(rule, Mapping) else getattr(rule, "source", None)
        metric = rule.get("metric") if isinstance(rule, Mapping) else getattr(rule, "metric", None)
        rule_id = rule.get("id") if isinstance(rule, Mapping) else getattr(rule, "id", None)
        if source == "TEST" and metric not in SUPPORTED_TEST_METRICS:
            raise ServiceError(
                422,
                "UNSUPPORTED_TEST_METRIC",
                f"Unsupported TEST metric '{metric}'. Supported TEST metrics: {supported_text}",
                details={
                    "rule_id": rule_id,
                    "metric": metric,
                    "supported_metrics": list(SUPPORTED_TEST_METRICS),
                },
            )


def compile_gate_policy(policy: QualityGatePolicy) -> CompiledGatePolicy:
    """Compile a QualityGatePolicy ORM row into one authoritative policy view."""
    risk_tier = getattr(policy, "risk_tier", None) or "STANDARD_PRODUCTION"
    raw_rules = policy.rules_json if isinstance(policy.rules_json, list) else []
    rules = tuple(raw_rules)
    uses_llm = policy_uses_llm_metrics(rules)
    uses_citations = any(
        isinstance(r, Mapping)
        and r.get("source") in ("EVAL", "BASELINE_DELTA")
        and str(r.get("metric", "")) in BACKEND_DERIVED_ONLY_METRICS
        for r in rules
    )
    enabled = bool(policy.enabled)
    is_high_risk_llm = bool(enabled and uses_llm and risk_tier == "HIGH_RISK_PRODUCTION")
    allows_protected_release = risk_tier != "DEV_EXPLORATORY"
    max_trial_stddev = _MAX_TRIAL_STDDEV_BY_TIER.get(risk_tier) if uses_llm else None
    timeout_minutes = getattr(policy, "human_review_timeout_minutes", None) or 1440
    test_rule_ids = frozenset(
        r.get("id")
        for r in rules
        if isinstance(r, Mapping) and r.get("source") == "TEST"
    )
    baseline_delta_rule_ids = frozenset(
        r.get("id")
        for r in rules
        if isinstance(r, Mapping) and r.get("source") == "BASELINE_DELTA"
    )
    return CompiledGatePolicy(
        policy_id=getattr(policy, "id", ""),
        enabled=enabled,
        block_warning=bool(getattr(policy, "block_warning", False)),
        allow_skipped_eval=bool(getattr(policy, "allow_skipped_eval", False)),
        risk_tier=risk_tier,
        rules=rules,
        uses_llm_metrics=uses_llm,
        uses_citations=uses_citations,
        requires_deterministic_hard_gate=is_high_risk_llm,
        has_deterministic_hard_gate=policy_has_deterministic_hard_gate(rules),
        requires_mandatory_human_review=is_high_risk_llm,
        allows_protected_release=allows_protected_release,
        max_trial_stddev=max_trial_stddev,
        human_review_timeout_minutes=timeout_minutes,
        test_rule_ids=test_rule_ids,
        baseline_delta_rule_ids=baseline_delta_rule_ids,
    )


def evidence(db, ctx, row: EvalRun | None) -> Evidence | None:
    if row is None:
        return None
    version = one(
        db,
        scoped(ctx, EvalDatasetVersion).where(
            EvalDatasetVersion.id == row.dataset_version_id
        ),
    )
    sampling = (row.env_fingerprint_json or {}).get("aof_sampling") or {}
    aggregation = sampling.get("aggregation_policy") if isinstance(sampling, dict) else None
    aggregation = aggregation or (row.trial_stats_json or {}).get("aggregation_policy")
    raw_versions = getattr(row, "engine_versions_json", None)
    engine_versions = (
        {str(k): str(v) for k, v in raw_versions.items()}
        if isinstance(raw_versions, Mapping)
        else None
    )
    return Evidence(
        row.project_id,
        version.content_sha256,
        row.eval_config_hash,
        version.case_count,
        {**(row.metrics_json or {}), **{k: getattr(row, k) for k in RESOURCE_METRICS}},
        row.status,
        row.failure_reason,
        row.total_trials,
        aggregation,
        engine_versions,
        count_unknown_required_cases(db, ctx, row.id),
    )


def _evaluate_with_directional_bounds(
    policy: QualityGatePolicy,
    compiled: CompiledGatePolicy,
    base_outcome: Outcome,
    sc_bounds: Mapping[str, tuple[str, str]],
    *,
    tests: Any,
    target_ev: Evidence,
    base_ev: Evidence | None,
    common_kw: Mapping[str, Any],
) -> Outcome:
    ge_metrics = {**target_ev.metrics, **{m: pair[0] for m, pair in sc_bounds.items()}}
    le_metrics = {**target_ev.metrics, **{m: pair[1] for m, pair in sc_bounds.items()}}
    out_ge = GateEngine.evaluate(
        policy, tests, replace(target_ev, metrics=ge_metrics), base_ev, **common_kw
    )
    if out_ge.verdict == "ERROR" and not out_ge.results:
        return out_ge
    out_le = (
        out_ge
        if ge_metrics == le_metrics
        else GateEngine.evaluate(
            policy, tests, replace(target_ev, metrics=le_metrics), base_ev, **common_kw
        )
    )
    if len(out_ge.results) != len(compiled.rules) or len(out_le.results) != len(compiled.rules):
        return base_outcome
    merged_results: list[dict[str, Any]] = []
    for idx, rule in enumerate(compiled.rules):
        if (
            isinstance(rule, Mapping)
            and rule.get("source") in ("EVAL", "BASELINE_DELTA")
            and rule.get("metric") in sc_bounds
        ):
            cmp_op = rule.get("comparison")
            if cmp_op in ("GE", "GTE", "GT"):
                merged_results.append(out_ge.results[idx])
            elif cmp_op in ("LE", "LTE", "LT"):
                merged_results.append(out_le.results[idx])
            else:
                return base_outcome
        else:
            merged_results.append(out_ge.results[idx])
    if any(item.get("outcome") == "ERROR" for item in merged_results):
        return base_outcome
    verdicts = {item["outcome"] for item in merged_results}
    final = next((v for v in ("FAIL", "WARNING", "SKIPPED") if v in verdicts), "PASS")
    if target_ev.unknown_required_case_count > 0 and not common_kw.get("unknown_required_approved"):
        return Outcome(
            "ERROR",
            out_ge.comparability,
            merged_results,
            "UNKNOWN_REQUIRED_OUTCOME",
            "GATE_BLOCKED",
        )
    blocked = final in ("ERROR", "FAIL") or (final == "WARNING" and policy.block_warning)
    return Outcome(
        final,
        out_ge.comparability,
        merged_results,
        None,
        "GATE_BLOCKED" if blocked else "SUCCEEDED",
    )


def evaluate_run_gate(
    db,
    ctx,
    run,
    policy: QualityGatePolicy,
    evaluator_crashed: bool,
    target: EvalRun | None = None,
    missing_report: bool = False,
    *,
    eval_disabled: bool = False,
    baseline_eval_run_id_override=_UNSET,
    unknown_required_approved: bool = False,
    allow_short_circuit_bounds: bool = False,
    allow_optimistic_review_bounds: bool = False,
) -> tuple[QualityGateDecision, str]:
    """Authoritative gate evaluation & QualityGateDecision creation (does NOT mutate PipelineRun)."""
    compiled = compile_gate_policy(policy)
    effective_baseline_id = (
        run.baseline_eval_run_id
        if baseline_eval_run_id_override is _UNSET
        else baseline_eval_run_id_override
    )
    baseline = None
    baseline_ineligible_reason: str | None = None
    if effective_baseline_id:
        project = db.scalar(scoped(ctx, Project).where(Project.id == run.project_id))
        if project is not None:
            try:
                validate_baseline_eligibility(db, ctx, project, effective_baseline_id)
            except ServiceError as exc:
                baseline_ineligible_reason = str(exc)
            else:
                baseline = db.scalar(
                    scoped(ctx, EvalRun).where(
                        EvalRun.id == effective_baseline_id,
                        EvalRun.project_id == run.project_id,
                    )
                )

    require_det_gate = bool(
        not eval_disabled
        and compiled.requires_deterministic_hard_gate
        and target is not None
        and target.status == "COMPLETED"
    )
    target_ev = evidence(db, ctx, target)
    base_ev = evidence(db, ctx, baseline)
    gate_kw: dict[str, Any] = {
        "evaluator_failed": evaluator_crashed,
        "missing_report": missing_report,
        "baseline_ineligible_reason": baseline_ineligible_reason,
        "eval_disabled": eval_disabled,
        "require_deterministic_hard_gate": require_det_gate,
        "unknown_required_approved": unknown_required_approved,
    }
    outcome = GateEngine.evaluate(
        policy,
        run.test_summary_json,
        target_ev,
        base_ev,
        **gate_kw,
    )
    if (
        allow_short_circuit_bounds
        and target is not None
        and target_ev is not None
        and outcome.verdict == "ERROR"
        and outcome.classification == "UNCOMPUTABLE_METRIC"
    ):
        eval_metrics = [
            str(r["metric"])
            for r in compiled.rules
            if isinstance(r, Mapping)
            and r.get("source") in ("EVAL", "BASELINE_DELTA")
            and r.get("metric")
        ]
        sc_bounds = compute_deterministic_short_circuit_bounds(
            db,
            ctx,
            target,
            eval_metrics,
            allow_optimistic_unknown=allow_optimistic_review_bounds,
        )
        if sc_bounds:
            sc_outcome = _evaluate_with_directional_bounds(
                policy,
                compiled,
                outcome,
                sc_bounds,
                tests=run.test_summary_json,
                target_ev=target_ev,
                base_ev=base_ev,
                common_kw=gate_kw,
            )
            # Never downgrade a non-waivable UNCOMPUTABLE_METRIC into a waivable FAIL;
            # adopt directional short-circuit bounds only when the policy genuinely succeeds.
            if sc_outcome.delivery == "SUCCEEDED":
                outcome = sc_outcome
    return (
        QualityGateDecision(
            workspace_id=ctx.workspace_id,
            pipeline_run_id=run.id,
            policy_id=policy.id,
            eval_run_id=target.id if target else None,
            baseline_eval_run_id=effective_baseline_id,
            verdict=outcome.verdict,
            comparability=outcome.comparability,
            rule_results_json=outcome.results,
            error_classification=outcome.classification,
        ),
        outcome.delivery,
    )


def _is_delivery_verdict_allowed(
    run,
    compiled: CompiledGatePolicy,
    decision: QualityGateDecision | None,
    waiver,
    *,
    has_env: bool,
    allow_skipped_gate: bool,
    require_evaluation: bool,
) -> bool:
    if not (decision and run.commit_sha and run.status in {"SUCCEEDED", "WAIVED"}):
        return False
    effective_verdict = (
        "SKIPPED"
        if (not compiled.enabled and decision.verdict == "PASS")
        else decision.verdict
    )
    if effective_verdict == "PASS":
        allowed = True
    elif effective_verdict == "SKIPPED":
        allowed = (
            True
            if not has_env
            else bool(allow_skipped_gate and not require_evaluation)
        )
    elif effective_verdict == "FAIL":
        allowed = waiver is not None
    elif effective_verdict == "WARNING":
        allowed = not compiled.block_warning or waiver is not None
    else:
        allowed = False
    if (
        allowed
        and has_env
        and any(
            isinstance(item, dict) and item.get("outcome") == "SKIPPED"
            for item in (decision.rule_results_json or [])
        )
        and not (allow_skipped_gate and not require_evaluation)
    ):
        allowed = False
    return allowed


def _check_delivery_human_review(
    db,
    ctx,
    *,
    run,
    compiled: CompiledGatePolicy,
    decision: QualityGateDecision,
    eval_run: EvalRun | None,
) -> None:
    """Enforce durable GateHumanReview requirements for UNKNOWN cases and HIGH_RISK_PRODUCTION."""
    if not compiled.enabled:
        return
    review = db.scalar(
        scoped(ctx, GateHumanReview).where(GateHumanReview.pipeline_run_id == run.id)
    )
    if review is not None and review.status in ("REJECTED", "TIMED_OUT", "PENDING"):
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            f"Run has non-approved human review status: {review.status}",
        )
    if (
        eval_run is not None
        and decision.verdict in ("PASS", "WARNING", "FAIL")
        and count_unknown_required_cases(db, ctx, eval_run.id) > 0
    ):
        approved_unknown = (
            review is not None
            and review.status == "APPROVED"
            and review.policy_id == decision.policy_id
            and review.eval_run_id == decision.eval_run_id
        )
        if not approved_unknown:
            raise ServiceError(
                409,
                "GATE_BLOCKED",
                "Delivery with UNKNOWN required verification cases requires an approved human review",
            )
    if compiled.requires_mandatory_human_review:
        approved = (
            review is not None
            and review.status == "APPROVED"
            and review.policy_id == decision.policy_id
            and review.eval_run_id == decision.eval_run_id
        )
        if not approved:
            raise ServiceError(
                409,
                "GATE_BLOCKED",
                "HIGH_RISK_PRODUCTION LLM-gated delivery requires an approved human review bound to this decision",
            )


def check_delivery_gate_eligibility(
    db,
    ctx,
    *,
    run,
    policy: QualityGatePolicy | None,
    decision: QualityGateDecision | None,
    waiver,
    eval_run: EvalRun | None,
    has_env: bool = False,
    is_protected_env: bool = False,
    allow_skipped_gate: bool = True,
    require_evaluation: bool = False,
) -> CompiledGatePolicy:
    """Live policy-level delivery/release eligibility check for Deployments trust boundaries."""
    if getattr(run, "trigger_type", None) == "LOCAL_SDK" or (
        eval_run is not None and getattr(eval_run, "origin", None) == "LOCAL_SDK"
    ):
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            "Local SDK self-reported runs cannot authorize delivery; promote through CI execution first",
        )
    if policy is None:
        raise ServiceError(409, "GATE_BLOCKED", "Pinned Quality Gate Policy is missing")
    compiled = compile_gate_policy(policy)
    if compiled.enabled and not compiled.rules:
        raise ServiceError(
            409, "GATE_BLOCKED", "Enabled Quality Gate Policy cannot have empty rules"
        )
    # DEV_EXPLORATORY can NEVER authorize protected environment delivery regardless of metrics.
    if is_protected_env and not compiled.allows_protected_release:
        raise ServiceError(
            409,
            "GATE_BLOCKED",
            "DEV_EXPLORATORY policy cannot authorize protected environment release",
        )
    if not _is_delivery_verdict_allowed(
        run,
        compiled,
        decision,
        waiver,
        has_env=has_env,
        allow_skipped_gate=allow_skipped_gate,
        require_evaluation=require_evaluation,
    ):
        raise ServiceError(409, "GATE_BLOCKED", "Run has no eligible delivery decision")
    if compiled.has_active_baseline_delta(decision):
        project = load_project(db, ctx, run.project_id)
        baseline_id = decision.baseline_eval_run_id if decision else None
        if not is_baseline_eligible(db, ctx, project, baseline_id):
            raise ServiceError(
                409,
                "GATE_BLOCKED",
                "Pinned Baseline Eval Run is not eligible for protected delivery",
            )
    assert decision is not None
    _check_delivery_human_review(
        db,
        ctx,
        run=run,
        compiled=compiled,
        decision=decision,
        eval_run=eval_run,
    )
    return compiled
