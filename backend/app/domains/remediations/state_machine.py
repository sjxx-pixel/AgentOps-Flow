from app.core.errors import ServiceError
from app.models import RemediationProposal

EDGES = {
    "DRAFT": {"PROPOSED", "FAILED", "CANCELLED"},
    "PROPOSED": {"VERIFYING", "REJECTED", "CANCELLED"},
    "VERIFYING": {"VERIFIED_PASS", "VERIFIED_BLOCKED", "FAILED", "CANCELLED"},
    "VERIFIED_PASS": {"APPROVED", "REJECTED"},
    "VERIFIED_BLOCKED": {"REJECTED"},
}


def transition(
    proposal: RemediationProposal, status: str, *, review_only: bool = False
) -> None:
    if review_only:
        allowed = proposal.status == "PROPOSED" and status == "APPROVED"
    else:
        allowed = status in EDGES.get(proposal.status, set())
    if not allowed:
        raise ServiceError(409, "CONFLICT", "Illegal remediation transition")
    proposal.status = status
    proposal.review_only = review_only
