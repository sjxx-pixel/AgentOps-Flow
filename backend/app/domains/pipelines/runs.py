from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.git import ProjectGitProvider
from app.adapters.protocols import PageRequest, RepoRef
from app.core.context import AccessContext
from app.core.db import scoped as scoped
from app.core.errors import ServiceError, invalid_header, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.domains.evaluations.executions import revoke_active_executions_for_run
from app.domains.projects import (
    SNAPSHOT_BRANCH,
    check_version,
    load_project,
    require_git_binding,
    require_operator,
    resolve_snapshot_artifact_ref,
    revoke_grants_for_target,
)
from app.domains.quality_gates import reviews as gate_reviews, service as gate_service
from app.models import Artifact, AuditEntry, GateWaiver, IdempotencyRecord, PipelineBlueprint, PipelineRun, QualityGateDecision, QualityGatePolicy, StageExecution
from app.models.base import new_id, utcnow
from app.schemas.governance import Page
from app.schemas.projects import BranchName
from app.schemas.runs import CommitSha, DecisionView, RunDetail, RunView, StageView, TriggerRun, WaiverView
from .authority import authority_input_for, validate_execution_authority
from .state_machine import FINISHED, transition


VERIFICATION_STAGES = frozenset({
    "checkout", "dependency_setup", "lint", "unit_tests", "integration_tests", "eval", "gate",
})


def _require_ordinary_branch(branch: str) -> None:
    if branch.startswith("aof-remediation/"):
        raise ServiceError(
            409, "VERIFICATION_ONLY", "Reserved remediation branches cannot run as ordinary pipelines"
        )


def load_run(db, ctx, identifier) -> PipelineRun:
    row = db.scalar(scoped(ctx, PipelineRun).where(PipelineRun.id == identifier))
    if row is None:
        raise missing()
    return row


_FAILURE_STATUSES = frozenset({"FAILED", "ABORTED", "SYNC_ERROR"})


def _failure_reasons_for_runs(
    db: Session, ctx: AccessContext, runs: list[PipelineRun]
) -> dict[str, str]:
    failed_ids = [r.id for r in runs if r.status in _FAILURE_STATUSES]
    if not failed_ids:
        return {}
    rows = db.execute(
        select(AuditEntry.resource_id, AuditEntry.details_json)
        .where(
            AuditEntry.workspace_id == ctx.workspace_id,
            AuditEntry.resource_type == "pipeline_run",
            AuditEntry.operation == "pipeline_run.transition",
            AuditEntry.resource_id.in_(failed_ids),
        )
        .order_by(AuditEntry.created_at.desc(), AuditEntry.id.desc())
    ).all()
    reasons: dict[str, str] = {}
    for resource_id, details in rows:
        if resource_id is None or resource_id in reasons:
            continue
        if isinstance(details, dict):
            reason = details.get("failure_reason")
            if isinstance(reason, str) and reason.strip():
                reasons[resource_id] = reason.strip()
    return reasons


def advance(
    db,
    ctx,
    run: PipelineRun,
    status: str,
    cause: str,
    *,
    failure_reason: str | None = None,
) -> None:
    """Authoritative PipelineRun state transition with audit trail and terminal cleanup."""
    previous = run.status
    transition(run, status)
    details: dict[str, Any] = {
        "from": previous,
        "to": status,
        "cause": cause,
        "version_no": run.version_no,
    }
    if failure_reason:
        details["failure_reason"] = failure_reason
    append(
        db,
        ctx,
        "pipeline_run.transition",
        "pipeline_run",
        run.id,
        details=details,
    )
    if status in FINISHED and run.finished_at is None:
        run.finished_at = utcnow()
    if status in FINISHED:
        revoke_active_executions_for_run(db, ctx, run.id)
        revoke_grants_for_target(
            db, ctx, target_kind="PIPELINE_RUN", target_id=run.id, reason="pipeline_run_finished"
        )
    db.flush()


