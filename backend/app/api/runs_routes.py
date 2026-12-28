import asyncio
import json
from time import monotonic
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import SecretBytes

from app.api.deps import Context, Database
from app.api.routes import PageNum, PageSize
from app.core.errors import ServiceError
from app.domains.pipelines.journal import Journal
from app.domains.pipelines.runs import Runs, load_run
from app.domains.workspaces.membership import resolve
from app.schemas.governance import Input, Page
from app.schemas.runs import CancelRun, RunDetail, RunView, TriggerRun

router = APIRouter(prefix="/api/v1")
Key = Annotated[str | None,Header(alias="Idempotency-Key")]


def _service(request: Request, db: Database):
    return Runs(db, request.app.state.git, artifacts=request.app.state.artifacts)


Service = Annotated[Runs,Depends(_service)]


@router.post("/projects/{id}/runs",status_code=202)
def trigger(id: UUID, data: TriggerRun, ctx: Context, service: Service,key: Key=None) -> RunView:
    return service.trigger(ctx,str(id),data,key)


@router.get("/projects/{id}/runs")
def list_runs(id: UUID,ctx: Context,service: Service,page: PageNum=1,page_size: PageSize=50,status: str|None=None, branch: str|None=None) -> Page[RunView]:
    return service.list(ctx,str(id),status,branch,page,page_size)


@router.get("/runs/{id}")
def detail(id: UUID,ctx: Context,service: Service) -> RunDetail:
    return service.detail(ctx,str(id))


@router.post("/runs/{id}/cancel",status_code=202)
def cancel(id: UUID,data: CancelRun,ctx: Context,service: Service,key: Key=None):
    return service.cancel(ctx,str(id),data,key)


@router.post("/runs/{id}/retry",status_code=202)
def retry(id: UUID,data: Input,ctx: Context,service: Service,key: Key=None) -> RunView:
    return service.retry(ctx,str(id),key)


@router.get("/runs/{id}/tests")
def tests(id: UUID,ctx: Context,service: Service):
    return service.tests(ctx,str(id))


@router.get("/runs/{id}/test-report")
def test_report(id: UUID,request: Request,ctx: Context,service: Service):
    from app.adapters.protocols import ArtifactRef
    from app.core.errors import missing
    artifact = service.test_artifact(ctx,str(id))
    if artifact is None:
        raise missing()
    ref = ArtifactRef(ctx.workspace_id,artifact.content_sha256,artifact.size_bytes,artifact.storage_key)
    with request.app.state.artifacts.read(ctx,ref) as stream:
        return Response(stream.read(),media_type=artifact.media_type,
                        headers={"X-Content-Type-Options":"nosniff","Content-Security-Policy":"sandbox"})


@router.get("/runs/{id}/gate-decision")
def gate_decision(id: UUID,ctx: Context,service: Service):
    return service.decision(ctx,str(id))


@router.get("/runs/{id}/logs/stream")
def stream(id: UUID, request: Request, ctx: Context, db: Database, offset: str="0"):
    load_run(db,ctx,str(id))
    db.commit()
    state = request.app.state
    journal = Journal(state.artifacts.root,ctx,str(id))
    cursor = request.headers.get("Last-Event-ID",offset)
    if not cursor.isascii() or not cursor.isdigit() or len(cursor)>20:
        raise ServiceError(409,"INVALID_OFFSET","Invalid journal cursor")
    resume = int(cursor)
    events = [(kind,data) for kind,data in journal.read() if data["offset"]>resume]
    if resume > journal.cursor:
        raise ServiceError(409,"INVALID_OFFSET","Cursor exceeds journal length")
    headers = {"Cache-Control":"no-cache","X-Accel-Buffering":"no"}
    if journal.done and resume == journal.cursor:
        return Response(status_code=204,headers=headers)

    def poll():
        proof = request.headers["authorization"].split(" ",1)[1]
        principal = state.identity.verify(SecretBytes(proof.encode()))
        with state.sessions() as session:
            resolve(session,ctx.workspace_id,principal,ctx.correlation_id)
        return list(journal.read())

    async def deliver():
        pending = events
        last = monotonic()
        while True:
            for kind,data in pending:
                yield f"id: {data['offset']}\nevent: {kind}\ndata: {json.dumps(data)}\n\n"
                last = monotonic()
            if journal.done:
                return
            if monotonic()-last >= 15:
                yield f'event: heartbeat\ndata: {{"offset":{journal.cursor}}}\n\n'
                last = monotonic()
            await asyncio.sleep(0.5)
            try:
                pending = await asyncio.to_thread(poll)
            except ServiceError:
                return
    return StreamingResponse(deliver(),media_type="text/event-stream",headers=headers)
