from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session

from app.api.deps import Context, Database
from app.api.projects_routes import _projects
from app.core.db import immediate_write_transaction
from app.core.errors import ServiceError
from app.domains.local_workspace import LocalWorkspace
from app.domains.local_workspace.companion import Companion
from app.domains.local_workspace.companion_auth import (
    authenticate_companion,
    issue_token,
    pair,
)
from app.domains.workspaces.governance import redactor_for
from app.models import (
    DevelopmentHost,
    DevelopmentHostCommand,
    DevelopmentService,
    LocalProjectBinding,
)
from app.schemas import local_workspace as s

router = APIRouter(prefix="/api/v1/local-workspace")
Key = Annotated[str, Header(alias="Idempotency-Key")]


def _workspace(request: Request, db: Database) -> LocalWorkspace:
    return LocalWorkspace(db, artifacts_root=request.app.state.artifacts.root)


Service = Annotated[LocalWorkspace, Depends(_workspace)]


def _companion(request: Request, db: Database) -> Companion:
    state = request.app.state
    headers = request.headers
    with immediate_write_transaction(db):
        device = authenticate_companion(
            db,
            state.companion_replay_cache,
            headers.get("authorization", ""),
            headers.get("x-aof-timestamp", ""),
            headers.get("x-aof-nonce", ""),
            request.state.correlation_id,
        )
    request.state.access_context = device.ctx
    return Companion(db, device)


Agent = Annotated[Companion, Depends(_companion)]


@router.post("/hosts/pairing-token", status_code=201)
def token(
    data: s.PairingTokenCreate, ctx: Context, db: Database, response: Response
) -> s.PairingTokenView:
    response.headers["Cache-Control"] = "no-store"
    return issue_token(db, ctx, data)


@router.get("/hosts")
def hosts(ctx: Context, service: Service) -> list[s.HostView]:
    return service.hosts(ctx)


@router.get("/hosts/{id}")
def host(id: UUID, ctx: Context, service: Service) -> s.HostView:
    return s.HostView.model_validate(service.get(ctx, DevelopmentHost, str(id)))


@router.post("/hosts/{id}/revoke")
def revoke(id: UUID, data: s.HostRevoke, ctx: Context, service: Service) -> s.HostView:
    return service.revoke_host(ctx, str(id), data.version_no)


@router.post("/hosts/{id}/roots", status_code=201)
def register(
    id: UUID, data: s.AuthorizedRootCreate, ctx: Context, service: Service
) -> s.AuthorizedRootView:
    return service.register(ctx, str(id), data)


@router.get("/hosts/{id}/roots")
def roots(id: UUID, ctx: Context, service: Service) -> list[s.AuthorizedRootView]:
    return service.roots(ctx, str(id))


@router.post("/roots/{id}/revoke")
def revoke_root(
    id: UUID, data: s.AuthorizedRootRevoke, ctx: Context, service: Service
) -> s.AuthorizedRootView:
    return service.revoke_root(ctx, str(id), data.version_no)


@router.put("/roots/{id}/curation")
def update_curation(
    id: UUID, data: s.AuthorizedRootCurationUpdate, ctx: Context, service: Service
) -> s.AuthorizedRootView:
    return service.update_curation(ctx, str(id), data)


@router.post("/roots/{id}/discover", status_code=202)
def discover(
    id: UUID, ctx: Context, service: Service, data: s.DiscoverRootRequest | None = None
) -> s.HostCommandView:
    req = data or s.DiscoverRootRequest()
    return service.discover(
        ctx, str(id), req.max_depth, req.relative_path, mode=req.mode
    )


@router.post("/roots/{id}/check-conflicts")
def check_conflicts(
    id: UUID,
    data: s.DirectoryConflictCheckRequest,
    ctx: Context,
    service: Service,
) -> s.DirectoryConflictCheckResponse:
    return service.check_directory_conflicts(ctx, str(id), data)


@router.get("/commands/{id}")
def command(id: UUID, ctx: Context, service: Service) -> s.HostCommandView:
    return s.HostCommandView.model_validate(
        service.get(ctx, DevelopmentHostCommand, str(id))
    )


@router.post("/bindings", status_code=201)
def bind(
    data: s.LocalProjectBindingCreate,
    request: Request,
    ctx: Context,
    db: Database,
    service: Service,
) -> s.LocalProjectBindingView:
    # Projects.create commits its own session. Join the binding transaction via a savepoint.
    with (
        immediate_write_transaction(db),
        Session(db.connection(), join_transaction_mode="create_savepoint") as nested,
    ):
        return service.bind(ctx, data, _projects(request, nested))


@router.post("/bindings/batch", status_code=201)
def bind_batch(
    data: s.BatchProjectRegisterRequest,
    request: Request,
    ctx: Context,
    db: Database,
    service: Service,
) -> s.BatchProjectRegisterResponse:
    with (
        immediate_write_transaction(db),
        Session(db.connection(), join_transaction_mode="create_savepoint") as nested,
    ):
        return service.bind_batch(ctx, data, _projects(request, nested))