def waive_run_gate(db, ctx, run_id: str, data, key):
    """Coordinate GateWaiver persistence (quality_gates) and WAIVED run transition (pipelines) atomically."""
    return gate_service.waive(
        db,
        ctx,
        run_id,
        data,
        key,
        on_run_waived=lambda s, c, run: advance(s, c, run, "WAIVED", "GATE_WAIVED"),
    )


def adjudicate_run_gate_review(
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
):
    """Coordinate GateHumanReview adjudication (quality_gates) and run transition (pipelines) atomically."""
    return gate_reviews.adjudicate_gate_review(
        db,
        ctx,
        run_id,
        decision_action=decision_action,
        note=note,
        expected_version=expected_version,
        idempotency_key=idempotency_key,
        view_fn=view_fn,
        redactor=redactor,
        on_run_transition=advance,
    )


def stages(db, ctx, identifier):
    return db.scalars(scoped(ctx, StageExecution).where(StageExecution.pipeline_run_id == identifier).order_by(StageExecution.ordinal)).all()


def create_run_intent(
    db, ctx, project, blueprint, *, operation, trigger_type, branch, commit_sha,
    parameters, retry_of=None, eval_plan=None, policy=None,
    automation_policy_sha256: str | None = None,
    source_snapshot_id: str | None = None,
) -> PipelineRun:
    """Pin policy, Baseline and enabled stages in the caller's transaction."""
    if source_snapshot_id is not None:
        if trigger_type == "REMEDIATION":
            raise ServiceError(
                409,
                "GIT_REPOSITORY_REQUIRED",
                "Remediation verification runs require a Git repository",
            )
        snap, _ = resolve_snapshot_artifact_ref(db, ctx, project.id, source_snapshot_id)
        if commit_sha != snap.content_sha256 or branch != SNAPSHOT_BRANCH:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "Snapshot run revision does not match selected source snapshot",
            )
    else:
        require_git_binding(project)
    if trigger_type != "REMEDIATION":
        _require_ordinary_branch(branch)
    if blueprint.existing_jenkinsfile_mode == "EXISTING":
        if trigger_type == "REMEDIATION":
            raise ServiceError(
                409,
                "UNTRUSTED_EXECUTION_AUTHORITY",
                "Verification runs cannot use Repository Jenkinsfile blueprints",
            )
        bp_cfg = blueprint.stage_config_json or {}
        pinned_sha = bp_cfg.get("commit_sha")
        pinned_snap = bp_cfg.get("source_snapshot_id")
        if commit_sha != pinned_sha or pinned_snap != source_snapshot_id:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "Repository Jenkinsfile differs from the pinned revision",
            )
    if policy is None:
        policy = db.scalars(
            scoped(ctx, QualityGatePolicy)
            .where(QualityGatePolicy.project_id == project.id)
            .order_by(QualityGatePolicy.revision.desc())
            .limit(1)
        ).one()
    run = PipelineRun(
        id=new_id(), workspace_id=ctx.workspace_id, project_id=project.id,
        blueprint_id=blueprint.id, policy_id=policy.id,
        baseline_eval_run_id=project.baseline_eval_run_id, retry_of_run_id=retry_of,
        source_snapshot_id=source_snapshot_id,
        client_run_token=new_id(), commit_sha=commit_sha, branch=branch,
        parameters_json=parameters, status="CREATED", trigger_type=trigger_type,
        eval_plan_json=eval_plan, automation_policy_sha256=automation_policy_sha256,
    )
    db.add(run)
    db.flush()
    eval_disabled = (eval_plan or {}).get("eval_enabled") is False
    for ordinal, stage in enumerate(blueprint.stage_config_json["stages"]):
        if stage["enabled"] and (trigger_type != "REMEDIATION" or stage["key"] in VERIFICATION_STAGES):
            db.add(StageExecution(
                workspace_id=ctx.workspace_id, pipeline_run_id=run.id,
                ordinal=ordinal, stage_key=stage["key"],
                status="SKIPPED" if (eval_disabled and stage["key"] == "eval") else "PENDING",
            ))
    append(db, ctx, operation, "pipeline_run", run.id)
    db.flush()
    return run


