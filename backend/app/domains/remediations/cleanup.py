"""Remediation domain project deletion inspection and purge operations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models import RemediationProposal

ACTIVE_PROPOSAL_STATUSES = ("DRAFT", "VERIFYING")


def project_deletion_info(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    run_ids: list[str],
    diagnostic_ids: list[str],
    policy_ids: list[str],
) -> dict[str, Any]:
    rows = list(
        db.scalars(
            scoped(ctx, RemediationProposal).where(
                RemediationProposal.project_id == project_id
            )
        )
    )
    proposal_ids = [r.id for r in rows]
    active = [r for r in rows if r.status in ACTIVE_PROPOSAL_STATUSES]
    blockers: list[dict[str, Any]] = []
    if active:
        blockers.append(
            {
                "code": "ACTIVE_REMEDIATION_PROPOSAL",
                "count": len(active),
                "message": "Wait for active remediation proposals to complete or cancel them first",
            }
        )
    foreign_conds = []
    if run_ids:
        foreign_conds.append(RemediationProposal.source_run_id.in_(run_ids))
        foreign_conds.append(RemediationProposal.verification_run_id.in_(run_ids))
    if diagnostic_ids:
        foreign_conds.append(RemediationProposal.diagnostic_report_id.in_(diagnostic_ids))
    if policy_ids:
        foreign_conds.append(RemediationProposal.replay_policy_id.in_(policy_ids))
    foreign_refs: list[dict[str, Any]] = []
    if foreign_conds:
        ext_count = len(
            list(
                db.scalars(
                    scoped(ctx, RemediationProposal)
                    .with_only_columns(RemediationProposal.id)
                    .where(
                        RemediationProposal.project_id != project_id,
                        or_(*foreign_conds),
                    )
                )
            )
        )
        if ext_count:
            foreign_refs.append(
                {
                    "code": "FOREIGN_REMEDIATION_REFERENCE",
                    "count": ext_count,
                    "message": "Another project's remediation proposal references this project's resources",
                }
            )
    return {
        "proposal_ids": proposal_ids,
        "counts": {"remediation_proposals": len(proposal_ids)},
        "blockers": blockers,
        "foreign_refs": foreign_refs,
    }


def purge_project(db: Session, ctx: AccessContext, project_id: str) -> dict[str, int]:
    deleted = exec_rowcount(
        db,
        delete(RemediationProposal).where(
            RemediationProposal.workspace_id == ctx.workspace_id,
            RemediationProposal.project_id == project_id,
        ),
    )
    db.flush()
    return {"remediation_proposals": deleted}
