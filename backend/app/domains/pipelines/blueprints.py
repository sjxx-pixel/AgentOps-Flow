from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.git import ProjectGitProvider
from app.adapters.git.files import JenkinsfileSnapshot
from app.adapters.generator import (
    JenkinsBlueprintSpec,
    TEMPLATE_VERSION,
    invalid_blueprint,
    validate_eval_options,
)
from app.adapters.protocols import PageRequest, PipelineGenerator, RepoRef
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.core.eval_policy import EvalIngestionError
from app.domains.audit import append
from app.domains.evaluations.metric_registry import validate_metric_ownership
from app.domains.projects import (
    check_version,
    load_project,
    read_snapshot_jenkinsfile,
    require_git_binding,
    require_operator,
    require_source_binding,
    resolve_snapshot_artifact_ref,
    stack_profile,
)
from app.models import EvalDataset, EvalDatasetVersion, PipelineBlueprint
from app.models.base import new_id
from app.schemas.blueprints import (
    BlueprintInput,
    BlueprintPreview,
    BlueprintView,
    EvalStageConfig,
    SaveBlueprint,
)
from app.schemas.governance import Page


class PipelineBlueprints:
    def __init__(
        self,
        db: Session,
        git: ProjectGitProvider,
        generator: PipelineGenerator,
        *,
        artifacts: Any = None,
    ):
        self.db = db
        self.git = git
        self.generator = generator
        self.artifacts = artifacts

    def list(
        self, ctx: AccessContext, project_id: str, page: PageRequest
    ) -> Page[BlueprintView]:
        load_project(self.db, ctx, project_id)
        scope = (
            PipelineBlueprint.workspace_id == ctx.workspace_id,
            PipelineBlueprint.project_id == project_id,
        )
        total = (
            self.db.scalar(
                select(func.count()).select_from(PipelineBlueprint).where(*scope)
            )
            or 0
        )
        rows = self.db.scalars(
            select(PipelineBlueprint)
            .where(*scope)
            .order_by(PipelineBlueprint.revision.desc())
            .offset((page.page - 1) * page.page_size)
            .limit(page.page_size)
        )
        return Page(
            items=[BlueprintView.model_validate(row) for row in rows],
            total=total,
            page=page.page,
            page_size=page.page_size,
        )

    def _check_revision(
        self, ctx: AccessContext, project_id: str, expected: int
    ) -> None:
        latest = (
            self.db.scalar(
                select(func.max(PipelineBlueprint.revision)).where(
                    PipelineBlueprint.workspace_id == ctx.workspace_id,
                    PipelineBlueprint.project_id == project_id,
                )
            )
            or 0
        )
        if latest != expected:
            raise ServiceError(
                409, "CONFLICT", "Pipeline Blueprint revision has changed"
            )

    def _validate_eval_stages(
        self, ctx: AccessContext, project_id: str, data: BlueprintInput, *, existing: bool
    ) -> None:
        for stage in data.stages:
            if stage.key != "eval":
                continue
            try:
                eval_cfg = EvalStageConfig.model_validate(stage.parameters)
                ownership: dict[str, list[str]] = {
                    str(e.provider): e.metrics
                    for e in eval_cfg.effective_engines()
                    if e.metrics
                }
                if ownership:
                    validate_metric_ownership(ownership)
            except (ValidationError, EvalIngestionError, ValueError) as exc:
                raise invalid_blueprint(str(exc)) from None
            validate_eval_options(stage.parameters, existing=existing)
            dvid = stage.parameters.get("dataset_version_id")
            if isinstance(dvid, str) and dvid:
                owned = self.db.scalar(
                    select(EvalDatasetVersion.id)
                    .join(
                        EvalDataset,
                        (EvalDataset.workspace_id == EvalDatasetVersion.workspace_id)
                        & (EvalDataset.id == EvalDatasetVersion.dataset_id),
                    )
                    .where(
                        EvalDatasetVersion.workspace_id == ctx.workspace_id,
                        EvalDatasetVersion.id == dvid,
                        EvalDataset.project_id == project_id,
                    )
                )
                if owned is None:
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Evaluation dataset version must belong to this Project",
                    )

    def _render(
        self,
        ctx: AccessContext,
        project_id: str,
        data: BlueprintInput,
        *,
        expected: int | None = None,
    ) -> tuple[BlueprintPreview, int]:
        require_operator(ctx)
        project = load_project(self.db, ctx, project_id)
        if expected is not None:
            self._check_revision(ctx, project_id, expected)
        existing = data.existing_jenkinsfile_mode == "EXISTING"
        self._validate_eval_stages(ctx, project_id, data, existing=existing)
        profile = stack_profile(project)
        stack = profile.effective.model_dump()
        detected_paths = (
            tuple(item.path for item in profile.detected.evidence)
            if profile.detected is not None
            else ()
        )
        stack_detected = profile.detected is not None
        version = project.version_no
        source_mode = require_source_binding(project)
        resolved_snap_id: str | None = None

        if source_mode == "SNAPSHOT":
            if getattr(data, "poll_scm_cron", None):
                raise invalid_blueprint(
                    "SCM polling is not supported for LOCAL_ONLY snapshot projects"
                )
            if existing and data.source_snapshot_id is None:
                raise invalid_blueprint(
                    "Existing Jenkinsfile mode requires a pinned source snapshot"
                )
            snap_id = str(data.source_snapshot_id) if data.source_snapshot_id else None
            snap, art_ref = resolve_snapshot_artifact_ref(
                self.db, ctx, project_id, snap_id
            )
            if data.commit_sha and data.commit_sha != snap.content_sha256:
                raise invalid_blueprint(
                    "commit_sha does not match selected source snapshot"
                )
            resolved_snap_id = snap.id
            sha = snap.content_sha256
            has_jf_meta = bool((snap.metadata_json or {}).get("has_jenkinsfile"))
            repository_url = ""
            self.db.commit()
            if self.artifacts is not None:
                jenkinsfile = read_snapshot_jenkinsfile(
                    self.artifacts, ctx, art_ref, read=existing
                )
            elif existing:
                raise invalid_blueprint(
                    "Snapshot artifact store unavailable for Existing Jenkinsfile mode"
                )
            else:
                jenkinsfile = JenkinsfileSnapshot(exists=has_jf_meta, content=None)
        else:
            if data.source_snapshot_id is not None:
                raise invalid_blueprint(
                    "Git-bound projects do not accept source_snapshot_id"
                )
            provider, url, default_branch = require_git_binding(project)
            if existing and not data.commit_sha:
                raise invalid_blueprint(
                    "Existing Jenkinsfile mode requires a pinned commit"
                )
            repo = RepoRef(url, project.credential_id, provider=provider)
            branch = data.branch or default_branch
            operation = "POST /projects/{id}/pipeline-blueprints"
            repository_url = self.git.checkout_url(repo, local=provider == "local")
            if repo.credential_id:
                append(
                    self.db,
                    ctx,
                    operation if expected is not None else operation + "/preview",
                    "credential",
                    repo.credential_id,
                )
            self.db.commit()
            sha = data.commit_sha or self.git.branch_head(ctx, repo, branch)
            jenkinsfile = self.git.inspect_jenkinsfile(ctx, repo, sha, read=existing)

        spec = JenkinsBlueprintSpec(
            stages=tuple(stage.model_dump() for stage in data.stages),
            jenkinsfile_mode=data.existing_jenkinsfile_mode,
            template_revision=TEMPLATE_VERSION,
            repository_url=repository_url,
            stack=stack,
            commit_sha=sha,
            existing_jenkinsfile=jenkinsfile.content,
            source_snapshot_id=resolved_snap_id if existing else None,
            detected_paths=detected_paths,
            stack_detected=stack_detected,
        )
        result = self.generator.render(ctx, spec)
        return BlueprintPreview(
            stage_config_json=result.stage_config,
            template_version=TEMPLATE_VERSION,
            rendered_jenkinsfile=result.text,
            existing_jenkinsfile_detected=jenkinsfile.exists,
            commit_sha=sha,
            source_snapshot_id=resolved_snap_id,
        ), version

    def preview(
        self, ctx: AccessContext, project_id: str, data: BlueprintInput
    ) -> BlueprintPreview:
        return self._render(ctx, project_id, data)[0]

    def save(
        self, ctx: AccessContext, project_id: str, data: SaveBlueprint
    ) -> BlueprintView:
        preview, project_version = self._render(
            ctx, project_id, data, expected=data.expected_revision
        )
        project = load_project(self.db, ctx, project_id, lock=True)
        check_version(project, project_version)
        self._check_revision(ctx, project_id, data.expected_revision)
        row = PipelineBlueprint(
            id=new_id(),
            workspace_id=ctx.workspace_id,
            project_id=project_id,
            revision=data.expected_revision + 1,
            stage_config_json=preview.stage_config_json,
            schedule_cron=data.schedule_cron,
            poll_scm_cron=data.poll_scm_cron,
            template_version=preview.template_version,
            rendered_jenkinsfile=preview.rendered_jenkinsfile,
            existing_jenkinsfile_mode=data.existing_jenkinsfile_mode,
        )
        self.db.add(row)
        append(
            self.db,
            ctx,
            "POST /projects/{id}/pipeline-blueprints",
            "pipeline_blueprint",
            row.id,
        )
        try:
            self.db.flush()
            response = BlueprintView.model_validate(row)
            self.db.commit()
        except IntegrityError:
            raise ServiceError(
                409, "CONFLICT", "Pipeline Blueprint revision has changed"
            ) from None
        return response
