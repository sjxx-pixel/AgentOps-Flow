from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.adapters.protocols import PageRequest
from app.api.deps import Context, Database, SdkContext
from app.api.routes import PageNum, PageSize
from app.core.errors import forbidden
from app.domains.evaluations.baseline import validate_baseline_eligibility
from app.domains.pipelines.blueprints import PipelineBlueprints
from app.domains.projects import (
    Projects,
    create_note,
    delete_note,
    list_notes,
    review_note,
    update_note,
)
from app.domains.quality_gates.service import ensure_default_policy
from app.domains.remediations.patch_guard import normalize_allowed_source_roots
from app.compose_dependencies import (
    ComposeManifestServicesView,
    StarterComposePreviewRequest,
    StarterComposePreviewView,
)
from app.project_context import ProjectContextView, read_project_context
from app.project_readiness import (
    ProjectReadinessView,
    ReadinessTarget,
    evaluate_project_readiness,
    inspect_project_compose_manifest,
    preview_project_starter_compose,
)
from app.project_deletion import (
    assert_project_archivable,
    delete_project as run_delete_project,
    inspect_project_deletion,
)
from app.schemas.blueprints import (
    BlueprintInput,
    BlueprintPreview,
    BlueprintView,
    SaveBlueprint,
)
from app.schemas.governance import Page
from app.schemas.projects import (
    BranchName,
    BranchView,
    CommitView,
    ConnectionCheck,
    ConnectionView,
    DetectStack,
    ProjectAttachGit,
    ProjectContextNoteCreate,
    ProjectContextNoteReview,
    ProjectContextNoteUpdate,
    ProjectContextNoteView,
    ProjectCreate,
    ProjectDeleteRequest,
    ProjectDeletionPreviewView,
    ProjectDeletionResultView,
    ProjectPatch,
    ProjectView,
    ReplaceStackOverrides,
    StackProfileView,
)

PublicContextRole = Literal["local_dev_workspace", "test_design", "diagnostics"]
router = APIRouter(prefix="/api/v1/projects")


def _projects(request: Request, db: Database) -> Projects:
    return Projects(
        db,
        request.app.state.git,
        request.app.state.project_detector,
        artifacts=request.app.state.artifacts,
        on_project_created=ensure_default_policy,
        validate_baseline=validate_baseline_eligibility,
        before_archive=assert_project_archivable,
        validate_remediation_roots=normalize_allowed_source_roots,
    )


def _blueprints(request: Request, db: Database) -> PipelineBlueprints:
    return PipelineBlueprints(
        db,
        request.app.state.git,
        request.app.state.pipeline_generator,
        artifacts=request.app.state.artifacts,
    )


def _pagination(page: PageNum = 1, page_size: PageSize = 50) -> PageRequest:
    return PageRequest(page, page_size)


ProjectService = Annotated[Projects, Depends(_projects)]
BlueprintService = Annotated[PipelineBlueprints, Depends(_blueprints)]
Pagination = Annotated[PageRequest, Depends(_pagination)]


@router.get("")
def list_projects(
    ctx: SdkContext, service: ProjectService, page: Pagination
) -> Page[ProjectView]:
    return service.list(ctx, page)


@router.post("", status_code=201)
def create_project(
    data: ProjectCreate, ctx: Context, service: ProjectService, response: Response
) -> ProjectView:
    project = service.create(ctx, data)
    response.headers["Location"] = f"/api/v1/projects/{project.id}"
    return project


@router.get("/{id}")
def get_project(id: UUID, ctx: Context, service: ProjectService) -> ProjectView:
    return service.get(ctx, str(id))


@router.get("/{id}/context")
def get_project_context(
    id: UUID,
    ctx: Context,
    request: Request,
    response: Response,
    db: Database,
    service: ProjectService,
    role: PublicContextRole = "local_dev_workspace",
) -> ProjectContextView:
    if role != "local_dev_workspace" and ctx.role not in {"admin", "operator"}:
        raise forbidden()
    response.headers["Cache-Control"] = "no-store"
    return read_project_context(
        db, request.app.state, ctx, str(id), service, consumer_role=role
    )


@router.get("/{id}/readiness")
def get_project_readiness(
    id: UUID,
    ctx: Context,
    request: Request,
    response: Response,
    db: Database,
    service: ProjectService,
    target: ReadinessTarget = "cd_local_compose",
    enable_eval: bool = False,
    enable_repair: bool = False,
    environment_id: UUID | None = None,
    branch: Annotated[str | None, Query(max_length=160)] = None,
    source_snapshot_id: UUID | None = None,
    include_templates: bool = True,
) -> ProjectReadinessView:
    response.headers["Cache-Control"] = "no-store"
    return evaluate_project_readiness(
        db,
        request.app.state,
        ctx,
        str(id),
        service,
        target=target,
        enable_eval=enable_eval,
        enable_repair=enable_repair,
        environment_id=str(environment_id) if environment_id else None,
        branch=branch,
        source_snapshot_id=str(source_snapshot_id) if source_snapshot_id else None,
        include_templates=include_templates,
    )


@router.get("/{id}/compose-manifest-services")
def get_compose_manifest_services(
    id: UUID,
    ctx: Context,
    request: Request,
    response: Response,
    db: Database,
    compose_file: Annotated[str, Query(max_length=255)] = "docker-compose.yml",
    branch: Annotated[str | None, Query(max_length=160)] = None,
    source_snapshot_id: UUID | None = None,
) -> ComposeManifestServicesView:
    response.headers["Cache-Control"] = "no-store"
    return inspect_project_compose_manifest(
        db,
        request.app.state,
        ctx,
        str(id),
        compose_file=compose_file,
        branch=branch,
        source_snapshot_id=str(source_snapshot_id) if source_snapshot_id else None,
    )


