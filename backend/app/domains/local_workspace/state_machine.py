"""Runtime liveness and probe health are independent observations."""

from app.core.errors import ServiceError
from app.models import DevelopmentRuntime
from app.models.base import utcnow

EDGES = {
    "STARTING": {"RUNNING", "FAILED", "UNKNOWN"},
    "RUNNING": {"STOPPING", "EXITED", "UNKNOWN"},
    "STOPPING": {"STOPPED", "UNKNOWN"},
    "UNKNOWN": {"RUNNING", "EXITED", "STOPPED"},
}
TERMINAL = frozenset({"FAILED", "STOPPED", "EXITED"})
HEALTH_STATUSES = frozenset({"UNKNOWN", "HEALTHY", "UNHEALTHY"})


def transition(runtime: DevelopmentRuntime, status: str) -> None:
    if runtime.status == status and (status in EDGES or status in TERMINAL):
        return
    if status not in EDGES.get(runtime.status, set()):
        raise ServiceError(
            409, "INVALID_RUNTIME_TRANSITION", "Illegal Development Runtime transition"
        )
    runtime.status = status
    if status == "RUNNING" and runtime.started_at is None:
        runtime.started_at = utcnow()
    if status in TERMINAL:
        runtime.finished_at = utcnow()


def set_health(runtime: DevelopmentRuntime, health_status: str) -> None:
    if health_status not in HEALTH_STATUSES:
        raise ServiceError(
            422, "INVALID_HEALTH_STATUS", "Invalid runtime health status"
        )
    if runtime.health_status != health_status:
        runtime.health_status = health_status
