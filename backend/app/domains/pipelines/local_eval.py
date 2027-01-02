"""Local Eval SDK inner-loop submission orchestration (LOCAL_SDK PipelineRun + EvalRun + Policy Preview)."""

from __future__ import annotations

from typing import Any

from app.adapters.generator import TEMPLATE_VERSION
from app.core.context import AccessContext
from app.core.db import scoped
from app.core.errors import ServiceError, invalid_header
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.evaluations.runs import (
    import_local_sdk_report,
    load_eval,
    resolve_or_create_local_sdk_dataset_version,
    serialize_eval_run,
)
from app.domains.projects import load_project, require_operator
from app.domains.quality_gates.case_diff import preview_local_eval_gate
from app.models import (
    EvalRun,
    IdempotencyRecord,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGatePolicy,
    StageExecution,
)
from app.models.base import new_id, utcnow
from app.schemas.evaluations import (
    LocalEvalRunSubmitRequest,
    LocalEvalRunSubmitResponse,
)

from .state_machine import transition

_LOCAL_PLACEHOLDER_JENKINSFILE = (
    "// Auto-initialized placeholder blueprint for local Eval SDK inner-loop runs\n"
    "pipeline {\n"
    "  agent none\n"
    "  stages {}\n"
    "}\n"
)


def _ensure_local_sdk_blueprint(
    db, ctx: AccessContext, project: Project
) -> PipelineBlueprint:
    existing = db.scalar(
        scoped(ctx, PipelineBlueprint)
        .where(
            PipelineBlueprint.project_id == project.id,
            PipelineBlueprint.existing_jenkinsfile_mode == "GENERATED",
        )
        .order_by(PipelineBlueprint.revision.desc())
        .limit(1)
    )
    if existing is not None:
        return existing
    latest_rev = (
        db.scalar(
            scoped(ctx, PipelineBlueprint)
            .with_only_columns(PipelineBlueprint.revision)
            .where(PipelineBlueprint.project_id == project.id)
            .order_by(PipelineBlueprint.revision.desc())
            .limit(1)
        )
        or 0
    )
    bp = PipelineBlueprint(
        id=new_id(),
        workspace_id=ctx.workspace_id,
        project_id=project.id,
        revision=int(latest_rev) + 1,
        stage_config_json={
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {}},
            ]
        },
        schedule_cron=None,
        poll_scm_cron=None,
        template_version=TEMPLATE_VERSION,
        rendered_jenkinsfile=_LOCAL_PLACEHOLDER_JENKINSFILE,
        existing_jenkinsfile_mode="GENERATED",
    )
    db.add(bp)
    db.flush()
    return bp


def _resolve_comparison_base_run(
    db,
    ctx: AccessContext,
    project: Project,
    target_run: EvalRun,
    explicit_base_id: str | None,
) -> EvalRun | None:
    if explicit_base_id:
        base = load_eval(db, ctx, explicit_base_id)
        if base.project_id != project.id or base.id == target_run.id:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "base_eval_run_id must reference a distinct Eval Run belonging to this Project",
            )
        return base
    if project.baseline_eval_run_id and project.baseline_eval_run_id != target_run.id:
        pinned = db.scalar(
            scoped(ctx, EvalRun).where(
                EvalRun.project_id == project.id,
                EvalRun.id == project.baseline_eval_run_id,
                EvalRun.status == "COMPLETED",
            )
        )
        if pinned is not None:
            return pinned
    same_dataset_prior = db.scalar(
        scoped(ctx, EvalRun)
        .where(
            EvalRun.project_id == project.id,
            EvalRun.dataset_version_id == target_run.dataset_version_id,
            EvalRun.id != target_run.id,
            EvalRun.status == "COMPLETED",
        )
        .order_by(EvalRun.created_at.desc(), EvalRun.id.desc())
        .limit(1)
    )
    if same_dataset_prior is not None:
        return same_dataset_prior
    return db.scalar(
        scoped(ctx, EvalRun)
        .where(
            EvalRun.project_id == project.id,
            EvalRun.id != target_run.id,
            EvalRun.status == "COMPLETED",
        )
        .order_by(EvalRun.created_at.desc(), EvalRun.id.desc())
        .limit(1)
    )


