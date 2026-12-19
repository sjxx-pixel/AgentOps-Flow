"""Device credentials select a host. The caller cannot select a Workspace."""

import hashlib
import hmac
import re
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from threading import Lock

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError, unauthenticated
from app.domains.audit import append
from app.domains.projects import require_operator
from app.domains.workspaces.membership import resolve
from app.models import DevelopmentHost, User
from app.models.base import new_id, utcnow
from app.schemas.local_workspace import (
    CompanionPairRequest,
    CompanionPairResponse,
    PairingTokenCreate,
    PairingTokenView,
)


class CompanionReplayCache:
    def __init__(self, capacity: int = 10000):
        self.lock = Lock()
        self.entries: OrderedDict[tuple[str, str], int] = OrderedDict()
        self.capacity = capacity

    def remember(self, key: str, nonce: str, now: int) -> None:
        with self.lock:
            while self.entries and next(iter(self.entries.values())) < now:
                self.entries.popitem(last=False)
            if (key, nonce) in self.entries:
                raise ServiceError(401, "REPLAY_DETECTED", "Duplicate device nonce")
            if len(self.entries) >= self.capacity:
                raise ServiceError(429, "REPLAY_CACHE_FULL", "Retry later")
            # A request dated 60s ahead can be accepted for another 120s.
            self.entries[key, nonce] = now + 120


@dataclass(frozen=True)
class Device:
    ctx: AccessContext
    host: DevelopmentHost


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _machine(db: Session, host: DevelopmentHost, correlation: str) -> AccessContext:
    wid = host.workspace_id
    actor = db.scalar(
        select(User.id).where(
            User.workspace_id == wid,
            User.identity_provider == "machine",
            User.subject == "system-reconciler",
            User.enabled.is_(True),
        )
    )
    if not actor:
        raise unauthenticated()
    ctx = resolve(db, wid, Principal(actor, wid, machine=True), correlation)
    require_operator(ctx)
    return ctx


def authenticate_companion(
    db: Session,
    cache: CompanionReplayCache,
    authorization: str,
    timestamp: str,
    nonce: str,
    correlation: str,
) -> Device:
    match = re.fullmatch(
        r"Bearer ([A-Za-z0-9_-]{1,64})\.([A-Za-z0-9_-]{1,128})", authorization
    )
    now = int(utcnow().timestamp())
    if (
        not match
        or not re.fullmatch(r"[0-9]{1,12}", timestamp)
        or abs(int(timestamp) - now) > 60
        or not re.fullmatch(r"[A-Za-z0-9._-]{16,128}", nonce)
    ):
        raise unauthenticated()
    key, secret = match.groups()
    host = db.scalar(
        select(DevelopmentHost)
        .where(DevelopmentHost.device_key_id == key)
        .with_for_update()
    )
    if (
        not host
        or host.status == "REVOKED"
        or not host.credential_hash
        or not hmac.compare_digest(digest(secret), host.credential_hash)
    ):
        raise unauthenticated()
    ctx = _machine(db, host, correlation)
    cache.remember(key, nonce, now)
    return Device(ctx, host)


def issue_token(
    db: Session, ctx: AccessContext, data: PairingTokenCreate
) -> PairingTokenView:
    require_operator(ctx)
    token = secrets.token_urlsafe(32)
    expires = utcnow() + timedelta(minutes=5)
    host = DevelopmentHost(
        workspace_id=ctx.workspace_id,
        status="PENDING_PAIRING",
        pairing_token_hash=digest(token),
        pairing_expires_at=expires,
        **data.model_dump(),
    )
    db.add(host)
    db.flush()
    append(db, ctx, "host.issue_token", "development_host", host.id)
    result = PairingTokenView(
        host_id=host.id,
        name=host.name,
        pairing_token=token,
        expires_at=expires,
        version_no=host.version_no,
    )
    db.commit()
    return result


def pair(
    db: Session, data: CompanionPairRequest, correlation: str
) -> CompanionPairResponse:
    host = db.scalar(
        select(DevelopmentHost)
        .where(
            DevelopmentHost.pairing_token_hash == digest(data.pairing_token),
            DevelopmentHost.status == "PENDING_PAIRING",
            DevelopmentHost.pairing_expires_at > utcnow(),
        )
        .with_for_update()
    )
    if not host:
        raise unauthenticated()
    ctx = _machine(db, host, correlation)
    secret = secrets.token_urlsafe(32)
    host.device_key_id = new_id()
    host.credential_hash = digest(secret)
    host.pairing_expires_at = None
    host.pairing_token_hash = None
    host.os_family = data.os_family
    host.host_fingerprint = data.host_fingerprint
    host.status = "ONLINE"
    host.last_seen_at = utcnow()
    append(db, ctx, "host.pair", "development_host", host.id)
    response = CompanionPairResponse(
        host_id=host.id,
        workspace_id=ctx.workspace_id,
        device_key_id=host.device_key_id,
        device_secret=secret,
    )
    db.commit()
    return response
