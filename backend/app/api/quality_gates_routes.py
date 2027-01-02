from decimal import Decimal
from uuid import UUID
from fastapi import APIRouter, Request
from app.api.deps import Context, Database, SdkContext
from app.api.routes import PageNum, PageSize
from app.api.runs_routes import Key
from app.core.db import record
from app.core.errors import ServiceError
from app.domains.pipelines.journal import redactor_for
from app.domains.pipelines.reconciler import finalize_terminal_run
from app.domains.pipelines.runs import adjudicate_run_gate_review, waive_run_gate
from app.domains.quality_gates import case_diff, reviews, service
from app.schemas.governance import Page
from app.schemas.quality_gates import (
    AdjudicateGateReviewInput,
    CaseDiffRowView,
    CaseDiffSortBy,
    CaseDiffSortDir,
    CaseDiffTransitionFilter,
    GateHumanReviewView,
    PolicyInput,
    WaiverInput,
)

router = APIRouter(prefix="/api/v1")


@router.get("/projects/{id}/quality-gate-policy")
def policy(id: UUID,ctx: Context,db: Database):
    return record(service.policy(db,ctx,str(id)))


@router.put("/projects/{id}/quality-gate-policy")
def update(id: UUID,data: PolicyInput,ctx: Context,db: Database):
    return service.update(db,ctx,str(id),data)


@router.post("/runs/{id}/gate-waiver",status_code=201)
def waiver(id: UUID,data: WaiverInput,ctx: Context,db: Database,key: Key=None):
    return waive_run_gate(db,ctx,str(id),data,key)


def _redacted_review_view(row, redactor) -> GateHumanReviewView:
    """Defense-in-depth redaction of review case_key and decision_note on API read paths (P2R-13)."""
    view = GateHumanReviewView.model_validate(row)
    if redactor is None:
        return view
    redacted_note = redactor.redact(view.decision_note) if view.decision_note else view.decision_note
    redacted_cases = []
    for item in view.pending_cases_json or []:
        if isinstance(item, dict):
            entry = dict(item)
            if isinstance(entry.get("case_key"), str):
                entry["case_key"] = redactor.redact(entry["case_key"])
            redacted_cases.append(entry)
        else:
            redacted_cases.append(item)
    return view.model_copy(
        update={"decision_note": redacted_note, "pending_cases_json": redacted_cases}
    )


@router.get("/projects/{id}/gate-reviews", response_model=Page[GateHumanReviewView])
def list_gate_reviews(
    id: UUID,
    request: Request,
    ctx: Context,
    db: Database,
    status: str | None = None,
    page: PageNum = 1,
    page_size: PageSize = 50,
):
    redactor = redactor_for(request.app.state, ctx)
    return reviews.list_project_gate_reviews(
        db,
        ctx,
        str(id),
        status,
        page,
        page_size,
        lambda row: _redacted_review_view(row, redactor),
    )


@router.get("/runs/{id}/gate-review", response_model=GateHumanReviewView)
def get_gate_review(id: UUID, request: Request, ctx: Context, db: Database):
    redactor = redactor_for(request.app.state, ctx)
    return _redacted_review_view(reviews.load_run_gate_review(db, ctx, str(id)), redactor)


@router.post("/runs/{id}/gate-review/adjudicate")
def adjudicate_gate_review(
    id: UUID,
    request: Request,
    data: AdjudicateGateReviewInput,
    ctx: Context,
    db: Database,
    key: Key = None,
):
    redactor = redactor_for(request.app.state, ctx)

    def _serialize(review_row, decision_row, run_status: str) -> dict:
        return {
            "review": _redacted_review_view(review_row, redactor).model_dump(mode="json"),
            "decision": record(decision_row),
            "run_status": run_status,
        }

    try:
        body = adjudicate_run_gate_review(
            db,
            ctx,
            str(id),
            decision_action=data.decision,
            note=data.note,
            expected_version=data.version_no,
            idempotency_key=key,
            view_fn=_serialize,
            redactor=redactor,
        )
    except ServiceError as exc:
        if exc.code == "HUMAN_REVIEW_TIMEOUT":
            finalize_terminal_run(request.app.state, ctx, str(id))
        raise
    finalize_terminal_run(request.app.state, ctx, str(id))
    return body


@router.get("/projects/{id}/compare")
def compare(id: UUID,base_run_id: UUID,target_run_id: UUID,ctx: SdkContext,db: Database):
    return service.compare(db,ctx,str(id),str(base_run_id),str(target_run_id))


@router.get("/projects/{id}/case-diff", response_model=Page[CaseDiffRowView])
def compare_case_diff(
    id: UUID,
    base_run_id: UUID,
    target_run_id: UUID,
    request: Request,
    ctx: SdkContext,
    db: Database,
    transition: CaseDiffTransitionFilter = "ALL",
    critical_only: bool = False,
    gate_rule_id: str | None = None,
    metric: str | None = None,
    min_delta: Decimal | None = None,
    max_delta: Decimal | None = None,
    search: str | None = None,
    sort_by: CaseDiffSortBy = "regression_first",
    sort_dir: CaseDiffSortDir = "asc",
    page: PageNum = 1,
    page_size: PageSize = 50,
):
    return case_diff.compare_cases(
        db,
        ctx,
        str(id),
        str(base_run_id),
        str(target_run_id),
        transition=transition,
        critical_only=critical_only,
        gate_rule_id=gate_rule_id,
        metric=metric,
        min_delta=min_delta,
        max_delta=max_delta,
        search=search,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        page_size=page_size,
        redactor=redactor_for(request.app.state, ctx),
    )
