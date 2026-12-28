"""Immutable Source Snapshot and short-lived fetch grant lifecycle (`projects` domain).

Follows AGENTS.md §3 & §5:
- Owns all writes to `SourceSnapshot` and `SourceSnapshotGrant`.
- Commits or rolls back short DB transactions BEFORE and AFTER `ArtifactStore` I/O.
- Enforces cross-boundary live parent status verification on execution-plane fetches.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
from pathlib import Path
import secrets
from typing import Any, BinaryIO, Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.adapters.git.files import JenkinsfileSnapshot, ManifestScan
from app.adapters.protocols import ArtifactRef, PageRequest
from app.core.config import Settings, SnapshotLimits
from app.core.context import AccessContext, Principal
from app.core.db import exec_rowcount, immediate_write_transaction, scoped
from app.core.errors import ServiceError, forbidden, invalid_header, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.audit import append
from app.models import (
    Artifact,
    IdempotencyRecord,
    PipelineRun,
    Project,
    Release,
    SourceSnapshot,
    SourceSnapshotGrant,
    User,
)
from app.models.base import new_id, utcnow
from app.schemas.governance import Page
from app.schemas.projects import SourceSnapshotOrigin, SourceSnapshotView

from .snapshot_archive import (
    CanonicalizedArchive,
    SnapshotSourceReader,
    canonicalize_archive,
    ensure_tmp_dir,
)

SNAPSHOT_BRANCH = "local-snapshot"
ACTIVE_PIPELINE_STATES = frozenset({"CREATED", "TRIGGERING", "QUEUED", "RUNNING"})
ACTIVE_RELEASE_STATES = frozenset({"DEPLOYING", "VERIFYING_HEALTH"})
GrantTargetKind = Literal["PIPELINE_RUN", "RELEASE"]


@dataclass(frozen=True)
class IssuedSnapshotGrant:
    grant: SourceSnapshotGrant
    token: str


@dataclass(frozen=True)
class SnapshotDownloadSource:
    workspace_id: str
    snapshot_id: str
    content_sha256: str
    size_bytes: int
    artifact_ref: ArtifactRef


def _sha256_str(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _system_actor_id(db: Session, workspace_id: str) -> str | None:
    return db.scalar(
        select(User.id).where(
            User.workspace_id == workspace_id,
            User.identity_provider == "machine",
            User.subject == "system-reconciler",
        )
    )


def _audit_grant_event(
    db: Session,
    workspace_id: str,
    grant_id: str,
    operation: str,
    *,
    ctx: AccessContext | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    if ctx is not None:
        append(db, ctx, operation, "source_snapshot_grant", grant_id, details=details)
        return
    actor_id = _system_actor_id(db, workspace_id)
    if actor_id:
        sys_ctx = AccessContext(
            Principal(actor_id, workspace_id, machine=True),
            workspace_id,
            "admin",
            new_id(),
        )
        append(db, sys_ctx, operation, "source_snapshot_grant", grant_id, details=details)


def _require_operator(ctx: AccessContext) -> None:
    if ctx.role not in {"operator", "admin"}:
        raise forbidden()


def _clean_label(label: str | None) -> str | None:
    if label is None:
        return None
    stripped = label.strip()
    if not stripped:
        return None
    if len(stripped) > 160 or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise ServiceError(422, "VALIDATION_ERROR", "Invalid snapshot label")
    return stripped


def _load_snapshot_project(
    db: Session, ctx: AccessContext, project_id: str, *, require_local_only: bool = True
) -> Project:
    project = db.scalar(
        select(Project).where(
            Project.workspace_id == ctx.workspace_id,
            Project.id == project_id,
        )
    )
    if project is None:
        raise missing()
    if project.status == "ARCHIVED":
        raise ServiceError(
            409, "PROJECT_ARCHIVED", "Archived project cannot create source snapshots"
        )
    if require_local_only and project.provider is not None:
        raise ServiceError(
            409,
            "ALREADY_GIT_BOUND",
            "Git-bound projects run from Git commits; source snapshots are for LOCAL_ONLY projects",
        )
    return project


def _resolve_creator_user_id(db: Session, ctx: AccessContext) -> str | None:
    return db.scalar(
        select(User.id).where(
            User.workspace_id == ctx.workspace_id,
            User.id == ctx.principal.id,
        )
    )


def _merge_snapshot_metadata(
    base_metadata: dict[str, Any] | None,
    canonical: CanonicalizedArchive,
) -> dict[str, Any]:
    meta = dict(base_metadata) if isinstance(base_metadata, dict) else {}
    existing_warnings = (
        [str(w) for w in meta.get("warnings", [])]
        if isinstance(meta.get("warnings"), list)
        else []
    )
    warnings = list(dict.fromkeys([*existing_warnings, *canonical.warnings]))[:32]
    existing_excluded = (
        dict(meta.get("excluded_counts", {}))
        if isinstance(meta.get("excluded_counts"), dict)
        else {}
    )
    for key, count in canonical.excluded_counts.items():
        existing_excluded[key] = int(existing_excluded.get(key, 0)) + int(count)
    meta["has_jenkinsfile"] = canonical.has_jenkinsfile
    meta["warnings"] = warnings
    meta["excluded_counts"] = existing_excluded
    return meta


def _persist_snapshot_row(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    stored: ArtifactRef,
    canonical: CanonicalizedArchive,
    *,
    origin: SourceSnapshotOrigin,
    label: str | None,
    metadata: dict[str, Any] | None,
) -> SourceSnapshot:
    _load_snapshot_project(db, ctx, project_id, require_local_only=True)
    art = Artifact(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        pipeline_run_id=None,
        name=f"source-snapshot-{canonical.content_sha256[:12]}.tar.gz",
        media_type="application/gzip",
        storage_key=stored.storage_key,
        content_sha256=stored.sha256,
        size_bytes=stored.size_bytes,
    )
    db.add(art)
    db.flush()
    snap = SourceSnapshot(
        id=new_id(),
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        artifact_id=art.id,
        origin=origin,
        content_sha256=canonical.content_sha256,
        size_bytes=stored.size_bytes,
        file_count=canonical.file_count,
        label=label,
        metadata_json=_merge_snapshot_metadata(metadata, canonical),
        created_by=_resolve_creator_user_id(db, ctx),
    )
    db.add(snap)
    db.flush()
    append(
        db,
        ctx,
        "source_snapshot.create",
        "source_snapshot",
        snap.id,
        details={
            "project_id": project_id,
            "origin": origin,
            "content_sha256": snap.content_sha256,
            "size_bytes": snap.size_bytes,
            "file_count": snap.file_count,
        },
    )
    return snap


def create_snapshot_from_staged_file(
    db: Session,
    ctx: AccessContext,
    artifact_store: Any,
    project_id: str,
    staged_path: Path,
    *,
    origin: SourceSnapshotOrigin = "HOSTD_LOCAL",
    label: str | None = None,
    metadata: dict[str, Any] | None = None,
    strict_secret_reject: bool = True,
    limits: SnapshotLimits | None = None,
) -> SourceSnapshotView:
    """Canonicalize a staged archive, publish to ArtifactStore outside DB tx, and persist row."""
    _require_operator(ctx)
    clean_lbl = _clean_label(label)
    _load_snapshot_project(db, ctx, project_id, require_local_only=True)
    # Close read-only DB transaction before filesystem and ArtifactStore I/O (AGENTS.md §5).
    db.rollback()

    effective_limits = limits or Settings().snapshot_limits()
    tmp_dir = ensure_tmp_dir(artifact_store.root)
    canonical = canonicalize_archive(
        staged_path,
        tmp_dir,
        effective_limits,
        strict_secret_reject=strict_secret_reject,
    )
    pub_scope = getattr(artifact_store, "publishing_scope", None)
    try:
        with pub_scope(ctx) if callable(pub_scope) else nullcontext():
            with canonical.archive_path.open("rb") as archive_fh:
                stored = artifact_store.put(ctx, archive_fh, canonical.content_sha256)
            with immediate_write_transaction(db):
                snap = _persist_snapshot_row(
                    db,
                    ctx,
                    project_id,
                    stored,
                    canonical,
                    origin=origin,
                    label=clean_lbl,
                    metadata=metadata,
                )
                view = SourceSnapshotView.model_validate(snap)
                db.commit()
        return view
    finally:
        canonical.archive_path.unlink(missing_ok=True)


def upload_snapshot(
    db: Session,
    ctx: AccessContext,
    artifact_store: Any,
    project_id: str,
    staged_path: Path,
    *,
    upload_sha256: str,
    label: str | None = None,
    idempotency_key: str | None = None,
    limits: SnapshotLimits | None = None,
) -> SourceSnapshotView:
    """Handle direct archive upload with optional Idempotency-Key replay protection."""
    _require_operator(ctx)
    clean_lbl = _clean_label(label)
    if not idempotency_key:
        return create_snapshot_from_staged_file(
            db,
            ctx,
            artifact_store,
            project_id,
            staged_path,
            origin="ARCHIVE_UPLOAD",
            label=clean_lbl,
            strict_secret_reject=True,
            limits=limits,
        )
    if len(idempotency_key) > 128 or any(
        not 33 <= ord(ch) <= 126 for ch in idempotency_key
    ):
        raise invalid_header()

    operation = "POST /projects/{id}/snapshots/upload"
    path = f"/projects/{project_id}/snapshots/upload"
    body = {"label": clean_lbl, "upload_sha256": upload_sha256}
    service = IdempotencyService(db)
    if db.scalar(
        scoped(ctx, IdempotencyRecord).where(
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == idempotency_key,
        )
    ):
        def _unexpected() -> Acceptance:
            raise RuntimeError("Committed snapshot idempotency record disappeared")

        replayed = service.execute(ctx, operation, idempotency_key, path, body, {}, _unexpected)
        return SourceSnapshotView.model_validate(replayed.body)

    _load_snapshot_project(db, ctx, project_id, require_local_only=True)
    db.rollback()

    effective_limits = limits or Settings().snapshot_limits()
    tmp_dir = ensure_tmp_dir(artifact_store.root)
    canonical = canonicalize_archive(
        staged_path, tmp_dir, effective_limits, strict_secret_reject=True
    )
    pub_scope = getattr(artifact_store, "publishing_scope", None)
    try:
        with pub_scope(ctx) if callable(pub_scope) else nullcontext():
            with canonical.archive_path.open("rb") as archive_fh:
                stored = artifact_store.put(ctx, archive_fh, canonical.content_sha256)

            def _accept() -> Acceptance:
                snap = _persist_snapshot_row(
                    db,
                    ctx,
                    project_id,
                    stored,
                    canonical,
                    origin="ARCHIVE_UPLOAD",
                    label=clean_lbl,
                    metadata=None,
                )
                return Acceptance(
                    snap.id,
                    201,
                    SourceSnapshotView.model_validate(snap).model_dump(mode="json"),
                )

            with immediate_write_transaction(db):
                result = service.execute(
                    ctx, operation, idempotency_key, path, body, {}, _accept
                )
                db.commit()
        return SourceSnapshotView.model_validate(result.body)
    finally:
        canonical.archive_path.unlink(missing_ok=True)


def load_snapshot(
    db: Session, ctx: AccessContext, project_id: str, snapshot_id: str
) -> SourceSnapshot:
    row = db.scalar(
        scoped(ctx, SourceSnapshot).where(
            SourceSnapshot.project_id == project_id,
            SourceSnapshot.id == snapshot_id,
        )
    )
    if row is None:
        raise missing()
    return row


def latest_snapshot(
    db: Session, ctx: AccessContext, project_id: str
) -> SourceSnapshot | None:
    return db.scalar(
        scoped(ctx, SourceSnapshot)
        .where(SourceSnapshot.project_id == project_id)
        .order_by(SourceSnapshot.created_at.desc(), SourceSnapshot.id.desc())
        .limit(1)
    )


def list_snapshots(
    db: Session, ctx: AccessContext, project_id: str, page: PageRequest
) -> Page[SourceSnapshotView]:
    if (
        db.scalar(
            select(Project.id).where(
                Project.workspace_id == ctx.workspace_id,
                Project.id == project_id,
            )
        )
        is None
    ):
        raise missing()
    scope = (
        SourceSnapshot.workspace_id == ctx.workspace_id,
        SourceSnapshot.project_id == project_id,
    )
    total = (
        db.scalar(select(func.count()).select_from(SourceSnapshot).where(*scope)) or 0
    )
    rows = db.scalars(
        select(SourceSnapshot)
        .where(*scope)
        .order_by(SourceSnapshot.created_at.desc(), SourceSnapshot.id.desc())
        .offset((page.page - 1) * page.page_size)
        .limit(page.page_size)
    )
    return Page(
        items=[SourceSnapshotView.model_validate(row) for row in rows],
        total=total,
        page=page.page,
        page_size=page.page_size,
    )


def get_snapshot(
    db: Session, ctx: AccessContext, project_id: str, snapshot_id: str
) -> SourceSnapshotView:
    return SourceSnapshotView.model_validate(
        load_snapshot(db, ctx, project_id, snapshot_id)
    )


def resolve_snapshot_artifact_ref(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    snapshot_id: str | None = None,
) -> tuple[SourceSnapshot, ArtifactRef]:
    """Resolve an active, unpurged SourceSnapshot and its ArtifactRef in DB (no I/O)."""
    snap = (
        load_snapshot(db, ctx, project_id, snapshot_id)
        if snapshot_id is not None
        else latest_snapshot(db, ctx, project_id)
    )
    if snap is None:
        raise ServiceError(
            409,
            "SOURCE_SNAPSHOT_REQUIRED",
            "Project has no Source Snapshot yet; capture a local folder snapshot or upload an archive first",
        )
    if snap.archive_purged_at is not None or snap.artifact_id is None:
        raise ServiceError(
            409,
            "SNAPSHOT_ARCHIVE_UNAVAILABLE",
            "Source Snapshot archive has been purged and is no longer available",
        )
    art = db.scalar(
        select(Artifact).where(
            Artifact.workspace_id == ctx.workspace_id,
            Artifact.id == snap.artifact_id,
        )
    )
    if art is None or art.content_sha256 != snap.content_sha256:
        raise ServiceError(
            409,
            "SNAPSHOT_ARCHIVE_UNAVAILABLE",
            "Source Snapshot artifact is missing or inconsistent",
        )
    return snap, ArtifactRef(
        workspace_id=art.workspace_id,
        sha256=art.content_sha256,
        size_bytes=art.size_bytes,
        storage_key=art.storage_key,
    )


def issue_grant(
    db: Session,
    ctx: AccessContext,
    *,
    project_id: str,
    snapshot_id: str,
    target_kind: GrantTargetKind,
    target_id: str,
    ttl_seconds: int = 3600,
    max_fetches: int = 5,
) -> IssuedSnapshotGrant:
    """Issue a short-lived execution-plane snapshot fetch grant in the caller's DB transaction."""
    if not 60 <= ttl_seconds <= 86400:
        raise ServiceError(422, "VALIDATION_ERROR", "Grant TTL must be 60..86400 seconds")
    if not 1 <= max_fetches <= 32:
        raise ServiceError(422, "VALIDATION_ERROR", "Grant max_fetches must be 1..32")
    snap, _ = resolve_snapshot_artifact_ref(db, ctx, project_id, snapshot_id)
    raw_token = secrets.token_hex(32)
    grant = SourceSnapshotGrant(
        id=new_id(),
        workspace_id=ctx.workspace_id,
        project_id=snap.project_id,
        snapshot_id=snap.id,
        target_kind=target_kind,
        target_id=target_id,
        token_sha256=_sha256_str(raw_token),
        status="ISSUED",
        fetch_count=0,
        max_fetches=max_fetches,
        expires_at=utcnow() + timedelta(seconds=ttl_seconds),
    )
    db.add(grant)
    db.flush()
    append(
        db,
        ctx,
        "source_snapshot_grant.issue",
        "source_snapshot_grant",
        grant.id,
        details={
            "snapshot_id": snap.id,
            "target_kind": target_kind,
            "target_id": target_id,
        },
    )
    return IssuedSnapshotGrant(grant=grant, token=raw_token)


