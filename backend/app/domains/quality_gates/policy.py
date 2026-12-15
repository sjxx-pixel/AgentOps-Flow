"""Authoritative Quality Gate policy compilation, evaluation, and delivery eligibility."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.db import one, scoped
from app.core.errors import ServiceError
from app.domains.evaluations.baseline import (
    is_baseline_eligible,
    validate_baseline_eligibility,
)
from app.domains.evaluations.calibrations import (
    resolve_calibration_preset,
    verify_judge_calibration_for_gate,
)
from app.domains.evaluations.metric_registry import (
    BACKEND_DERIVED_ONLY_METRICS,
    RESOURCE_METRICS,
    policy_has_deterministic_hard_gate,
    policy_requires_judge_calibration,
)
from app.domains.evaluations.runs import bind_judge_calibration
from app.domains.projects import load_project
from app.models import (
    EvalDatasetVersion,
    EvalRun,
    GateHumanReview,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
)
from .engine import Evidence, GateEngine

_UNSET = object()


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


@dataclass(frozen=True)
class CompiledGatePolicy:
    """Single authoritative interpretation of a QualityGatePolicy revision."""

    policy_id: str
    enabled: bool
    block_warning: bool
    allow_skipped_eval: bool
    risk_tier: str
    rules: tuple[Any, ...]
    raw_calibration_preset: Mapping[str, Any] | None
    effective_calibration_preset: Mapping[str, Any]
    uses_judge: bool
    uses_citations: bool
    requires_judge_calibration: bool
    requires_deterministic_hard_gate: bool
    has_deterministic_hard_gate: bool
    requires_mandatory_human_review: bool
    allows_protected_release: bool
    min_confidence: Decimal | None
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


def compile_gate_policy(policy: QualityGatePolicy) -> CompiledGatePolicy:
    """Compile a QualityGatePolicy ORM row into one authoritative policy view."""
    risk_tier = getattr(policy, "risk_tier", None) or "STANDARD_PRODUCTION"
    raw_rules = policy.rules_json if isinstance(policy.rules_json, list) else []
    rules = tuple(raw_rules)
    raw_preset = (
        policy.calibration_preset_json
        if isinstance(policy.calibration_preset_json, Mapping)
        else None
    )
    effective_preset = (
        raw_preset
        if raw_preset is not None
        else resolve_calibration_preset(risk_tier)
    )
    uses_judge = policy_requires_judge_calibration(rules)
    uses_citations = any(
        isinstance(r, Mapping)
        and r.get("source") in ("EVAL", "BASELINE_DELTA")
        and str(r.get("metric", "")) in BACKEND_DERIVED_ONLY_METRICS
        for r in rules
    )
    enabled = bool(policy.enabled)
    requires_judge_calibration = bool(
        enabled and uses_judge and risk_tier != "DEV_EXPLORATORY"
    )
    requires_deterministic_hard_gate = bool(
        requires_judge_calibration
        and (
            risk_tier == "HIGH_RISK_PRODUCTION"
            or effective_preset.get("require_deterministic_hard_gate") is True
        )
    )
    requires_mandatory_human_review = bool(
        enabled
        and uses_judge
        and (
            risk_tier == "HIGH_RISK_PRODUCTION"
            or effective_preset.get("require_human_review") is True
        )
    )
    allows_protected_release = risk_tier != "DEV_EXPLORATORY"
    min_confidence = (
        _parse_decimal(effective_preset.get("min_confidence")) if uses_judge else None
    )
    max_trial_stddev = (
        _parse_decimal(effective_preset.get("max_trial_stddev")) if uses_judge else None
    )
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
        raw_calibration_preset=raw_preset,
        effective_calibration_preset=effective_preset,
        uses_judge=uses_judge,
        uses_citations=uses_citations,
        requires_judge_calibration=requires_judge_calibration,
        requires_deterministic_hard_gate=requires_deterministic_hard_gate,
        has_deterministic_hard_gate=policy_has_deterministic_hard_gate(rules),
        requires_mandatory_human_review=requires_mandatory_human_review,
        allows_protected_release=allows_protected_release,
        min_confidence=min_confidence,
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
        getattr(row, "judge_fingerprint_sha256", None),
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

    calibration_error: str | None = None
    require_det_gate = False
    if (
        not eval_disabled
        and compiled.requires_judge_calibration
        and target is not None
        and target.status == "COMPLETED"
    ):
        require_det_gate = compiled.requires_deterministic_hard_gate
        cal, cal_err = verify_judge_calibration_for_gate(
            db,
            ctx,
            project_id=run.project_id,
            required_risk_tier=compiled.risk_tier,
            judge_fingerprint_sha256=getattr(target, "judge_fingerprint_sha256", None),
            policy_preset=compiled.raw_calibration_preset,
            eval_run=target,
        )
        if cal_err:
            calibration_error = cal_err
        elif cal is not None:
            bind_judge_calibration(db, ctx, target, cal.id)

    outcome = GateEngine.evaluate(
        policy,
        run.test_summary_json,
        evidence(db, ctx, target),
        evidence(db, ctx, baseline),
        evaluator_failed=evaluator_crashed,
        missing_report=missing_report,
        baseline_ineligible_reason=baseline_ineligible_reason,
        eval_disabled=eval_disabled,
        calibration_error=calibration_error,
        require_deterministic_hard_gate=require_det_gate,
    )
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


def _check_delivery_review_and_calibration(
    db,
    ctx,
    *,
    run,
    compiled: CompiledGatePolicy,
    decision: QualityGateDecision,
    eval_run: EvalRun | None,
    is_protected_env: bool,
) -> None:
    """Enforce mandatory high-risk review (F04) and live calibration validity (F14)."""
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
    if not compiled.uses_judge:
        return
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
                "High-risk Judge-gated delivery requires an approved human review bound to this decision",
            )
    if is_protected_env and compiled.requires_judge_calibration:
        _, cal_err = verify_judge_calibration_for_gate(
            db,
            ctx,
            project_id=run.project_id,
            required_risk_tier=compiled.risk_tier,
            judge_fingerprint_sha256=(
                getattr(eval_run, "judge_fingerprint_sha256", None)
                if eval_run is not None
                else None
            ),
            policy_preset=compiled.raw_calibration_preset,
            eval_run=eval_run,
        )
        if cal_err is not None:
            raise ServiceError(
                409,
                "GATE_BLOCKED",
                f"Judge calibration is no longer valid for protected delivery: {cal_err}",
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
    if policy is None:
        raise ServiceError(409, "GATE_BLOCKED", "Pinned Quality Gate Policy is missing")
    compiled = compile_gate_policy(policy)
    if compiled.enabled and not compiled.rules:
        raise ServiceError(
            409, "GATE_BLOCKED", "Enabled Quality Gate Policy cannot have empty rules"
        )
    # F05: DEV_EXPLORATORY can NEVER authorize protected environment delivery regardless of metrics.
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
    _check_delivery_review_and_calibration(
        db,
        ctx,
        run=run,
        compiled=compiled,
        decision=decision,
        eval_run=eval_run,
        is_protected_env=is_protected_env,
    )
    return compiled
