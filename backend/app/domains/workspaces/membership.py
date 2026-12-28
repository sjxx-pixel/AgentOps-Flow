import hmac
from pathlib import Path
from typing import cast
from sqlalchemy import and_, select, update
from sqlalchemy.orm import Session
from pydantic import SecretBytes
from app.adapters.identity import password_hash
from app.adapters.protocols import IdentityProvider, LoginProof, TokenGrant
from app.core.context import AccessContext, Principal, Role
from app.core.errors import ServiceError, forbidden, unauthenticated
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


def refresh(
    session: Session,
    identity: IdentityProvider,
    ctx: AccessContext,
) -> TokenGrant:
    if ctx.principal.machine:
        raise forbidden()
    row = session.execute(
        membership_query(ctx.workspace_id).where(User.id == ctx.principal.id)
    ).one_or_none()
    if not row:
        raise unauthenticated()
    user, _ = row
    if not user.password_hash or user.password_hash == "consumed":
        raise unauthenticated()
    issue = getattr(identity, "issue", None)
    if not callable(issue):
        raise forbidden()
    return cast(TokenGrant, issue(ctx.workspace_id, ctx.principal.id))


def _password_matches(stored_hash: str, plaintext: bytes) -> bool:
    raw = stored_hash.removeprefix("bootstrap:")
    if raw == "consumed" or "$" not in raw:
        return False
    salt_hex = raw.split("$", 1)[0]
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    return hmac.compare_digest(password_hash(plaintext, salt), raw)


def change_password(
    session: Session,
    ctx: AccessContext,
    *,
    current_password: bytes | None,
    new_password: bytes,
    bootstrap_secret_path: Path | None = None,
) -> None:
    user = session.scalar(
        select(User).where(
            User.workspace_id == ctx.workspace_id,
            User.id == ctx.principal.id,
            User.identity_provider == "local",
            User.enabled.is_(True),
        )
    )
    if user is None or not user.password_hash:
        raise unauthenticated()
    if current_password is not None:
        if not _password_matches(user.password_hash, current_password):
            raise ServiceError(401, "UNAUTHENTICATED", "Current password is incorrect")
    else:
        bootstrap_matched = False
        if bootstrap_secret_path is not None and bootstrap_secret_path.is_file():
            try:
                boot_pw = bootstrap_secret_path.read_text(encoding="utf-8").strip().encode("utf-8")
            except OSError:
                boot_pw = b""
            if boot_pw:
                bootstrap_matched = _password_matches(user.password_hash, boot_pw)
        if not bootstrap_matched:
            raise ServiceError(
                400,
                "CURRENT_PASSWORD_REQUIRED",
                "Current password is required to change a custom password",
            )
    user.password_hash = password_hash(new_password)
    append(session, ctx, "POST /auth/password", "user", user.id)
    session.commit()