def create_remediation_run(
    db: Session, ctx: AccessContext, project_id: str, *, blueprint_id: str,
    branch: str, commit_sha: str, proposal_id: str, repo_url: str | None = None,
) -> PipelineRun:
    """Attach verification to the proposal transaction without committing it."""
    require_operator(ctx)
    project = load_project(db, ctx, project_id, lock=True)
    require_git_binding(project)
    if project.status == "ARCHIVED":
        raise ServiceError(409, "CONFLICT", "Project is archived")
    blueprint = db.scalar(scoped(ctx, PipelineBlueprint).where(
        PipelineBlueprint.project_id == project_id, PipelineBlueprint.id == str(blueprint_id)
    ))
    if blueprint is None:
        raise missing()
    if blueprint.existing_jenkinsfile_mode == "EXISTING":
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Verification runs cannot use Repository Jenkinsfile blueprints",
        )
    try:
        TypeAdapter(tuple[BranchName, CommitSha]).validate_python((branch, commit_sha))
        if repo_url:
            url = urlsplit(repo_url)
            if (
                url.password is not None
                or (url.scheme != "ssh" and url.username is not None)
                or url.query
                or url.fragment
            ):
                raise ValueError("Repository URL cannot contain credentials or parameters")
    except ValueError:
        raise ServiceError(422, "VALIDATION_ERROR", "Invalid verification revision") from None
    plan = {"remediation_proposal_id": str(proposal_id)}
    if repo_url:
        plan["remediation_repo_url"] = repo_url
    return create_run_intent(
        db, ctx, project, blueprint, operation="remediation.verify",
        trigger_type="REMEDIATION", branch=branch, commit_sha=commit_sha,
        parameters={}, eval_plan=plan,
    )


