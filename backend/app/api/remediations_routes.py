from functools import partial
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response

from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.domains.pipelines.journal import redactor_for
from app.domains.remediations import RemediationService
from app.schemas.governance import Page
from app.schemas.remediations import (
    ApproveRemediationInput,
    CancelRemediationInput,
    CreateRemediationInput,
    RejectRemediationInput,
    RemediationView,
    VerifyRemediationInput,
)

router = APIRouter(prefix="/api/v1")


def remediations(request: Request, db: Database) -> RemediationService:
    state = request.app.state
    return RemediationService(db, state.secrets, partial(redactor_for, state))


Service = Annotated[RemediationService, Depends(remediations)]
Key = Annotated[str | None, Header(alias="Idempotency-Key")]


@router.post("/diagnostics/{id}/remediations", status_code=202)
def propose(
    id: UUID,
    data: CreateRemediationInput,
    ctx: Context,
    service: Service,
    key: Key = None,
) -> RemediationView:
    return service.propose(ctx, str(id), data, key)


@router.get("/runs/{id}/remediations")
def list_proposals(
    id: UUID,
    ctx: Context,
    service: Service,
    page: PageNum = 1,
    page_size: PageSize = 50,
) -> Page[RemediationView]:
    return service.list(ctx, str(id), page, page_size)


@router.get("/remediations/{id}")
def get(id: UUID, ctx: Context, service: Service) -> RemediationView:
    return service.get(ctx, str(id))


@router.get("/remediations/{id}/patch", response_class=Response)
def download(id: UUID, ctx: Context, service: Service) -> Response:
    content = service.patch_bytes(ctx, str(id))
    return Response(
        content,
        media_type="text/x-diff; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="aof-remediation-{str(id)[:8]}.patch"',
            "Cache-Control": "no-store",
            "ETag": f'"{sha256(content).hexdigest()}"',
        },
    )


@router.post("/remediations/{id}/verify", status_code=202)
def verify(
    id: UUID,
    data: VerifyRemediationInput,
    ctx: Context,
    service: Service,
    key: Key = None,
) -> RemediationView:
    return service.verify(ctx, str(id), data, key)


@router.post("/remediations/{id}/approve")
def approve(
    id: UUID,
    data: ApproveRemediationInput,
    ctx: Context,
    service: Service,
    key: Key = None,
) -> RemediationView:
    return service.approve(ctx, str(id), data, key)


@router.post("/remediations/{id}/reject")
def reject(
    id: UUID,
    data: RejectRemediationInput,
    ctx: Context,
    service: Service,
    key: Key = None,
) -> RemediationView:
    return service.reject(ctx, str(id), data, key)


@router.post("/remediations/{id}/cancel", status_code=202)
def cancel(
    id: UUID,
    data: CancelRemediationInput,
    ctx: Context,
    service: Service,
    key: Key = None,
) -> RemediationView:
    return service.cancel(ctx, str(id), data, key)
