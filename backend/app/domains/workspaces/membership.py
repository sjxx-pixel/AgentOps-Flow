from typing import cast
from sqlalchemy import and_, select, update
from sqlalchemy.orm import Session
from pydantic import SecretBytes
from app.adapters.protocols import IdentityProvider, LoginProof, TokenGrant
from app.core.context import AccessContext, Principal, Role
from app.core.errors import forbidden, unauthenticated
from app.domains.audit import append
from app.models import User, WorkspaceMembership


def membership_query(wid: str):
    return (
        select(User, WorkspaceMembership.role)
        .join(
            WorkspaceMembership,
            and_(
                User.workspace_id == WorkspaceMembership.workspace_id,
                User.id == WorkspaceMembership.user_id,
            ),
        )
        .where(User.workspace_id == wid, User.enabled.is_(True))
    )


def resolve(
    session: Session, wid: str, principal: Principal, correlation_id: str
) -> AccessContext:
    if principal.workspace_id != wid:
        raise forbidden()
    row = session.execute(
        membership_query(wid).where(User.id == principal.id)
    ).one_or_none()
    if not row:
        raise unauthenticated()
    user, role = row
    verified = Principal(
        user.id, wid, user.display_name, user.identity_provider == "machine"
    )
    return AccessContext(verified, wid, cast(Role, role), correlation_id)


def login(
    session: Session,
    identity: IdentityProvider,
    wid: str,
    proof: LoginProof,
    correlation_id: str,
) -> TokenGrant:
    grant = identity.login(wid, proof)
    principal = identity.verify(SecretBytes(grant.access_token.encode()))
    ctx = resolve(session, wid, principal, correlation_id)
    user_scope = (User.workspace_id == wid, User.id == principal.id)
    stored = session.scalar(select(User.password_hash).where(*user_scope))
    if not stored or stored == "consumed":
        raise unauthenticated()
    if stored.startswith("bootstrap:"):
        claimed = session.scalar(
            update(User)
            .where(*user_scope, User.password_hash == stored)
            .values(password_hash="consumed")
            .returning(User.id)
        )
        if claimed is None:
            raise unauthenticated()
    append(session, ctx, "POST /auth/login", "user", principal.id)
    session.commit()
    return grant