class Runs:
    def __init__(
        self, db: Session, git: ProjectGitProvider, *, artifacts: Any = None
    ):
        self.db = db
        self.git = git
        self.artifacts = artifacts

    def list(self, ctx, project_id, status, branch, page, page_size):
        load_project(self.db, ctx, project_id)
        query = scoped(ctx, PipelineRun).where(PipelineRun.project_id == project_id)
        if status:
            query = query.where(PipelineRun.status == status)
        if branch:
            query = query.where(PipelineRun.branch == branch)
        total = self.db.scalar(select(func.count()).select_from(query.subquery()))
        rows = list(self.db.scalars(query.order_by(PipelineRun.created_at.desc(), PipelineRun.id.desc()).offset((page-1)*page_size).limit(page_size)))
        reasons = _failure_reasons_for_runs(self.db, ctx, rows)
        items = [
            RunView.model_validate(r).model_copy(
                update={"failure_reason": reasons.get(r.id)}
            )
            for r in rows
        ]
        return Page(items=items, total=total, page=page, page_size=page_size)

    def detail(self, ctx, identifier):
        run = load_run(self.db, ctx, identifier)
        reasons = _failure_reasons_for_runs(self.db, ctx, [run])
        run_view = RunView.model_validate(run).model_copy(
            update={"failure_reason": reasons.get(run.id)}
        )
        return RunDetail(run=run_view, stages=[StageView.model_validate(s) for s in stages(self.db,ctx,identifier)])

    def tests(self, ctx, identifier):
        run = load_run(self.db,ctx,identifier)
        artifact = self.test_artifact(ctx, identifier)
        return {"run_id":identifier, "summary":run.test_summary_json,"artifact_id":artifact.id if artifact else None}

    def test_artifact(self, ctx, identifier):
        return self.db.scalar(scoped(ctx,Artifact).where(Artifact.pipeline_run_id == identifier,
                              Artifact.name.in_(("junit.json","junit.xml"))))

    def decision(self, ctx, identifier):
        decision = self.db.scalar(scoped(ctx, QualityGateDecision).where(QualityGateDecision.pipeline_run_id == identifier))
        if not decision:
            raise missing()
        waiver = self.db.scalar(scoped(ctx, GateWaiver).where(GateWaiver.decision_id == decision.id))
        return {
            "decision": DecisionView.model_validate(decision),
            "waiver": WaiverView.model_validate(waiver) if waiver is not None else None,
        }

    def cancel(self, ctx, identifier, data, key):
        require_operator(ctx)
        run = load_run(self.db,ctx,identifier)
        operation = "POST /runs/{run_id}/cancel"
        def accept():
            if run.status in FINISHED or run.status == "GATE_EVALUATING":
                raise ServiceError(409, "CONFLICT","Execution already finished")
            if data.version_no != run.version_no:
                raise ServiceError(409,"STALE_VERSION","Pipeline Run has changed")
            run.cancel_requested_at = run.cancel_requested_at or utcnow()
            append(self.db,ctx,operation,"pipeline_run",identifier)
            return Acceptance(identifier,202,{"run_id":identifier,"cancel_requested":True})
        result = IdempotencyService(self.db).execute(ctx,operation,key,f"/runs/{identifier}/cancel",data.model_dump(),{},accept)
        self.db.commit()
        return result.body

    def retry(self,ctx,identifier,key):
        require_operator(ctx)
        original = load_run(self.db,ctx,identifier)
        _require_ordinary_branch(original.branch)
        if original.trigger_type == "REMEDIATION":
            raise ServiceError(409, "VERIFICATION_ONLY", "Verification runs cannot be retried")
        if original.trigger_type == "LOCAL_SDK":
            raise ServiceError(
                409,
                "LOCAL_SDK_RUN",
                "Local SDK runs are executed locally via `aof eval` and cannot be retried on CI",
            )
        if original.status not in FINISHED or not original.commit_sha:
            raise ServiceError(409,"CONFLICT","Retry requires a completed run with a pinned commit")
        run_eval = False if (original.eval_plan_json or {}).get("eval_enabled") is False else None
        if original.source_snapshot_id:
            data = TriggerRun(
                blueprint_id=UUID(original.blueprint_id),
                source_snapshot_id=UUID(original.source_snapshot_id),
                parameters=original.parameters_json,
                run_eval=run_eval,
            )
        else:
            data = TriggerRun(
                blueprint_id=original.blueprint_id,
                branch=original.branch,
                commit_sha=original.commit_sha,
                parameters=original.parameters_json,
                run_eval=run_eval,
            )
        return self.trigger(ctx,original.project_id,data,key,retry=identifier)

    def _resolve_commit_sha(self, ctx, repo, branch, data, authority_input, retry):
        try:
            sha = data.commit_sha or self.git.branch_head(ctx, repo, branch)
            if retry:
                self.git.inspect_jenkinsfile(ctx, repo, sha, read=False)
            elif data.commit_sha:
                number = 1
                seen_pages: set[tuple[str, ...]] = set()
                while True:
                    history = self.git.commits(ctx, repo, branch, PageRequest(number, 100))
                    if any(c.sha == sha for c in history.items):
                        break
                    fingerprint = tuple(c.sha for c in history.items)
                    if (
                        not history.items
                        or fingerprint in seen_pages
                        or number * 100 >= history.total
                    ):
                        raise ServiceError(422, "VALIDATION_ERROR", "Commit is outside selected branch")
                    seen_pages.add(fingerprint)
                    number += 1
            validate_execution_authority(self.git, ctx, repo, authority_input, sha, allow_existing=True)
            return sha
        except ServiceError as exc:
            if exc.status == 404:
                raise ServiceError(
                    409 if retry else 422,
                    "CONFLICT" if retry else "VALIDATION_ERROR",
                    "Source revision unavailable",
                ) from None
            raise

    def _prepare_trigger_source(self, ctx, project, data, retry):
        use_snapshot = project.provider is None or (
            retry is not None and data.source_snapshot_id is not None
        )
        if not use_snapshot:
            if data.source_snapshot_id is not None:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "Git-bound projects trigger runs from Git branches, not source snapshots",
                )
            provider, url, default_branch = require_git_binding(project)
            branch = data.branch or default_branch
            _require_ordinary_branch(branch)
            return False, branch, RepoRef(url, project.credential_id, provider=provider), None, None, None
        snap_id = str(data.source_snapshot_id) if data.source_snapshot_id else None
        snap, art_ref = resolve_snapshot_artifact_ref(self.db, ctx, project.id, snap_id)
        if data.commit_sha and data.commit_sha != snap.content_sha256:
            raise ServiceError(
                422, "VALIDATION_ERROR", "commit_sha does not match selected source snapshot"
            )
        return True, SNAPSHOT_BRANCH, None, snap.id, snap.content_sha256, art_ref

    def trigger(self, ctx, project_id, data, key, retry=None):
        require_operator(ctx)
        if not key or len(key)>128 or any(not 33 <= ord(c) <= 126 for c in key):
            raise invalid_header()
        project = load_project(self.db,ctx,project_id)
        operation = "POST /runs/{run_id}/retry" if retry else "POST /projects/{id}/runs"
        path = f"/runs/{retry}/retry" if retry else f"/projects/{project_id}/runs"
        body = {} if retry else data.model_dump(mode="json")
        service = IdempotencyService(self.db)
        if self.db.scalar(scoped(ctx, IdempotencyRecord).where(IdempotencyRecord.operation==operation, IdempotencyRecord.idempotency_key==key)):
            def unexpected():
                raise RuntimeError("Committed reservation disappeared")
            result = service.execute(ctx,operation,key,path,body,{},unexpected)
            return RunView.model_validate(result.body).model_dump(mode="json")
        if project.status == "ARCHIVED":
            raise ServiceError(409,"CONFLICT","Project is archived")
        is_snapshot, branch, repo, snap_id, snap_sha, art_ref = self._prepare_trigger_source(
            ctx, project, data, retry
        )
        blueprint = self.db.scalar(scoped(ctx,PipelineBlueprint).where(PipelineBlueprint.project_id==project_id,PipelineBlueprint.id==str(data.blueprint_id)))
        if not blueprint:
            raise missing()
        if data.run_eval is False and blueprint.existing_jenkinsfile_mode == "EXISTING":
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "Cannot disable AI evaluation on an Existing Jenkinsfile blueprint",
            )
        version = project.version_no
        blueprint_id = blueprint.id
        authority_input = authority_input_for(blueprint)
        config = blueprint.stage_config_json
        if data.run_eval is not False:
            from app.domains.evaluations.dispatch import parameters
            parameters(self.db, ctx, project_id, config, preflight=True)
        self.db.commit()
        if is_snapshot:
            assert snap_sha is not None
            validate_execution_authority(
                None,
                ctx,
                None,
                authority_input,
                snap_sha,
                allow_existing=True,
                source_snapshot_id=snap_id,
                snapshot_artifact_ref=art_ref,
                artifact_store=self.artifacts,
            )
            sha = snap_sha
        else:
            sha = self._resolve_commit_sha(ctx, repo, branch, data, authority_input, retry)

        def accept():
            current = load_project(self.db,ctx,project_id,lock=True)
            check_version(current,version)
            current_bp = self.db.scalar(
                scoped(ctx, PipelineBlueprint).where(
                    PipelineBlueprint.project_id == project_id,
                    PipelineBlueprint.id == blueprint_id,
                )
            )
            if not current_bp:
                raise missing()
            run = create_run_intent(
                self.db, ctx, current, current_bp, operation=operation,
                trigger_type="RETRY" if retry else "MANUAL", retry_of=retry,
                commit_sha=sha, branch=branch, parameters=data.parameters,
                eval_plan={"eval_enabled": False} if data.run_eval is False else None,
                source_snapshot_id=snap_id,
            )
            return Acceptance(run.id,202,RunView.model_validate(run).model_dump(mode="json"))
        result = service.execute(ctx,operation,key,path,body,{},accept)
        self.db.commit()
        return result.body
