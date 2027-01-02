from uuid import UUID
from contextlib import nullcontext
from typing import Annotated
from fastapi import APIRouter, Depends, Header, Request, Response
from app.core.errors import ServiceError
from app.api.deps import Context, Database, SdkContext
from app.api.routes import PageNum, PageSize
from app.adapters.eval import decode
from app.adapters.llm import ModelConfig
from app.adapters.llm.candidate_adapter import build_candidate_generator
from app.adapters.observability import FAILURE_LOG_MAX_BYTES
from app.adapters.protocols import EvalBinding, SealedSecret
from app.domains.evaluations import (
    candidates as cands,
    datasets as ds,
    egress as eval_egress,
    executions as execs,
    playbooks as pbs,
    runs,
)
from app.domains.projects import Projects, require_operator
from app.domains.pipelines.local_eval import submit_local_eval_run
from app.domains.pipelines.runs import load_run, scoped
from app.domains.pipelines.journal import redactor_for
from app.models import (
    Credential,
    DiagnosticReport,
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    PipelineRun,
    Workspace,
)
from app.project_context import read_project_context
from app.schemas.evaluations import (
    CandidateEditRequest,
    CandidateReviewRequest,
    EvalCaseResultView,
    EvalExecutionView,
    EvalRunView,
    EvaluationCandidateView,
    GenerateCandidatesRequest,
    GenerateCandidatesResponse,
    ImportFailureLogsRequest,
    ImportLangfuseTracesRequest,
    IssueExecutionRequest,
    IssuedExecutionView,
    LocalEvalRunSubmitRequest,
    LocalEvalRunSubmitResponse,
    NewDataset,
    ParseFailureLogsRequest,
    ParseFailureLogsResponse,
    PlaybookView,
    PublishApprovedRequest,
    Review,
    StageCandidatesResponse,
    StageFromDiagnosticRequest,
    StageFromFailureRequest,
    TestGenerationRunView,
    VersionImport,
)
from app.schemas.governance import ModelSettings, Page

router = APIRouter(prefix="/api/v1")


@router.get("/datasets")
def datasets(ctx: SdkContext, db: Database, project_id: UUID | None=None, page: PageNum=1, page_size: PageSize=50):
    query = scoped(ctx,EvalDataset)
    if project_id:
        query = query.where(EvalDataset.project_id == str(project_id))
    return ds.page_rows(db,query.order_by(EvalDataset.created_at.desc(),EvalDataset.id),page,page_size)


@router.post("/datasets",status_code=201)
def create(data: NewDataset, ctx: Context, db: Database):
    return ds.create(db,ctx,data)


@router.get("/datasets/{id}/versions")
def versions(id: UUID, ctx: SdkContext, db: Database, page: PageNum=1, page_size: PageSize=50):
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
    row = runs.import_report(
        db,
        ctx,
        raw,
        binding,
        redactor_for(request.app.state, ctx),
        observability=getattr(request.app.state, "observability", None),
    )
    db.commit()
    if row.failure_reason == "EGRESS_DENIED":
        raise ds.invalid("EGRESS_DENIED")
    return run_view(db, ctx, row)


async def sdk_bounded_body(request: Request, ctx: SdkContext) -> bytes:
    require_operator(ctx)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > ds.LIMIT:
            raise ServiceError(413, "TOO_LARGE", "Local SDK submission exceeds 32 MiB")
        raw.extend(chunk)
    return bytes(raw)


SdkBody = Annotated[bytes, Depends(sdk_bounded_body)]


async def local_eval_submit_document(raw: SdkBody) -> LocalEvalRunSubmitRequest:
    try:
        return LocalEvalRunSubmitRequest.model_validate_json(raw)
    except ValueError as exc:
        raise ds.invalid(f"Invalid local evaluation submission: {exc}") from None