@router.delete("/bindings/{id}", status_code=204)
def delete_binding(id: UUID, ctx: Context, service: Service) -> None:
    service.delete_binding(ctx, str(id))


@router.get("/bindings")
def list_bindings(
    ctx: Context,
    service: Service,
    project_id: UUID | None = None,
    host_id: UUID | None = None,
) -> list[s.LocalProjectBindingView]:
    return service.list_bindings(
        ctx,
        project_id=str(project_id) if project_id else None,
        host_id=str(host_id) if host_id else None,
    )


@router.get("/projects/summary")
def project_summaries(
    ctx: Context, service: Service
) -> list[s.ProjectLocalSummaryView]:
    return service.project_summaries(ctx)


@router.get("/projects/{project_id}/workspace")
def project_workspace(
    project_id: UUID, ctx: Context, service: Service
) -> s.ProjectLocalWorkspaceView:
    return service.project_workspace(ctx, str(project_id))


@router.post("/projects/{project_id}/check-ports", status_code=202)
def check_project_ports(
    project_id: UUID,
    ctx: Context,
    service: Service,
    data: s.CheckPortsInput | None = None,
) -> list[s.HostCommandView]:
    req = data or s.CheckPortsInput()
    return service.check_project_ports(
        ctx, str(project_id), req.bind_address, extra_ports=req.extra_ports
    )


@router.get("/bindings/{id}")
def binding(id: UUID, ctx: Context, service: Service) -> s.LocalProjectBindingView:
    return s.LocalProjectBindingView.model_validate(
        service.get(ctx, LocalProjectBinding, str(id))
    )


@router.patch("/bindings/{id}/evidence")
def update_binding_evidence(
    id: UUID,
    data: s.LocalBindingEvidenceUpdate,
    ctx: Context,
    service: Service,
) -> s.LocalProjectBindingView:
    return service.update_binding_evidence(ctx, str(id), data)


@router.patch("/bindings/{id}/compose-deps-config")
def update_compose_deps_config(
    id: UUID,
    data: s.LocalBindingComposeDepsConfigUpdate,
    ctx: Context,
    service: Service,
) -> s.LocalProjectBindingView:
    return service.update_compose_deps_config(ctx, str(id), data)


@router.post("/bindings/{id}/compose-deps/inspect", status_code=202)
def inspect_compose_deps(
    id: UUID,
    ctx: Context,
    service: Service,
    data: s.ComposeDepsInspectInput | None = None,
) -> s.HostCommandView:
    return service.inspect_compose_deps(ctx, str(id), data)


@router.post("/bindings/{id}/compose-deps/start", status_code=202)
def start_compose_deps(
    id: UUID,
    ctx: Context,
    service: Service,
    key: Key = "",
    data: s.ComposeDepsActionInput | None = None,
) -> s.HostCommandView:
    return service.start_compose_deps(ctx, str(id), key, data)


@router.post("/bindings/{id}/compose-deps/stop", status_code=202)
def stop_compose_deps(
    id: UUID,
    ctx: Context,
    service: Service,
    key: Key = "",
    data: s.ComposeDepsActionInput | None = None,
) -> s.HostCommandView:
    return service.stop_compose_deps(ctx, str(id), key, data)


@router.post("/bindings/{id}/services", status_code=201)
def create_service(
    id: UUID, data: s.DevelopmentServiceCreate, ctx: Context, service: Service
) -> s.DevelopmentServiceView:
    return service.create_service(ctx, str(id), data)


@router.get("/services/{id}")
def read_service(id: UUID, ctx: Context, service: Service) -> s.DevelopmentServiceView:
    return s.DevelopmentServiceView.model_validate(
        service.get(ctx, DevelopmentService, str(id))
    )


@router.post("/services/{id}/confirm")
def confirm(
    id: UUID, data: s.DevelopmentServiceConfirm, ctx: Context, service: Service
) -> s.DevelopmentServiceView:
    return service.confirm(ctx, str(id), data)


@router.patch("/services/{id}")
def update_service(
    id: UUID, data: s.DevelopmentServiceUpdate, ctx: Context, service: Service
) -> s.DevelopmentServiceView:
    return service.update_service(ctx, str(id), data)


@router.delete("/services/{id}", status_code=204)
def delete_service(id: UUID, ctx: Context, service: Service) -> None:
    service.delete_service(ctx, str(id))


@router.post("/services/{id}/start", status_code=202)
def start(
    id: UUID,
    ctx: Context,
    service: Service,
    key: Key = "",
    data: s.RuntimeActionInput | None = None,
) -> s.DevelopmentRuntimeView:
    req = data or s.RuntimeActionInput()
    return service.start_service(
        ctx, str(id), req.bind_address, key, override_port=req.override_port
    )


