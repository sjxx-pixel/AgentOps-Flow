from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.domains.diagnostics import Diagnostics
from app.domains.pipelines.journal import redactor_for
from app.schemas.diagnostics import (
    DiagnosticFeedback,
    DiagnosticModelReadinessView,
    DiagnosticView,
    ErrorExplainRequest,
    ErrorExplainView,
    NewDiagnostic,
)
from app.schemas.governance import Page

router = APIRouter(prefix="/api/v1")


def diagnostics(request: Request, db: Database) -> Diagnostics:
    state = request.app.state
    return Diagnostics(
        db,
        state.git,
        state.artifacts.root,
        state.secrets,
        partial(redactor_for, state),
        state.llm.configured,
    )


Service = Annotated[Diagnostics, Depends(diagnostics)]


@router.get("/diagnostics/model-readiness")
def get_model_readiness(
    ctx: Context,
    service: Service,
    project_id: UUID | None = None,
) -> DiagnosticModelReadinessView:
    return service.model_readiness(ctx, str(project_id) if project_id else None)


@router.post("/diagnostics/explain-error")
def explain_error(
    data: ErrorExplainRequest,
    ctx: Context,
    service: Service,
) -> ErrorExplainView:
    return service.explain_error(ctx, data)


@router.get("/runs/{run_id}/diagnostics")
def list_reports(
    run_id: UUID,
    ctx: Context,
    service: Service,
    page: PageNum = 1,
    page_size: PageSize = 50,
) -> Page[DiagnosticView]:
    return service.list(ctx, str(run_id), page, page_size)


@router.post("/runs/{run_id}/diagnostics", status_code=201)
def create_report(
    run_id: UUID, data: NewDiagnostic, ctx: Context, service: Service
) -> DiagnosticView:
    return service.create(ctx, str(run_id), data)


@router.patch("/diagnostics/{id}/feedback")
def rate_report(
    id: UUID, data: DiagnosticFeedback, ctx: Context, service: Service
) -> DiagnosticView:
    return service.feedback(ctx, str(id), data)
