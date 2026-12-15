from collections.abc import Callable
from dataclasses import asdict
from datetime import timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.git import ProjectGitProvider
from app.adapters.protocols import PageRequest, ProjectDetector, RepoRef
from app.core.context import AccessContext
from app.core.db import immediate_write_transaction
from app.core.errors import ServiceError, forbidden, missing
from app.domains.audit import append
from app.models import (
    Credential,
    DeploymentEnvironment,
    PipelineBlueprint,
    Project,
)
from app.models.base import new_id, utcnow
from app.schemas.governance import Page
from app.schemas.projects import (
    BranchView,
    CommitView,
    ConnectionView,
    DetectedStack,
    DetectStack,
    ProjectCreate,
    ProjectPatch,
    ProjectView,
    ReplaceStackOverrides,
    StackProfileView,
    StackValues,
)


def load_project(
    db: Session, ctx: AccessContext, identifier: str, *, lock: bool = False
) -> Project:
    query = select(Project).where(
        Project.workspace_id == ctx.workspace_id, Project.id == identifier
    )
    if lock:
        query = query.with_for_update()
    project = db.scalar(query)
    if project is None:
        raise missing()
    return project


def check_version(project: Project, version: int) -> None:
    if project.version_no != version:
        raise ServiceError(409, "STALE_VERSION", "Project version has changed")


def require_operator(ctx: AccessContext) -> None:
    if ctx.role not in {"operator", "admin"}:
        raise forbidden()


def stack_profile(project: Project) -> StackProfileView:
    stored = project.stack_profile_json or {}
    detected = (
        DetectedStack.model_validate(stored["detected"])
        if "detected" in stored
        else None
    )
    values = (
        StackValues.model_validate(detected.model_dump()) if detected else StackValues()
    )
    base_map = values.model_dump()
    base_map["container_port"] = detected.detected_port if detected else 8080
    overrides = project.stack_overrides_json or {}
    return StackProfileView(
        commit_sha=stored.get("commit_sha"),
        detected=detected,
        overrides=overrides,
        effective=StackValues.model_validate(base_map | overrides),
        version_no=project.version_no,
    )


