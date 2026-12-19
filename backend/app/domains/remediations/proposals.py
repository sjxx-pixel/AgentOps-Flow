import json
from collections.abc import Callable
from hashlib import sha256

from sqlalchemy import event, func, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.adapters.llm import ModelConfig
from app.adapters.protocols import SecretProvider
from app.core.context import AccessContext
from app.core.errors import ServiceError, forbidden, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.core.redaction import Redactor
from app.domains.audit import append
from app.domains.diagnostics import (
    _model_settings,
    assert_run_egress_allowed,
    resolve_profile_model_config,
)
from app.domains.evaluations.dispatch import FULL_SHA, bound_version
from app.domains.pipelines.runs import load_run, scoped
from app.domains.pipelines.state_machine import FINISHED
from app.domains.projects import load_project, require_git_binding, require_operator
from app.models import (
    DiagnosticReport,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
    Release,
    RemediationProposal,
)
from app.models.base import new_id, utcnow
from app.schemas.governance import Input, Page
from app.schemas.remediations import (
    ApproveRemediationInput,
    CancelRemediationInput,
    CreateRemediationInput,
    RejectRemediationInput,
    RemediationView,
    VerifyRemediationInput,
)

from .patch_guard import validate_source_path
from .state_machine import transition


def _deny_verification_source(
    connection: Connection, workspace_id: str, run_id: str
) -> None:
    kind = connection.scalar(
        select(PipelineRun.trigger_type).where(
            PipelineRun.workspace_id == workspace_id, PipelineRun.id == run_id
        )
    )
    if kind == "REMEDIATION":
        raise ServiceError(
            409, "VERIFICATION_ONLY", "Verification runs cannot authorize delivery"
        )


# Both automatic and manual release commands flush a Release before taking the
# deployment lock. Enforce this invariant even before a worker observes success.
@event.listens_for(Release, "before_insert")
def _guard_release(mapper, connection: Connection, release: Release) -> None:
    _deny_verification_source(connection, release.workspace_id, release.pipeline_run_id)


@event.listens_for(PipelineRun, "before_insert")
def _guard_retry(mapper, connection: Connection, run: PipelineRun) -> None:
    if run.retry_of_run_id:
        _deny_verification_source(connection, run.workspace_id, run.retry_of_run_id)


def _human(ctx: AccessContext, *, admin: bool = False) -> None:
    require_operator(ctx)
    if ctx.principal.machine or (admin and ctx.role != "admin"):
        raise forbidden()


def config_hash(config: ModelConfig) -> str:
    public = [
        config.endpoint,
        config.model,
        config.protocol,
        config.supports_json_mode,
        config.credential_id,
    ]
    return sha256(json.dumps(public, separators=(",", ":")).encode()).hexdigest()


def load_proposal(
    db: Session, ctx: AccessContext, identifier: str
) -> RemediationProposal:
    row = db.scalar(
        scoped(ctx, RemediationProposal).where(RemediationProposal.id == identifier)
    )
    if row is None:
        raise missing()
    return row


def report_for(db: Session, ctx: AccessContext, identifier: str) -> DiagnosticReport:
    report = db.scalar(
        scoped(ctx, DiagnosticReport).where(DiagnosticReport.id == identifier)
    )
    if report is None:
        raise missing()
    return report


def _changed() -> ServiceError:
    return ServiceError(409, "SOURCE_CHANGED", "Remediation source or patch changed")


def checked_diff(row: RemediationProposal, redactor: Redactor) -> str:
    diff = row.patch_unified_diff
    if not diff or sha256(diff.encode()).hexdigest() != row.patch_sha256:
        raise _changed()
    if redactor.redact(diff) != diff:
        raise ServiceError(409, "SECRET_DETECTED", "Patch contains sensitive data")
    return diff


