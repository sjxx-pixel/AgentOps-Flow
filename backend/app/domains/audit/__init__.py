from sqlalchemy.orm import Session
from app.core.context import AccessContext
from app.models import AuditEntry


def append(
    session: Session,
    ctx: AccessContext,
    operation: str,
    resource_type: str,
    resource_id: str,
    details: dict | None = None,
) -> None:
    session.add(
        AuditEntry(
            workspace_id=ctx.workspace_id,
            actor_id=ctx.principal.id,
            operation=operation,
            resource_type=resource_type,
            resource_id=resource_id,
            correlation_id=ctx.correlation_id,
            details_json=details or {},
        )
    )
