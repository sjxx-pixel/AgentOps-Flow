from uuid import UUID
from contextlib import nullcontext
from typing import Annotated
from fastapi import APIRouter, Depends, Header, Request, Response
from app.core.errors import ServiceError
from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.api.runs_routes import Key
from app.adapters.eval import decode
from app.adapters.protocols import EvalBinding
from app.domains.evaluations import calibrations as cals, datasets as ds, executions as execs, runs
from app.domains.projects import require_operator
from app.domains.pipelines.runs import load_run, scoped
from app.domains.pipelines.journal import redactor_for
from app.models import EvalCallRecord, EvalDataset, EvalDatasetVersion, EvalRun, PipelineRun
from app.schemas.evaluations import (
    CreateJudgeCalibrationInput,
    EvalCallRecordView,
    EvalCaseResultView,
    EvalExecutionView,
    EvalRunView,
    InvalidateCalibrationInput,
    IssueExecutionRequest,
    IssuedExecutionView,
    JudgeCalibrationView,
    NewDataset,
    Promotion,
    Review,
    VersionImport,
)
from app.schemas.governance import Page

router = APIRouter(prefix="/api/v1")


@router.get("/datasets")
def datasets(ctx: Context, db: Database, project_id: UUID | None=None, page: PageNum=1, page_size: PageSize=50):
    query = scoped(ctx,EvalDataset)
    if project_id:
        query = query.where(EvalDataset.project_id == str(project_id))
    return ds.page_rows(db,query.order_by(EvalDataset.created_at.desc(),EvalDataset.id),page,page_size)


@router.post("/datasets",status_code=201)
def create(data: NewDataset, ctx: Context, db: Database):
    return ds.create(db,ctx,data)


@router.get("/datasets/{id}/versions")
def versions(id: UUID, ctx: Context, db: Database, page: PageNum=1, page_size: PageSize=50):
    ds.dataset(db,ctx,str(id))
    return ds.page_rows(db,ds.versions(ctx,str(id)).order_by(EvalDatasetVersion.created_at.desc(),EvalDatasetVersion.id),page,page_size)


async def bounded_body(request: Request, ctx: Context) -> bytes:
    require_operator(ctx)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > ds.LIMIT:
            raise ServiceError(413,"TOO_LARGE","Import exceeds 32 MiB")
        raw.extend(chunk)
    return bytes(raw)


Body = Annotated[bytes, Depends(bounded_body)]


async def version_document(raw: Body) -> VersionImport:
    try:
        return VersionImport.model_validate_json(raw)
    except ValueError:
        raise ds.invalid("Invalid dataset version") from None


@router.post("/datasets/{id}/versions/import",status_code=201)
def publish(id: UUID, data: Annotated[VersionImport,Depends(version_document)], response: Response, ctx: Context, db: Database):
    row, created = ds.import_version(db,ctx,str(id),data)
    response.status_code = 201 if created else 200
    return row


@router.get("/datasets/{id}/versions/{ver}/export")
def export(id: UUID, ver: str, response: Response, ctx: Context, db: Database):
    row, cases = ds.export(db,ctx,str(id),ver)
    response.headers["ETag"] = f'"{row.content_sha256}"'
    return dict(version_tag=ver,cases=cases)


def run_view(db: Database, ctx: Context, row: EvalRun) -> EvalRunView:
    pipeline = load_run(db, ctx, row.pipeline_run_id)
    return runs.serialize_eval_run(row, pipeline.eval_plan_json)


@router.post("/eval-runs/import",status_code=201, response_model=EvalRunView)
def import_eval(request: Request, raw: Body, ctx: Context, db: Database,
                      pipeline_run_id: UUID | None=None, dataset_version_id: UUID | None=None, trial_index: int | None=None):
    require_operator(ctx)
    try:
        header = decode(raw)["run"]
        binding = EvalBinding(str(pipeline_run_id or UUID(header["pipeline_run_id"])),
            str(dataset_version_id or UUID(header["dataset_version_id"])),trial_index if trial_index is not None else header["trial_index"])
    except (ValueError,KeyError,TypeError,AttributeError,RecursionError):
        raise ds.invalid("Invalid evaluation binding") from None
    row = runs.import_report(db,ctx,raw,binding,redactor_for(request.app.state,ctx))
    db.commit()
    if row.failure_reason == "EGRESS_DENIED":
        raise ds.invalid("EGRESS_DENIED")
    return run_view(db, ctx, row)


