from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, Form, Request, UploadFile

from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.api.runs_routes import Key
from app.domains.deployments import bootstrap, releases
from app.domains.deployments.environments import (
    create_environment,
    decommission_environment,
    list_environments,
    patch_environment,
)
from app.schemas.deployments import (
    Approval,
    DataBootstrapCreate,
    DataBootstrapView,
    EnvironmentCreate,
    EnvironmentDecommission,
    EnvironmentPatch,
    EnvironmentView,
    ReleaseCancel,
    ReleaseCreate,
    ReleaseRecover,
    ReleaseView,
    RollbackRequest,
)
from app.schemas.governance import Page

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


@router.post("/releases/{id}/cancel", status_code=200)
def cancel(
    id: UUID,
    data: ReleaseCancel,
    db: Database,
    ctx: Context,
    key: Key = None,
) -> ReleaseView:
    return releases.cancel(db, ctx, str(id), data, key)


@router.post("/releases/{id}/rollback", status_code=202)
def rollback(
    id: UUID,
    data: RollbackRequest,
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


@router.get("/environments/{id}/data-bootstrap")
def list_bootstraps(
    id: UUID,
    db: Database,
    ctx: Context,
    page: PageNum = 1,
    page_size: PageSize = 50,
) -> Page[DataBootstrapView]:
    return bootstrap.list_bootstrap_jobs(db, ctx, str(id), page, page_size)


@router.post("/environments/{id}/data-bootstrap", status_code=202)
def create_bootstrap(
    id: UUID,
    data: DataBootstrapCreate,
    db: Database,
    ctx: Context,
    key: Key = None,
) -> DataBootstrapView:
    return bootstrap.create_bootstrap_job(db, ctx, str(id), data, key)


@router.post("/environments/{id}/data-bootstrap/upload", status_code=202)
async def upload_bootstrap(
    id: UUID,
    db: Database,
    ctx: Context,
    file: Annotated[UploadFile, File(...)],
    payload_kind: Annotated[str, Form()] = "SQLITE_DB",
    mode: Annotated[str, Form()] = "IF_EMPTY",
    target_service: Annotated[str, Form()] = "app",
    target_path: Annotated[str, Form()] = "/var/lib/aof-data/app.sqlite3",
    confirm_environment_name: Annotated[str | None, Form()] = None,
    reason: Annotated[str | None, Form()] = None,
    key: Key = None,
) -> DataBootstrapView:
    raw = await file.read(bootstrap.MAX_DIRECT_BOOTSTRAP_BYTES + 1)
    data = DataBootstrapCreate(
        source_kind="DIRECT_UPLOAD",
        payload_kind=payload_kind,  # type: ignore[arg-type]
        mode=mode,  # type: ignore[arg-type]
        target_service=target_service,
        target_path=target_path,
        confirm_environment_name=confirm_environment_name,
        reason=reason,
    )
    return bootstrap.create_bootstrap_job(
        db, ctx, str(id), data, key, payload_bytes_data=raw
    )


@router.post("/data-bootstrap/{id}/abort")
def abort_bootstrap(
    id: UUID,
    data: ReleaseCancel,
    db: Database,
    ctx: Context,
) -> DataBootstrapView:
    return bootstrap.abort_bootstrap_job(db, ctx, str(id), data.version_no, data.reason)
