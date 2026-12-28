from uuid import UUID

from fastapi import APIRouter, Request

from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.api.runs_routes import Key
from app.domains.deployments import releases
from app.domains.deployments.environments import (
    create_environment,
    decommission_environment,
    list_environments,
    patch_environment,
)
from app.schemas.deployments import (
    Approval,
    EnvironmentCreate,
    EnvironmentDecommission,
    EnvironmentPatch,
    EnvironmentView,
    ReleaseCreate,
    ReleaseRecover,
    ReleaseView,
)
from app.schemas.governance import Input, Page

router = APIRouter(prefix="/api/v1")


@router.get("/projects/{id}/environments")
def environments(
    id: UUID,
    request: Request,
    db: Database,
    ctx: Context,
    page: PageNum = 1,
    page_size: PageSize = 50,
) -> Page[EnvironmentView]:
    return list_environments(
        db, ctx, str(id), page, page_size, request.app.state.secrets
    )


@router.post("/projects/{id}/environments", status_code=201)
def add_environment(
    id: UUID,
    data: EnvironmentCreate,
    request: Request,
    db: Database,
    ctx: Context,
) -> EnvironmentView:
    state = request.app.state
    return create_environment(
        db, ctx, str(id), data, state.secrets, state.artifacts.root
    )


@router.patch("/environments/{id}")
def update_environment(
    id: UUID,
    data: EnvironmentPatch,
    request: Request,
    db: Database,
    ctx: Context,
) -> EnvironmentView:
    state = request.app.state
    return patch_environment(
        db, ctx, str(id), data, state.secrets, state.artifacts.root
    )


@router.post("/environments/{id}/decommission")
def decommission(
    id: UUID,
    data: EnvironmentDecommission,
    request: Request,
    db: Database,
    ctx: Context,
) -> EnvironmentView:
    return decommission_environment(
        db, ctx, str(id), data, request.app.state.secrets
    )


@router.get("/projects/{id}/releases")
def history(
    id: UUID,
    db: Database,
    ctx: Context,
    environment_id: UUID | None = None,
    status: str | None = None,
    page: PageNum = 1,
    page_size: PageSize = 50,
) -> Page[ReleaseView]:
    return releases.list_releases(
        db, ctx, str(id), environment_id, status, page, page_size
    )


@router.post("/projects/{id}/releases", status_code=202)
def create(
    id: UUID,
    data: ReleaseCreate,
    db: Database,
    ctx: Context,
    request: Request,
    key: Key = None,
) -> ReleaseView:
    return releases.create(
        db,
        ctx,
        str(id),
        data,
        key,
        request.app.state.build_manifests,
        git=request.app.state.git,
    )


@router.get("/releases/{id}")
def detail(id: UUID, db: Database, ctx: Context) -> ReleaseView:
    return ReleaseView.model_validate(releases.release(db, ctx, str(id)))


@router.get("/releases/{id}/lineage")
def lineage(id: UUID, request: Request, db: Database, ctx: Context):
    return releases.lineage(db, ctx, str(id), request.app.state.secrets)


@router.get("/runs/{id}/lineage")
def forward(id: UUID, db: Database, ctx: Context):
    return releases.forward_lineage(db, ctx, str(id))


@router.post("/releases/{id}/approve", status_code=202)
def approve(
    id: UUID,
    data: Approval,
    request: Request,
    db: Database,
    ctx: Context,
    key: Key = None,
) -> ReleaseView:
    return releases.approve(
        db, ctx, str(id), data, key, manifests=request.app.state.build_manifests
    )


@router.post("/releases/{id}/rollback", status_code=202)
def rollback(
    id: UUID,
    data: Input,
    request: Request,
    db: Database,
    ctx: Context,
    key: Key = None,
) -> ReleaseView:
    return releases.rollback(
        db, ctx, str(id), data, key, manifests=request.app.state.build_manifests
    )


@router.post("/releases/{id}/recover", status_code=202)
def recover(
    id: UUID,
    data: ReleaseRecover,
    db: Database,
    ctx: Context,
    key: Key = None,
) -> ReleaseView:
    return releases.recover_unresolved_release(db, ctx, str(id), data, key)