def verification_inputs(
    db: Session, ctx: AccessContext, row: RemediationProposal
) -> tuple[PipelineBlueprint, QualityGatePolicy]:
    run = load_run(db, ctx, row.source_run_id)
    if (
        run.project_id != row.project_id
        or run.commit_sha != row.base_commit_sha
        or row.proposal_branch != f"aof-remediation/{row.id[:8]}"
    ):
        raise _changed()
    blueprint = db.scalar(
        scoped(ctx, PipelineBlueprint).where(
            PipelineBlueprint.id == run.blueprint_id,
            PipelineBlueprint.project_id == row.project_id,
        )
    )
    policy = db.scalar(
        scoped(ctx, QualityGatePolicy)
        .where(QualityGatePolicy.project_id == row.project_id)
        .order_by(QualityGatePolicy.revision.desc())
        .limit(1)
    )
    if (
        not blueprint
        or blueprint.existing_jenkinsfile_mode != "GENERATED"
        or not policy
        or not policy.enabled
    ):
        raise ServiceError(
            409,
            "VERIFICATION_REQUIRED",
            "Generated blueprint and enabled policy required",
        )
    enabled = {
        stage["key"]: stage.get("parameters", {})
        for stage in blueprint.stage_config_json["stages"]
        if stage["enabled"]
    }
    evaluation = enabled.get("eval", {})
    version = evaluation.get("dataset_version_id")
    if not ({"unit_tests", "integration_tests"} & enabled.keys()) or not version:
        raise ServiceError(
            409, "VERIFICATION_REQUIRED", "Tests and a bound evaluation are required"
        )
    if (evaluation.get("model_config_json") or {}).get("mode") == "live":
        report = report_for(db, ctx, row.diagnostic_report_id)
        assert_run_egress_allowed(db, ctx, run.id, report.eval_run_id)
    bound_version(db, ctx, row.project_id, version)
    return blueprint, policy