@router.get("/eval-runs", response_model=Page[EvalRunView])
def evaluations(ctx: Context,db: Database,project_id: UUID | None=None,pipeline_run_id: UUID | None=None,
                dataset_version_id: UUID | None=None,status: str | None=None,page: PageNum=1,page_size: PageSize=50):
    query = scoped(ctx, EvalRun).add_columns(PipelineRun.eval_plan_json).join(
        PipelineRun, PipelineRun.id == EvalRun.pipeline_run_id
    ).where(PipelineRun.workspace_id == ctx.workspace_id)
    for field,value in (("project_id",project_id),("pipeline_run_id",pipeline_run_id),("dataset_version_id",dataset_version_id),("status",status)):
        if value is not None:
            query = query.where(getattr(EvalRun,field) == str(value))
    return ds.page_rows(
        db, query.order_by(EvalRun.created_at.desc(), EvalRun.id), page, page_size,
        convert=lambda pair: runs.serialize_eval_run(*pair), joined=True,
    )


@router.get("/eval-runs/{id}", response_model=EvalRunView)
def detail(id: UUID,ctx: Context,db: Database):
    return run_view(db, ctx, runs.load_eval(db,ctx,str(id)))


@router.get("/eval-runs/{id}/cases")
def cases(id: UUID,ctx: Context,db: Database,status: str | None=None,review_status: str | None=None,page: PageNum=1,page_size: PageSize=50):
    return runs.cases(db,ctx,str(id),status,review_status,page,page_size)


@router.patch("/eval-runs/{id}/cases/{case_id}", response_model=EvalCaseResultView)
def review(id: UUID,case_id: UUID,data: Review,ctx: Context,db: Database):
    return runs.review(db,ctx,str(id),str(case_id),data)


@router.post("/eval-runs/{id}/promote-failures",status_code=201)
def promote(id: UUID,data: Promotion,ctx: Context,db: Database,key: Key=None):
    return runs.promote(db,ctx,str(id),data,key)


@router.post("/eval-executions", status_code=201, response_model=IssuedExecutionView)
def create_eval_execution(
    request: Request,
    data: IssueExecutionRequest,
    ctx: Context,
    db: Database,
):
    require_operator(ctx)
    verifier_key_id = getattr(request.app.state, "active_verifier_key_id", None)
    prepared = execs.prepare_execution_inputs(
        db,
        ctx,
        str(data.pipeline_run_id),
        str(data.dataset_version_id),
        execution_mode=data.execution_mode,
    )
    # Close read-only transaction before filesystem/artifact store I/O.
    db.rollback()
    artifact_store = getattr(request.app.state, "artifacts", None)
    pub_scope = getattr(artifact_store, "publishing_scope", None)
    with pub_scope(ctx) if callable(pub_scope) else nullcontext():
        stored = execs.store_execution_inputs(ctx, prepared, artifact_store)
        issued = execs.persist_issued_execution(
            db,
            ctx,
            prepared,
            execution_mode=data.execution_mode,
            verifier_key_id=verifier_key_id,
            ttl_seconds=data.ttl_seconds,
            stored_artifact=stored,
        )
        db.commit()
    base = EvalExecutionView.model_validate(issued.execution).model_dump()
    return IssuedExecutionView(
        **base,
        challenge=issued.challenge,
        input_fetch_token=issued.input_fetch_token,
    )


@router.get("/eval-executions/{execution_id}", response_model=EvalExecutionView)
def get_eval_execution(execution_id: UUID, ctx: Context, db: Database):
    return EvalExecutionView.model_validate(execs.load_execution(db, ctx, str(execution_id)))


