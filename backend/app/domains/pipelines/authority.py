"""Pipeline Blueprint execution authority verification (v1.4-A)."""

from dataclasses import dataclass

from app.adapters.git import ProjectGitProvider
from app.adapters.protocols import RepoRef
from app.core.context import AccessContext
from app.core.errors import ServiceError
from app.models import PipelineBlueprint


@dataclass(frozen=True)
class AuthorityInput:
    mode: str
    pinned_commit_sha: str | None
    rendered_jenkinsfile: str


def authority_input_for(blueprint: PipelineBlueprint) -> AuthorityInput:
    return AuthorityInput(
        mode=blueprint.existing_jenkinsfile_mode,
        pinned_commit_sha=(blueprint.stage_config_json or {}).get("commit_sha"),
        rendered_jenkinsfile=blueprint.rendered_jenkinsfile,
    )


def validate_execution_authority(
    git: ProjectGitProvider | None,
    ctx: AccessContext,
    repo: RepoRef,
    blueprint: AuthorityInput | PipelineBlueprint,
    commit_sha: str,
    *,
    allow_existing: bool = True,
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
    if git is None:
        raise ServiceError(
            409,
            "UNTRUSTED_EXECUTION_AUTHORITY",
            "Repository Jenkinsfile verification requires Git inspection",
        )
    if commit_sha != spec.pinned_commit_sha:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Repository Jenkinsfile differs from the pinned revision",
        )
    inspected = git.inspect_jenkinsfile(ctx, repo, commit_sha, read=True)
    if inspected.content != spec.rendered_jenkinsfile.encode():
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Repository Jenkinsfile differs from the pinned revision",
        )
