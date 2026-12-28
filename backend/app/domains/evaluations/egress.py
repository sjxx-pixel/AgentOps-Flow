"""Single authoritative transitive egress policy for the `evaluations` domain (C-2).

Preserves ADR-0010 frozen ceiling + live tightening semantics across:
- Dataset `allow_external_llm` toggles (live)
- DatasetVersion `approval_manifest_json["inherited_allow_external_llm"]` (frozen publication ceiling)
- Bound `KnowledgeSnapshot.allow_external_llm` (live, fail-closed on missing snapshot)
- Referenced/approved `ProjectContextNote.allow_external_llm` (live, fail-closed on missing note)
- Workspace external LLM endpoint configuration and local-destination authorization.

Lives inside `domains/evaluations/` (strictly keeping business policy out of `app/core/`
per AGENTS.md §3 and respecting `ALLOWED_DOMAIN_DEPS`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import scoped
from app.core.eval_policy import is_local_endpoint
from app.models import (
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    KnowledgeSnapshot,
    ProjectContextNote,
    Workspace,
)


class TransitiveEgressDecision(BaseModel):
    """Structured transitive egress evaluation result shared across control-plane callers."""

    external_llm_allowed: bool
    reason: str
    dataset_count: int
    restricted_dataset_count: int
    restricted_knowledge_count: int = 0
    restricted_note_count: int = 0


@dataclass(frozen=True)
class EvalVersionEgress:
    """Resolved live + frozen-ceiling egress verdict for a single EvalDatasetVersion binding."""

    allowed: bool
    reason: str
    snapshot_ids: tuple[str, ...] = ()


def manifest_allows_external_llm(approval_manifest: Mapping[str, Any] | None) -> bool:
    """Return False when a dataset version's frozen approval manifest disallows external LLM egress."""
    if not isinstance(approval_manifest, Mapping):
        return True
    return approval_manifest.get("inherited_allow_external_llm", True) is not False


