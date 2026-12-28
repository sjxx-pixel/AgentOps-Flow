"""Knowledge domain project deletion inspection and purge operations (v1.6-A).

Strictly purges project-exclusive KnowledgeSources, KnowledgeSnapshots, and their
KnowledgeSnapshotItems while preserving all workspace-shared (project_id IS NULL)
knowledge sources and snapshots.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models.knowledge import KnowledgeSnapshot, KnowledgeSnapshotItem, KnowledgeSource


def project_deletion_info(
    db: Session,
    ctx: AccessContext,
    project_id: str,
) -> dict[str, Any]:
    source_ids = list(
        db.scalars(
            scoped(ctx, KnowledgeSource)
            .with_only_columns(KnowledgeSource.id)
            .where(KnowledgeSource.project_id == project_id)
        )
    )
    snapshot_filter = (
        or_(
            KnowledgeSnapshot.project_id == project_id,
            KnowledgeSnapshot.source_id.in_(source_ids),
        )
        if source_ids
        else (KnowledgeSnapshot.project_id == project_id)
    )
    snapshot_ids = list(
        db.scalars(
            scoped(ctx, KnowledgeSnapshot)
            .with_only_columns(KnowledgeSnapshot.id)
            .where(snapshot_filter)
        )
    )
    item_ids = (
        list(
            db.scalars(
                scoped(ctx, KnowledgeSnapshotItem)
                .with_only_columns(KnowledgeSnapshotItem.id)
                .where(KnowledgeSnapshotItem.snapshot_id.in_(snapshot_ids))
            )
        )
        if snapshot_ids
        else []
    )

    foreign_refs: list[dict[str, Any]] = []
    if source_ids:
        # Guard against any snapshot owned by ANOTHER project referencing a source owned by this project.
        other_project_snaps = list(
            db.scalars(
                scoped(ctx, KnowledgeSnapshot)
                .with_only_columns(KnowledgeSnapshot.id)
                .where(
                    KnowledgeSnapshot.source_id.in_(source_ids),
                    KnowledgeSnapshot.project_id.is_not(None),
                    KnowledgeSnapshot.project_id != project_id,
                )
            )
        )
        if other_project_snaps:
            foreign_refs.append(
                {
                    "code": "FOREIGN_KNOWLEDGE_SNAPSHOT_REFERENCE",
                    "count": len(other_project_snaps),
                    "message": "Another project owns snapshots referencing this project's knowledge source",
                }
            )

    return {
        "source_ids": source_ids,
        "snapshot_ids": snapshot_ids,
        "item_ids": item_ids,
        "counts": {
            "knowledge_sources": len(source_ids),
            "knowledge_snapshots": len(snapshot_ids),
            "knowledge_snapshot_items": len(item_ids),
        },
        "blockers": [],
        "foreign_refs": foreign_refs,
    }


def purge_project(
    db: Session,
    ctx: AccessContext,
    project_id: str,
) -> dict[str, int]:
    """Delete project-exclusive knowledge items, snapshots, and sources in FK-safe order."""
    info = project_deletion_info(db, ctx, project_id)
    snapshot_ids: list[str] = info["snapshot_ids"]
    source_ids: list[str] = info["source_ids"]

    items_deleted = 0
    if snapshot_ids:
        items_deleted = exec_rowcount(
            db,
            delete(KnowledgeSnapshotItem).where(
                KnowledgeSnapshotItem.workspace_id == ctx.workspace_id,
                KnowledgeSnapshotItem.snapshot_id.in_(snapshot_ids),
            ),
        )
    snaps_deleted = 0
    if snapshot_ids:
        snaps_deleted = exec_rowcount(
            db,
            delete(KnowledgeSnapshot).where(
                KnowledgeSnapshot.workspace_id == ctx.workspace_id,
                KnowledgeSnapshot.id.in_(snapshot_ids),
            ),
        )
    sources_deleted = 0
    if source_ids:
        sources_deleted = exec_rowcount(
            db,
            delete(KnowledgeSource).where(
                KnowledgeSource.workspace_id == ctx.workspace_id,
                KnowledgeSource.id.in_(source_ids),
            ),
        )
    db.flush()
    return {
        "knowledge_snapshot_items": items_deleted,
        "knowledge_snapshots": snaps_deleted,
        "knowledge_sources": sources_deleted,
    }
