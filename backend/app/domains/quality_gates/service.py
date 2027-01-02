from collections.abc import Callable
from decimal import Decimal
from app.core.db import immediate_write_transaction, one, record, scoped
from app.core.errors import ServiceError, conflict, forbidden
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.evaluations.runs import results_query
from app.models import (
    EvalRun,
    GateHumanReview,
    GateWaiver,
    PipelineRun,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
)
from .case_diff import summarize_comparison_details
from .engine import comparability
from .policy import (
    compile_gate_policy,
    evidence as evidence,
    validate_policy_rules,
)


def ensure_default_policy(db, ctx, project: Project) -> QualityGatePolicy:
    """Authoritative QualityGatePolicy initializer for newly created Projects."""
    row = QualityGatePolicy(
        workspace_id=ctx.workspace_id,
        project_id=project.id,
        revision=1,
        enabled=False,
        block_warning=False,
        rules_json=[],
    )
    db.add(row)
    return row


def policy(db, ctx, project_id):
    return one(
        db,
        scoped(ctx, QualityGatePolicy)
        .where(QualityGatePolicy.project_id == project_id)
        .order_by(QualityGatePolicy.revision.desc())
        .limit(1),
    )


def update(db, ctx, project_id, data):
    if ctx.role != "admin":
        raise forbidden()
    validate_policy_rules(data.rules)
    with immediate_write_transaction(db):
        prior = policy(db, ctx, project_id)
        if prior.revision != data.expected_revision:
            raise conflict("Stale policy revision")
        prior_tier = prior.risk_tier or "STANDARD_PRODUCTION"
        risk_tier = getattr(data, "risk_tier", None) or prior_tier
        timeout_minutes = (
            getattr(data, "human_review_timeout_minutes", None)
            or getattr(prior, "human_review_timeout_minutes", None)
            or 1440
        )
        row = QualityGatePolicy(
            workspace_id=ctx.workspace_id,
            project_id=project_id,
            revision=prior.revision + 1,
            enabled=data.enabled,
            block_warning=data.block_warning,
            allow_skipped_eval=data.allow_skipped_eval,
            risk_tier=risk_tier,
            calibration_preset_json=None,
            human_review_timeout_minutes=timeout_minutes,
            rules_json=[r.model_dump(mode="json") for r in data.rules],
        )
        db.add(row)
        db.flush()
        append(db, ctx, "quality_gate_policy.revise", "quality_gate_policy", row.id)
        db.commit()
    return record(row)


def waive(
    db,
    ctx,
    identifier,
    data,
    key,
    *,
    on_run_waived: Callable[[object, object, PipelineRun], None],
):
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()
    if on_run_waived is None:
        raise ServiceError(500, "MISCONFIGURED", "Pipeline run transition hook is required")

    def accept():
        run = one(db, scoped(ctx, PipelineRun).where(PipelineRun.id == identifier))
        if run.trigger_type == "REMEDIATION":
            raise ServiceError(409, "VERIFICATION_ONLY", "Verification runs cannot be waived")
        decision = db.scalar(
            scoped(ctx, QualityGateDecision).where(
                QualityGateDecision.pipeline_run_id == identifier
            )
        )
        if run.status != "GATE_BLOCKED" or not decision or decision.verdict not in ("FAIL", "WARNING"):
            raise conflict("Run has no waivable decision")
        # F04: Never waive an explicitly rejected/timed-out human review, or a HIGH_RISK_PRODUCTION
        # Judge-gated run that lacks an APPROVED human review.
        existing_review = db.scalar(
            scoped(ctx, GateHumanReview).where(GateHumanReview.pipeline_run_id == run.id)
        )
        if existing_review is not None and existing_review.status in ("REJECTED", "TIMED_OUT", "PENDING"):
            raise ServiceError(
                409,
                "MANDATORY_HUMAN_REVIEW_REQUIRED",
                "Human review rejection or timeout cannot be bypassed via gate waiver",
            )
        pol = db.scalar(
            scoped(ctx, QualityGatePolicy).where(QualityGatePolicy.id == decision.policy_id)
        )
        if pol is not None and compile_gate_policy(pol).requires_mandatory_human_review:
            approved_review = db.scalar(
                scoped(ctx, GateHumanReview).where(
                    GateHumanReview.pipeline_run_id == run.id,
                    GateHumanReview.policy_id == decision.policy_id,
                    GateHumanReview.eval_run_id == decision.eval_run_id,
                    GateHumanReview.status == "APPROVED",
                )
            )
            if approved_review is None:
                raise ServiceError(
                    409,
                    "MANDATORY_HUMAN_REVIEW_REQUIRED",
                    "High-risk Judge-gated runs require an approved human review and cannot be waived",
                )
        row = GateWaiver(
            workspace_id=ctx.workspace_id,
            actor_id=ctx.principal.id,
            reason=data.reason,
            decision_id=decision.id,
        )
        db.add(row)
        on_run_waived(db, ctx, run)
        db.flush()
        append(db, ctx, "gate_decision.waive", "gate_waiver", row.id)
        return Acceptance(row.id, 201, record(row))

    result = IdempotencyService(db).execute(
        ctx, "gate_decision.waive", key, f"/runs/{identifier}/gate-waiver", data.model_dump(), {}, accept
    )
    db.commit()
    return result.body


