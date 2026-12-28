"""Composition-root coordinator for archive safety checks and controlled project deletion.

Orchestrates public domain inspection and purge operations inside one atomic DB
transaction without adding upward domain imports or mutating owned aggregates directly.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import immediate_write_transaction
from app.core.errors import ServiceError, forbidden
from app.domains.audit import append
from app.domains.deployments import cleanup as deploy_cleanup
from app.domains.diagnostics import cleanup as diag_cleanup
from app.domains.evaluations import cleanup as eval_cleanup
from app.domains.knowledge import cleanup as knowledge_cleanup
from app.domains.local_workspace import LocalWorkspace
from app.domains.pipelines import cleanup as pipe_cleanup
from app.domains.projects import (
    check_version,
    clear_project_references,
    clear_snapshot_artifact_refs,
    delete_project_record,
    foreign_project_references,
    load_project,
    note_ids_for_project,
    purge_notes_for_project,
    purge_snapshots_for_project,
    require_operator,
    snapshot_deletion_info,
)
from app.domains.quality_gates import cleanup as gate_cleanup
from app.domains.remediations import cleanup as rem_cleanup
from app.schemas.projects import (
    ArtifactCleanupSummary,
    ProjectDeleteRequest,
    ProjectDeletionBlocker,
    ProjectDeletionPreviewView,
    ProjectDeletionResultView,
)

PRESERVED_SHARED_RESOURCES = [
    "credentials",
    "development_hosts",
    "authorized_roots",
    "workspace_knowledge_sources",
    "workspace_settings",
    "audit_entries",
    "host_source_files",
]

BUSINESS_HISTORY_KEYS = (
    "source_snapshots",
    "pipeline_blueprints",
    "pipeline_runs",
    "stage_executions",
    "artifacts",
    "eval_datasets",
    "eval_dataset_versions",
    "eval_cases",
    "eval_executions",
    "eval_runs",
    "eval_case_results",
    "eval_call_records",
    "custom_gate_policies",
    "quality_gate_decisions",
    "gate_waivers",
    "gate_human_reviews",
    "deployment_environments",
    "releases",
    "diagnostic_reports",
    "remediation_proposals",
    "knowledge_sources",
    "knowledge_snapshots",
    "project_context_notes",
    "test_generation_runs",
    "evaluation_candidates",
)


def _gather_project_state(
    db: Session, ctx: AccessContext, project_id: str
) -> dict[str, Any]:
    lw = LocalWorkspace(db)
    local_info = lw.project_deletion_info(ctx, project_id)
    note_ids = note_ids_for_project(db, ctx, project_id)
    snap_info = snapshot_deletion_info(db, ctx, project_id)
    knowledge_info = knowledge_cleanup.project_deletion_info(db, ctx, project_id)
    pipe_info = pipe_cleanup.collect_project_ids(db, ctx, project_id)
    run_ids: list[str] = pipe_info["run_ids"]
    artifact_ids: list[str] = pipe_info["artifact_ids"]
    eval_info = eval_cleanup.project_deletion_info(
        db, ctx, project_id, run_ids=run_ids, artifact_ids=artifact_ids
    )
    eval_run_ids: list[str] = eval_info["eval_run_ids"]
    gate_info = gate_cleanup.project_deletion_info(
        db, ctx, project_id, run_ids=run_ids, eval_run_ids=eval_run_ids
    )
    deploy_info = deploy_cleanup.project_deletion_info(
        db, ctx, project_id, run_ids=run_ids
    )
    diag_info = diag_cleanup.project_deletion_info(
        db, ctx, project_id, run_ids=run_ids, eval_run_ids=eval_run_ids
    )
    rem_info = rem_cleanup.project_deletion_info(
        db,
        ctx,
        project_id,
        run_ids=run_ids,
        diagnostic_ids=diag_info["diagnostic_ids"],
        policy_ids=gate_info["policy_ids"],
    )

    foreign_refs: list[dict[str, Any]] = [
        *foreign_project_references(
            db,
            ctx,
            project_id,
            blueprint_ids=pipe_info["blueprint_ids"],
            env_ids=deploy_info["env_ids"],
            eval_run_ids=eval_run_ids,
        ),
        *pipe_cleanup.foreign_references(
            db,
            ctx,
            project_id,
            blueprint_ids=pipe_info["blueprint_ids"],
            run_ids=run_ids,
            stage_ids=pipe_info["stage_ids"],
            policy_ids=gate_info["policy_ids"],
            eval_run_ids=eval_run_ids,
            dataset_version_ids=eval_info["dataset_version_ids"],
            execution_ids=eval_info["execution_ids"],
            proposal_ids=rem_info["proposal_ids"],
            artifact_ids=artifact_ids,
        ),
        *eval_info["foreign_refs"],
        *gate_info["foreign_refs"],
        *deploy_info["foreign_refs"],
        *diag_info["foreign_refs"],
        *rem_info["foreign_refs"],
        *knowledge_info["foreign_refs"],
        *eval_cleanup.foreign_knowledge_snapshot_references(
            db, ctx, project_id, knowledge_info["snapshot_ids"]
        ),
        *lw.foreign_artifact_references(ctx, project_id, artifact_ids),
    ]

    counts: dict[str, int] = {
        **local_info["counts"],
        **snap_info["counts"],
        **pipe_info["counts"],
        **eval_info["counts"],
        **gate_info["counts"],
        **deploy_info["counts"],
        **diag_info["counts"],
        **rem_info["counts"],
        **knowledge_info["counts"],
        "project_context_notes": len(note_ids),
    }
    delete_blockers: list[dict[str, Any]] = [
        *local_info["blockers"],
        *pipe_info["blockers"],
        *eval_info["blockers"],
        *gate_info["blockers"],
        *deploy_info["blockers"],
        *rem_info["blockers"],
        *foreign_refs,
    ]
    archive_blockers: list[dict[str, Any]] = [
        *local_info["blockers"],
        *pipe_info["blockers"],
        *eval_info["blockers"],
        *gate_info["blockers"],
        *deploy_info["archive_blockers"],
        *rem_info["blockers"],
    ]
    warnings: list[dict[str, Any]] = [
        *pipe_info["warnings"],
        *deploy_info["warnings"],
    ]
    has_business_history = bool(gate_info["has_custom_policy"]) or any(
        counts.get(key, 0) > 0 for key in BUSINESS_HISTORY_KEYS
    )
    resource_ids = {
        "local_bindings": sorted(local_info["binding_ids"]),
        "development_services": sorted(local_info["service_ids"]),
        "development_runtimes": sorted(local_info["runtime_ids"]),
        "host_commands": sorted(local_info["terminal_command_ids"]),
        "source_snapshots": sorted(snap_info["snapshot_ids"]),
        "source_snapshot_grants": sorted(snap_info["grant_ids"]),
        "pipeline_blueprints": sorted(pipe_info["blueprint_ids"]),
        "pipeline_runs": sorted(run_ids),
        "stage_executions": sorted(pipe_info["stage_ids"]),
        "artifacts": sorted(artifact_ids),
        "eval_datasets": sorted(eval_info["dataset_ids"]),
        "eval_dataset_versions": sorted(eval_info["dataset_version_ids"]),
        "eval_cases": sorted(eval_info["case_ids"]),
        "eval_executions": sorted(eval_info["execution_ids"]),
        "eval_runs": sorted(eval_run_ids),
        "eval_case_results": sorted(eval_info["case_result_ids"]),
        "eval_call_records": sorted(eval_info["call_record_ids"]),
        "quality_gate_policies": sorted(gate_info["policy_ids"]),
        "quality_gate_decisions": sorted(gate_info["decision_ids"]),
        "gate_waivers": sorted(gate_info["waiver_ids"]),
        "gate_human_reviews": sorted(gate_info["review_ids"]),
        "deployment_environments": sorted(deploy_info["env_ids"]),
        "releases": sorted(deploy_info["release_ids"]),
        "diagnostic_reports": sorted(diag_info["diagnostic_ids"]),
        "remediation_proposals": sorted(rem_info["proposal_ids"]),
        "knowledge_sources": sorted(knowledge_info["source_ids"]),
        "knowledge_snapshots": sorted(knowledge_info["snapshot_ids"]),
        "knowledge_snapshot_items": sorted(knowledge_info["item_ids"]),
        "project_context_notes": sorted(note_ids),
        "test_generation_runs": sorted(eval_info["generation_run_ids"]),
        "evaluation_candidates": sorted(eval_info["candidate_ids"]),
    }
    return {
        "counts": counts,
        "resource_ids": resource_ids,
        "delete_blockers": delete_blockers,
        "archive_blockers": archive_blockers,
        "foreign_refs": foreign_refs,
        "warnings": warnings,
        "has_business_history": has_business_history,
        "run_ids": run_ids,
        "artifact_storage_keys": sorted(
            set(pipe_info["artifact_storage_keys"]) | set(snap_info["artifact_storage_keys"])
        ),
    }


def _compute_impact_digest(
    project_id: str,
    version_no: int,
    project_status: str,
    has_business_history: bool,
    counts: dict[str, int],
    resource_ids: dict[str, list[str]],
    blockers: list[dict[str, Any]],
) -> str:
    payload = {
        "project_id": project_id,
        "version_no": version_no,
        "project_status": project_status,
        "has_business_history": has_business_history,
        "counts": counts,
        "resource_ids": resource_ids,
        "blockers": [(b["code"], b.get("count", 1)) for b in blockers],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def assert_project_archivable(db: Session, ctx: AccessContext, project_id: str) -> None:
    """Prevent archiving while active managed runtimes, leases, commands, runs, or locks exist."""
    LocalWorkspace(db).lock_project_resources(ctx, project_id)
    info = _gather_project_state(db, ctx, project_id)
    blockers = info["archive_blockers"]
    if blockers:
        first = blockers[0]
        raise ServiceError(
            409,
            first["code"],
            first["message"],
            details={"blockers": blockers},
        )


def inspect_project_deletion(
    db: Session, ctx: AccessContext, project_id: str
) -> ProjectDeletionPreviewView:
    require_operator(ctx)
    project = load_project(db, ctx, project_id)
    info = _gather_project_state(db, ctx, project_id)
    blockers = info["delete_blockers"]
    has_history = bool(info["has_business_history"])
    digest = _compute_impact_digest(
        project.id,
        project.version_no,
        project.status,
        has_history,
        info["counts"],
        info["resource_ids"],
        blockers,
    )
    return ProjectDeletionPreviewView(
        project_id=project.id,
        project_name=project.name,
        project_slug=project.slug,
        project_status=project.status,
        version_no=project.version_no,
        can_delete=len(blockers) == 0,
        has_business_history=has_history,
        confirmation_mode="PROJECT_NAME" if has_history else "NORMAL",
        impact_digest=digest,
        counts=info["counts"],
        preserved_shared_resources=list(PRESERVED_SHARED_RESOURCES),
        blockers=[ProjectDeletionBlocker.model_validate(b) for b in blockers],
        warnings=[ProjectDeletionBlocker.model_validate(w) for w in info["warnings"]],
    )


def _record_cleanup_outcome(summary: ArtifactCleanupSummary, outcome: str) -> None:
    if outcome == "CLEANED":
        summary.cleaned += 1
    elif outcome == "SHARED_PRESERVED":
        summary.shared_preserved += 1
    elif outcome == "ALREADY_MISSING":
        summary.already_missing += 1
    else:
        summary.deferred += 1


def _cleanup_artifacts_post_commit(
    state: Any,
    ctx: AccessContext,
    storage_keys: list[str],
    run_ids: list[str],
    pre_commit_tokens: dict[str, Any] | None = None,
) -> ArtifactCleanupSummary:
    summary = ArtifactCleanupSummary()
    artifacts = getattr(state, "artifacts", None)
    sessions = getattr(state, "sessions", None)
    if artifacts is None or sessions is None:
        summary.deferred = len(storage_keys) + len(run_ids)
        return summary

    delete_if_unref = getattr(artifacts, "delete_if_unreferenced", None)
    tokens = pre_commit_tokens or {}
    for key in storage_keys:
        try:
            if callable(delete_if_unref):
                def _is_ref(storage_key: str = key) -> bool:
                    with sessions() as check_db:
                        return pipe_cleanup.is_artifact_storage_key_referenced(
                            check_db, ctx, storage_key
                        )

                expected = tokens.get(key)
                if expected is not None:
                    outcome = delete_if_unref(ctx, key, _is_ref, expected_token=expected)
                else:
                    outcome = delete_if_unref(ctx, key, _is_ref)
            else:
                with sessions() as check_db:
                    if pipe_cleanup.is_artifact_storage_key_referenced(
                        check_db, ctx, key
                    ):
                        outcome = "SHARED_PRESERVED"
                    else:
                        outcome = artifacts.delete(ctx, key)
            _record_cleanup_outcome(summary, outcome)
        except SQLAlchemyError:
            summary.deferred += 1
        except (OSError, ValueError):
            summary.failed += 1

    delete_journal = getattr(artifacts, "delete_journal", None)
    if callable(delete_journal):
        for rid in run_ids:
            try:
                _record_cleanup_outcome(summary, delete_journal(ctx, rid))
            except (OSError, ValueError):
                summary.failed += 1
    elif run_ids:
        summary.deferred += len(run_ids)
    return summary


def delete_project(
    db: Session,
    state: Any,
    ctx: AccessContext,
    project_id: str,
    data: ProjectDeleteRequest,
) -> ProjectDeletionResultView:
    """Atomically delete a project and its owned rows after locked preflight re-verification."""
    if ctx.principal.machine:
        raise forbidden()
    require_operator(ctx)
    if not data.confirmed:
        raise ServiceError(422, "CONFIRMATION_REQUIRED", "Deletion confirmation is required")

    storage_keys: list[str] = []
    run_ids: list[str] = []
    local_runtime_ids: list[str] = []
    pre_commit_tokens: dict[str, Any] = {}
    deleted_counts: dict[str, int] = {}
    project_slug = ""
    project_name = ""
    has_history = False
    artifacts_root = getattr(getattr(state, "artifacts", None), "root", None)
    lw = LocalWorkspace(db, artifacts_root=artifacts_root)

    with immediate_write_transaction(db):
        project = load_project(db, ctx, project_id, lock=True)
        check_version(project, data.version_no)
        lw.lock_project_resources(ctx, project_id)
        project_slug = project.slug
        project_name = project.name
        info = _gather_project_state(db, ctx, project_id)
        has_history = bool(info["has_business_history"])
        if has_history and ctx.role != "admin":
            raise forbidden()

        blockers = info["delete_blockers"]
        if info["foreign_refs"]:
            raise ServiceError(
                409,
                "PROJECT_REFERENCED_BY_OTHER_PROJECT",
                "Another project references this project's resources",
                details={"blockers": info["foreign_refs"]},
            )
        if blockers:
            raise ServiceError(
                409,
                "PROJECT_DELETION_BLOCKED",
                blockers[0]["message"],
                details={"blockers": blockers},
            )
        live_digest = _compute_impact_digest(
            project.id,
            project.version_no,
            project.status,
            has_history,
            info["counts"],
            info["resource_ids"],
            blockers,
        )
        if data.impact_digest != live_digest:
            raise ServiceError(
                409,
                "DELETION_IMPACT_CHANGED",
                "Project resources changed after deletion preview; refresh preview and confirm again",
                details={"expected_impact_digest": live_digest},
            )
        if has_history and (data.confirm_project_name or "").strip() != project.name:
            raise ServiceError(
                422,
                "CONFIRMATION_NAME_MISMATCH",
                "Type the exact project name to confirm permanent deletion",
            )

        run_ids = list(info["run_ids"])
        local_runtime_ids = list(info["resource_ids"]["development_runtimes"])
        storage_keys = list(info["artifact_storage_keys"])
        artifacts_store = getattr(state, "artifacts", None)
        token_fn = getattr(artifacts_store, "content_token", None)
        if callable(token_fn):
            for key in storage_keys:
                try:
                    tok = token_fn(ctx, key)
                    if tok is not None:
                        pre_commit_tokens[key] = tok
                except (OSError, ValueError):
                    pass

        # Step 1: Break circular back-references owned by this project.
        clear_project_references(db, ctx, project_id)
        clear_snapshot_artifact_refs(db, ctx, project_id)
        pipe_cleanup.clear_back_references(db, ctx, project_id, run_ids)
        eval_cleanup.clear_back_references(db, ctx, project_id)

        # Step 2: Purge each domain's owned aggregates in FK-safe order.
        deleted_counts.update(lw.purge_project(ctx, project_id))
        deleted_counts.update(rem_cleanup.purge_project(db, ctx, project_id))
        deleted_counts.update(diag_cleanup.purge_project(db, ctx, run_ids))
        deleted_counts.update(
            gate_cleanup.purge_project_decisions_and_reviews(db, ctx, project_id, run_ids)
        )
        deleted_counts.update(deploy_cleanup.purge_project(db, ctx, project_id))
        deleted_counts.update(eval_cleanup.purge_project(db, ctx, project_id))
        deleted_counts.update(knowledge_cleanup.purge_project(db, ctx, project_id))
        deleted_counts.update(pipe_cleanup.purge_project(db, ctx, project_id, run_ids))
        deleted_counts.update(purge_snapshots_for_project(db, ctx, project_id))
        deleted_counts.update(gate_cleanup.purge_project_policies(db, ctx, project_id))
        deleted_counts["project_context_notes"] = purge_notes_for_project(
            db, ctx, project_id
        )
        deleted_counts["projects"] = delete_project_record(db, ctx, project_id)

        append(
            db,
            ctx,
            "project.delete",
            "project",
            project_id,
            details={
                "slug": project_slug,
                "name": project_name,
                "has_business_history": has_history,
                "deleted_counts": deleted_counts,
            },
        )
        db.commit()

    lw.cleanup_runtime_logs(ctx, local_runtime_ids)
    artifact_cleanup = _cleanup_artifacts_post_commit(
        state, ctx, storage_keys, run_ids, pre_commit_tokens
    )
    return ProjectDeletionResultView(
        deleted=True,
        project_id=project_id,
        project_slug=project_slug,
        project_name=project_name,
        has_business_history=has_history,
        deleted_counts=deleted_counts,
        artifact_cleanup=artifact_cleanup,
    )
