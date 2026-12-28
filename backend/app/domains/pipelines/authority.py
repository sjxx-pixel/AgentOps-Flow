"""Pipeline Blueprint execution authority verification (v1.4-A)."""

from dataclasses import dataclass
from typing import Any

from app.adapters.git import ProjectGitProvider
from app.adapters.protocols import ArtifactRef, RepoRef
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.domains.projects import read_snapshot_jenkinsfile
from app.models import PipelineBlueprint


@dataclass(frozen=True)
class AuthorityInput:
    mode: str
    pinned_commit_sha: str | None
    rendered_jenkinsfile: str
    pinned_source_snapshot_id: str | None = None


def authority_input_for(blueprint: PipelineBlueprint) -> AuthorityInput:
    cfg = blueprint.stage_config_json or {}
    return AuthorityInput(
        mode=blueprint.existing_jenkinsfile_mode,
        pinned_commit_sha=cfg.get("commit_sha"),
        rendered_jenkinsfile=blueprint.rendered_jenkinsfile,
        pinned_source_snapshot_id=cfg.get("source_snapshot_id"),
    )


def validate_execution_authority(
    git: ProjectGitProvider | None,
    ctx: AccessContext,
    repo: RepoRef | None,
    blueprint: AuthorityInput | PipelineBlueprint,
    commit_sha: str,
    *,
    allow_existing: bool = True,
    source_snapshot_id: str | None = None,
    snapshot_artifact_ref: ArtifactRef | None = None,
    artifact_store: Any = None,
) -> None:
    """Verify blueprint revision authority without holding or reopening a DB transaction."""
    spec = blueprint if isinstance(blueprint, AuthorityInput) else authority_input_for(blueprint)
    if spec.mode != "EXISTING":
        return
    if not allow_existing:
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Repository Jenkinsfile blueprints cannot authorize protected delivery",
        )
    if commit_sha != spec.pinned_commit_sha:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Repository Jenkinsfile differs from the pinned revision",
        )
    if source_snapshot_id is not None:
        if spec.pinned_source_snapshot_id != source_snapshot_id:
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "Snapshot Jenkinsfile differs from the pinned source snapshot",
            )
        if artifact_store is None or snapshot_artifact_ref is None:
            raise ServiceError(
                409,
                "UNTRUSTED_EXECUTION_AUTHORITY",
                "Snapshot Jenkinsfile verification requires artifact inspection",
            )
        inspected = read_snapshot_jenkinsfile(
            artifact_store, ctx, snapshot_artifact_ref, read=True
        )
        if inspected.content != spec.rendered_jenkinsfile.encode():
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "Repository Jenkinsfile differs from the pinned revision",
            )
        return
    if spec.pinned_source_snapshot_id is not None:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Blueprint is pinned to a source snapshot and cannot run against a Git commit",
        )
    if git is None or repo is None:
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Repository Jenkinsfile verification requires Git inspection",
        )
    inspected = git.inspect_jenkinsfile(ctx, repo, commit_sha, read=True)
    if inspected.content != spec.rendered_jenkinsfile.encode():
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Repository Jenkinsfile differs from the pinned revision",
        )