def compare(db, ctx, project_id, base_id, target_id):
    query = scoped(ctx, EvalRun).where(EvalRun.project_id == project_id)
    base_run = one(db, query.where(EvalRun.id == base_id))
    target_run = one(db, query.where(EvalRun.id == target_id))
    base = evidence(db, ctx, base_run)
    target = evidence(db, ctx, target_run)
    level = comparability(target, base)
    metric_keys = sorted(base.metrics.keys() | target.metrics.keys())
    metrics = []
    for k in metric_keys:
        a, b = base.metrics.get(k), target.metrics.get(k)
        metrics.append(
            dict(
                name=k,
                base=str(a) if a is not None else None,
                target=str(b) if b is not None else None,
                delta=(
                    str(Decimal(str(b)) - Decimal(str(a)))
                    if level == "DIRECT" and a is not None and b is not None
                    else None
                ),
            )
        )
    newly_failed, newly_unknown, fixed = [], [], []
    if level in ("DIRECT", "LIMITED"):
        def statuses(identifier):
            return {c.case_key: (r.derived_status or r.status) for r, c in db.execute(results_query(ctx, identifier))}

        a, b = statuses(base_id), statuses(target_id)
        for k in sorted(a.keys() & b.keys()):
            if a[k] == "PASS" and b[k] in ("FAIL", "ERROR", "UNKNOWN"):
                newly_failed.append(k)
                if b[k] == "UNKNOWN":
                    newly_unknown.append(k)
            if b[k] == "PASS" and a[k] in ("FAIL", "ERROR", "UNKNOWN"):
                fixed.append(k)
    if level == "LIMITED" and (base.engine_versions or {}) != (target.engine_versions or {}):
        reason = "Evaluation engine versions differ"
    else:
        reason = {
            "DIRECT": "Matching dataset, evaluator configuration, and engine versions",
            "LIMITED": "Evaluator configurations or trial settings differ",
            "INCOMPATIBLE": "Dataset contents differ",
        }[level]
    details = summarize_comparison_details(
        db,
        ctx,
        project_id,
        base_run,
        target_run,
        base,
        target,
        level,
        metric_keys,
    )
    return dict(
        base_run_id=base_id,
        target_run_id=target_id,
        comparability=level,
        reason=reason,
        base_engine_versions=base.engine_versions or {},
        target_engine_versions=target.engine_versions or {},
        metrics=metrics,
        newly_failed_cases=newly_failed,
        newly_unknown_cases=newly_unknown,
        fixed_cases=fixed,
        **details,
    )
