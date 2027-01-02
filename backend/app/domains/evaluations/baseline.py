"""Baseline self-validity, evidence trust ranking, and cache provenance verification."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.models import (
    EvalCallRecord,
    EvalCaseResult,
    EvalDatasetVersion,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    Project,
)
from .metric_registry import RESOURCE_METRICS
from .runs import CASE_FIELDS, RUN_FIELDS, evidence_digest, project_fields

TRUST_RANK: dict[str, int] = {
    "UNVERIFIED": 0,
    "SELF_REPORTED": 1,
    "OBSERVED": 2,
    "ATTESTED": 3,
}

ELIGIBLE_SCHEDULED_ORIGINS = frozenset({"REPOSITORY_RUNNER", "PLATFORM_RUNNER"})


def _validate_cache_baseline(
    db: Session,
    ctx: AccessContext,
    project: Project,
    row: EvalRun,
    consuming_eval_plan: dict | None,
) -> None:
    if not row.cache_source_eval_run_id:
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Cached Eval Run has no verifiable source execution",
        )
    source_pair = db.execute(
        select(
            EvalRun,
            PipelineRun.trigger_type,
            PipelineBlueprint.existing_jenkinsfile_mode,
        )
        .join(PipelineRun, PipelineRun.id == EvalRun.pipeline_run_id)
        .join(PipelineBlueprint, PipelineBlueprint.id == PipelineRun.blueprint_id)
        .where(
            EvalRun.workspace_id == ctx.workspace_id,
            PipelineRun.workspace_id == ctx.workspace_id,
            PipelineBlueprint.workspace_id == ctx.workspace_id,
            EvalRun.project_id == project.id,
            PipelineRun.project_id == project.id,
            PipelineBlueprint.project_id == project.id,
            EvalRun.id == row.cache_source_eval_run_id,
        )
    ).one_or_none()
    if source_pair is None:
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Cached Eval Run source is not eligible for a protected Baseline",
        )
    source, src_trigger, src_mode = source_pair
    if (
        source.status != "COMPLETED"
        or src_trigger in {"REMEDIATION", "LOCAL_SDK"}
        or src_mode == "EXISTING"
        or source.origin not in ELIGIBLE_SCHEDULED_ORIGINS
        or source.trust_level == "UNVERIFIED"
        or source.trust_level != row.trust_level
        or source.integrity_status != "VERIFIED"
        or source.dataset_version_id != row.dataset_version_id
        or not source.verified_evidence_sha256
        or not source.report_sha256
    ):
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Cached Eval Run source is not eligible for a protected Baseline",
        )
    pinned_source_digest = (consuming_eval_plan or {}).get(
        "cache_source_evidence_sha256"
    )
    if not pinned_source_digest or pinned_source_digest != source.verified_evidence_sha256:
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Cached Eval Run source digest is missing or diverged from consuming run plan",
        )
    # Cached clones never own fresh resource measurements; any non-null resource column is tampered (F07).
    if any(getattr(row, field) is not None for field in RESOURCE_METRICS):
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Cached Eval Run cannot carry resource measurements",
        )
    version = db.scalar(
        select(EvalDatasetVersion).where(
            EvalDatasetVersion.workspace_id == ctx.workspace_id,
            EvalDatasetVersion.id == source.dataset_version_id,
        )
    )
    source_cases = list(
        db.scalars(
            select(EvalCaseResult).where(
                EvalCaseResult.workspace_id == ctx.workspace_id,
                EvalCaseResult.eval_run_id == source.id,
            )
        )
    )
    clone_cases = list(
        db.scalars(
            select(EvalCaseResult).where(
                EvalCaseResult.workspace_id == ctx.workspace_id,
                EvalCaseResult.eval_run_id == row.id,
            )
        )
    )
    source_calls = list(
        db.scalars(
            select(EvalCallRecord).where(
                EvalCallRecord.workspace_id == ctx.workspace_id,
                EvalCallRecord.eval_run_id == source.id,
            )
        )
    )
    if (
        version is None
        or len(source_cases) != version.case_count
        or len(clone_cases) != version.case_count
        or evidence_digest(source, source_cases, source_calls)
        != source.verified_evidence_sha256
        or project_fields(row, RUN_FIELDS) != project_fields(source, RUN_FIELDS)
        or [project_fields(c, CASE_FIELDS) for c in sorted(clone_cases, key=lambda c: c.case_id)]
        != [project_fields(c, CASE_FIELDS) for c in sorted(source_cases, key=lambda c: c.case_id)]
    ):
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Cached Eval Run diverged from its verified source evidence",
        )


def validate_baseline_eligibility(
    db: Session, ctx: AccessContext, project: Project, eval_run_id: str
) -> None:
    """Reject manual, remediation, unverified, unknown-integrity, EXISTING-Jenkinsfile, or invalid-cache Baselines."""
    row_tuple = db.execute(
        select(
            EvalRun,
            PipelineRun.trigger_type,
            PipelineRun.eval_plan_json,
            PipelineBlueprint.existing_jenkinsfile_mode,
        )
        .join(PipelineRun, PipelineRun.id == EvalRun.pipeline_run_id)
        .join(PipelineBlueprint, PipelineBlueprint.id == PipelineRun.blueprint_id)
        .where(
            EvalRun.workspace_id == ctx.workspace_id,
            PipelineRun.workspace_id == ctx.workspace_id,
            PipelineBlueprint.workspace_id == ctx.workspace_id,
            EvalRun.project_id == project.id,
            PipelineRun.project_id == project.id,
            PipelineBlueprint.project_id == project.id,
            EvalRun.id == eval_run_id,
        )
    ).one_or_none()
    if row_tuple is None:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Baseline must be a completed Eval Run for this Project",
        )
    row, trigger_type, consuming_eval_plan, existing_mode = row_tuple
    if trigger_type == "REMEDIATION":
        raise ServiceError(
            409, "VERIFICATION_ONLY", "Verification runs cannot be a Baseline"
        )
    if trigger_type == "LOCAL_SDK" or row.origin == "LOCAL_SDK":
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Local SDK self-reported Eval Runs cannot be pinned as a Baseline; promote through CI execution first",
        )
    if row.status != "COMPLETED":
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Baseline must be a completed Eval Run for this Project",
        )
    if existing_mode == "EXISTING":
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Repository Jenkinsfile evaluations cannot be pinned as a protected Baseline",
        )
    if (
        row.origin in {"MANUAL_IMPORT", "LEGACY"}
        or row.trust_level == "UNVERIFIED"
        or row.integrity_status != "VERIFIED"
    ):
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Manual, legacy, unverified, or non-verified-integrity Eval Runs cannot be pinned as a Baseline",
        )
    case_count = db.scalar(
        select(EvalDatasetVersion.case_count).where(
            EvalDatasetVersion.workspace_id == ctx.workspace_id,
            EvalDatasetVersion.id == row.dataset_version_id,
        )
    )
    if not case_count or case_count <= 0:
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Empty dataset evaluations cannot be pinned as a Baseline",
        )
    if row.origin == "CACHE":
        _validate_cache_baseline(db, ctx, project, row, consuming_eval_plan)
    elif not row.report_sha256:
        raise ServiceError(
            409,
            "BASELINE_INELIGIBLE",
            "Baseline requires verifiable report provenance",
        )


def is_baseline_eligible(
    db: Session, ctx: AccessContext, project: Project, eval_run_id: str | None
) -> bool:
    if not eval_run_id:
        return False
    try:
        validate_baseline_eligibility(db, ctx, project, eval_run_id)
        return True
    except ServiceError:
        return False
