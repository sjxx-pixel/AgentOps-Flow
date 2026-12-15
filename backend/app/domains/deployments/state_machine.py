from app.core.errors import ServiceError
from app.models import Release
from app.models.base import utcnow

TRANSITIONS = {
    "PENDING_APPROVAL": {"ACQUIRING_LOCK", "FAILED"},
    "ACQUIRING_LOCK": {"DEPLOYING", "FAILED"},
    "DEPLOYING": {"VERIFYING_HEALTH", "FAILED"},
    "VERIFYING_HEALTH": {"HEALTHY", "DEGRADED"},
    "HEALTHY": {"ROLLING_BACK"},
    "DEGRADED": {"ROLLING_BACK", "FAILED"},
    "ROLLING_BACK": {"ROLLED_BACK", "FAILED", "HEALTHY", "DEGRADED"},
}


def transition(release: Release, status: str) -> None:
    if status not in TRANSITIONS.get(release.status, ()):
        raise ServiceError(409, "INVALID_STATE", "Invalid release transition")
    release.status = status
    if status == "DEPLOYING":
        release.started_at = utcnow()
    if status in {"HEALTHY", "FAILED", "ROLLED_BACK"} and release.finished_at is None:
        release.finished_at = utcnow()