class Projects:
    def __init__(
        self,
        db: Session,
        git: ProjectGitProvider,
        detector: ProjectDetector,
        *,
        on_project_created: Callable[[Session, AccessContext, Project], object] | None = None,
        validate_baseline: Callable[[Session, AccessContext, Project, str], None] | None = None,
    ):
        self.db = db
        self.git = git
        self.detector = detector
        self.on_project_created = on_project_created
        self.validate_baseline = validate_baseline

    def list(self, ctx: AccessContext, page: PageRequest) -> Page[ProjectView]:
        scope = Project.workspace_id == ctx.workspace_id
        total = (
            self.db.scalar(select(func.count()).select_from(Project).where(scope)) or 0
        )
        records = self.db.scalars(
            select(Project)
            .where(scope)
            .order_by(Project.created_at.desc(), Project.id.desc())
            .offset((page.page - 1) * page.page_size)
            .limit(page.page_size)
        )
        return Page(
            items=[ProjectView.model_validate(row) for row in records],
            total=total,
            page=page.page,
            page_size=page.page_size,
        )

    def _check_credential(
        self, ctx: AccessContext, provider: str, credential_id: str | None
    ) -> None:
        if credential_id is None:
            return
        if provider == "local":
            raise ServiceError(
                422, "VALIDATION_ERROR", "Local Git does not use a Credential"
            )
        credential = self.db.scalar(
            select(Credential.kind).where(
                Credential.workspace_id == ctx.workspace_id,
                Credential.id == credential_id,
            )
        )
        if credential is None:
            raise missing()
        if credential not in {'git', 'github', 'gitee'}:
            raise ServiceError(422, 'VALIDATION_ERROR', 'Incompatible Git credential kind')

    def create(self, ctx: AccessContext, data: ProjectCreate) -> ProjectView:
        require_operator(ctx)
        if self.on_project_created is None:
            raise ServiceError(
                500, "MISCONFIGURED", "Default gate policy initializer not configured"
            )
        values = data.model_dump(mode="json")
        self.git.validate_repository(
            data.provider, RepoRef(data.repository_url, values["credential_id"])
        )
        self._check_credential(ctx, data.provider, values["credential_id"])
        project = Project(id=new_id(), workspace_id=ctx.workspace_id, **values)
        self.db.add(project)
        self.db.flush()
        self.on_project_created(self.db, ctx, project)
        append(self.db, ctx, "POST /projects", "project", project.id)
        response = ProjectView.model_validate(project)
        self.db.commit()
        return response

    def get(self, ctx: AccessContext, identifier: str) -> ProjectView:
        return ProjectView.model_validate(load_project(self.db, ctx, identifier))

    def patch(
        self, ctx: AccessContext, identifier: str, data: ProjectPatch
    ) -> ProjectView:
        require_operator(ctx)
        project = load_project(self.db, ctx, identifier)
        check_version(project, data.version_no)
        changes = data.model_dump(
            mode="json", exclude_unset=True, exclude={"version_no"}
        )
        fenced_fields = {
            "credential_id",
            "webhook_credential_id",
            "webhook_branch_filter",
            "webhook_blueprint_id",
            "auto_deploy_environment_id",
            "default_branch",
        }
        if (fenced_fields & changes.keys()) or changes.get("status") == "ARCHIVED":
            if (
                self.db.scalar(
                    select(DeploymentEnvironment.id)
                    .where(
                        DeploymentEnvironment.workspace_id == ctx.workspace_id,
                        DeploymentEnvironment.project_id == project.id,
                        DeploymentEnvironment.locked_by_release_id.is_not(None),
                    )
                    .limit(1)
                )
                is not None
            ):
                raise ServiceError(
                    409,
                    "ENVIRONMENT_LOCKED",
                    "Cannot modify deployment or automation authority while an active deployment holds an environment lock",
                )
        if "credential_id" in changes:
            self._check_credential(ctx, project.provider, changes["credential_id"])
        if "default_branch" in changes:
            if (
                ctx.role != "admin"
                and project.webhook_branch_filter is None
                and (project.webhook_credential_id or project.auto_deploy_environment_id)
            ):
                raise forbidden()
        if "webhook_credential_id" in changes:
            if ctx.role != "admin":
                raise forbidden()
            wcred = changes["webhook_credential_id"]
            if wcred is not None:
                kind = self.db.scalar(
                    select(Credential.kind).where(
                        Credential.workspace_id == ctx.workspace_id,
                        Credential.id == wcred,
                    )
                )
                if kind is None:
                    raise missing()
                if kind != "webhook":
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Incompatible webhook credential kind"
                    )
        if "webhook_branch_filter" in changes:
            if ctx.role != "admin":
                raise forbidden()
        if "webhook_blueprint_id" in changes:
            if ctx.role != "admin":
                raise forbidden()
            wbp = changes["webhook_blueprint_id"]
            if wbp is not None and not self.db.scalar(
                select(PipelineBlueprint.id).where(
                    PipelineBlueprint.workspace_id == ctx.workspace_id,
                    PipelineBlueprint.id == wbp,
                    PipelineBlueprint.project_id == project.id,
                )
            ):
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "Webhook Blueprint must belong to this Project",
                )
        if "auto_deploy_environment_id" in changes:
            if ctx.role != "admin":
                raise forbidden()
            aenv = changes["auto_deploy_environment_id"]
            if aenv is not None and not self.db.scalar(
                select(DeploymentEnvironment.id).where(
                    DeploymentEnvironment.workspace_id == ctx.workspace_id,
                    DeploymentEnvironment.id == aenv,
                    DeploymentEnvironment.project_id == project.id,
                )
            ):
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "Auto-deploy environment must belong to this Project",
                )
        if "baseline_eval_run_id" in changes:
            if ctx.role != "admin":
                raise forbidden()
            baseline = changes["baseline_eval_run_id"]
            if baseline is not None:
                if self.validate_baseline is None:
                    raise ServiceError(
                        500, "MISCONFIGURED", "Baseline eligibility validator not configured"
                    )
                self.validate_baseline(self.db, ctx, project, baseline)
        for field, value in changes.items():
            setattr(project, field, value)
        project.version_no += 1
        append(self.db, ctx, "PATCH /projects/{id}", "project", identifier)
        self.db.flush()
        response = ProjectView.model_validate(project)
        self.db.commit()
        return response

    def _reference(
        self, ctx: AccessContext, project: Project, operation: str
    ) -> RepoRef:
        repo = RepoRef(project.repository_url, project.credential_id)
        if repo.credential_id:
            with immediate_write_transaction(self.db):
                append(self.db, ctx, operation, "credential", repo.credential_id)
                self.db.commit()
        else:
            self.db.rollback()
        return repo

    def test_connection(self, ctx: AccessContext, identifier: str) -> ConnectionView:
        require_operator(ctx)
        project = load_project(self.db, ctx, identifier)
        repo = self._reference(ctx, project, "POST /projects/{id}/test-connection")
        if not self.git.test_connection(ctx, repo).connected:
            raise ServiceError(
                422, "VALIDATION_ERROR", "Repository connection rejected"
            )
        return ConnectionView(checked_at=utcnow())

    def branches(
        self, ctx: AccessContext, identifier: str, page: PageRequest
    ) -> Page[BranchView]:
        project = load_project(self.db, ctx, identifier)
        repo = self._reference(ctx, project, "GET /projects/{id}/branches")
        result = self.git.branches(ctx, repo, page)
        return Page(
            items=[
                BranchView(name=row.name, head_sha=row.head_sha) for row in result.items
            ],
            total=result.total,
            page=result.page,
            page_size=result.page_size,
        )

    def commits(
        self, ctx: AccessContext, identifier: str, branch: str | None, page: PageRequest
    ) -> Page[CommitView]:
        project = load_project(self.db, ctx, identifier)
        branch = branch or project.default_branch
        repo = self._reference(ctx, project, "GET /projects/{id}/commits")
        result = self.git.commits(ctx, repo, branch, page)
        return Page(
            items=[
                CommitView(
                    sha=row.sha,
                    subject=row.subject,
                    committed_at=row.time.astimezone(timezone.utc),
                )
                for row in result.items
            ],
            total=result.total,
            page=result.page,
            page_size=result.page_size,
        )

    def detect(
        self, ctx: AccessContext, identifier: str, data: DetectStack
    ) -> StackProfileView:
        require_operator(ctx)
        project = load_project(self.db, ctx, identifier)
        check_version(project, data.version_no)
        branch = data.branch or project.default_branch
        repo = self._reference(ctx, project, "POST /projects/{id}/detect-stack")
        sha = self.git.branch_head(ctx, repo, branch)
        scan = self.git.scan_manifests(ctx, repo, sha)
        detected = self.detector.detect(ctx, scan.files)
        project = load_project(self.db, ctx, identifier)
        check_version(project, data.version_no)
        project.stack_profile_json = {
            "commit_sha": sha,
            "detected": asdict(detected) | {"truncated": scan.truncated},
        }
        project.version_no += 1
        append(self.db, ctx, "POST /projects/{id}/detect-stack", "project", identifier)
        return self._save_stack(project)

    def get_stack(self, ctx: AccessContext, identifier: str) -> StackProfileView:
        return stack_profile(load_project(self.db, ctx, identifier))

    def replace_overrides(
        self, ctx: AccessContext, identifier: str, data: ReplaceStackOverrides
    ) -> StackProfileView:
        require_operator(ctx)
        project = load_project(self.db, ctx, identifier)
        check_version(project, data.version_no)
        project.stack_overrides_json = data.overrides.model_dump(exclude_unset=True)
        project.version_no += 1
        append(self.db, ctx, "PUT /projects/{id}/stack-profile", "project", identifier)
        return self._save_stack(project)

    def _save_stack(self, project: Project) -> StackProfileView:
        self.db.flush()
        response = stack_profile(project)
        self.db.commit()
        return response