def submit_local_eval_run(
    db,
    ctx: AccessContext,
    project_id: str,
    data: LocalEvalRunSubmitRequest,
    idempotency_key: str | None,
    *,
    redactor,
    observability: Any = None,
) -> dict[str, Any]:
    """Atomically ingest a local SDK Wire v1 evaluation run and compute deterministic policy preview."""
    require_operator(ctx)
    if idempotency_key is not None and (
        not idempotency_key
        or len(idempotency_key) > 128
        or any(not 33 <= ord(c) <= 126 for c in idempotency_key)
    ):
        raise invalid_header()

    operation = "POST /projects/{id}/local-eval-runs"
    path = f"/projects/{project_id}/local-eval-runs"
    req_body = data.model_dump(mode="json")

    def _execute_core() -> dict[str, Any]:
        project = load_project(db, ctx, project_id)
        if project.status == "ARCHIVED":
            raise ServiceError(409, "CONFLICT", "Project is archived")
        blueprint = _ensure_local_sdk_blueprint(db, ctx, project)
        policy = db.scalars(
            scoped(ctx, QualityGatePolicy)
            .where(QualityGatePolicy.project_id == project.id)
            .order_by(QualityGatePolicy.revision.desc())
            .limit(1)
        ).one()

        version, owner = resolve_or_create_local_sdk_dataset_version(
            db,
            ctx,
            project.id,
            dataset_version_id=str(data.dataset_version_id) if data.dataset_version_id else None,
            dataset_spec=data.dataset,
        )
        now = utcnow()
        run = PipelineRun(
            id=new_id(),
            workspace_id=ctx.workspace_id,
            project_id=project.id,
            blueprint_id=blueprint.id,
            policy_id=policy.id,
            baseline_eval_run_id=project.baseline_eval_run_id,
            retry_of_run_id=None,
            source_snapshot_id=None,
            client_run_token=new_id(),
            commit_sha=data.commit_sha,
            branch=data.branch.strip(),
            parameters_json={"suite_name": data.suite_name},
            status="CREATED",
            trigger_type="LOCAL_SDK",
            eval_plan_json={
                "local_sdk": True,
                "suite_name": data.suite_name,
                "cache_decision": "DISABLED",
            },
            queued_at=now,
            started_at=now,
        )
        db.add(run)
        db.flush()
        stage_row = StageExecution(
            workspace_id=ctx.workspace_id,
            pipeline_run_id=run.id,
            ordinal=0,
            stage_key="eval",
            status="RUNNING",
            started_at=now,
        )
        db.add(stage_row)
        db.flush()

        transition(run, "TRIGGERING")
        transition(run, "QUEUED")
        transition(run, "RUNNING")

        eval_run = import_local_sdk_report(
            db,
            ctx,
            dict(data.report),
            pipeline=run,
            version=version,
            owner=owner,
            redactor=redactor,
            observability=observability,
        )
        base_run = _resolve_comparison_base_run(
            db,
            ctx,
            project,
            eval_run,
            str(data.base_eval_run_id) if data.base_eval_run_id else None,
        )
        comp, gate_preview = preview_local_eval_gate(
            db, ctx, project.id, eval_run, base_run=base_run
        )

        if eval_run.status != "COMPLETED":
            stage_row.status = "FAILED"
            transition(run, "FAILED")
        else:
            stage_row.status = "SUCCEEDED"
            transition(run, "GATE_EVALUATING")
            verdict = gate_preview.get("verdict")
            blocked = verdict in ("FAIL", "ERROR") or (
                verdict == "WARNING" and bool(policy.block_warning)
            )
            transition(run, "GATE_BLOCKED" if blocked else "SUCCEEDED")

        stage_row.finished_at = now
        run.finished_at = now
        append(
            db,
            ctx,
            operation,
            "pipeline_run",
            run.id,
            details={"eval_run_id": eval_run.id, "suite_name": data.suite_name},
        )
        db.flush()

        workbench_path = (
            f"/projects/{project.id}/comparison?base_run_id={base_run.id}&target_run_id={eval_run.id}"
            if base_run is not None
            else f"/evaluations/{eval_run.id}"
        )
        resp = LocalEvalRunSubmitResponse(
            eval_run=serialize_eval_run(eval_run, run.eval_plan_json),
            pipeline_run_id=run.id,
            dataset_id=owner.id,
            dataset_version_id=version.id,
            dataset_version_tag=version.version_tag,
            comparison_base_eval_run_id=base_run.id if base_run is not None else None,
            comparability=comp,  # type: ignore[arg-type]
            gate_preview=gate_preview,
            workbench_path=workbench_path,
        )
        return resp.model_dump(mode="json")

    if idempotency_key is None:
        body = _execute_core()
        db.commit()
        return body

    idem = IdempotencyService(db)
    if db.scalar(
        scoped(ctx, IdempotencyRecord).where(
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == idempotency_key,
        )
    ):
        def _unexpected():
            raise RuntimeError("Committed reservation disappeared")

        result = idem.execute(ctx, operation, idempotency_key, path, req_body, {}, _unexpected)
        return result.body

    def _accept() -> Acceptance:
        body = _execute_core()
        return Acceptance(body["eval_run"]["id"], 201, body)

    result = idem.execute(ctx, operation, idempotency_key, path, req_body, {}, _accept)
    db.commit()
    return result.body