@router.post("/services/{id}/restart", status_code=202)
def restart(
    id: UUID,
    ctx: Context,
    service: Service,
    key: Key = "",
    data: s.RuntimeActionInput | None = None,
) -> s.DevelopmentRuntimeView:
    req = data or s.RuntimeActionInput()
    return service.restart_service(
        ctx, str(id), req.bind_address, key, override_port=req.override_port
    )


@router.post("/runtimes/{id}/stop", status_code=202)
def stop(
    id: UUID, ctx: Context, service: Service, key: Key = ""
) -> s.DevelopmentRuntimeView:
    return service.stop_runtime(ctx, str(id), key)


@router.post("/runtimes/{id}/force-release")
def force_release_runtime(
    id: UUID,
    data: s.ForceReleaseRuntimeInput,
    ctx: Context,
    service: Service,
) -> s.DevelopmentRuntimeView:
    return service.force_release_runtime(ctx, str(id), data)


@router.get("/runtimes/{id}")
def runtime(id: UUID, ctx: Context, service: Service) -> s.DevelopmentRuntimeView:
    return service.runtime_view(ctx, str(id))


@router.get("/runtimes/{id}/logs")
def runtime_logs(
    id: UUID,
    ctx: Context,
    service: Service,
    request: Request,
    response: Response,
    cursor: Annotated[int | None, Query(ge=0)] = None,
    tail: Annotated[int | None, Query(ge=1, le=s.MAX_RUNTIME_LOG_LINES)] = None,
    limit: Annotated[int, Query(ge=1, le=s.MAX_RUNTIME_LOG_LINES)] = 200,
) -> s.RuntimeLogsView:
    response.headers["Cache-Control"] = "no-store"
    redactor = redactor_for(request.app.state, ctx)
    return service.runtime_logs(
        ctx,
        str(id),
        request.app.state.artifacts.root,
        redactor=redactor,
        cursor=cursor,
        tail=tail,
        limit=limit,
    )


@router.post("/companion/pair")
def pairing(
    data: s.CompanionPairRequest, request: Request, response: Response, db: Database
) -> s.CompanionPairResponse:
    response.headers["Cache-Control"] = "no-store"
    with immediate_write_transaction(db):
        return pair(db, data, request.state.correlation_id)


@router.post("/companion/poll")
def poll_commands(
    data: s.CompanionPollRequest, agent: Agent
) -> s.CompanionPollResponse:
    return agent.poll(data)


@router.post("/companion/commands/{id}/result")
def result(
    id: UUID, data: s.CompanionCommandResultRequest, agent: Agent
) -> s.HostCommandView:
    return agent.result(str(id), data)


@router.get("/companion/runtimes/active")
def active(agent: Agent) -> list[s.CompanionActiveRuntimeView]:
    return agent.active()


@router.post("/companion/runtimes/{id}/observe", status_code=204)
def observe(id: UUID, data: s.CompanionRuntimeObservationInput, agent: Agent) -> None:
    agent.observe(str(id), data)


@router.post("/companion/runtimes/{id}/logs")
def ingest_logs(
    id: UUID,
    data: s.CompanionRuntimeLogsInput,
    request: Request,
    response: Response,
    agent: Agent,
) -> s.CompanionRuntimeLogsAckView:
    response.headers["Cache-Control"] = "no-store"
    return agent.ingest_logs(str(id), data, request.app.state)


@router.post("/companion/snapshots/{command_id}/chunks/{idx}")
async def upload_snapshot_chunk(
    command_id: UUID,
    idx: int,
    request: Request,
    response: Response,
    agent: Agent,
    x_aof_chunk_sha256: Annotated[str | None, Header(alias="X-AOF-Chunk-SHA256")] = None,
) -> s.CompanionSnapshotChunkAckView:
    response.headers["Cache-Control"] = "no-store"
    limits = request.app.state.settings.snapshot_limits()
    raw = bytearray()
    async for piece in request.stream():
        if len(raw) + len(piece) > limits.chunk_size_bytes:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Snapshot chunk exceeds {limits.chunk_size_bytes} byte limit",
            )
        raw.extend(piece)
    return agent.upload_snapshot_chunk(
        str(command_id),
        idx,
        bytes(raw),
        chunk_sha256=x_aof_chunk_sha256,
        artifacts_root=request.app.state.artifacts.root,
        limits=limits,
    )


@router.post("/companion/snapshots/{command_id}/complete")
def complete_snapshot_upload(
    command_id: UUID,
    data: s.CompanionSnapshotCompleteRequest,
    request: Request,
    response: Response,
    agent: Agent,
) -> s.CompanionSnapshotCompleteResponse:
    response.headers["Cache-Control"] = "no-store"
    limits = request.app.state.settings.snapshot_limits()
    return agent.complete_snapshot_upload(
        str(command_id),
        data,
        artifact_store=request.app.state.artifacts,
        limits=limits,
    )
