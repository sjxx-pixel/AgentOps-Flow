"""Pipelines domain project deletion inspection, foreign-ref checks, and purge operations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_, update
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models import Artifact, PipelineBlueprint, PipelineRun, StageExecution

ACTIVE_RUN_STATUSES = ("CREATED", "TRIGGERING", "QUEUED", "RUNNING", "GATE_EVALUATING")


def _blueprint_dataset_version_ids(stage_config_json: Any) -> set[str]:
    found: set[str] = set()
    stages = (
        stage_config_json.get("stages")
        if isinstance(stage_config_json, dict)
        else stage_config_json
    )
    if not isinstance(stages, list):
        return found
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        params = stage.get("parameters")
        if isinstance(params, dict):
            dvid = params.get("dataset_version_id")
            if isinstance(dvid, str) and dvid:
                found.add(dvid)
    return found


def _eval_plan_referenced_ids(eval_plan_json: Any) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {
        "dataset_version_id": set(),
        "eval_run_id": set(),
        "execution_id": set(),
        "proposal_id": set(),
    }
    if not isinstance(eval_plan_json, dict):
        return found
    key_map = (
        ("dataset_version_id", "dataset_version_id"),
        ("cache_source_eval_run_id", "eval_run_id"),
        ("source_baseline_eval_run_id", "eval_run_id"),
        ("authoritative_execution_id", "execution_id"),
        ("remediation_proposal_id", "proposal_id"),
    )
    for src_key, bucket in key_map:
        val = eval_plan_json.get(src_key)
        if isinstance(val, str) and val:
            found[bucket].add(val)
    return found


def collect_project_ids(
    db: Session, ctx: AccessContext, project_id: str
) -> dict[str, Any]:
    blueprints = list(
        db.scalars(
            scoped(ctx, PipelineBlueprint).where(
                PipelineBlueprint.project_id == project_id
            )
        )
    )
    runs = list(
        db.scalars(
            scoped(ctx, PipelineRun).where(PipelineRun.project_id == project_id)
        )
    )
    run_ids = [r.id for r in runs]
    stage_ids = (
        list(
            db.scalars(
                scoped(ctx, StageExecution)
                .with_only_columns(StageExecution.id)
                .where(StageExecution.pipeline_run_id.in_(run_ids))
            )
        )
        if run_ids
        else []
    )
    artifacts = list(
        db.scalars(scoped(ctx, Artifact).where(Artifact.project_id == project_id))
    )
    active_runs = [r for r in runs if r.status in ACTIVE_RUN_STATUSES]
    sync_error_runs = [r for r in runs if r.status == "SYNC_ERROR"]
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if active_runs:
        blockers.append(
            {
                "code": "ACTIVE_PIPELINE_RUN",
                "count": len(active_runs),
                "message": "Wait for active CI/CD pipeline runs to complete or abort them first",
            }
        )
    if sync_error_runs:
        warnings.append(
            {
                "code": "SYNC_ERROR_PIPELINE_RUN",
                "count": len(sync_error_runs),
                "message": "One or more pipeline runs ended in SYNC_ERROR; confirm the external Jenkins build has finished",
            }
        )
    return {
        "blueprint_ids": [b.id for b in blueprints],
        "run_ids": run_ids,
        "stage_ids": stage_ids,
        "artifact_ids": [a.id for a in artifacts],
        "artifact_storage_keys": sorted({a.storage_key for a in artifacts if a.storage_key}),
        "counts": {
            "pipeline_blueprints": len(blueprints),
            "pipeline_runs": len(runs),
            "stage_executions": len(stage_ids),
            "artifacts": len(artifacts),
        },
        "blockers": blockers,
        "warnings": warnings,
    }


def _count_foreign_eval_plans(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    dataset_version_ids: list[str],
    eval_run_ids: list[str],
    execution_ids: list[str],
    proposal_ids: list[str],
) -> int:
    if not (dataset_version_ids or eval_run_ids or execution_ids or proposal_ids):
        return 0
    targets = {
        "dataset_version_id": set(dataset_version_ids),
        "eval_run_id": set(eval_run_ids),
        "execution_id": set(execution_ids),
        "proposal_id": set(proposal_ids),
    }
    ext_plans = list(
        db.scalars(
            scoped(ctx, PipelineRun)
            .with_only_columns(PipelineRun.eval_plan_json)
            .where(
                PipelineRun.project_id != project_id,
                PipelineRun.eval_plan_json.is_not(None),
            )
        )
    )
    return sum(
        1
        for plan in ext_plans
        if any(
            _eval_plan_referenced_ids(plan)[k] & v for k, v in targets.items() if v
        )
    )


def foreign_references(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    blueprint_ids: list[str],
    run_ids: list[str],
    stage_ids: list[str],
    policy_ids: list[str],
    eval_run_ids: list[str],
    dataset_version_ids: list[str],
    execution_ids: list[str],
    proposal_ids: list[str],
    artifact_ids: list[str],
) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []

    def _add(code: str, count: int, message: str) -> None:
        if count > 0:
            refs.append({"code": code, "count": count, "message": message})

    run_conds = []
    if blueprint_ids:
        run_conds.append(PipelineRun.blueprint_id.in_(blueprint_ids))
    if policy_ids:
        run_conds.append(PipelineRun.policy_id.in_(policy_ids))
    if eval_run_ids:
        run_conds.append(PipelineRun.baseline_eval_run_id.in_(eval_run_ids))
    if run_ids:
        run_conds.append(PipelineRun.retry_of_run_id.in_(run_ids))
    if run_conds:
        _add(
            "FOREIGN_PIPELINE_RUN_REFERENCE",
            len(
                list(
                    db.scalars(
                        scoped(ctx, PipelineRun)
                        .with_only_columns(PipelineRun.id)
                        .where(PipelineRun.project_id != project_id, or_(*run_conds))
                    )
                )
            ),
            "Another project's pipeline run references this project's blueprint, policy, or run",
        )

    art_conds = []
    if run_ids:
        art_conds.append(Artifact.pipeline_run_id.in_(run_ids))
    if stage_ids:
        art_conds.append(Artifact.stage_execution_id.in_(stage_ids))
    if art_conds:
        _add(
            "FOREIGN_ARTIFACT_REFERENCE",
            len(
                list(
                    db.scalars(
                        scoped(ctx, Artifact)
                        .with_only_columns(Artifact.id)
                        .where(Artifact.project_id != project_id, or_(*art_conds))
                    )
                )
            ),
            "Another project's artifact references this project's pipeline run or stage execution",
        )

    if artifact_ids:
        _add(
            "FOREIGN_STAGE_ARTIFACT_REFERENCE",
            len(
                list(
                    db.scalars(
                        scoped(ctx, StageExecution)
                        .join(
                            PipelineRun,
                            (PipelineRun.workspace_id == StageExecution.workspace_id)
                            & (PipelineRun.id == StageExecution.pipeline_run_id),
                        )
                        .with_only_columns(StageExecution.id)
                        .where(
                            PipelineRun.project_id != project_id,
                            StageExecution.log_artifact_id.in_(artifact_ids),
                        )
                    )
                )
            ),
            "Another project's stage execution references this project's artifact",
        )

    if dataset_version_ids:
        dv_set = set(dataset_version_ids)
        ext_bps = list(
            db.scalars(
                scoped(ctx, PipelineBlueprint).where(
                    PipelineBlueprint.project_id != project_id
                )
            )
        )
        bp_hits = sum(
            1
            for bp in ext_bps
            if bool(_blueprint_dataset_version_ids(bp.stage_config_json) & dv_set)
        )
        _add(
            "FOREIGN_BLUEPRINT_DATASET_REFERENCE",
            bp_hits,
            "Another project's pipeline blueprint references this project's dataset version",
        )

    _add(
        "FOREIGN_EVAL_PLAN_REFERENCE",
        _count_foreign_eval_plans(
            db,
            ctx,
            project_id,
            dataset_version_ids=dataset_version_ids,
            eval_run_ids=eval_run_ids,
            execution_ids=execution_ids,
            proposal_ids=proposal_ids,
        ),
        "Another project's pipeline evaluation plan references this project's resources",
    )

    return refs


def clear_back_references(
    db: Session, ctx: AccessContext, project_id: str, run_ids: list[str]
) -> None:
    db.execute(
        update(PipelineRun)
        .where(
            PipelineRun.workspace_id == ctx.workspace_id,
            PipelineRun.project_id == project_id,
        )
        .values(baseline_eval_run_id=None, retry_of_run_id=None)
    )
    if run_ids:
        db.execute(
            update(StageExecution)
            .where(
                StageExecution.workspace_id == ctx.workspace_id,
                StageExecution.pipeline_run_id.in_(run_ids),
            )
            .values(log_artifact_id=None)
        )
    db.flush()


def purge_project(
    db: Session, ctx: AccessContext, project_id: str, run_ids: list[str]
) -> dict[str, int]:
    artifacts_deleted = exec_rowcount(
        db,
        delete(Artifact).where(
            Artifact.workspace_id == ctx.workspace_id,
            Artifact.project_id == project_id,
        ),
    )
    stages_deleted = (
        exec_rowcount(
            db,
            delete(StageExecution).where(
                StageExecution.workspace_id == ctx.workspace_id,
                StageExecution.pipeline_run_id.in_(run_ids),
            ),
        )
        if run_ids
        else 0
    )
    runs_deleted = exec_rowcount(
        db,
        delete(PipelineRun).where(
            PipelineRun.workspace_id == ctx.workspace_id,
            PipelineRun.project_id == project_id,
        ),
    )
    blueprints_deleted = exec_rowcount(
        db,
        delete(PipelineBlueprint).where(
            PipelineBlueprint.workspace_id == ctx.workspace_id,
            PipelineBlueprint.project_id == project_id,
        ),
    )
    db.flush()
    return {
        "artifacts": artifacts_deleted,
        "stage_executions": stages_deleted,
        "pipeline_runs": runs_deleted,
        "pipeline_blueprints": blueprints_deleted,
    }


def is_artifact_storage_key_referenced(
    db: Session, ctx: AccessContext, storage_key: str
) -> bool:
    return (
        db.scalar(
            scoped(ctx, Artifact)
            .with_only_columns(Artifact.id)
            .where(Artifact.storage_key == storage_key)
            .limit(1)
        )
        is not None
    )
