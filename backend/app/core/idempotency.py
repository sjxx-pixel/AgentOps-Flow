import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.context import AccessContext
from app.core.errors import ServiceError, invalid_header
from app.models import IdempotencyRecord
from app.models.base import new_id


@dataclass(frozen=True)
class Acceptance:
    resource_id: str
    status: int
    body: dict


class IdempotencyService:
    """The caller authorizes first and commits this reservation, intent and audit together."""

    def __init__(self, session: Session):
        self.session = session

    def execute(
        self,
        ctx: AccessContext,
        operation: str,
        key: str,
        path: str,
        body: dict,
        query: dict,
        accept: Callable[[], Acceptance],
    ) -> Acceptance:
        if not key or not re.fullmatch(r"[!-~]{1,128}", key):
            raise invalid_header()
        canonical = json.dumps(
            [ctx.principal.id, operation, path, query, body],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        lookup = select(IdempotencyRecord).where(
            IdempotencyRecord.workspace_id == ctx.workspace_id,
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == key,
        )
        record = IdempotencyRecord(
            workspace_id=ctx.workspace_id,
            operation=operation,
            idempotency_key=key,
            request_hash=digest,
            resource_id=new_id(),
            response_status=0,
            response_json={},
        )
        inserted = False
        try:
            with self.session.begin_nested():
                self.session.add(record)
                self.session.flush()
                inserted = True
                result = accept()
                record.resource_id = result.resource_id
                record.response_status = result.status
                record.response_json = result.body
                return result
        except IntegrityError:
            if inserted:
                raise
            existing = self.session.scalars(lookup).one_or_none()
            if existing is None:
                raise
            if existing.request_hash != digest:
                raise ServiceError(
                    409, "CONFLICT", "Idempotency key already used for another request"
                ) from None
            return Acceptance(
                existing.resource_id, existing.response_status, existing.response_json
            )
