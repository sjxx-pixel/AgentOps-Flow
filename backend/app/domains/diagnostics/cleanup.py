"""Diagnostics domain project deletion inspection and purge operations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models import DiagnosticReport, PipelineRun


def project_deletion_info(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    run_ids: list[str],
    eval_run_ids: list[str],
) -> dict[str, Any]:
    diagnostic_ids = (
        list(
            db.scalars(
                scoped(ctx, DiagnosticReport)
                .with_only_columns(DiagnosticReport.id)
                .where(DiagnosticReport.pipeline_run_id.in_(run_ids))
            )
        )
        if run_ids
        else []
    )
    foreign_refs: list[dict[str, Any]] = []
    if eval_run_ids:
        ext_count = len(
            list(
                db.scalars(
                    scoped(ctx, DiagnosticReport)
                    .join(
                        PipelineRun,
                        (PipelineRun.workspace_id == DiagnosticReport.workspace_id)
                        & (PipelineRun.id == DiagnosticReport.pipeline_run_id),
                    )
                    .with_only_columns(DiagnosticReport.id)
                    .where(
                        PipelineRun.project_id != project_id,
                        DiagnosticReport.eval_run_id.in_(eval_run_ids),
                    )
                )
            )
        )
        if ext_count:
            foreign_refs.append(
                {
                    "code": "FOREIGN_DIAGNOSTIC_REFERENCE",
                    "count": ext_count,
                    "message": "Another project's diagnostic report references this project's evaluation run",
                }
            )
    return {
        "diagnostic_ids": diagnostic_ids,
        "counts": {"diagnostic_reports": len(diagnostic_ids)},
        "blockers": [],
        "foreign_refs": foreign_refs,
    }


def purge_project(
    db: Session, ctx: AccessContext, run_ids: list[str]
) -> dict[str, int]:
    if not run_ids:
        return {"diagnostic_reports": 0}
    deleted = exec_rowcount(
        db,
        delete(DiagnosticReport).where(
            DiagnosticReport.workspace_id == ctx.workspace_id,
            DiagnosticReport.pipeline_run_id.in_(run_ids),
        ),
    )
    db.flush()
    return {"diagnostic_reports": deleted}
