"""Durable human review queue inside GATE_EVALUATING (ADR-0008).

Preserves the strict 5-state GateEngine while pausing low-confidence, high-variance,
UNKNOWN, or HIGH_RISK_PRODUCTION Judge outcomes inside GATE_EVALUATING across restarts.
Unresolved review timeouts settle deterministically to non-waivable ERROR (HUMAN_REVIEW_TIMEOUT).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.db import one, page_rows, scoped
from app.core.errors import ServiceError, conflict, forbidden
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.evaluations.citations import citation_report_outcome
from app.domains.evaluations.metric_registry import resolve_metric_definition
from app.domains.projects import load_project
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalRun,
    GateHumanReview,
    PipelineRun,
    QualityGateDecision,
    QualityGatePolicy,
)
from app.models.base import utcnow
from .policy import CompiledGatePolicy, compile_gate_policy, evaluate_run_gate

RunTransitionFn = Callable[[Any, Any, PipelineRun, str, str], None]


def _load_pipeline_run(db, ctx, run_id: str) -> PipelineRun:
    return one(db, scoped(ctx, PipelineRun).where(PipelineRun.id == run_id))


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


class _ReviewTimedOutInTx(Exception):
    """Internal sentinel to roll back idempotency savepoint before atomic timeout settlement."""


def _case_unknown_reasons(case_result: EvalCaseResult) -> list[str]:
    if case_result.derived_status == "UNKNOWN":
        return ["UNKNOWN_REQUIRED_OUTCOME"]
    evidence = (
        case_result.evidence_json if isinstance(case_result.evidence_json, dict) else {}
    )
    for sample in evidence.get("aof_trials") or ():
        if isinstance(sample, dict) and sample.get("derived_status") == "UNKNOWN":
            return ["UNKNOWN_REQUIRED_OUTCOME"]
    return []


def _has_high_trial_variance(
    rules: Sequence[Any], eval_run: EvalRun, max_stddev: Decimal | None
) -> bool:
    if max_stddev is None or not isinstance(eval_run.trial_stats_json, dict):
        return False
    metrics_stats = eval_run.trial_stats_json.get("metrics") or {}
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("source") not in (
            "EVAL",
            "BASELINE_DELTA",
        ):
            continue
        metric_name = str(rule.get("metric", ""))
        defn = resolve_metric_definition(metric_name)
        if defn is None or not defn.requires_llm:
            continue
        stat = metrics_stats.get(metric_name)
        sd = _dec(stat.get("stddev")) if isinstance(stat, dict) else None
        if sd is not None and sd > max_stddev:
            return True
    return False


def _policy_requires_citation_support(compiled_policy: CompiledGatePolicy) -> bool:
    if compiled_policy.risk_tier == "HIGH_RISK_PRODUCTION":
        return True
    return any(
        isinstance(r, Mapping)
        and r.get("source") in ("EVAL", "BASELINE_DELTA")
        and str(r.get("metric", "")) == "CitationSupportRate"
        for r in compiled_policy.rules
    )


def _citation_uncertainty_reasons(
    case_result: EvalCaseResult, compiled_policy: CompiledGatePolicy
) -> list[str]:
    if case_result.derived_status == "UNKNOWN":
        return ["UNKNOWN_REQUIRED_OUTCOME"]
    if (
        _policy_requires_citation_support(compiled_policy)
        and citation_report_outcome(case_result.citation_verification_json) == "UNVERIFIED"
    ):
        return ["UNKNOWN_REQUIRED_OUTCOME"]
    return []


def _redact_pending_cases(
    pending_cases: list[dict[str, Any]], redactor: Any | None
) -> list[dict[str, Any]]:
    if redactor is None:
        return [dict(item) for item in pending_cases]
    cleaned: list[dict[str, Any]] = []
    for item in pending_cases:
        row = dict(item)
        if isinstance(row.get("case_key"), str):
            row["case_key"] = redactor.redact(row["case_key"])
        cleaned.append(row)
    return cleaned


def _case_review_reasons(
    case_result: EvalCaseResult,
    *,
    is_critical: bool,
    requires_authoritative_verification: bool,
    evaluation_mode: str | None = None,
    compiled_policy: CompiledGatePolicy,
) -> list[str]:
    reasons: list[str] = []
    if compiled_policy.uses_llm_metrics:
        reasons = _case_unknown_reasons(case_result)
        if (
            _policy_requires_citation_support(compiled_policy)
            and citation_report_outcome(case_result.citation_verification_json) == "UNVERIFIED"
            and "UNKNOWN_REQUIRED_OUTCOME" not in reasons
        ):
            reasons.append("UNKNOWN_REQUIRED_OUTCOME")
    elif compiled_policy.uses_citations:
        reasons = _citation_uncertainty_reasons(case_result, compiled_policy)
    effective_status = case_result.derived_status or case_result.status
    if (
        (
            requires_authoritative_verification
            or is_critical
            or evaluation_mode in ("HYBRID", "SEMANTIC_OR_HUMAN")
        )
        and effective_status == "UNKNOWN"
        and "UNKNOWN_REQUIRED_OUTCOME" not in reasons
    ):
        reasons.append("UNKNOWN_REQUIRED_OUTCOME")
    return reasons


def evaluate_review_triggers(
    db,
    ctx,
    *,
    policy: QualityGatePolicy,
    eval_run: EvalRun | None,
    redactor=None,
    compiled: CompiledGatePolicy | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Identify mandatory human review triggers inside GATE_EVALUATING.

    Required cases (critical or requiring authoritative verification) whose derived status is
    UNKNOWN always trigger review under any enabled policy. Non-required cases trigger review
    only when the policy uses Judge or citation-support rules.
    """
    compiled_policy = compiled or compile_gate_policy(policy)
    if not compiled_policy.enabled or eval_run is None or eval_run.status != "COMPLETED":
        return [], []

    max_stddev = compiled_policy.max_trial_stddev
    reasons: list[str] = []
    pending_cases: list[dict[str, Any]] = []

    rows = db.execute(
        scoped(ctx, EvalCaseResult)
        .add_columns(
            EvalCase.case_key,
            EvalCase.is_critical,
            EvalCase.requires_authoritative_verification,
            EvalCase.evaluation_mode,
        )
        .join(EvalCase, EvalCase.id == EvalCaseResult.case_id)
        .where(
            EvalCase.workspace_id == ctx.workspace_id,
            EvalCaseResult.eval_run_id == eval_run.id,
        )
        .order_by(EvalCase.case_key)
    ).all()

    for case_result, case_key, is_critical, requires_auth, evaluation_mode in rows:
        case_reasons = _case_review_reasons(
            case_result,
            is_critical=bool(is_critical),
            requires_authoritative_verification=bool(requires_auth),
            evaluation_mode=evaluation_mode,
            compiled_policy=compiled_policy,
        )
        if not case_reasons:
            continue
        for reason in case_reasons:
            if reason not in reasons:
                reasons.append(reason)
        pending_cases.append(
            {
                "case_key": redactor.redact(case_key) if redactor is not None else case_key,
                "case_result_id": case_result.id,
                "derived_status": case_result.derived_status or case_result.status,
                "reasons": case_reasons,
            }
        )

    if compiled_policy.uses_llm_metrics:
        if _has_high_trial_variance(compiled_policy.rules, eval_run, max_stddev):
            reasons.append("HIGH_VARIANCE")
        if compiled_policy.requires_mandatory_human_review:
            reasons.append("HIGH_RISK_MANDATORY_REVIEW")

    return reasons, pending_cases


