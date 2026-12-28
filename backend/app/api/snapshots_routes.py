"""HTTP routes for Immutable Source Snapshots and execution-plane download grants."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.datastructures import FormData, UploadFile
from starlette.types import Message

from app.adapters.protocols import PageRequest
from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.core.errors import ServiceError
from app.domains.local_workspace import LocalWorkspace
from app.domains.projects import require_operator
from app.domains.projects.snapshot_archive import ensure_tmp_dir, iter_stream_chunks
from app.domains.projects.snapshots import (
    list_snapshots,
    open_snapshot_download_stream,
    upload_snapshot,
    verify_and_open_grant,
)
from app.schemas.governance import Page
from app.schemas.projects import (
    CaptureLocalSnapshotRequest,
    CaptureLocalSnapshotResponse,
    SourceSnapshotView,
)

Key = Annotated[str | None, Header(alias="Idempotency-Key")]

router = APIRouter(prefix="/api/v1")
worker_fetch_router = APIRouter(prefix="/api/v1")


def _pagination(page: PageNum = 1, page_size: PageSize = 50) -> PageRequest:
    return PageRequest(page, page_size)


Pagination = Annotated[PageRequest, Depends(_pagination)]


async def _parse_bounded_multipart(
    request: Request, max_bytes: int, overhead_bytes: int
) -> FormData:
    """Enforce a hard byte cap on chunked multipart uploads before Starlette spools to disk."""
    max_body_bytes = max_bytes + overhead_bytes
    received = 0
    raw_receive = request.receive

    async def _bounded_receive() -> Message:
        nonlocal received
        msg = await raw_receive()
        if msg.get("type") == "http.request":
            body = msg.get("body", b"")
            received += len(body)
            if received > max_body_bytes:
                raise ServiceError(
                    413,
                    "TOO_LARGE",
                    f"Uploaded archive exceeds {max_bytes} bytes compressed limit",
                )
        return msg

    bounded_request = Request(request.scope, receive=_bounded_receive)
    return await bounded_request.form(max_files=4, max_fields=16)


async def _stream_request_upload(
    request: Request,
    tmp_dir: Path,
    max_bytes: int,
    query_label: str | None,
) -> tuple[Path, str, str | None]:
    """Stream multipart or raw archive body to a temp file under `tmp_dir` with hard cap."""
    content_type = (request.headers.get("content-type") or "").lower()
    is_multipart = content_type.startswith("multipart/form-data")
    overhead = 1024 * 1024 if is_multipart else 0
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit():
        if int(content_length) > max_bytes + overhead:
            raise ServiceError(
                413,
                "TOO_LARGE",
                f"Uploaded archive exceeds {max_bytes} bytes compressed limit",
            )

    fd, raw_name = tempfile.mkstemp(prefix="snap-upload-", suffix=".bin", dir=tmp_dir)
    os.close(fd)
    path = Path(raw_name)
    digest = hashlib.sha256()
    total = 0
    resolved_label = query_label
    try:
        if is_multipart:
            form = await _parse_bounded_multipart(request, max_bytes, overhead)
            try:
                file_part = form.get("file")
                if not isinstance(file_part, UploadFile):
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Multipart upload requires a 'file' field"
                    )
                form_label = form.get("label")
                if isinstance(form_label, str) and form_label.strip() and not resolved_label:
                    resolved_label = form_label
                with path.open("wb") as out:
                    while True:
                        chunk = await file_part.read(65536)
                        if not chunk:
                            break
                        if total + len(chunk) > max_bytes:
                            raise ServiceError(
                                413,
                                "TOO_LARGE",
                                f"Uploaded archive exceeds {max_bytes} bytes compressed limit",
                            )
                        out.write(chunk)
                        digest.update(chunk)
                        total += len(chunk)
            finally:
                await form.close()
        else:
            with path.open("wb") as out:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    if total + len(chunk) > max_bytes:
                        raise ServiceError(
                            413,
                            "TOO_LARGE",
                            f"Uploaded archive exceeds {max_bytes} bytes compressed limit",
                        )
                    out.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
        if total == 0:
            raise ServiceError(422, "VALIDATION_ERROR", "Uploaded archive is empty")
        return path, digest.hexdigest(), resolved_label
    except BaseException:
        path.unlink(missing_ok=True)
        raise


@router.get("/projects/{id}/snapshots")
def get_project_snapshots(
    id: UUID,
    ctx: Context,
    db: Database,
    page: Pagination,
) -> Page[SourceSnapshotView]:
    return list_snapshots(db, ctx, str(id), page)


@router.post("/projects/{id}/snapshots/upload", status_code=201)
async def upload_project_snapshot(
    id: UUID,
    request: Request,
    response: Response,
    ctx: Context,
    db: Database,
    label: Annotated[str | None, Query(max_length=160)] = None,
    key: Key = None,
) -> SourceSnapshotView:
    require_operator(ctx)
    # Close read-only auth session before streaming potentially large upload bytes.
    db.rollback()
    limits = request.app.state.settings.snapshot_limits()
    tmp_dir = ensure_tmp_dir(request.app.state.artifacts.root)
    staged_path, upload_sha256, resolved_label = await _stream_request_upload(
        request, tmp_dir, limits.max_compressed_bytes, label
    )
    try:
        view = upload_snapshot(
            db,
            ctx,
            request.app.state.artifacts,
            str(id),
            staged_path,
            upload_sha256=upload_sha256,
            label=resolved_label,
            idempotency_key=key,
            limits=limits,
        )
    finally:
        staged_path.unlink(missing_ok=True)
    response.headers["Location"] = f"/api/v1/projects/{id}/snapshots"
    return view


@router.post("/projects/{id}/snapshots/capture-local", status_code=202)
def capture_local_project_snapshot(
    id: UUID,
    request: Request,
    ctx: Context,
    db: Database,
    data: CaptureLocalSnapshotRequest | None = None,
    key: Key = None,
) -> CaptureLocalSnapshotResponse:
    require_operator(ctx)
    req = data or CaptureLocalSnapshotRequest()
    lw = LocalWorkspace(db, artifacts_root=request.app.state.artifacts.root)
    return lw.capture_local_snapshot(
        ctx,
        str(id),
        label=req.label,
        binding_id=str(req.binding_id) if req.binding_id else None,
        idempotency_key=key,
    )


@worker_fetch_router.get("/source-snapshots/{snapshot_id}/download")
@router.get("/source-snapshots/{snapshot_id}/download")
def download_source_snapshot(
    snapshot_id: UUID,
    request: Request,
    db: Database,
    x_workspace_id: Annotated[str | None, Header(alias="X-Workspace-Id")] = None,
    x_aof_snapshot_token: Annotated[
        str | None, Header(alias="X-AOF-Snapshot-Token")
    ] = None,
) -> StreamingResponse:
    source = verify_and_open_grant(
        db,
        workspace_id=x_workspace_id or "",
        snapshot_id=str(snapshot_id),
        fetch_token=x_aof_snapshot_token or "",
    )
    # Close DB transaction before streaming canonical archive from ArtifactStore.
    db.rollback()
    stream = open_snapshot_download_stream(
        getattr(request.app.state, "artifacts", None), source
    )
    return StreamingResponse(
        iter_stream_chunks(stream),
        media_type="application/gzip",
        headers={
            "X-AOF-Content-SHA256": source.content_sha256,
            "Cache-Control": "no-store",
            "Content-Length": str(source.size_bytes),
            "X-Content-Type-Options": "nosniff",
        },
    )