def revoke_grants_for_target(
    db: Session,
    ctx: AccessContext,
    *,
    target_kind: GrantTargetKind,
    target_id: str,
    reason: str = "target_finished",
) -> int:
    """Revoke all remaining ISSUED grants bound to a PipelineRun or Release."""
    rows = list(
        db.scalars(
            scoped(ctx, SourceSnapshotGrant).where(
                SourceSnapshotGrant.target_kind == target_kind,
                SourceSnapshotGrant.target_id == target_id,
                SourceSnapshotGrant.status == "ISSUED",
            )
        )
    )
    now = utcnow()
    for row in rows:
        row.status = "REVOKED"
        row.revoked_at = now
        append(
            db,
            ctx,
            "source_snapshot_grant.revoke",
            "source_snapshot_grant",
            row.id,
            details={"target_kind": target_kind, "target_id": target_id, "reason": reason},
        )
    if rows:
        db.flush()
    return len(rows)


def _is_grant_target_active(db: Session, grant: SourceSnapshotGrant) -> bool:
    if grant.target_kind == "PIPELINE_RUN":
        status = db.scalar(
            select(PipelineRun.status).where(
                PipelineRun.workspace_id == grant.workspace_id,
                PipelineRun.id == grant.target_id,
            )
        )
        return status in ACTIVE_PIPELINE_STATES
    if grant.target_kind == "RELEASE":
        status = db.scalar(
            select(Release.status).where(
                Release.workspace_id == grant.workspace_id,
                Release.id == grant.target_id,
            )
        )
        return status in ACTIVE_RELEASE_STATES
    return False