def manifest_snapshot_ids(approval_manifest: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Extract deduplicated knowledge snapshot IDs referenced by a frozen approval manifest."""
    if not isinstance(approval_manifest, Mapping):
        return ()
    seen: list[str] = []
    for sid in approval_manifest.get("knowledge_snapshot_ids") or ():
        if isinstance(sid, str) and sid and sid not in seen:
            seen.append(sid)
    return tuple(seen)


def sources_allow_external_llm(
    *,
    dataset_allow: bool,
    approval_manifest: Mapping[str, Any] | None = None,
    snapshot_allows: Sequence[bool] = (),
    note_allows: Sequence[bool] = (),
) -> bool:
    """Pure frozen-ceiling + live-tightening conjunction across dataset, manifest, snapshots, and notes."""
    return (
        bool(dataset_allow)
        and manifest_allows_external_llm(approval_manifest)
        and all(bool(flag) for flag in snapshot_allows)
        and all(bool(flag) for flag in note_allows)
    )


def effective_external_llm(
    owner: Any,
    knowledge_binding: Mapping[str, Any] | None = None,
    version: Any = None,
) -> bool:
    """Authoritative egress predicate for an EvalDataset + optional EvalDatasetVersion + knowledge binding."""
    kb = knowledge_binding or {}
    manifest = getattr(version, "approval_manifest_json", None) if version is not None else None
    return sources_allow_external_llm(
        dataset_allow=bool(owner.allow_external_llm),
        approval_manifest=manifest if isinstance(manifest, Mapping) else None,
        snapshot_allows=(bool(kb.get("knowledge_allow_external_llm", True)),),
    )


def workspace_has_external_llm(db: Session, workspace_id: str) -> bool:
    """Return True when the Workspace configures at least one non-local external LLM endpoint."""
    settings = db.scalar(
        select(Workspace.model_settings_json).where(Workspace.id == workspace_id)
    )
    if not isinstance(settings, dict):
        return False
    profiles = settings.get("profiles")
    if isinstance(profiles, list):
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            endpoint = profile.get("endpoint")
            if (
                isinstance(endpoint, str)
                and endpoint.strip()
                and not profile.get("is_local")
                and not is_local_endpoint(endpoint)
            ):
                return True
        return False
    endpoint = settings.get("endpoint")
    return (
        isinstance(endpoint, str)
        and bool(endpoint.strip())
        and not is_local_endpoint(endpoint)
    )


def _unique_nonempty_ids(raw_ids: Sequence[str] | None) -> list[str]:
    seen: list[str] = []
    for raw in raw_ids or ():
        text = str(raw).strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def _live_snapshot_egress(
    db: Session,
    ctx: AccessContext,
    snapshot_ids: Sequence[str],
) -> tuple[bool, int]:
    """Check live KnowledgeSnapshot allow_external_llm flags; returns (all_found, restricted_count)."""
    unique_ids = _unique_nonempty_ids(snapshot_ids)
    if not unique_ids:
        return True, 0
    snaps = list(
        db.scalars(
            scoped(ctx, KnowledgeSnapshot).where(KnowledgeSnapshot.id.in_(unique_ids))
        )
    )
    if len(snaps) != len(unique_ids):
        return False, len(unique_ids)
    return True, sum(1 for snap in snaps if not snap.allow_external_llm)


def _live_note_egress(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    note_ids: Sequence[str],
) -> tuple[bool, int]:
    """Check live ProjectContextNote allow_external_llm flags; returns (all_found, restricted_count)."""
    unique_ids = _unique_nonempty_ids(note_ids)
    if not unique_ids:
        return True, 0
    notes = list(
        db.scalars(
            scoped(ctx, ProjectContextNote).where(
                ProjectContextNote.project_id == project_id,
                ProjectContextNote.id.in_(unique_ids),
            )
        )
    )
    if len(notes) != len(unique_ids):
        return False, len(unique_ids)
    return True, sum(1 for note in notes if not note.allow_external_llm)


def _live_dataset_version_restrictions(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    version_ids: Sequence[str],
) -> tuple[bool, int, list[str]]:
    """Verify frozen manifest ceilings and collect manifest snapshot IDs for explicit dataset versions."""
    unique_ids = _unique_nonempty_ids(version_ids)
    if not unique_ids:
        return True, 0, []
    rows = db.execute(
        select(
            EvalDataset.allow_external_llm,
            EvalDatasetVersion.approval_manifest_json,
        )
        .join(EvalDatasetVersion, EvalDatasetVersion.dataset_id == EvalDataset.id)
        .where(
            EvalDataset.workspace_id == ctx.workspace_id,
            EvalDataset.project_id == project_id,
            EvalDatasetVersion.workspace_id == ctx.workspace_id,
            EvalDatasetVersion.id.in_(unique_ids),
        )
    ).all()
    if len(rows) != len(unique_ids):
        return False, len(unique_ids), []
    restricted = 0
    snap_ids: list[str] = []
    for ds_allow, manifest in rows:
        if not ds_allow or not manifest_allows_external_llm(manifest):
            restricted += 1
        for sid in manifest_snapshot_ids(manifest):
            if sid not in snap_ids:
                snap_ids.append(sid)
    return True, restricted, snap_ids


def resolve_eval_version_egress(
    db: Session,
    ctx: AccessContext,
    *,
    project_id: str,
    dataset_version_id: str,
    extra_snapshot_ids: Sequence[str] = (),
) -> EvalVersionEgress:
    """Resolve frozen-ceiling + live-tightening egress for an EvalDatasetVersion and bound snapshots."""
    row = db.execute(
        select(EvalDataset.allow_external_llm, EvalDatasetVersion.approval_manifest_json)
        .join(EvalDatasetVersion, EvalDatasetVersion.dataset_id == EvalDataset.id)
        .where(
            EvalDataset.workspace_id == ctx.workspace_id,
            EvalDataset.project_id == project_id,
            EvalDatasetVersion.workspace_id == ctx.workspace_id,
            EvalDatasetVersion.id == dataset_version_id,
        )
    ).first()
    if row is None:
        return EvalVersionEgress(allowed=False, reason="UNKNOWN_DATASET")

    dataset_allow, approval_manifest = bool(row[0]), row[1]
    combined_snaps = _unique_nonempty_ids(
        [*manifest_snapshot_ids(approval_manifest), *extra_snapshot_ids]
    )
    snaps_found, restricted_snaps = _live_snapshot_egress(db, ctx, combined_snaps)
    if not snaps_found:
        return EvalVersionEgress(
            allowed=False,
            reason="UNKNOWN_KNOWLEDGE_SNAPSHOT",
            snapshot_ids=tuple(combined_snaps),
        )
    if not dataset_allow:
        return EvalVersionEgress(
            allowed=False,
            reason="DATASET_EGRESS_RESTRICTED",
            snapshot_ids=tuple(combined_snaps),
        )
    if not manifest_allows_external_llm(approval_manifest):
        return EvalVersionEgress(
            allowed=False,
            reason="VERSION_EGRESS_RESTRICTED",
            snapshot_ids=tuple(combined_snaps),
        )
    if restricted_snaps > 0:
        return EvalVersionEgress(
            allowed=False,
            reason="KNOWLEDGE_EGRESS_RESTRICTED",
            snapshot_ids=tuple(combined_snaps),
        )
    return EvalVersionEgress(
        allowed=True,
        reason="AUTHORIZED",
        snapshot_ids=tuple(combined_snaps),
    )


def _decision(
    *,
    allowed: bool,
    reason: str,
    total: int,
    restricted_datasets: int,
    restricted_knowledge: int = 0,
    restricted_notes: int = 0,
) -> TransitiveEgressDecision:
    return TransitiveEgressDecision(
        external_llm_allowed=allowed,
        reason=reason,
        dataset_count=total,
        restricted_dataset_count=restricted_datasets,
        restricted_knowledge_count=restricted_knowledge,
        restricted_note_count=restricted_notes,
    )


def evaluate_transitive_egress(
    db: Session,
    ctx: AccessContext,
    *,
    project_id: str,
    project_status: str,
    stack_commit_sha: str | None,
    has_bindings: bool,
    missing_binding_digest: bool,
    dataset_ids: Sequence[str] | None = None,
    dataset_version_ids: Sequence[str] | None = None,
    knowledge_snapshot_ids: Sequence[str] | None = None,
    note_ids: Sequence[str] | None = None,
    destination_is_local: bool = False,
    require_provenance: bool = True,
) -> TransitiveEgressDecision:
    """Enforce ADR-0010 transitive egress across Workspace, Project, Datasets, Versions, Knowledge, Notes, and Destination."""
    ds_query = scoped(ctx, EvalDataset).with_only_columns(EvalDataset.allow_external_llm)
    if dataset_ids is not None:
        ds_query = ds_query.where(
            EvalDataset.project_id == project_id,
            EvalDataset.id.in_(list(dataset_ids)),
        )
    else:
        ds_query = ds_query.where(EvalDataset.project_id == project_id)
    dataset_flags = list(db.scalars(ds_query))
    total = len(dataset_flags)
    restricted = sum(1 for allowed in dataset_flags if not allowed)

    ver_found, ver_restricted, ver_snaps = _live_dataset_version_restrictions(
        db, ctx, project_id, dataset_version_ids or ()
    )
    if not ver_found:
        return _decision(
            allowed=False,
            reason="DATASET_EGRESS_RESTRICTED",
            total=total,
            restricted_datasets=max(restricted, ver_restricted),
        )
    restricted_versions = ver_restricted > 0

    all_snap_ids = _unique_nonempty_ids([*(knowledge_snapshot_ids or ()), *ver_snaps])
    snaps_found, restricted_knowledge = _live_snapshot_egress(db, ctx, all_snap_ids)
    if not snaps_found:
        return _decision(
            allowed=False,
            reason="MISSING_KNOWLEDGE_PROVENANCE",
            total=total,
            restricted_datasets=restricted,
            restricted_knowledge=restricted_knowledge,
        )

    notes_found, restricted_notes = _live_note_egress(db, ctx, project_id, note_ids or ())
    if not notes_found:
        return _decision(
            allowed=False,
            reason="MISSING_MEMORY_PROVENANCE",
            total=total,
            restricted_datasets=restricted,
            restricted_knowledge=restricted_knowledge,
            restricted_notes=restricted_notes,
        )

    if destination_is_local:
        return _decision(
            allowed=True,
            reason="LOCAL_DESTINATION_AUTHORIZED",
            total=total,
            restricted_datasets=restricted,
            restricted_knowledge=restricted_knowledge,
            restricted_notes=restricted_notes,
        )

    denial_reason = _first_egress_denial_reason(
        db,
        ctx,
        project_status=project_status,
        total_datasets=total,
        restricted_datasets=restricted,
        restricted_versions=restricted_versions,
        restricted_knowledge=restricted_knowledge,
        restricted_notes=restricted_notes,
        require_provenance=require_provenance,
        missing_binding_digest=missing_binding_digest,
        has_bindings=has_bindings,
        stack_commit_sha=stack_commit_sha,
    )
    return _decision(
        allowed=denial_reason is None,
        reason="AUTHORIZED" if denial_reason is None else denial_reason,
        total=total,
        restricted_datasets=restricted,
        restricted_knowledge=restricted_knowledge,
        restricted_notes=restricted_notes,
    )


def _first_egress_denial_reason(
    db: Session,
    ctx: AccessContext,
    *,
    project_status: str,
    total_datasets: int,
    restricted_datasets: int,
    restricted_versions: bool,
    restricted_knowledge: int,
    restricted_notes: int,
    require_provenance: bool,
    missing_binding_digest: bool,
    has_bindings: bool,
    stack_commit_sha: str | None,
) -> str | None:
    if project_status != "ACTIVE":
        return "PROJECT_ARCHIVED"
    if restricted_datasets > 0 or restricted_versions:
        return "DATASET_EGRESS_RESTRICTED"
    if restricted_knowledge > 0:
        return "KNOWLEDGE_EGRESS_RESTRICTED"
    if restricted_notes > 0:
        return "MEMORY_EGRESS_RESTRICTED"
    if total_datasets == 0:
        return "NO_EGRESS_AUTHORIZATION"
    if require_provenance and (missing_binding_digest or (not has_bindings and not stack_commit_sha)):
        return "MISSING_PROVENANCE_DIGEST"
    if not workspace_has_external_llm(db, ctx.workspace_id):
        return "WORKSPACE_EXTERNAL_LLM_UNCONFIGURED"
    return None


def eval_runs_allow_external_llm(
    db: Session,
    ctx: AccessContext,
    *,
    project_id: str,
    eval_run_ids: Sequence[str],
    stage_version_ids: Sequence[str] = (),
    check_approved_notes: bool = True,
) -> bool:
    """Authoritative run-lineage egress check for diagnostics/remediation consumers (C-2).

    Enforces frozen ceiling + live tightening across stage dataset versions, contributing EvalRuns'
    dataset versions & bound snapshots, and optionally project-level approved ProjectContextNotes.
    """
    for version_id in _unique_nonempty_ids(stage_version_ids):
        if not resolve_eval_version_egress(
            db, ctx, project_id=project_id, dataset_version_id=version_id
        ).allowed:
            return False

    run_ids = _unique_nonempty_ids(eval_run_ids)
    if run_ids:
        rows = db.execute(
            select(
                EvalRun.dataset_version_id,
                EvalRun.reference_knowledge_snapshot_id,
                EvalRun.runtime_knowledge_snapshot_id,
            ).where(
                EvalRun.workspace_id == ctx.workspace_id,
                EvalRun.id.in_(run_ids),
            )
        ).all()
        if len(rows) != len(run_ids):
            return False
        for ver_id, ref_id, rt_id in rows:
            extra_snaps = [sid for sid in (ref_id, rt_id) if isinstance(sid, str) and sid]
            if not resolve_eval_version_egress(
                db,
                ctx,
                project_id=project_id,
                dataset_version_id=str(ver_id),
                extra_snapshot_ids=extra_snaps,
            ).allowed:
                return False

    if check_approved_notes:
        restricted_note = db.scalar(
            scoped(ctx, ProjectContextNote)
            .with_only_columns(ProjectContextNote.id)
            .where(
                ProjectContextNote.project_id == project_id,
                ProjectContextNote.review_status == "APPROVED",
                ProjectContextNote.allow_external_llm.is_(False),
            )
            .limit(1)
        )
        if restricted_note is not None:
            return False
    return True
