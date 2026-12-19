"""Quality gates domain project deletion inspection and purge operations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models import (
    GateHumanReview,
    GateWaiver,
    QualityGateDecision,
    QualityGatePolicy,
)


def is_default_untouched_policy(row: QualityGatePolicy) -> bool:
    """Return True only when row strictly matches the untouched auto-initialized rev-1 policy."""
    return (
        row.revision == 1
        and row.enabled is False
        and row.block_warning is False
        and row.allow_skipped_eval is False
        and row.risk_tier == "STANDARD_PRODUCTION"
        and row.calibration_preset_json is None
        and row.human_review_timeout_minutes == 1440
        and isinstance(row.rules_json, list)
        and len(row.rules_json) == 0
    )


def project_deletion_info(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    run_ids: list[str],
    eval_run_ids: list[str],
) -> dict[str, Any]:
    policies = list(
        db.scalars(
            scoped(ctx, QualityGatePolicy).where(
                QualityGatePolicy.project_id == project_id
            )
        )
    )
    policy_ids = [p.id for p in policies]
    custom_policy_count = sum(1 for p in policies if not is_default_untouched_policy(p))
    has_custom_policy = custom_policy_count > 0 or len(policies) > 1

    decision_ids = (
        list(
            db.scalars(
                scoped(ctx, QualityGateDecision)
                .with_only_columns(QualityGateDecision.id)
                .where(QualityGateDecision.pipeline_run_id.in_(run_ids))
            )
        )
        if run_ids
        else []
    )
    waiver_ids = (
        list(
            db.scalars(
                scoped(ctx, GateWaiver)
                .with_only_columns(GateWaiver.id)
                .where(GateWaiver.decision_id.in_(decision_ids))
            )
        )
        if decision_ids
        else []
    )
    reviews = list(
        db.scalars(
            scoped(ctx, GateHumanReview).where(
                GateHumanReview.project_id == project_id
            )
        )
    )
    pending_reviews = [r for r in reviews if r.status == "PENDING"]

    blockers: list[dict[str, Any]] = []
    if pending_reviews:
        blockers.append(
            {
                "code": "PENDING_GATE_HUMAN_REVIEW",
                "count": len(pending_reviews),
                "message": "Resolve pending quality gate human reviews first",
            }
        )

    foreign_refs: list[dict[str, Any]] = []
    dec_conds = []
    if policy_ids:
        dec_conds.append(QualityGateDecision.policy_id.in_(policy_ids))
    if eval_run_ids:
        dec_conds.append(QualityGateDecision.eval_run_id.in_(eval_run_ids))
        dec_conds.append(QualityGateDecision.baseline_eval_run_id.in_(eval_run_ids))
    if dec_conds:
        ext_dec_q = (
            scoped(ctx, QualityGateDecision)
            .with_only_columns(QualityGateDecision.id)
            .where(or_(*dec_conds))
        )
        if decision_ids:
            ext_dec_q = ext_dec_q.where(QualityGateDecision.id.not_in(decision_ids))
        ext_dec = len(list(db.scalars(ext_dec_q)))
        if ext_dec:
            foreign_refs.append(
                {
                    "code": "FOREIGN_GATE_DECISION_REFERENCE",
                    "count": ext_dec,
                    "message": "Another project's gate decision references this project's policy or eval run",
                }
            )
    rev_conds = []
    if policy_ids:
        rev_conds.append(GateHumanReview.policy_id.in_(policy_ids))
    if run_ids:
        rev_conds.append(GateHumanReview.pipeline_run_id.in_(run_ids))
    if eval_run_ids:
        rev_conds.append(GateHumanReview.eval_run_id.in_(eval_run_ids))
    if rev_conds:
        ext_rev = len(
            list(
                db.scalars(
                    scoped(ctx, GateHumanReview)
                    .with_only_columns(GateHumanReview.id)
                    .where(
                        GateHumanReview.project_id != project_id,
                        or_(*rev_conds),
                    )
                )
            )
        )
        if ext_rev:
            foreign_refs.append(
                {
                    "code": "FOREIGN_GATE_REVIEW_REFERENCE",
                    "count": ext_rev,
                    "message": "Another project's gate review references this project's resources",
                }
            )

    return {
        "policy_ids": policy_ids,
        "decision_ids": decision_ids,
        "waiver_ids": waiver_ids,
        "review_ids": [r.id for r in reviews],
        "has_custom_policy": has_custom_policy,
        "counts": {
            "quality_gate_policies": len(policy_ids),
            "custom_gate_policies": custom_policy_count,
            "quality_gate_decisions": len(decision_ids),
            "gate_waivers": len(waiver_ids),
            "gate_human_reviews": len(reviews),
        },
        "blockers": blockers,
        "foreign_refs": foreign_refs,
    }


def purge_project_decisions_and_reviews(
    db: Session, ctx: AccessContext, project_id: str, run_ids: list[str]
) -> dict[str, int]:
    decision_ids = (
        list(
            db.scalars(
                scoped(ctx, QualityGateDecision)
                .with_only_columns(QualityGateDecision.id)
                .where(QualityGateDecision.pipeline_run_id.in_(run_ids))
            )
        )
        if run_ids
        else []
    )
    waivers_deleted = 0
    if decision_ids:
        waivers_deleted = exec_rowcount(
            db,
            delete(GateWaiver).where(
                GateWaiver.workspace_id == ctx.workspace_id,
                GateWaiver.decision_id.in_(decision_ids),
            ),
        )
    reviews_deleted = exec_rowcount(
        db,
        delete(GateHumanReview).where(
            GateHumanReview.workspace_id == ctx.workspace_id,
            GateHumanReview.project_id == project_id,
        ),
    )
    decisions_deleted = 0
    if decision_ids:
        decisions_deleted = exec_rowcount(
            db,
            delete(QualityGateDecision).where(
                QualityGateDecision.workspace_id == ctx.workspace_id,
                QualityGateDecision.id.in_(decision_ids),
            ),
        )
    db.flush()
    return {
        "gate_waivers": waivers_deleted,
        "gate_human_reviews": reviews_deleted,
        "quality_gate_decisions": decisions_deleted,
    }


def purge_project_policies(
    db: Session, ctx: AccessContext, project_id: str
) -> dict[str, int]:
    deleted = exec_rowcount(
        db,
        delete(QualityGatePolicy).where(
            QualityGatePolicy.workspace_id == ctx.workspace_id,
            QualityGatePolicy.project_id == project_id,
        ),
    )
    db.flush()
    return {"quality_gate_policies": deleted}
