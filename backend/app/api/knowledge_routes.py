"""Thin FastAPI routes for external read-only knowledge sources and immutable snapshots (v1.6-A)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from app.api.deps import Context
from app.domains.knowledge import KnowledgeService
from app.schemas import knowledge as s

router = APIRouter(prefix="/api/v1/knowledge", tags=["knowledge"])


def _knowledge_service(request: Request) -> KnowledgeService:
    return request.app.state.knowledge


Service = Annotated[KnowledgeService, Depends(_knowledge_service)]


@router.get("/sources")
def list_sources(
    ctx: Context,
    service: Service,
    project_id: UUID | None = None,
    include_shared: bool = Query(default=True),
) -> list[s.KnowledgeSourceView]:
    return service.list_sources(
        ctx,
        project_id=str(project_id) if project_id else None,
        include_shared=include_shared,
    )


@router.post("/sources", status_code=201)
def create_source(
    data: s.KnowledgeSourceCreate, ctx: Context, service: Service
) -> s.KnowledgeSourceView:
    return service.create_source(ctx, data)


@router.get("/sources/{id}")
def get_source(id: UUID, ctx: Context, service: Service) -> s.KnowledgeSourceView:
    return service.get_source(ctx, str(id))


@router.patch("/sources/{id}")
def update_source(
    id: UUID, data: s.KnowledgeSourceUpdate, ctx: Context, service: Service
) -> s.KnowledgeSourceView:
    return service.update_source(ctx, str(id), data)


@router.delete("/sources/{id}")
def delete_source(id: UUID, ctx: Context, service: Service) -> dict:
    return service.delete_source(ctx, str(id))


@router.post("/sources/{id}/test-connection")
def test_connection(
    id: UUID, ctx: Context, service: Service
) -> s.KnowledgeConnectionTestView:
    return service.test_connection(ctx, str(id))


@router.post("/sources/{id}/snapshots", status_code=201)
def capture_snapshot(
    id: UUID,
    data: s.KnowledgeSnapshotCaptureRequest,
    ctx: Context,
    service: Service,
) -> s.KnowledgeSnapshotDetailView:
    return service.capture_snapshot(ctx, str(id), data)


@router.get("/snapshots")
def list_snapshots(
    ctx: Context,
    service: Service,
    source_id: UUID | None = None,
    project_id: UUID | None = None,
    include_shared: bool = Query(default=True),
) -> list[s.KnowledgeSnapshotView]:
    return service.list_snapshots(
        ctx,
        source_id=str(source_id) if source_id else None,
        project_id=str(project_id) if project_id else None,
        include_shared=include_shared,
    )


@router.get("/snapshots/{id}")
def get_snapshot(
    id: UUID, ctx: Context, service: Service
) -> s.KnowledgeSnapshotDetailView:
    return service.get_snapshot(ctx, str(id))


@router.post("/authority-conflicts/check")
def check_authority_conflicts(
    data: s.AuthorityConflictCheckRequest,
    ctx: Context,
    service: Service,
) -> s.AuthorityConflictReportView:
    return service.check_authority_conflict(ctx, data)