class RemediationService:
    def __init__(
        self,
        db: Session,
        secrets: SecretProvider,
        redactor: Callable[[AccessContext], Redactor],
    ):
        self.db = db
        self.secrets = secrets
        self.redactor = redactor

    def _command(
        self,
        ctx: AccessContext,
        action: str,
        identifier: str,
        data: Input,
        key: str | None,
        mutate: Callable[[], RemediationProposal],
    ) -> RemediationView:
        _human(ctx, admin=action in {"approve", "reject"})
        operation = f"remediation.{action}"
        status = 200 if action in {"approve", "reject"} else 202

        def accept() -> Acceptance:
            row = mutate()
            append(self.db, ctx, operation, "remediation_proposal", row.id)
            self.db.flush()
            body = RemediationView.model_validate(row).model_dump(mode="json")
            return Acceptance(row.id, status, body)

        result = IdempotencyService(self.db).execute(
            ctx,
            operation,
            key or "",
            identifier,
            data.model_dump(mode="json"),
            {},
            accept,
        )
        self.db.commit()
        return RemediationView.model_validate(result.body)

    def _current(
        self, ctx: AccessContext, identifier: str, version: int
    ) -> RemediationProposal:
        row = load_proposal(self.db, ctx, identifier)
        if row.version_no != version:
            raise ServiceError(409, "STALE_VERSION", "Remediation proposal has changed")
        return row

    def propose(
        self,
        ctx: AccessContext,
        diagnostic_report_id: str,
        data: CreateRemediationInput,
        key: str | None,
    ) -> RemediationView:
        def create() -> RemediationProposal:
            report = report_for(self.db, ctx, diagnostic_report_id)
            run = load_run(self.db, ctx, report.pipeline_run_id)
            require_git_binding(load_project(self.db, ctx, run.project_id))
            if not run.commit_sha or not FULL_SHA.fullmatch(run.commit_sha):
                raise ServiceError(
                    422, "VALIDATION_ERROR", "Full source commit SHA required"
                )
            paths = [validate_source_path(path) for path in data.source_paths]
            if not 1 <= len(paths) <= 8 or len(set(paths)) != len(paths):
                raise ServiceError(
                    422, "VALIDATION_ERROR", "Select one to eight distinct source paths"
                )
            assert_run_egress_allowed(self.db, ctx, run.id, report.eval_run_id)
            tier = report.facts_json.get("routing_tier")
            if tier not in ("FAST", "DEEP"):
                tier = "DEEP" if run.status == "GATE_BLOCKED" else "FAST"
            routing = _model_settings(self.db, ctx).diagnostic_routing
            selected = None
            if routing:
                selected = (
                    routing.deep_profile_id
                    if tier == "DEEP"
                    else routing.fast_profile_id
                )
            profile, config = resolve_profile_model_config(
                self.db, ctx, selected, secrets=self.secrets
            )
            identifier = new_id()
            row = RemediationProposal(
                id=identifier,
                workspace_id=ctx.workspace_id,
                project_id=run.project_id,
                source_run_id=run.id,
                diagnostic_report_id=report.id,
                requested_by=ctx.principal.id,
                status="DRAFT",
                routing_tier=tier,
                model_profile_id=profile,
                model_config_sha256=config_hash(config),
                target_branch=run.branch,
                proposal_branch=f"aof-remediation/{identifier[:8]}",
                base_commit_sha=run.commit_sha,
                source_paths_json=paths,
            )
            self.db.add(row)
            return row

        return self._command(ctx, "propose", diagnostic_report_id, data, key, create)

    def list(
        self, ctx: AccessContext, run_id: str, page: int, page_size: int
    ) -> Page[RemediationView]:
        load_run(self.db, ctx, run_id)
        query = scoped(ctx, RemediationProposal).where(
            RemediationProposal.source_run_id == run_id
        )
        total = self.db.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = self.db.scalars(
            query.order_by(
                RemediationProposal.created_at.desc(), RemediationProposal.id.desc()
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return Page(
            items=[RemediationView.model_validate(r) for r in rows],
            total=total,
            page=page,
            page_size=page_size,
        )

    def get(self, ctx: AccessContext, proposal_id: str) -> RemediationView:
        return RemediationView.model_validate(load_proposal(self.db, ctx, proposal_id))

    def patch_bytes(self, ctx: AccessContext, proposal_id: str) -> bytes:
        _human(ctx)
        row = load_proposal(self.db, ctx, proposal_id)
        if not row.patch_unified_diff:
            raise missing()
        return checked_diff(row, self.redactor(ctx)).encode()

    def verify(
        self,
        ctx: AccessContext,
        proposal_id: str,
        data: VerifyRemediationInput,
        key: str | None,
    ) -> RemediationView:
        def start() -> RemediationProposal:
            row = self._current(ctx, proposal_id, data.version_no)
            project = load_project(self.db, ctx, row.project_id)
            provider, _, default_branch = require_git_binding(project)
            verification_inputs(self.db, ctx, row)
            checked_diff(row, self.redactor(ctx))
            if provider == "local":
                if data.branch or data.commit_sha:
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Local candidate is managed automatically",
                    )
            else:
                if (
                    not data.commit_sha
                    or (data.branch is not None and data.branch != row.proposal_branch)
                    or row.proposal_branch in {row.target_branch, default_branch}
                ):
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Use the proposal branch and provide its commit",
                    )
                row.candidate_commit_sha = data.commit_sha
            row.verification_mode = data.verification_mode
            transition(row, "VERIFYING")
            row.preparation_token = new_id()
            return row

        return self._command(ctx, "verify", proposal_id, data, key, start)

    def approve(
        self,
        ctx: AccessContext,
        proposal_id: str,
        data: ApproveRemediationInput,
        key: str | None,
    ) -> RemediationView:
        def decide() -> RemediationProposal:
            row = self._current(ctx, proposal_id, data.version_no)
            if row.patch_sha256 != data.patch_sha256:
                raise _changed()
            redactor = self.redactor(ctx)
            checked_diff(row, redactor)
            project = load_project(self.db, ctx, row.project_id)
            provider, _, _ = require_git_binding(project)
            if data.review_only and provider == "local":
                raise ServiceError(
                    409, "VERIFICATION_REQUIRED", "Local changes require verification"
                )
            transition(row, "APPROVED", review_only=data.review_only)
            row.approved_by = ctx.principal.id
            row.approved_at = utcnow()
            row.decision_note = redactor.redact(data.decision_note)
            return row

        return self._command(ctx, "approve", proposal_id, data, key, decide)

    def reject(
        self,
        ctx: AccessContext,
        proposal_id: str,
        data: RejectRemediationInput,
        key: str | None,
    ) -> RemediationView:
        def decide() -> RemediationProposal:
            row = self._current(ctx, proposal_id, data.version_no)
            transition(row, "REJECTED")
            row.decision_note = self.redactor(ctx).redact(data.decision_note)
            return row

        return self._command(ctx, "reject", proposal_id, data, key, decide)

    def cancel(
        self,
        ctx: AccessContext,
        proposal_id: str,
        data: CancelRemediationInput,
        key: str | None,
    ) -> RemediationView:
        def stop() -> RemediationProposal:
            row = self._current(ctx, proposal_id, data.version_no)
            if row.status == "VERIFYING":
                row.cancel_requested_at = row.cancel_requested_at or utcnow()
                if row.verification_run_id:
                    run = load_run(self.db, ctx, row.verification_run_id)
                    if run.status not in FINISHED and run.status != "GATE_EVALUATING":
                        run.cancel_requested_at = row.cancel_requested_at
            else:
                transition(row, "CANCELLED")
            if data.decision_note:
                row.decision_note = self.redactor(ctx).redact(data.decision_note)
            return row

        return self._command(ctx, "cancel", proposal_id, data, key, stop)