@router.post("/eval-executions/{execution_id}/claim-challenge")
def claim_eval_execution_challenge(
    execution_id: UUID,
    request: Request,
    ctx: Context,
    db: Database,
):
    challenge = execs.claim_execution_challenge(
        db,
        ctx,
        str(execution_id),
        secret_provider=getattr(request.app.state, "secrets", None),
    )
    db.commit()
    return Response(
        content=f'{{"execution_id":"{execution_id}","challenge":"{challenge}"}}',
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/eval-executions/{execution_id}/revoke", response_model=EvalExecutionView)
def revoke_eval_execution(execution_id: UUID, ctx: Context, db: Database):
    row = execs.revoke_execution(db, ctx, str(execution_id))
    db.commit()
    return EvalExecutionView.model_validate(row)


@router.get("/eval-executions/{execution_id}/dataset-inputs")
def download_eval_execution_inputs(
    execution_id: UUID,
    request: Request,
    db: Database,
    x_workspace_id: Annotated[str | None, Header(alias="X-Workspace-Id")] = None,
    x_aof_execution_token: Annotated[str | None, Header(alias="X-AOF-Execution-Token")] = None,
):
    artifact_store = getattr(request.app.state, "artifacts", None)
    source = execs.resolve_projected_inputs_source(
        db,
        x_workspace_id or "",
        str(execution_id),
        x_aof_execution_token or "",
        has_artifact_store=artifact_store is not None,
    )
    # Close read-only DB transaction before artifact store I/O.
    db.rollback()
    raw, content_sha256 = execs.read_projected_inputs_artifact(
        source, artifact_store=artifact_store
    )
    return Response(
        content=raw,
        media_type="application/x-ndjson",
        headers={
            "X-AOF-Content-SHA256": content_sha256,
            "Cache-Control": "no-store",
        },
    )


@router.post("/eval-executions/{execution_id}/submit", status_code=201, response_model=EvalRunView)
def submit_attested_eval(
    execution_id: UUID,
    request: Request,
    raw: Body,
    ctx: Context,
    db: Database,
):
    artifact_store = getattr(request.app.state, "artifacts", None)
    pub_scope = getattr(artifact_store, "publishing_scope", None)
    with pub_scope(ctx) if callable(pub_scope) else nullcontext():
        row = runs.import_attested_report(
            db,
            ctx,
            str(execution_id),
            raw,
            redactor_for(request.app.state, ctx),
            verifier_keys=getattr(request.app.state, "eval_verifier_keys", None),
            artifact_store=artifact_store,
        )
        db.commit()
    return run_view(db, ctx, row)


@router.get("/eval-runs/{id}/call-records", response_model=Page[EvalCallRecordView])
def eval_call_records(
    id: UUID,
    ctx: Context,
    db: Database,
    page: PageNum = 1,
    page_size: PageSize = 50,
):
    runs.load_eval(db, ctx, str(id))
    query = (
        scoped(ctx, EvalCallRecord)
        .where(EvalCallRecord.eval_run_id == str(id))
        .order_by(EvalCallRecord.trial_index, EvalCallRecord.sequence_no, EvalCallRecord.id)
    )
    return ds.page_rows(
        db,
        query,
        page,
        page_size,
        convert=lambda row: EvalCallRecordView.model_validate(row),
    )


@router.get("/projects/{id}/judge-calibrations", response_model=Page[JudgeCalibrationView])
def list_calibrations(
    id: UUID,
    ctx: Context,
    db: Database,
    page: PageNum = 1,
    page_size: PageSize = 50,
):
    return cals.list_judge_calibrations(
        db,
        ctx,
        str(id),
        page,
        page_size,
        lambda row: JudgeCalibrationView.model_validate(row),
    )


@router.post("/projects/{id}/judge-calibrations", status_code=201, response_model=JudgeCalibrationView)
def create_calibration(
    id: UUID,
    data: CreateJudgeCalibrationInput,
    ctx: Context,
    db: Database,
):
    row = cals.create_judge_calibration(db, ctx, str(id), data)
    db.commit()
    return JudgeCalibrationView.model_validate(row)


@router.get("/judge-calibrations/{id}", response_model=JudgeCalibrationView)
def get_calibration(id: UUID, ctx: Context, db: Database):
    return JudgeCalibrationView.model_validate(
        cals.load_judge_calibration(db, ctx, str(id))
    )


@router.post("/judge-calibrations/{id}/invalidate", response_model=JudgeCalibrationView)
def invalidate_calibration(
    id: UUID,
    request: Request,
    data: InvalidateCalibrationInput,
    ctx: Context,
    db: Database,
):
    row = cals.invalidate_judge_calibration(
        db,
        ctx,
        str(id),
        data.reason,
        data.version_no,
        redactor=redactor_for(request.app.state, ctx),
    )
    db.commit()
    return JudgeCalibrationView.model_validate(row)