@router.post("/{id}/starter-compose-preview")
def post_starter_compose_preview(
    id: UUID,
    data: StarterComposePreviewRequest,
    ctx: Context,
    response: Response,
    db: Database,
) -> StarterComposePreviewView:
    response.headers["Cache-Control"] = "no-store"
    return preview_project_starter_compose(db, ctx, str(id), data)


@router.get("/{id}/context-notes")
def get_context_notes(
    id: UUID,
    ctx: Context,
    db: Database,
    service: ProjectService,
    approved_only: bool = False,
) -> list[ProjectContextNoteView]:
    service.get(ctx, str(id))
    return list_notes(db, ctx, str(id), approved_only=approved_only)


@router.post("/{id}/context-notes", status_code=201)
def add_context_note(
    id: UUID,
    data: ProjectContextNoteCreate,
    ctx: Context,
    db: Database,
    service: ProjectService,
) -> ProjectContextNoteView:
    service.get(ctx, str(id))
    return create_note(db, ctx, str(id), data)


@router.patch("/{id}/context-notes/{note_id}")
def edit_context_note(
    id: UUID,
    note_id: UUID,
    data: ProjectContextNoteUpdate,
    ctx: Context,
    db: Database,
    service: ProjectService,
) -> ProjectContextNoteView:
    service.get(ctx, str(id))
    return update_note(db, ctx, str(id), str(note_id), data)


@router.post("/{id}/context-notes/{note_id}/review")
def review_context_note(
    id: UUID,
    note_id: UUID,
    data: ProjectContextNoteReview,
    ctx: Context,
    db: Database,
    service: ProjectService,
) -> ProjectContextNoteView:
    service.get(ctx, str(id))
    return review_note(db, ctx, str(id), str(note_id), data)


@router.delete("/{id}/context-notes/{note_id}", status_code=204)
def remove_context_note(
    id: UUID,
    note_id: UUID,
    ctx: Context,
    db: Database,
    service: ProjectService,
) -> Response:
    service.get(ctx, str(id))
    delete_note(db, ctx, str(id), str(note_id))
    return Response(status_code=204)


@router.patch("/{id}")
def patch_project(
    id: UUID, data: ProjectPatch, ctx: Context, service: ProjectService
) -> ProjectView:
    return service.patch(ctx, str(id), data)


@router.get("/{id}/deletion-preview")
def get_deletion_preview(
    id: UUID, ctx: Context, db: Database
) -> ProjectDeletionPreviewView:
    return inspect_project_deletion(db, ctx, str(id))


@router.delete("/{id}")
def delete_project(
    id: UUID,
    data: ProjectDeleteRequest,
    ctx: Context,
    request: Request,
    db: Database,
) -> ProjectDeletionResultView:
    return run_delete_project(db, request.app.state, ctx, str(id), data)


@router.post("/{id}/attach-git")
def attach_git(
    id: UUID, data: ProjectAttachGit, ctx: Context, service: ProjectService
) -> ProjectView:
    return service.attach_git(ctx, str(id), data)


@router.post("/{id}/test-connection")
def test_connection(
    id: UUID,
    ctx: Context,
    service: ProjectService,
    data: ConnectionCheck | None = None,
) -> ConnectionView:
    return service.test_connection(ctx, str(id))


@router.get("/{id}/branches")
def branches(
    id: UUID, ctx: Context, service: ProjectService, page: Pagination
) -> Page[BranchView]:
    return service.branches(ctx, str(id), page)


@router.get("/{id}/commits")
def commits(
    id: UUID,
    ctx: Context,
    service: ProjectService,
    page: Pagination,
    branch: BranchName | None = None,
) -> Page[CommitView]:
    return service.commits(ctx, str(id), branch, page)


@router.post("/{id}/detect-stack")
def detect_stack(
    id: UUID, data: DetectStack, ctx: Context, service: ProjectService
) -> StackProfileView:
    return service.detect(ctx, str(id), data)


@router.get("/{id}/stack-profile")
def get_stack(id: UUID, ctx: Context, service: ProjectService) -> StackProfileView:
    return service.get_stack(ctx, str(id))


@router.put("/{id}/stack-profile")
def replace_stack(
    id: UUID,
    data: ReplaceStackOverrides,
    ctx: Context,
    service: ProjectService,
) -> StackProfileView:
    return service.replace_overrides(ctx, str(id), data)


@router.get("/{id}/pipeline-blueprints")
def list_blueprints(
    id: UUID,
    ctx: Context,
    service: BlueprintService,
    page: Pagination,
) -> Page[BlueprintView]:
    return service.list(ctx, str(id), page)


@router.post("/{id}/pipeline-blueprints/preview")
def preview_blueprint(
    id: UUID,
    data: BlueprintInput,
    ctx: Context,
    service: BlueprintService,
) -> BlueprintPreview:
    return service.preview(ctx, str(id), data)


@router.post("/{id}/pipeline-blueprints", status_code=201)
def save_blueprint(
    id: UUID,
    data: SaveBlueprint,
    ctx: Context,
    service: BlueprintService,
) -> BlueprintView:
    return service.save(ctx, str(id), data)
