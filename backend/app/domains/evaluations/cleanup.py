"""Evaluations domain project deletion inspection and purge operations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_, update
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models import (
    EvalCallRecord,
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalExecution,
    EvalRun,
    JudgeCalibration,
)
from app.models.base import utcnow


def project_deletion_info(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    run_ids: list[str],
    artifact_ids: list[str],
) -> dict[str, Any]:
    now = utcnow()
    dataset_ids = list(
        db.scalars(
            scoped(ctx, EvalDataset)
            .with_only_columns(EvalDataset.id)
            .where(EvalDataset.project_id == project_id)
        )
    )
    dataset_version_ids = (
        list(
            db.scalars(
                scoped(ctx, EvalDatasetVersion)
                .with_only_columns(EvalDatasetVersion.id)
                .where(EvalDatasetVersion.dataset_id.in_(dataset_ids))
            )
        )
        if dataset_ids
        else []
    )
    case_ids = (
        list(
            db.scalars(
                scoped(ctx, EvalCase)
                .with_only_columns(EvalCase.id)
                .where(EvalCase.dataset_version_id.in_(dataset_version_ids))
            )
        )
        if dataset_version_ids
        else []
    )
    executions = list(
        db.scalars(
            scoped(ctx, EvalExecution).where(EvalExecution.project_id == project_id)
        )
    )
    execution_ids = [e.id for e in executions]
    eval_runs = list(
        db.scalars(scoped(ctx, EvalRun).where(EvalRun.project_id == project_id))
    )
    eval_run_ids = [r.id for r in eval_runs]
    case_result_ids = (
        list(
            db.scalars(
                scoped(ctx, EvalCaseResult)
                .with_only_columns(EvalCaseResult.id)
                .where(EvalCaseResult.eval_run_id.in_(eval_run_ids))
            )
        )
        if eval_run_ids
        else []
    )
    call_record_ids = (
        list(
            db.scalars(
                scoped(ctx, EvalCallRecord)
                .with_only_columns(EvalCallRecord.id)
                .where(EvalCallRecord.eval_run_id.in_(eval_run_ids))
            )
        )
        if eval_run_ids
        else []
    )
    calibrations = list(
        db.scalars(
            scoped(ctx, JudgeCalibration).where(
                JudgeCalibration.project_id == project_id
            )
        )
    )
    calibration_ids = [c.id for c in calibrations]

    active_eval_runs = [r for r in eval_runs if r.status in ("PENDING", "RUNNING")]
    active_executions = [
        e for e in executions if e.status == "ISSUED" and e.expires_at > now
    ]
    blockers: list[dict[str, Any]] = []
    if active_eval_runs:
        blockers.append(
            {
                "code": "ACTIVE_EVAL_RUN",
                "count": len(active_eval_runs),
                "message": "Wait for running or pending evaluation runs to finish first",
            }
        )
    if active_executions:
        blockers.append(
            {
                "code": "ACTIVE_EVAL_EXECUTION",
                "count": len(active_executions),
                "message": "Wait for active attested evaluation executions to complete or expire",
            }
        )

    foreign_refs = _collect_foreign_eval_refs(
        db,
        ctx,
        project_id,
        dataset_version_ids=dataset_version_ids,
        case_ids=case_ids,
        eval_run_ids=eval_run_ids,
        case_result_ids=case_result_ids,
        execution_ids=execution_ids,
        calibration_ids=calibration_ids,
        run_ids=run_ids,
        artifact_ids=artifact_ids,
    )
    return {
        "dataset_ids": dataset_ids,
        "dataset_version_ids": dataset_version_ids,
        "case_ids": case_ids,
        "eval_run_ids": eval_run_ids,
        "case_result_ids": case_result_ids,
        "call_record_ids": call_record_ids,
        "execution_ids": execution_ids,
        "calibration_ids": calibration_ids,
        "counts": {
            "eval_datasets": len(dataset_ids),
            "eval_dataset_versions": len(dataset_version_ids),
            "eval_cases": len(case_ids),
            "eval_executions": len(execution_ids),
            "eval_runs": len(eval_run_ids),
            "eval_case_results": len(case_result_ids),
            "eval_call_records": len(call_record_ids),
            "judge_calibrations": len(calibration_ids),
        },
        "blockers": blockers,
        "foreign_refs": foreign_refs,
    }


def _count_foreign_rows(db: Session, ctx: AccessContext, model, project_id: str, conds: list[Any]) -> int:
    if not conds:
        return 0
    return len(
        list(
            db.scalars(
                scoped(ctx, model)
                .with_only_columns(model.id)
                .where(model.project_id != project_id, or_(*conds))
            )
        )
    )


def _collect_foreign_eval_refs(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    dataset_version_ids: list[str],
    case_ids: list[str],
    eval_run_ids: list[str],
    case_result_ids: list[str],
    execution_ids: list[str],
    calibration_ids: list[str],
    run_ids: list[str],
    artifact_ids: list[str],
) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []

    def _add(code: str, count: int, message: str) -> None:
        if count > 0:
            refs.append({"code": code, "count": count, "message": message})

    er_conds = [
        cond
        for vals, cond in (
            (dataset_version_ids, EvalRun.dataset_version_id.in_(dataset_version_ids)),
            (eval_run_ids, EvalRun.cache_source_eval_run_id.in_(eval_run_ids)),
            (execution_ids, EvalRun.execution_id.in_(execution_ids)),
            (calibration_ids, EvalRun.judge_calibration_id.in_(calibration_ids)),
            (run_ids, EvalRun.pipeline_run_id.in_(run_ids)),
        )
        if vals
    ]
    _add(
        "FOREIGN_EVAL_RUN_REFERENCE",
        _count_foreign_rows(db, ctx, EvalRun, project_id, er_conds),
        "Another project's evaluation run references this project's dataset, run, or calibration",
    )

    ex_conds = [
        cond
        for vals, cond in (
            (dataset_version_ids, EvalExecution.dataset_version_id.in_(dataset_version_ids)),
            (run_ids, EvalExecution.pipeline_run_id.in_(run_ids)),
            (artifact_ids, EvalExecution.dataset_artifact_id.in_(artifact_ids)),
        )
        if vals
    ]
    _add(
        "FOREIGN_EVAL_EXECUTION_REFERENCE",
        _count_foreign_rows(db, ctx, EvalExecution, project_id, ex_conds),
        "Another project's evaluation execution references this project's resources",
    )

    cal_conds = [
        cond
        for vals, cond in (
            (dataset_version_ids, JudgeCalibration.calibration_dataset_version_id.in_(dataset_version_ids)),
            (eval_run_ids, JudgeCalibration.source_eval_run_id.in_(eval_run_ids)),
        )
        if vals
    ]
    _add(
        "FOREIGN_CALIBRATION_REFERENCE",
        _count_foreign_rows(db, ctx, JudgeCalibration, project_id, cal_conds),
        "Another project's judge calibration references this project's dataset or eval run",
    )

    cr_conds = [
        cond
        for vals, cond in (
            (case_ids, EvalCaseResult.case_id.in_(case_ids)),
            (artifact_ids, EvalCaseResult.actual_output_artifact_id.in_(artifact_ids)),
            (artifact_ids, EvalCaseResult.raw_evidence_artifact_id.in_(artifact_ids)),
        )
        if vals
    ]
    if cr_conds:
        cr_q = (
            scoped(ctx, EvalCaseResult)
            .join(
                EvalRun,
                (EvalRun.workspace_id == EvalCaseResult.workspace_id)
                & (EvalRun.id == EvalCaseResult.eval_run_id),
            )
            .with_only_columns(EvalCaseResult.id)
            .where(EvalRun.project_id != project_id, or_(*cr_conds))
        )
        _add(
            "FOREIGN_EVAL_CASE_RESULT_REFERENCE",
            len(list(db.scalars(cr_q))),
            "Another project's evaluation case result references this project's case or artifact",
        )

    rec_conds = [
        cond
        for vals, cond in (
            (artifact_ids, EvalCallRecord.raw_artifact_id.in_(artifact_ids)),
            (case_result_ids, EvalCallRecord.case_result_id.in_(case_result_ids)),
        )
        if vals
    ]
    if rec_conds:
        rec_q = (
            scoped(ctx, EvalCallRecord)
            .join(
                EvalRun,
                (EvalRun.workspace_id == EvalCallRecord.workspace_id)
                & (EvalRun.id == EvalCallRecord.eval_run_id),
            )
            .with_only_columns(EvalCallRecord.id)
            .where(EvalRun.project_id != project_id, or_(*rec_conds))
        )
        _add(
            "FOREIGN_EVAL_CALL_RECORD_REFERENCE",
            len(list(db.scalars(rec_q))),
            "Another project's evaluation call record references this project's case result or artifact",
        )

    return refs


def clear_back_references(db: Session, ctx: AccessContext, project_id: str) -> None:
    db.execute(
        update(EvalRun)
        .where(
            EvalRun.workspace_id == ctx.workspace_id,
            EvalRun.project_id == project_id,
        )
        .values(cache_source_eval_run_id=None, judge_calibration_id=None)
    )
    db.execute(
        update(JudgeCalibration)
        .where(
            JudgeCalibration.workspace_id == ctx.workspace_id,
            JudgeCalibration.project_id == project_id,
        )
        .values(source_eval_run_id=None)
    )
    db.flush()


def purge_project(db: Session, ctx: AccessContext, project_id: str) -> dict[str, int]:
    eval_run_ids = list(
        db.scalars(
            scoped(ctx, EvalRun)
            .with_only_columns(EvalRun.id)
            .where(EvalRun.project_id == project_id)
        )
    )
    dataset_ids = list(
        db.scalars(
            scoped(ctx, EvalDataset)
            .with_only_columns(EvalDataset.id)
            .where(EvalDataset.project_id == project_id)
        )
    )
    dataset_version_ids = (
        list(
            db.scalars(
                scoped(ctx, EvalDatasetVersion)
                .with_only_columns(EvalDatasetVersion.id)
                .where(EvalDatasetVersion.dataset_id.in_(dataset_ids))
            )
        )
        if dataset_ids
        else []
    )
    counts: dict[str, int] = {}
    counts["eval_call_records"] = (
        exec_rowcount(
            db,
            delete(EvalCallRecord).where(
                EvalCallRecord.workspace_id == ctx.workspace_id,
                EvalCallRecord.eval_run_id.in_(eval_run_ids),
            ),
        )
        if eval_run_ids
        else 0
    )
    counts["eval_case_results"] = (
        exec_rowcount(
            db,
            delete(EvalCaseResult).where(
                EvalCaseResult.workspace_id == ctx.workspace_id,
                EvalCaseResult.eval_run_id.in_(eval_run_ids),
            ),
        )
        if eval_run_ids
        else 0
    )
    counts["judge_calibrations"] = exec_rowcount(
        db,
        delete(JudgeCalibration).where(
            JudgeCalibration.workspace_id == ctx.workspace_id,
            JudgeCalibration.project_id == project_id,
        ),
    )
    counts["eval_runs"] = exec_rowcount(
        db,
        delete(EvalRun).where(
            EvalRun.workspace_id == ctx.workspace_id,
            EvalRun.project_id == project_id,
        ),
    )
    counts["eval_executions"] = exec_rowcount(
        db,
        delete(EvalExecution).where(
            EvalExecution.workspace_id == ctx.workspace_id,
            EvalExecution.project_id == project_id,
        ),
    )
    counts["eval_cases"] = (
        exec_rowcount(
            db,
            delete(EvalCase).where(
                EvalCase.workspace_id == ctx.workspace_id,
                EvalCase.dataset_version_id.in_(dataset_version_ids),
            ),
        )
        if dataset_version_ids
        else 0
    )
    counts["eval_dataset_versions"] = (
        exec_rowcount(
            db,
            delete(EvalDatasetVersion).where(
                EvalDatasetVersion.workspace_id == ctx.workspace_id,
                EvalDatasetVersion.dataset_id.in_(dataset_ids),
            ),
        )
        if dataset_ids
        else 0
    )
    counts["eval_datasets"] = exec_rowcount(
        db,
        delete(EvalDataset).where(
            EvalDataset.workspace_id == ctx.workspace_id,
            EvalDataset.project_id == project_id,
        ),
    )
    db.flush()
    return counts