def resolve_review_triggers_for_decision(
    db,
    ctx,
    *,
    policy: QualityGatePolicy,
    decision: QualityGateDecision,
    eval_run: EvalRun | None,
    eval_disabled: bool = False,
    redactor=None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Resolve pending human review triggers with deterministic TEST-rule FAIL and hard-ERROR precedence."""
    if eval_disabled:
        return [], []
    if decision.verdict == "ERROR" and decision.error_classification not in (
        "UNKNOWN_REQUIRED_OUTCOME",
        "UNCOMPUTABLE_METRIC",
    ):
        return [], []
    compiled = compile_gate_policy(policy)
    trigger_reasons, pending_cases = evaluate_review_triggers(
        db, ctx, policy=policy, eval_run=eval_run, redactor=redactor, compiled=compiled
    )
    if not trigger_reasons:
        return [], []
    if (
        decision.verdict == "ERROR"
        and decision.error_classification == "UNCOMPUTABLE_METRIC"
    ):
        run = db.scalar(
            scoped(ctx, PipelineRun).where(PipelineRun.id == decision.pipeline_run_id)
        )
        if run is None or eval_run is None:
            return [], []
        _, post_review_delivery = evaluate_run_gate(
            db,
            ctx,
            run,
            policy,
            False,
            eval_run,
            unknown_required_approved=("UNKNOWN_REQUIRED_OUTCOME" in trigger_reasons),
            allow_short_circuit_bounds=True,
            allow_optimistic_review_bounds=True,
        )
        if post_review_delivery != "SUCCEEDED":
            return [], []
        return trigger_reasons, pending_cases
    if decision.verdict == "FAIL":
        test_failed = any(
            isinstance(item, dict)
            and item.get("id") in compiled.test_rule_ids
            and item.get("outcome") in ("FAIL", "ERROR")
            for item in (decision.rule_results_json or [])
        )
        if "UNKNOWN_REQUIRED_OUTCOME" not in trigger_reasons or test_failed:
            return [], []
    return trigger_reasons, pending_cases


def ensure_pending_review(
    db,
    ctx,
    *,
    run,
    policy: QualityGatePolicy,
    eval_run: EvalRun | None,
    trigger_reasons: list[str],
    pending_cases: list[dict[str, Any]],
    redactor=None,
) -> GateHumanReview:
    existing = db.scalar(
        scoped(ctx, GateHumanReview).where(GateHumanReview.pipeline_run_id == run.id)
    )
    if existing is not None:
        return existing
    timeout_minutes = compile_gate_policy(policy).human_review_timeout_minutes
    sanitized_cases = _redact_pending_cases(pending_cases, redactor)
    review = GateHumanReview(
        workspace_id=ctx.workspace_id,
        project_id=run.project_id,
        pipeline_run_id=run.id,
        policy_id=policy.id,
        eval_run_id=eval_run.id if eval_run else None,
        status="PENDING",
        trigger_reasons_json=trigger_reasons,
        pending_cases_json=sanitized_cases,
        due_at=utcnow() + timedelta(minutes=timeout_minutes),
    )
    db.add(review)
    db.flush()
    append(
        db,
        ctx,
        "gate_human_review.open",
        "gate_human_review",
        review.id,
        details={
            "pipeline_run_id": run.id,
            "trigger_reasons": trigger_reasons,
            "pending_case_count": len(pending_cases),
            "due_at": review.due_at.isoformat(),
        },
    )
    return review


def settle_timed_out_review(
    db,
    ctx,
    run,
    review: GateHumanReview,
    *,
    on_run_transition: RunTransitionFn,
) -> QualityGateDecision | None:
    """Settle an overdue PENDING human review to TIMED_OUT and non-waivable ERROR."""
    if on_run_transition is None:
        raise ServiceError(500, "MISCONFIGURED", "Pipeline run transition hook is required")
    if review.status != "PENDING" or utcnow() < review.due_at:
        return None
    review.status = "TIMED_OUT"
    existing_decision = db.scalar(
        scoped(ctx, QualityGateDecision).where(
            QualityGateDecision.pipeline_run_id == run.id
        )
    )
    if existing_decision is None:
        decision = QualityGateDecision(
            workspace_id=ctx.workspace_id,
            pipeline_run_id=run.id,
            policy_id=review.policy_id,
            eval_run_id=review.eval_run_id,
            baseline_eval_run_id=run.baseline_eval_run_id,
            verdict="ERROR",
            comparability="NO_BASELINE",
            rule_results_json=[],
            error_classification="HUMAN_REVIEW_TIMEOUT",
        )
        db.add(decision)
    else:
        decision = existing_decision
    append(
        db,
        ctx,
        "gate_human_review.timeout",
        "gate_human_review",
        review.id,
        details={"pipeline_run_id": run.id, "due_at": review.due_at.isoformat()},
    )
    if run.status == "GATE_EVALUATING":
        on_run_transition(db, ctx, run, "GATE_BLOCKED", "HUMAN_REVIEW_TIMEOUT")
    db.flush()
    return decision


def settle_pending_review_timeout_for_run(
    db,
    ctx,
    run: PipelineRun,
    *,
    on_run_transition: RunTransitionFn,
) -> QualityGateDecision | None:
    """Check and settle any overdue PENDING GateHumanReview for a run inside GATE_EVALUATING."""
    pending_review = db.scalar(
        scoped(ctx, GateHumanReview).where(GateHumanReview.pipeline_run_id == run.id)
    )
    if pending_review is None or pending_review.status != "PENDING":
        return None
    return settle_timed_out_review(
        db, ctx, run, pending_review, on_run_transition=on_run_transition
    )


def load_run_gate_review(db, ctx, run_id: str) -> GateHumanReview:
    _load_pipeline_run(db, ctx, run_id)
    return one(
        db, scoped(ctx, GateHumanReview).where(GateHumanReview.pipeline_run_id == run_id)
    )


def list_project_gate_reviews(
    db, ctx, project_id: str, status: str | None, page: int, size: int, view_fn
):
    load_project(db, ctx, project_id)
    query = scoped(ctx, GateHumanReview).where(
        GateHumanReview.project_id == project_id
    )
    if status:
        query = query.where(GateHumanReview.status == status)
    query = query.order_by(GateHumanReview.created_at.desc(), GateHumanReview.id.desc())
    return page_rows(db, query, page, size, view_fn)


def adjudicate_gate_review(
    db,
    ctx,
    run_id: str,
    *,
    decision_action: str,
    note: str,
    expected_version: int,
    idempotency_key: str | None,
    view_fn,
    redactor=None,
    on_run_transition: RunTransitionFn,
):
    """Human-admin adjudication of a PENDING GateHumanReview inside GATE_EVALUATING."""
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()
    if on_run_transition is None:
        raise ServiceError(500, "MISCONFIGURED", "Pipeline run transition hook is required")

    # Settle overdue timeouts OUTSIDE the idempotency reservation callback so we never commit
    # a provisional response_status=0 idempotency row on error (F20).
    pre_run = _load_pipeline_run(db, ctx, run_id)
    pre_review = one(
        db,
        scoped(ctx, GateHumanReview).where(
            GateHumanReview.pipeline_run_id == pre_run.id
        ),
    )
    if pre_review.status == "TIMED_OUT":
        raise ServiceError(
            409,
            "HUMAN_REVIEW_TIMEOUT",
            "Human review deadline expired; run settled to non-waivable ERROR",
        )
    if (
        pre_review.status == "PENDING"
        and pre_run.status == "GATE_EVALUATING"
        and utcnow() >= pre_review.due_at
    ):
        settle_timed_out_review(
            db, ctx, pre_run, pre_review, on_run_transition=on_run_transition
        )
        db.commit()
        raise ServiceError(
            409,
            "HUMAN_REVIEW_TIMEOUT",
            "Human review deadline expired; run settled to non-waivable ERROR",
        )

    cleaned_note = note.strip()
    if redactor is not None:
        cleaned_note = redactor.redact(cleaned_note)

    def accept():
        run = _load_pipeline_run(db, ctx, run_id)
        review = one(
            db,
            scoped(ctx, GateHumanReview).where(
                GateHumanReview.pipeline_run_id == run.id
            ),
        )
        if review.version_no != expected_version:
            raise ServiceError(409, "STALE_VERSION", "Gate review version mismatch")
        if review.status == "TIMED_OUT":
            raise ServiceError(
                409,
                "HUMAN_REVIEW_TIMEOUT",
                "Human review deadline expired; run settled to non-waivable ERROR",
            )
        if review.status != "PENDING" or run.status != "GATE_EVALUATING":
            raise conflict("Gate human review is not pending adjudication")
        now = utcnow()
        # P2R-12: Re-check deadline atomically inside the idempotency savepoint; on expiry
        # roll back the savepoint so no response_status=0 idempotency placeholder is committed.
        if now >= review.due_at:
            raise _ReviewTimedOutInTx()

        policy = one(
            db,
            scoped(ctx, QualityGatePolicy).where(QualityGatePolicy.id == run.policy_id),
        )
        eval_run = (
            db.scalar(scoped(ctx, EvalRun).where(EvalRun.id == review.eval_run_id))
            if review.eval_run_id
            else None
        )

        review.decided_by = ctx.principal.id
        review.decided_at = now
        review.decision_note = cleaned_note

        if decision_action == "REJECT":
            review.status = "REJECTED"
            gate_decision = QualityGateDecision(
                workspace_id=ctx.workspace_id,
                pipeline_run_id=run.id,
                policy_id=policy.id,
                eval_run_id=eval_run.id if eval_run else None,
                baseline_eval_run_id=run.baseline_eval_run_id,
                verdict="FAIL",
                comparability="NO_BASELINE",
                rule_results_json=[
                    {
                        "id": "human-review",
                        "observed": "REJECTED",
                        "threshold": "APPROVED",
                        "outcome": "FAIL",
                        "reason": review.decision_note,
                    }
                ],
                error_classification=None,
            )
            db.add(gate_decision)
            next_status = "GATE_BLOCKED"
            cause = "HUMAN_REVIEW_REJECTED"
        else:
            review.status = "APPROVED"
            approved_unknown = "UNKNOWN_REQUIRED_OUTCOME" in (
                review.trigger_reasons_json or []
            )
            gate_decision, next_status = evaluate_run_gate(
                db,
                ctx,
                run,
                policy,
                False,
                eval_run,
                missing_report=(eval_run is None),
                eval_disabled=False,
                unknown_required_approved=approved_unknown,
                allow_short_circuit_bounds=True,
            )
            db.add(gate_decision)
            cause = f"HUMAN_REVIEW_APPROVED:{gate_decision.verdict}"

        on_run_transition(db, ctx, run, next_status, cause)

        append(
            db,
            ctx,
            "gate_human_review.adjudicate",
            "gate_human_review",
            review.id,
            details={
                "pipeline_run_id": run.id,
                "decision": review.status,
                "gate_verdict": gate_decision.verdict,
                "run_status": run.status,
            },
        )
        db.flush()
        return Acceptance(review.id, 200, view_fn(review, gate_decision, run.status))

    try:
        res = IdempotencyService(db).execute(
            ctx,
            "gate_human_review.adjudicate",
            idempotency_key or "",
            f"/runs/{run_id}/gate-review/adjudicate",
            {
                "decision": decision_action,
                "note": cleaned_note,
                "version_no": expected_version,
            },
            {},
            accept,
        )
    except _ReviewTimedOutInTx:
        t_run = _load_pipeline_run(db, ctx, run_id)
        t_review = one(
            db,
            scoped(ctx, GateHumanReview).where(
                GateHumanReview.pipeline_run_id == t_run.id
            ),
        )
        if t_review.status == "PENDING" and t_run.status == "GATE_EVALUATING":
            settle_timed_out_review(
                db, ctx, t_run, t_review, on_run_transition=on_run_transition
            )
            db.commit()
        raise ServiceError(
            409,
            "HUMAN_REVIEW_TIMEOUT",
            "Human review deadline expired; run settled to non-waivable ERROR",
        ) from None
    db.commit()
    return res.body
