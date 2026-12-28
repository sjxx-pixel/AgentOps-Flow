from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.api.deps import Database
from app.core.errors import ServiceError
from app.domains.pipelines.webhooks import MAX_WEBHOOK_BYTES, handle_webhook

router = APIRouter(prefix="/api/v1")


async def _read_bounded_body(request: Request) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > MAX_WEBHOOK_BYTES:
            raise ServiceError(413, "TOO_LARGE", "Webhook payload exceeds 1 MiB limit")
    return bytes(buf)


async def _dispatch_webhook(
    provider: str, project_id: UUID, request: Request, db: Database
) -> JSONResponse:
    raw = await _read_bounded_body(request)
    status, payload = handle_webhook(
        db,
        request.app.state.secrets,
        provider,
        str(project_id),
        raw,
        dict(request.headers),
        request.state.correlation_id,
        git=request.app.state.git,
    )
    return JSONResponse(payload, status_code=status)


@router.post("/webhooks/gitee/{project_id}")
async def gitee_webhook(
    project_id: UUID, request: Request, db: Database
) -> JSONResponse:
    return await _dispatch_webhook("gitee", project_id, request, db)


@router.post("/webhooks/github/{project_id}")
async def github_webhook(
    project_id: UUID, request: Request, db: Database
) -> JSONResponse:
    return await _dispatch_webhook("github", project_id, request, db)


@router.post("/webhooks/gitlab/{project_id}")
async def gitlab_webhook(
    project_id: UUID, request: Request, db: Database
) -> JSONResponse:
    return await _dispatch_webhook("gitlab", project_id, request, db)


@router.post("/webhooks/gitea/{project_id}")
async def gitea_webhook(
    project_id: UUID, request: Request, db: Database
) -> JSONResponse:
    return await _dispatch_webhook("gitea", project_id, request, db)
