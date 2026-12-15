from app.core.errors import ServiceError
from app.models import PipelineRun

EDGES = {
    "CREATED": {"TRIGGERING", "ABORTED", "SYNC_ERROR"},
    "TRIGGERING": {"QUEUED", "FAILED", "ABORTED", "SYNC_ERROR"},
    "QUEUED": {"RUNNING", "ABORTED", "SYNC_ERROR"},
    "RUNNING": {"GATE_EVALUATING", "FAILED", "ABORTED", "SYNC_ERROR"},
    "GATE_EVALUATING": {"SUCCEEDED", "GATE_BLOCKED"},
    "GATE_BLOCKED": {"WAIVED"},
}
FINISHED = {"SUCCEEDED", "GATE_BLOCKED", "FAILED", "ABORTED", "SYNC_ERROR", "WAIVED"}


def transition(run: PipelineRun, status: str) -> None:
    if status == run.status:
        return
    if status not in EDGES.get(run.status, set()):
        raise ServiceError(409, "CONFLICT", "Illegal Pipeline Run transition")
    run.status = status