def verify_and_open_grant(
    db: Session,
    *,
    workspace_id: str,
    snapshot_id: str,
    fetch_token: str,
) -> SnapshotDownloadSource:
    """Authorize an execution-plane snapshot download in a short DB tx with live parent check."""
    ws_id = workspace_id.strip()
    token = fetch_token.strip()
    if not ws_id or not token:
        raise forbidden()
    tok_hash = _sha256_str(token)
    with immediate_write_transaction(db):
        row = db.scalar(
            select(SourceSnapshotGrant)
            .where(
                SourceSnapshotGrant.workspace_id == ws_id,
                SourceSnapshotGrant.snapshot_id == snapshot_id,
                SourceSnapshotGrant.token_sha256 == tok_hash,
            )
            .with_for_update()
        )
        if row is None or not hmac.compare_digest(tok_hash, row.token_sha256):
            raise forbidden()
        if row.status != "ISSUED":
            raise ServiceError(409, "GRANT_NOT_ACTIVE", "Snapshot grant is no longer active")
        now = utcnow()
        if row.expires_at <= now:
            row.status = "EXPIRED"
            _audit_grant_event(
                db, ws_id, row.id, "source_snapshot_grant.expire", details={"reason": "expired"}
            )
            db.commit()
            raise ServiceError(410, "GRANT_EXPIRED", "Snapshot grant has expired")
        if row.fetch_count >= row.max_fetches:
            row.status = "REVOKED"
            row.revoked_at = now
            _audit_grant_event(
                db,
                ws_id,
                row.id,
                "source_snapshot_grant.revoke",
                details={"reason": "fetch_limit_exceeded"},
            )
            db.commit()
            raise ServiceError(
                409, "GRANT_FETCH_LIMIT_EXCEEDED", "Snapshot grant fetch limit exceeded"
            )
        if not _is_grant_target_active(db, row):
            row.status = "REVOKED"
            row.revoked_at = now
            _audit_grant_event(
                db,
                ws_id,
                row.id,
                "source_snapshot_grant.revoke",
                details={"reason": "parent_target_inactive"},
            )
            db.commit()
            raise ServiceError(
                409, "GRANT_NOT_ACTIVE", "Parent execution target is no longer active"
            )
        snap = db.scalar(
            select(SourceSnapshot).where(
                SourceSnapshot.workspace_id == ws_id,
                SourceSnapshot.id == snapshot_id,
            )
        )
        if snap is None or snap.archive_purged_at is not None or snap.artifact_id is None:
            raise ServiceError(
                409, "SNAPSHOT_ARCHIVE_UNAVAILABLE", "Source Snapshot archive unavailable"
            )
        art = db.scalar(
            select(Artifact).where(
                Artifact.workspace_id == ws_id,
                Artifact.id == snap.artifact_id,
            )
        )
        if art is None or art.content_sha256 != snap.content_sha256:
            raise ServiceError(
                500, "ARTIFACT_INTEGRITY_ERROR", "Source Snapshot artifact mismatch"
            )
        row.fetch_count += 1
        source = SnapshotDownloadSource(
            workspace_id=ws_id,
            snapshot_id=snap.id,
            content_sha256=snap.content_sha256,
            size_bytes=art.size_bytes,
            artifact_ref=ArtifactRef(
                workspace_id=ws_id,
                sha256=art.content_sha256,
                size_bytes=art.size_bytes,
                storage_key=art.storage_key,
            ),
        )
        db.commit()
        return source


