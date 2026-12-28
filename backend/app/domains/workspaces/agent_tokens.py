"""Workspace-scoped revocable Agent API Tokens for MCP Server authentication (ADR-0014).

Security invariants:
- Tokens are restricted to `viewer` or `operator` roles (never `admin`) and always resolve
  with `Principal.machine = True` so machine-gated admin/approval/waiver/release boundaries stay closed.
- Only human Workspace admins may issue, list, or revoke Agent API Tokens.
- Raw tokens (`aof_tok_<random>`) are returned exactly once on issuance and stored solely as SHA-256 digests.
- `last_used_at` updates are throttled (60s) to avoid write-lock contention on read-heavy MCP workloads.
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import secrets
from typing import cast

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.context import AccessContext, Principal, Role
from app.core.db import immediate_write_transaction, one, scoped
from app.core.errors import forbidden, invalid, unauthenticated
from app.domains.audit import append
from app.models import AgentApiToken, User
from app.models.base import utcnow
from app.schemas.governance import AgentTokenCreate, AgentTokenIssuedView, AgentTokenView

AGENT_TOKEN_PREFIX = "aof_tok_"
_LAST_USED_UPDATE_INTERVAL = timedelta(seconds=60)


def _require_human_admin(ctx: AccessContext) -> None:
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def issue_agent_token(
    db: Session, ctx: AccessContext, data: AgentTokenCreate
) -> AgentTokenIssuedView:
    """Issue a workspace-scoped revocable MCP Agent API Token (raw secret returned once)."""
    _require_human_admin(ctx)
    clean_name = data.name.strip()
    if not clean_name:
        raise invalid("Agent token name must not be blank")
    raw_token = f"{AGENT_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    now = utcnow()
    expires_at = (
        now + timedelta(days=data.expires_in_days)
        if data.expires_in_days is not None
        else None
    )
    row = AgentApiToken(
        workspace_id=ctx.workspace_id,
        created_by_user_id=ctx.principal.id,
        name=clean_name,
        role=data.role,
        token_prefix=raw_token[:16],
        token_hash=_hash_token(raw_token),
        expires_at=expires_at,
    )
    with immediate_write_transaction(db):
        db.add(row)
        db.flush()
        append(
            db,
            ctx,
            "agent_token.issue",
            "agent_api_token",
            row.id,
            details={
                "name": row.name,
                "role": row.role,
                "token_prefix": row.token_prefix,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
        )
        view = AgentTokenView.model_validate(row)
        db.commit()
    return AgentTokenIssuedView(**view.model_dump(), token=raw_token)


def list_agent_tokens(db: Session, ctx: AccessContext) -> list[AgentTokenView]:
    """List Agent API Tokens in the caller's Workspace (never exposing token hashes or secrets)."""
    _require_human_admin(ctx)
    rows = db.scalars(
        scoped(ctx, AgentApiToken).order_by(
            AgentApiToken.created_at.desc(), AgentApiToken.id.desc()
        )
    ).all()
    return [AgentTokenView.model_validate(row) for row in rows]


def revoke_agent_token(
    db: Session, ctx: AccessContext, token_id: str
) -> AgentTokenView:
    """Idempotently revoke an Agent API Token."""
    _require_human_admin(ctx)
    with immediate_write_transaction(db):
        row = one(
            db,
            scoped(ctx, AgentApiToken).where(AgentApiToken.id == token_id),
        )
        if row.revoked_at is None:
            row.revoked_at = utcnow()
            db.flush()
            append(
                db,
                ctx,
                "agent_token.revoke",
                "agent_api_token",
                row.id,
                details={"name": row.name, "token_prefix": row.token_prefix},
            )
            db.commit()
        return AgentTokenView.model_validate(row)


def authenticate_agent_token(
    db: Session,
    raw_token: str,
    *,
    expected_workspace_id: str | None,
    correlation_id: str,
) -> AccessContext:
    """Authenticate an `aof_tok_...` bearer token strictly as a machine principal."""
    if not raw_token or not raw_token.startswith(AGENT_TOKEN_PREFIX) or len(raw_token) > 256:
        raise unauthenticated()
    digest = _hash_token(raw_token)
    pair = db.execute(
        select(AgentApiToken, User)
        .join(
            User,
            and_(
                AgentApiToken.workspace_id == User.workspace_id,
                AgentApiToken.created_by_user_id == User.id,
            ),
        )
        .where(AgentApiToken.token_hash == digest)
    ).one_or_none()
    if pair is None:
        raise unauthenticated()
    token_row, creator = pair
    now = utcnow()
    if (
        not creator.enabled
        or token_row.revoked_at is not None
        or (token_row.expires_at is not None and token_row.expires_at <= now)
    ):
        raise unauthenticated()
    if expected_workspace_id is not None and expected_workspace_id != token_row.workspace_id:
        raise forbidden()
    if token_row.role not in ("viewer", "operator"):
        raise forbidden()
    if (
        token_row.last_used_at is None
        or (now - token_row.last_used_at) >= _LAST_USED_UPDATE_INTERVAL
    ):
        with immediate_write_transaction(db):
            token_row.last_used_at = now
            db.commit()
    principal = Principal(
        id=creator.id,
        workspace_id=token_row.workspace_id,
        display_name=f"agent:{token_row.name}",
        machine=True,
    )
    return AccessContext(
        principal=principal,
        workspace_id=token_row.workspace_id,
        role=cast(Role, token_row.role),
        correlation_id=correlation_id,
    )
