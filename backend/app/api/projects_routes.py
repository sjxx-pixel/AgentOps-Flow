from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.adapters.protocols import PageRequest
from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.domains.evaluations.baseline import validate_baseline_eligibility
from app.domains.pipelines.blueprints import PipelineBlueprints
from app.domains.projects import Projects
from app.domains.quality_gates.service import ensure_default_policy
from app.project_context import ConsumerRole, ProjectContextView, read_project_context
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
    ProjectCreate,
    ProjectDeleteRequest,
    ProjectDeletionPreviewView,
    ProjectDeletionResultView,
    ProjectPatch,
    ProjectView,
    ReplaceStackOverrides,
    StackProfileView,
)

router = APIRouter(prefix="/api/v1/projects")


def _projects(request: Request, db: Database) -> Projects:
    return Projects(
        db,
        request.app.state.git,
        request.app.state.project_detector,
        on_project_created=ensure_default_policy,
        validate_baseline=validate_baseline_eligibility,
        before_archive=assert_project_archivable,
    )


def _blueprints(request: Request, db: Database) -> PipelineBlueprints:
    return PipelineBlueprints(
        db, request.app.state.git, request.app.state.pipeline_generator
    )


def _pagination(page: PageNum = 1, page_size: PageSize = 50) -> PageRequest:
    return PageRequest(page, page_size)


ProjectService = Annotated[Projects, Depends(_projects)]
BlueprintService = Annotated[PipelineBlueprints, Depends(_blueprints)]
Pagination = Annotated[PageRequest, Depends(_pagination)]


@router.get("")
def list_projects(
    ctx: Context, service: ProjectService, page: Pagination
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
    role: ConsumerRole = "local_dev_workspace",
) -> ProjectContextView:
    response.headers["Cache-Control"] = "no-store"
    return read_project_context(
        db, request.app.state, ctx, str(id), service, consumer_role=role
    )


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