def open_snapshot_download_stream(
    artifact_store: Any, source: SnapshotDownloadSource
) -> BinaryIO:
    """Open and hash-verify the canonical snapshot `.tar.gz` OUTSIDE any DB transaction."""
    if artifact_store is None:
        raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Artifact store unavailable")
    read_ctx = AccessContext(
        Principal(f"snapshot:{source.snapshot_id}", source.workspace_id, machine=True),
        source.workspace_id,
        "viewer",
        new_id(),
    )
    try:
        return artifact_store.read(read_ctx, source.artifact_ref)
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise ServiceError(
            500, "ARTIFACT_INTEGRITY_ERROR", "Stored snapshot archive unavailable or corrupted"
        ) from exc


def read_snapshot_manifest_scan(
    artifact_store: Any, ctx: AccessContext, artifact_ref: ArtifactRef
) -> ManifestScan:
    """Static bounded manifest scan over an immutable SourceSnapshot (call OUTSIDE DB tx)."""
    if artifact_store is None:
        raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Artifact store unavailable")
    with artifact_store.read(ctx, artifact_ref) as stream:
        return SnapshotSourceReader.scan_manifests(stream)


def read_snapshot_jenkinsfile(
    artifact_store: Any, ctx: AccessContext, artifact_ref: ArtifactRef, *, read: bool
) -> JenkinsfileSnapshot:
    """Inspect or read root Jenkinsfile from an immutable SourceSnapshot (call OUTSIDE DB tx)."""
    if artifact_store is None:
        raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Artifact store unavailable")
    with artifact_store.read(ctx, artifact_ref) as stream:
        return SnapshotSourceReader.inspect_jenkinsfile(stream, read=read)