@router.post(
    "/projects/{id}/local-eval-runs",
    status_code=201,
    response_model=LocalEvalRunSubmitResponse,
)
def submit_local_eval(
    id: UUID,
    data: Annotated[LocalEvalRunSubmitRequest, Depends(local_eval_submit_document)],
    request: Request,
    ctx: SdkContext,
    db: Database,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    return submit_local_eval_run(
        db,
        ctx,
        str(id),
        data,
        idempotency_key,
        redactor=redactor_for(request.app.state, ctx),
        observability=getattr(request.app.state, "observability", None),
    )


@router.get("/eval-runs", response_model=Page[EvalRunView])
def evaluations(ctx: SdkContext,db: Database,project_id: UUID | None=None,pipeline_run_id: UUID | None=None,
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
def detail(id: UUID,ctx: SdkContext,db: Database):
    return run_view(db, ctx, runs.load_eval(db,ctx,str(id)))


@router.get("/eval-runs/{id}/cases")
def cases(id: UUID,ctx: SdkContext,db: Database,status: str | None=None,review_status: str | None=None,page: PageNum=1,page_size: PageSize=50):
    return runs.cases(db,ctx,str(id),status,review_status,page,page_size)


@router.patch("/eval-runs/{id}/cases/{case_id}", response_model=EvalCaseResultView)
def review(id: UUID,case_id: UUID,data: Review,ctx: Context,db: Database):
    return runs.review(db,ctx,str(id),str(case_id),data)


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
            observability=getattr(request.app.state, "observability", None),
        )
        db.commit()
    return run_view(db, ctx, row)


def _resolve_candidate_llm_adapter(
    request: Request,
    db: Database,
    ctx: Context,
    profile_id: str | None,
    *,
    max_tokens: int | None = None,
    timeout_seconds: int | None = None,
):
    workspace = db.get(Workspace, ctx.workspace_id)
    settings = ModelSettings.model_validate(
        (workspace.model_settings_json if workspace else None) or {}
    )
    profile = None
    selected_id = profile_id if profile_id is not None else settings.default_profile_id
    if selected_id:
        profile = settings.by_id.get(selected_id)
    elif settings.profiles:
        profile = settings.profiles[0]
    if profile is None:
        return None, False
    token: str | None = None
    if profile.credential_id:
        cred = ds.one(
            db,
            scoped(ctx, Credential).where(
                Credential.id == str(profile.credential_id),
                Credential.kind.in_(("model", "llm")),
            ),
        )
        token = (
            request.app.state.secrets.open(
                ctx, str(cred.id), SealedSecret(cred.ciphertext, cred.key_version)
            )
            .get_secret_value()
            .decode("ascii")
        )
    cfg = ModelConfig(
        endpoint=profile.endpoint,
        model=profile.model,
        credential_id=str(profile.credential_id) if profile.credential_id else None,
        token=token,
        protocol=profile.protocol,
        supports_json_mode=profile.supports_json_mode,
        is_local=bool(profile.is_local),
        vendor=profile.vendor,
        thinking_mode=profile.thinking_mode,
    )
    adapter = build_candidate_generator(
        request.app.state.llm,
        cfg,
        redactor_for(request.app.state, ctx),
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
    )
    return adapter, bool(profile.is_local)


@router.get("/playbooks", response_model=list[PlaybookView])
def list_playbooks(ctx: Context):
    return [PlaybookView.model_validate(p.summary()) for p in pbs.list_playbooks()]


@router.get("/playbooks/{playbook_id}/{version}", response_model=PlaybookView)
def get_playbook(playbook_id: str, version: str, ctx: Context):
    return PlaybookView.model_validate(pbs.load_playbook(playbook_id, version).summary())


@router.post(
    "/datasets/{id}/generate-candidates",
    status_code=201,
    response_model=GenerateCandidatesResponse,
)
def generate_dataset_candidates(
    id: UUID,
    data: GenerateCandidatesRequest,
    request: Request,
    ctx: Context,
    db: Database,
):
    require_operator(ctx)
    target_ds = ds.dataset(db, ctx, str(id))
    projects_svc = Projects(db, request.app.state.git, request.app.state.project_detector)
    pctx = read_project_context(
        db, request.app.state, ctx, target_ds.project_id, projects_svc, consumer_role="test_design"
    )
    llm_adapter = None
    dest_local = False
    if data.producer == "NATIVE_LLM":
        llm_adapter, dest_local = _resolve_candidate_llm_adapter(
            request,
            db,
            ctx,
            data.model_profile_id,
            max_tokens=data.max_tokens,
            timeout_seconds=data.timeout_seconds,
        )
    snap_ids = [str(s) for s in data.knowledge_snapshot_ids]
    if data.runtime_knowledge_snapshot_id:
        snap_ids.append(str(data.runtime_knowledge_snapshot_id))
    for ctx_snap in pctx.projection.knowledge_snapshots:
        if ctx_snap.snapshot_id not in snap_ids:
            snap_ids.append(ctx_snap.snapshot_id)
    note_ids = [n.note_id for n in pctx.projection.approved_notes]
    dataset_ids = [target_ds.id]
    dataset_version_ids: list[str] = []
    if data.source_eval_run_id:
        src_run = runs.load_eval(db, ctx, str(data.source_eval_run_id))
        dataset_version_ids.append(src_run.dataset_version_id)
        src_ver = db.get(EvalDatasetVersion, src_run.dataset_version_id)
        if src_ver is not None and src_ver.dataset_id not in dataset_ids:
            dataset_ids.append(src_ver.dataset_id)
        for src_snap in (
            src_run.reference_knowledge_snapshot_id,
            src_run.runtime_knowledge_snapshot_id,
        ):
            if src_snap and src_snap not in snap_ids:
                snap_ids.append(src_snap)
    egress = eval_egress.evaluate_transitive_egress(
        db,
        ctx,
        project_id=target_ds.project_id,
        project_status=pctx.projection.identity.status,
        stack_commit_sha=pctx.projection.stack.commit_sha,
        has_bindings=bool(pctx.projection.local_bindings),
        missing_binding_digest=any(
            b.discovery_digest is None for b in pctx.projection.local_bindings
        ),
        dataset_ids=dataset_ids,
        dataset_version_ids=dataset_version_ids or None,
        knowledge_snapshot_ids=snap_ids or None,
        note_ids=note_ids or None,
        destination_is_local=dest_local,
        require_provenance=False,
    )
    run_view, cand_views, rejected_views = cands.generate_candidates(
        db,
        ctx,
        str(id),
        data,
        context_projection=pctx.projection.model_dump(mode="json"),
        context_sha256=pctx.provenance.digest_sha256,
        egress_summary=egress.model_dump(mode="json"),
        llm_generator=llm_adapter,
    )
    return GenerateCandidatesResponse(
        generation_run=run_view,
        candidates=cand_views,
        rejected=rejected_views,
    )


@router.get("/datasets/{id}/generation-runs", response_model=list[TestGenerationRunView])
def list_dataset_generation_runs(id: UUID, ctx: Context, db: Database):
    return cands.list_generation_runs(db, ctx, str(id))


@router.get("/datasets/{id}/candidates", response_model=list[EvaluationCandidateView])
def list_dataset_candidates(
    id: UUID,
    ctx: Context,
    db: Database,
    approval_status: str | None = None,
):
    return cands.list_candidates(db, ctx, str(id), approval_status=approval_status)


@router.post(
    "/datasets/{id}/candidates/stage-from-diagnostic",
    status_code=201,
    response_model=StageCandidatesResponse,
)
def stage_candidates_from_diagnostic(
    id: UUID,
    data: StageFromDiagnosticRequest,
    ctx: Context,
    db: Database,
):
    require_operator(ctx)
    diag = ds.one(
        db,
        scoped(ctx, DiagnosticReport).where(
            DiagnosticReport.id == str(data.diagnostic_report_id)
        ),
    )
    run = load_run(db, ctx, diag.pipeline_run_id)
    return cands.stage_from_diagnostic_cases(
        db,
        ctx,
        str(id),
        diagnostic_report_id=diag.id,
        diagnostic_project_id=run.project_id,
        suggested_cases=diag.suggested_cases_json or [],
    )


@router.post(
    "/datasets/{id}/candidates/stage-from-failure",
    status_code=201,
    response_model=StageCandidatesResponse,
)
def stage_candidates_from_failure(
    id: UUID,
    data: StageFromFailureRequest,
    ctx: Context,
    db: Database,
):
    return cands.stage_from_eval_failure(
        db,
        ctx,
        str(id),
        eval_run_id=str(data.eval_run_id),
        case_result_ids=[str(cid) for cid in data.case_result_ids],
    )


async def failure_log_bounded_body(request: Request, ctx: SdkContext) -> bytes:
    require_operator(ctx)
    # Reject payloads whose JSON wrapper + 4 MiB string exceed 5 MiB wire envelope before buffering.
    wire_cap = FAILURE_LOG_MAX_BYTES + (1024 * 1024)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > wire_cap:
            raise ServiceError(413, "TOO_LARGE", "Failure log request exceeds size limit")
        raw.extend(chunk)
    return bytes(raw)


FailureLogBody = Annotated[bytes, Depends(failure_log_bounded_body)]


async def parse_failure_logs_document(raw: FailureLogBody) -> ParseFailureLogsRequest:
    try:
        return ParseFailureLogsRequest.model_validate_json(raw)
    except ValueError as exc:
        raise ds.invalid(f"Invalid failure log preview request: {exc}") from None


async def import_failure_logs_document(raw: FailureLogBody) -> ImportFailureLogsRequest:
    try:
        return ImportFailureLogsRequest.model_validate_json(raw)
    except ValueError as exc:
        raise ds.invalid(f"Invalid failure log import request: {exc}") from None


@router.post(
    "/datasets/{id}/candidates/parse-failure-logs",
    response_model=ParseFailureLogsResponse,
)
def parse_failure_logs_route(
    id: UUID,
    data: Annotated[ParseFailureLogsRequest, Depends(parse_failure_logs_document)],
    request: Request,
    ctx: SdkContext,
    db: Database,
):
    return cands.preview_failure_logs(
        db,
        ctx,
        str(id),
        data,
        redactor=redactor_for(request.app.state, ctx),
        observability=getattr(request.app.state, "observability", None),
    )


@router.post(
    "/datasets/{id}/candidates/import-failure-logs",
    status_code=201,
    response_model=StageCandidatesResponse,
)
def import_failure_logs_route(
    id: UUID,
    data: Annotated[ImportFailureLogsRequest, Depends(import_failure_logs_document)],
    request: Request,
    ctx: SdkContext,
    db: Database,
):
    return cands.import_failure_logs(
        db,
        ctx,
        str(id),
        data,
        redactor=redactor_for(request.app.state, ctx),
        observability=getattr(request.app.state, "observability", None),
    )


@router.post(
    "/datasets/{id}/candidates/import-langfuse-traces",
    status_code=201,
    response_model=StageCandidatesResponse,
)
def import_langfuse_traces_route(
    id: UUID,
    data: ImportLangfuseTracesRequest,
    request: Request,
    ctx: Context,
    db: Database,
):
    return cands.import_langfuse_traces(
        db, ctx, str(id), data, observability=request.app.state.observability
    )


@router.patch("/candidates/{candidate_id}", response_model=EvaluationCandidateView)
def update_candidate(
    candidate_id: UUID,
    data: CandidateEditRequest,
    ctx: Context,
    db: Database,
):
    return cands.edit_candidate(db, ctx, str(candidate_id), data)


@router.post("/candidates/{candidate_id}/review", response_model=EvaluationCandidateView)
def review_candidate(
    candidate_id: UUID,
    data: CandidateReviewRequest,
    ctx: Context,
    db: Database,
):
    return cands.review_candidate(db, ctx, str(candidate_id), data)


@router.post("/datasets/{id}/publish-approved", status_code=201)
def publish_approved(
    id: UUID,
    data: PublishApprovedRequest,
    response: Response,
    ctx: Context,
    db: Database,
):
    row, created = cands.publish_approved_candidates(db, ctx, str(id), data)
    response.status_code = 201 if created else 200
    return row
