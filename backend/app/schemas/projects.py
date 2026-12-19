from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, computed_field, model_validator

from app.schemas.governance import Endpoint, Input, Resource

Provider = Literal["github", "gitee", "local"]
SourceKind = Literal["LOCAL_ONLY", "GIT_BOUND"]
ProjectStatus = Literal["ACTIVE", "ARCHIVED"]
Name = Annotated[str, Field(min_length=1, max_length=160)]
Version = Annotated[int, Field(strict=True, ge=1)]


def _branch_name(name: str) -> str:
    if (
        name.startswith("-")
        or name == "@"
        or name.endswith(".")
        or ".." in name
        or "@{" in name
        or any(
            ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in name
        )
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in name.split("/")
        )
    ):
        raise ValueError("Invalid Git branch")
    return name


BranchName = Annotated[
    str, Field(min_length=1, max_length=255), AfterValidator(_branch_name)
]


class ProjectCreate(Input):
    slug: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: Name
    provider: Provider | None = None
    repository_url: Endpoint | None = None
    default_branch: BranchName | None = None
    credential_id: UUID | None = None

    @model_validator(mode="after")
    def validate_git_binding(self):
        binding = (self.provider, self.repository_url, self.default_branch)
        if any(value is None for value in binding):
            if any(value is not None for value in binding):
                raise ValueError(
                    "Provider, repository URL and default branch must be supplied together"
                )
            if self.credential_id is not None:
                raise ValueError("LOCAL_ONLY projects cannot have a Git credential")
        return self


class ProjectAttachGit(Input):
    version_no: Version
    provider: Provider
    repository_url: Endpoint
    default_branch: BranchName
    credential_id: UUID | None = None


class ProjectPatch(Input):
    version_no: Version
    name: Name | None = None
    status: ProjectStatus | None = None
    default_branch: BranchName | None = None
    credential_id: UUID | None = None
    webhook_credential_id: UUID | None = None
    webhook_branch_filter: BranchName | None = None
    webhook_blueprint_id: UUID | None = None
    auto_deploy_environment_id: UUID | None = None
    baseline_eval_run_id: UUID | None = None

    @model_validator(mode="after")
    def require_values(self):
        for field in self.model_fields_set.intersection(
            {"name", "status", "default_branch"}
        ):
            if getattr(self, field) is None:
                raise ValueError("Project fields cannot be cleared")
        return self


class ProjectView(Resource):
    workspace_id: str
    slug: str
    name: str
    status: str
    provider: str | None
    repository_url: str | None
    default_branch: str | None
    credential_id: str | None
    webhook_credential_id: str | None = None
    webhook_branch_filter: str | None = None
    webhook_blueprint_id: str | None = None
    auto_deploy_environment_id: str | None = None
    baseline_eval_run_id: str | None
    stack_profile_json: dict | None
    stack_overrides_json: dict
    version_no: int

    @computed_field
    def source_kind(self) -> SourceKind:
        return "GIT_BOUND" if self.provider is not None else "LOCAL_ONLY"


class ConnectionCheck(Input):
    pass


class ConnectionView(BaseModel):
    reachable: Literal[True] = True
    checked_at: datetime


class BranchView(BaseModel):
    name: str
    head_sha: str


class CommitView(BaseModel):
    sha: str
    subject: str
    committed_at: datetime


class DetectStack(Input):
    version_no: Version
    branch: BranchName | None = None


class StackOverrides(Input):
    languages: list[str] | None = None
    frameworks: list[str] | None = None
    package_managers: list[str] | None = None
    test_runners: list[str] | None = None
    container_manifests: list[str] | None = None
    compose_files: list[str] | None = None
    compose_services: list[str] | None = None
    container_port: Annotated[int, Field(strict=True, ge=1, le=65535)] | None = None
    entry_service: Annotated[str, Field(min_length=1, max_length=120)] | None = None

    @model_validator(mode="after")
    def require_arrays(self):
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Overrides cannot be null")
        return self


class ReplaceStackOverrides(Input):
    version_no: Version
    overrides: StackOverrides


class StackValues(BaseModel):
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    test_runners: list[str] = Field(default_factory=list)
    container_manifests: list[str] = Field(default_factory=list)
    compose_files: list[str] = Field(default_factory=list)
    compose_services: list[str] = Field(default_factory=list)
    detected_port: int = 8080
    container_port: int = 8080
    entry_service: str | None = None


class Evidence(BaseModel):
    field: str
    value: str
    path: str


class DetectedStack(StackValues):
    evidence: list[Evidence]
    truncated: bool


class StackProfileView(BaseModel):
    commit_sha: str | None
    detected: DetectedStack | None
    overrides: dict[str, list[str] | int | str]
    effective: StackValues
    version_no: int


class ProjectDeletionBlocker(BaseModel):
    code: str
    count: int = 1
    message: str


class ProjectDeletionPreviewView(BaseModel):
    project_id: str
    project_name: str
    project_slug: str
    project_status: str
    version_no: int
    can_delete: bool
    has_business_history: bool
    confirmation_mode: Literal["NORMAL", "PROJECT_NAME"]
    impact_digest: str
    counts: dict[str, int] = Field(default_factory=dict)
    preserved_shared_resources: list[str] = Field(default_factory=list)
    blockers: list[ProjectDeletionBlocker] = Field(default_factory=list)
    warnings: list[ProjectDeletionBlocker] = Field(default_factory=list)


class ProjectDeleteRequest(Input):
    version_no: Version
    confirmed: bool = True
    confirm_project_name: str | None = Field(default=None, max_length=160)
    impact_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ArtifactCleanupSummary(BaseModel):
    cleaned: int = 0
    shared_preserved: int = 0
    already_missing: int = 0
    failed: int = 0
    deferred: int = 0


class ProjectDeletionResultView(BaseModel):
    deleted: Literal[True] = True
    project_id: str
    project_slug: str
    project_name: str
    has_business_history: bool
    deleted_counts: dict[str, int] = Field(default_factory=dict)
    artifact_cleanup: ArtifactCleanupSummary = Field(
        default_factory=ArtifactCleanupSummary
    )
