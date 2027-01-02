from typing import Annotated
from uuid import UUID
from fastapi import Depends, Header, Request
from pydantic import SecretBytes
from sqlalchemy.orm import Session
from app.core.context import AccessContext, Role
from app.core.errors import forbidden, invalid_header, unauthenticated
from app.domains.workspaces.agent_tokens import AGENT_TOKEN_PREFIX, authenticate_agent_token
from app.domains.workspaces.governance import Governance
from app.domains.workspaces.membership import resolve


def canonical_id(value: str | None) -> str:
    try:
        if value and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise invalid_header()


def workspace_id(x_workspace_id: Annotated[str | None, Header()] = None) -> str:
    return canonical_id(x_workspace_id)


def db(request: Request):
    with request.app.state.sessions() as session:
        yield session


Database = Annotated[Session, Depends(db)]
WorkspaceId = Annotated[str, Depends(workspace_id)]


def access(
    request: Request,
    wid: WorkspaceId,
    session: Database,
    authorization: Annotated[str | None, Header()] = None,
) -> AccessContext:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise unauthenticated()
    principal = request.app.state.identity.verify(SecretBytes(token.encode()))
    ctx = resolve(session, wid, principal, request.state.correlation_id)
    session.commit()
    request.state.access_context = ctx
    return ctx


Context = Annotated[AccessContext, Depends(access)]


def sdk_access(
    request: Request,
    wid: WorkspaceId,
    session: Database,
    authorization: Annotated[str | None, Header()] = None,
) -> AccessContext:
    """Authenticate either a user JWT or a narrow workspace AgentApiToken (`aof_tok_...`)."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise unauthenticated()
    if token.startswith(AGENT_TOKEN_PREFIX):
        ctx = authenticate_agent_token(
            session,
            token,
            expected_workspace_id=wid,
            correlation_id=request.state.correlation_id,
        )
        request.state.access_context = ctx
        return ctx
    principal = request.app.state.identity.verify(SecretBytes(token.encode()))
    ctx = resolve(session, wid, principal, request.state.correlation_id)
    session.commit()
    request.state.access_context = ctx
    return ctx


SdkContext = Annotated[AccessContext, Depends(sdk_access)]


def require_role(role: Role):
    ranks = {"viewer": 0, "operator": 1, "admin": 2}

    def check(ctx: Context) -> AccessContext:
        if ranks[ctx.role] < ranks[role]:
            raise forbidden()
        return ctx

    return check


Admin = Annotated[AccessContext, Depends(require_role("admin"))]


def require_human_admin(ctx: Admin) -> AccessContext:
    if ctx.principal.machine:
        raise forbidden()
    return ctx


def governance(request: Request, session: Database):
    return Governance(session, request.app.state.secrets)


Service = Annotated[Governance, Depends(governance)]