def read_snapshot_file(
    artifact_store: Any, ctx: AccessContext, artifact_ref: ArtifactRef, relpath: str
) -> bytes | None:
    """Read one bounded file from an immutable SourceSnapshot (call OUTSIDE DB tx)."""
    if artifact_store is None:
        raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Artifact store unavailable")
    with artifact_store.read(ctx, artifact_ref) as stream:
        return SnapshotSourceReader.read_file(stream, relpath)


def read_snapshot_readiness_bundle(
    artifact_store: Any,
    ctx: AccessContext,
    artifact_ref: ArtifactRef,
    extra_paths: set[str],
) -> tuple[ManifestScan, dict[str, bytes]]:
    """Single-pass static scan + extra readiness files from a SourceSnapshot (call OUTSIDE DB tx)."""
    if artifact_store is None:
        raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Artifact store unavailable")
    with artifact_store.read(ctx, artifact_ref) as stream:
        return SnapshotSourceReader.scan_readiness_bundle(stream, extra_paths)


def snapshot_deletion_info(
    db: Session, ctx: AccessContext, project_id: str
) -> dict[str, Any]:
    """Collect SourceSnapshot and SourceSnapshotGrant metadata for project deletion preview."""
    snapshots = list(
        db.scalars(
            scoped(ctx, SourceSnapshot).where(SourceSnapshot.project_id == project_id)
        )
    )
    grant_ids = list(
        db.scalars(
            scoped(ctx, SourceSnapshotGrant)
            .with_only_columns(SourceSnapshotGrant.id)
            .where(SourceSnapshotGrant.project_id == project_id)
        )
    )
    art_ids = [s.artifact_id for s in snapshots if s.artifact_id]
    storage_keys: list[str] = []
    if art_ids:
        storage_keys = sorted(
            {
                key
                for key in db.scalars(
                    select(Artifact.storage_key).where(
                        Artifact.workspace_id == ctx.workspace_id,
                        Artifact.id.in_(art_ids),
                    )
                )
                if key
            }
        )
    return {
        "snapshot_ids": [s.id for s in snapshots],
        "grant_ids": grant_ids,
        "artifact_storage_keys": storage_keys,
        "counts": {
            "source_snapshots": len(snapshots),
            "source_snapshot_grants": len(grant_ids),
        },
    }


def clear_snapshot_artifact_refs(
    db: Session, ctx: AccessContext, project_id: str
) -> None:
    """Break FK links from source_snapshots -> artifacts before artifact deletion."""
    db.execute(
        update(SourceSnapshot)
        .where(
            SourceSnapshot.workspace_id == ctx.workspace_id,
            SourceSnapshot.project_id == project_id,
        )
        .values(artifact_id=None)
    )
    db.flush()


def purge_snapshots_for_project(
    db: Session, ctx: AccessContext, project_id: str
) -> dict[str, int]:
    """Delete grants then snapshots for a project after pipeline_runs are purged."""
    grants_deleted = exec_rowcount(
        db,
        delete(SourceSnapshotGrant).where(
            SourceSnapshotGrant.workspace_id == ctx.workspace_id,
            SourceSnapshotGrant.project_id == project_id,
        ),
    )
    snapshots_deleted = exec_rowcount(
        db,
        delete(SourceSnapshot).where(
            SourceSnapshot.workspace_id == ctx.workspace_id,
            SourceSnapshot.project_id == project_id,
        ),
    )
    db.flush()
    return {
        "source_snapshot_grants": grants_deleted,
        "source_snapshots": snapshots_deleted,
    }
