"""SQL-first reviewed project context notes inside `domains/projects/` (ADR-0010, ADR-0016)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, one, scoped
from app.core.errors import ServiceError, conflict, forbidden, invalid
from app.domains.audit import append
from app.models import ProjectContextNote
from app.models.base import utcnow
from app.schemas.projects import (
    ProjectContextNoteCreate,
    ProjectContextNoteReview,
    ProjectContextNoteUpdate,
    ProjectContextNoteView,
    SutContract,
)


def _require_human_operator(ctx: AccessContext) -> None:
    if ctx.role not in {"admin", "operator"}:
        raise forbidden()
    if ctx.principal.machine:
        raise ServiceError(
            403,
            "HUMAN_APPROVAL_REQUIRED",
            "Human operator approval is required to review project context notes",
        )


def compute_note_content_sha256(
    *,
    kind: str,
    title: str,
    body_json: Any,
    source_refs_json: Any,
    sensitivity_level: str,
    allow_external_llm: bool,
) -> str:
    payload = {
        "kind": kind,
        "title": title,
        "body_json": body_json,
        "source_refs_json": source_refs_json,
        "sensitivity_level": sensitivity_level,
        "allow_external_llm": bool(allow_external_llm),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def list_notes(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    approved_only: bool = False,
) -> list[ProjectContextNoteView]:
    query = scoped(ctx, ProjectContextNote).where(
        ProjectContextNote.project_id == project_id
    )
    if approved_only:
        query = query.where(ProjectContextNote.review_status == "APPROVED")
    rows = db.scalars(
        query.order_by(ProjectContextNote.created_at.desc(), ProjectContextNote.id.desc())
    ).all()
    return [ProjectContextNoteView.model_validate(row) for row in rows]


def create_note(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    data: ProjectContextNoteCreate,
) -> ProjectContextNoteView:
    if ctx.role not in {"admin", "operator"}:
        raise forbidden()
    if data.sensitivity_level == "RESTRICTED" and data.allow_external_llm:
        raise invalid("Restricted notes cannot allow external LLM egress")
    digest = compute_note_content_sha256(
        kind=data.kind,
        title=data.title.strip(),
        body_json=data.body_json,
        source_refs_json=data.source_refs_json,
        sensitivity_level=data.sensitivity_level,
        allow_external_llm=data.allow_external_llm,
    )
    row = ProjectContextNote(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        kind=data.kind,
        title=data.title.strip(),
        body_json=data.body_json,
        source_refs_json=data.source_refs_json,
        sensitivity_level=data.sensitivity_level,
        allow_external_llm=data.allow_external_llm,
        content_sha256=digest,
        review_status="DRAFT",
    )
    db.add(row)
    db.flush()
    append(db, ctx, "project_context_note.create", "project_context_note", row.id)
    view = ProjectContextNoteView.model_validate(row)
    db.commit()
    return view


def update_note(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    note_id: str,
    data: ProjectContextNoteUpdate,
) -> ProjectContextNoteView:
    if ctx.role not in {"admin", "operator"}:
        raise forbidden()
    row = one(
        db,
        scoped(ctx, ProjectContextNote).where(
            ProjectContextNote.project_id == project_id,
            ProjectContextNote.id == note_id,
        ),
    )
    if row.version_no != data.version_no:
        raise conflict("Version mismatch")
    changes = data.model_dump(exclude={"version_no"}, exclude_unset=True)
    if "title" in changes and changes["title"] is not None:
        changes["title"] = changes["title"].strip()
    new_sensitivity = changes.get("sensitivity_level", row.sensitivity_level)
    new_allow = changes.get("allow_external_llm", row.allow_external_llm)
    if new_sensitivity == "RESTRICTED" and new_allow:
        raise invalid("Restricted notes cannot allow external LLM egress")
    new_kind = changes.get("kind", row.kind)
    new_body = changes.get("body_json", row.body_json)
    if new_kind == "IO_CONTRACT":
        try:
            SutContract.model_validate(new_body)
        except ValueError:
            raise invalid("Invalid IO_CONTRACT body_json schema or forbidden literal") from None
    for field, value in changes.items():
        setattr(row, field, value)
    row.content_sha256 = compute_note_content_sha256(
        kind=row.kind,
        title=row.title,
        body_json=row.body_json,
        source_refs_json=row.source_refs_json,
        sensitivity_level=row.sensitivity_level,
        allow_external_llm=row.allow_external_llm,
    )
    # Any edit invalidates prior review immediately.
    row.review_status = "DRAFT"
    row.reviewed_content_sha256 = None
    row.reviewed_by = None
    row.reviewed_at = None
    row.version_no += 1
    append(db, ctx, "project_context_note.update", "project_context_note", row.id)
    db.flush()
    view = ProjectContextNoteView.model_validate(row)
    db.commit()
    return view


def review_note(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    note_id: str,
    data: ProjectContextNoteReview,
) -> ProjectContextNoteView:
    _require_human_operator(ctx)
    row = one(
        db,
        scoped(ctx, ProjectContextNote).where(
            ProjectContextNote.project_id == project_id,
            ProjectContextNote.id == note_id,
        ),
    )
    if row.version_no != data.version_no:
        raise conflict("Version mismatch")
    if row.content_sha256 != data.expected_content_sha256:
        raise conflict("Note content changed since review preview")
    row.review_status = data.decision
    row.reviewed_content_sha256 = row.content_sha256
    row.reviewed_by = ctx.principal.id
    row.reviewed_at = utcnow()
    row.version_no += 1
    append(
        db,
        ctx,
        f"project_context_note.{data.decision.lower()}",
        "project_context_note",
        row.id,
    )
    db.flush()
    view = ProjectContextNoteView.model_validate(row)
    db.commit()
    return view


def delete_note(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    note_id: str,
) -> None:
    if ctx.role not in {"admin", "operator"}:
        raise forbidden()
    row = one(
        db,
        scoped(ctx, ProjectContextNote).where(
            ProjectContextNote.project_id == project_id,
            ProjectContextNote.id == note_id,
        ),
    )
    append(db, ctx, "project_context_note.delete", "project_context_note", row.id)
    db.delete(row)
    db.commit()


def note_ids_for_project(db: Session, ctx: AccessContext, project_id: str) -> list[str]:
    return list(
        db.scalars(
            scoped(ctx, ProjectContextNote)
            .with_only_columns(ProjectContextNote.id)
            .where(ProjectContextNote.project_id == project_id)
        )
    )


def purge_notes_for_project(db: Session, ctx: AccessContext, project_id: str) -> int:
    return exec_rowcount(
        db,
        delete(ProjectContextNote).where(
            ProjectContextNote.workspace_id == ctx.workspace_id,
            ProjectContextNote.project_id == project_id,
        ),
    )
