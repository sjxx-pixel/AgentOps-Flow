"""Deployments domain project deletion inspection and purge operations."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, or_
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import exec_rowcount, scoped
from app.models import DeploymentEnvironment, Release

ACTIVE_RELEASE_STATUSES = (
    "PENDING_APPROVAL",
    "ACQUIRING_LOCK",
    "DEPLOYING",
    "VERIFYING_HEALTH",
    "ROLLING_BACK",
)


def project_deletion_info(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    *,
    run_ids: list[str],
) -> dict[str, Any]:
    envs = list(
        db.scalars(
            scoped(ctx, DeploymentEnvironment).where(
                DeploymentEnvironment.project_id == project_id
            )
        )
    )
    env_ids = [e.id for e in envs]
    releases = list(
        db.scalars(
            scoped(ctx, Release).where(Release.project_id == project_id)
        )
    )
    release_ids = [r.id for r in releases]

    locked_envs = [e for e in envs if e.locked_by_release_id is not None]
    live_envs = [e for e in envs if e.current_healthy_release_id is not None]
    active_releases = [r for r in releases if r.status in ACTIVE_RELEASE_STATUSES]

    blockers: list[dict[str, Any]] = []
    archive_blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if locked_envs:
        item = {
            "code": "ENVIRONMENT_LOCKED",
            "count": len(locked_envs),
            "message": "An active deployment holds an environment lock",
        }
        blockers.append(item)
        archive_blockers.append(item)
    if active_releases:
        item = {
            "code": "ACTIVE_RELEASE",
            "count": len(active_releases),
            "message": "Wait for in-progress or pending-approval releases to finish first",
        }
        blockers.append(item)
        archive_blockers.append(item)
    if live_envs:
        blockers.append(
            {
                "code": "LIVE_DEPLOYMENT_PRESENT",
                "count": len(live_envs),
                "message": "Project has deployment environments with an active healthy release; permanent deletion is blocked to prevent unmanaged live deployments",
            }
        )
        warnings.append(
            {
                "code": "LIVE_DEPLOYMENT_PRESENT",
                "count": len(live_envs),
                "message": "Existing deployed services will continue running; restore the project to manage them",
            }
        )

    foreign_refs: list[dict[str, Any]] = []
    ext_conds = []
    if env_ids:
        ext_conds.append(Release.environment_id.in_(env_ids))
    if run_ids:
        ext_conds.append(Release.pipeline_run_id.in_(run_ids))
    if release_ids:
        ext_conds.append(Release.rollback_target_release_id.in_(release_ids))
        ext_conds.append(Release.rollback_of_release_id.in_(release_ids))
    if ext_conds:
        ext_releases = len(
            list(
                db.scalars(
                    scoped(ctx, Release)
                    .with_only_columns(Release.id)
                    .where(Release.project_id != project_id, or_(*ext_conds))
                )
            )
        )
        if ext_releases:
            foreign_refs.append(
                {
                    "code": "FOREIGN_RELEASE_REFERENCE",
                    "count": ext_releases,
                    "message": "Another project's release references this project's environment, run, or release",
                }
            )
    if release_ids:
        ext_envs = len(
            list(
                db.scalars(
                    scoped(ctx, DeploymentEnvironment)
                    .with_only_columns(DeploymentEnvironment.id)
                    .where(
                        DeploymentEnvironment.project_id != project_id,
                        or_(
                            DeploymentEnvironment.locked_by_release_id.in_(release_ids),
                            DeploymentEnvironment.current_healthy_release_id.in_(
                                release_ids
                            ),
                        ),
                    )
                )
            )
        )
        if ext_envs:
            foreign_refs.append(
                {
                    "code": "FOREIGN_ENVIRONMENT_REFERENCE",
                    "count": ext_envs,
                    "message": "Another project's environment references this project's release",
                }
            )

    return {
        "env_ids": env_ids,
        "release_ids": release_ids,
        "counts": {
            "deployment_environments": len(env_ids),
            "releases": len(release_ids),
        },
        "blockers": blockers,
        "archive_blockers": archive_blockers,
        "warnings": warnings,
        "foreign_refs": foreign_refs,
    }


def purge_project(db: Session, ctx: AccessContext, project_id: str) -> dict[str, int]:
    """Delete project releases in self-FK-safe topological leaf order, then environments."""
    releases = list(
        db.scalars(
            scoped(ctx, Release)
            .where(Release.project_id == project_id)
            .with_for_update()
        )
    )
    remaining = {r.id: r for r in releases}
    releases_deleted = 0
    while remaining:
        referenced: set[str] = set()
        for r in remaining.values():
            if r.rollback_target_release_id in remaining:
                referenced.add(r.rollback_target_release_id)
            if r.rollback_of_release_id in remaining:
                referenced.add(r.rollback_of_release_id)
        leaves = [rid for rid in remaining if rid not in referenced]
        if not leaves:
            leaves = list(remaining)
        releases_deleted += exec_rowcount(
            db,
            delete(Release).where(
                Release.workspace_id == ctx.workspace_id,
                Release.id.in_(leaves),
            ),
        )
        db.flush()
        for rid in leaves:
            remaining.pop(rid, None)

    envs_deleted = exec_rowcount(
        db,
        delete(DeploymentEnvironment).where(
            DeploymentEnvironment.workspace_id == ctx.workspace_id,
            DeploymentEnvironment.project_id == project_id,
        ),
    )
    db.flush()
    return {
        "releases": releases_deleted,
        "deployment_environments": envs_deleted,
    }
