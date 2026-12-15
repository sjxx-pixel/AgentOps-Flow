from typing import Annotated
from uuid import UUID
from fastapi import APIRouter, Query, Request, Response
from pydantic import SecretBytes
from sqlalchemy import select
from app.api.deps import Admin, Context, Database, Service, WorkspaceId
from app.adapters.protocols import LoginProof
from app.domains.workspaces import membership
from app.core.probes import dependencies
from app.models import Workspace
from app.schemas.governance import (
    AuditView,
    CredentialView,
    Grant,
    JenkinsSettings,
    Login,
    Me,
    ModelSettings,
    NewCredential,
    Page,
    PrincipalView,
    Rotation,
    WorkspaceView,
)

router = APIRouter(prefix="/api/v1")
PageNum = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=200)]


@router.get("/system/health")
def health():
    return {"status": "ok"}


@router.get("/auth/bootstrap-context")
def bootstrap_context(session: Database, response: Response) -> dict[str, str | None]:
    workspaces = session.execute(select(Workspace.id, Workspace.name).limit(2)).all()
    workspace = workspaces[0] if len(workspaces) == 1 else None
    response.headers["Cache-Control"] = "no-store"
    return {
        "single_workspace_id": workspace.id if workspace else None,
        "single_workspace_name": workspace.name if workspace else None,
    }


@router.post("/auth/login", response_model=Grant)
def login(
    data: Login,
    request: Request,
    response: Response,
    wid: WorkspaceId,
    session: Database,
):
    identity = request.app.state.identity
    host = request.client.host if request.client else ""
    request.app.state.throttle.check(host)
    grant = membership.login(
        session,
        identity,
        wid,
        LoginProof(
            data.subject, SecretBytes(data.password.get_secret_value().encode())
        ),
        request.state.correlation_id,
    )
    response.headers["Cache-Control"] = "no-store"
    return Grant(access_token=grant.access_token, expires_at=grant.expires_at)


@router.get("/auth/me")
def me(ctx: Context) -> Me:
    return Me(
        principal=PrincipalView(
            id=ctx.principal.id, display_name=ctx.principal.display_name
        ),
        workspace_id=ctx.workspace_id,
        role=ctx.role,
    )


@router.get("/workspaces", response_model=Page[WorkspaceView])
def workspaces(
    ctx: Context, service: Service, page: PageNum = 1, page_size: PageSize = 50
):
    return service.workspaces(ctx, page, page_size)


@router.get("/audit-entries", response_model=Page[AuditView])
def audit(
    ctx: Admin,
    service: Service,
    page: PageNum = 1,
    page_size: PageSize = 50,
    operation: str | None = None,
    correlation_id: UUID | None = None,
    resource_id: UUID | None = None,
):
    return service.audit(ctx, page, page_size, operation, correlation_id, resource_id)


@router.get("/credentials", response_model=Page[CredentialView])
def credentials(
    ctx: Admin, service: Service, page: PageNum = 1, page_size: PageSize = 50
):
    return service.credentials(ctx, page, page_size)


@router.post("/credentials", status_code=201)
def create(data: NewCredential, ctx: Admin, service: Service) -> CredentialView:
    return service.save_credential(ctx, data)


@router.put("/credentials/{id}")
def rotate(id: UUID, data: Rotation, request: Request, ctx: Admin, service: Service) -> CredentialView:
    return service.save_credential(ctx, data, str(id), artifacts_root=request.app.state.artifacts.root)


@router.get("/settings/jenkins", response_model=JenkinsSettings)
def jenkins(ctx: Admin, service: Service):
    return service.settings(ctx, "jenkins")


@router.put("/settings/jenkins", response_model=JenkinsSettings)
def save_jenkins(data: JenkinsSettings, ctx: Admin, service: Service):
    return service.settings(ctx, "jenkins", data)


@router.get("/settings/models", response_model=ModelSettings)
def models(ctx: Admin, service: Service):
    return service.settings(ctx, "models")


@router.put("/settings/models", response_model=ModelSettings)
def save_models(data: ModelSettings, ctx: Admin, service: Service):
    return service.settings(ctx, "models", data)


@router.get("/system/dependencies")
def probe(ctx: Context, request: Request, session: Database):
    settings = session.scalars(
        select(Workspace.jenkins_settings_json).where(Workspace.id == ctx.workspace_id)
    ).one()
    session.commit()
    return dependencies(
        request.app.state.engine, request.app.state.artifacts.root, settings.get("url")
    )
