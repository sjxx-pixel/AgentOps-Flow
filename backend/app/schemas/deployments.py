from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator
import re

from app.adapters.deploy.compose import IMAGE, DIGEST
from app.adapters.deploy.compose_guard import (
    normalize_bind_prefixes,
    validate_compose_profile,
    validate_compose_relpath,
    validate_env_vars,
    validate_image_override_ref,
    validate_probe_path,
    validate_remote_dir,
    validate_service_name,
    validate_ssh_target,
)
from app.domains.deployments.persistence_policy import (
    PersistencePolicy,
    normalize_persistence_policy,
)
from app.schemas.governance import Input, Resource
from app.schemas.projects import Version

DeployMode = Literal["MANAGED_IMAGE", "REPO_COMPOSE"]
TargetType = Literal["LOCAL_COMPOSE", "REMOTE_SSH_COMPOSE"]
ProbeMode = Literal["HTTP", "TCP"]
ProtectionLevel = Literal["STANDARD", "PROTECTED"]
EvidenceTrustLevel = Literal["UNVERIFIED", "SELF_REPORTED", "OBSERVED", "ATTESTED"]
EnvVarsMode = Literal["MERGE", "REPLACE"]
PortNum = Annotated[int, Field(strict=True, ge=1, le=65535)]


class ComposeDeploymentOptions(Input):
    selected_services: list[str] = Field(default_factory=list, max_length=64)
    compose_profiles: list[str] = Field(default_factory=list, max_length=16)
    image_overrides: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_options(self) -> "ComposeDeploymentOptions":
        dedup_services: list[str] = []
        for raw_svc in self.selected_services:
            svc = validate_service_name(raw_svc)
            if svc not in dedup_services:
                dedup_services.append(svc)
        self.selected_services = dedup_services

        dedup_profiles: list[str] = []
        for raw_prof in self.compose_profiles:
            prof = validate_compose_profile(raw_prof)
            if prof not in dedup_profiles:
                dedup_profiles.append(prof)
        self.compose_profiles = dedup_profiles

        if len(self.image_overrides) > 32:
            raise ValueError("Too many image_overrides (max 32)")
        cleaned_overrides: dict[str, str] = {}
        for raw_key, raw_val in self.image_overrides.items():
            key = validate_service_name(raw_key)
            if key in cleaned_overrides:
                raise ValueError(f"Duplicate service '{key}' in image_overrides")
            cleaned_overrides[key] = validate_image_override_ref(raw_val)
        self.image_overrides = dict(sorted(cleaned_overrides.items()))
        return self


def normalize_compose_options(
    raw: ComposeDeploymentOptions | dict[str, Any] | None,
    *,
    deploy_mode: str,
    entry_service: str | None,
    protection_level: str,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    opts = (
        raw
        if isinstance(raw, ComposeDeploymentOptions)
        else ComposeDeploymentOptions.model_validate(raw)
    )
    if deploy_mode == "REPO_COMPOSE" and opts.selected_services:
        if not entry_service or entry_service not in opts.selected_services:
            raise ValueError(
                f"selected_services must include entry_service '{entry_service}' in REPO_COMPOSE mode"
            )
    if protection_level == "PROTECTED":
        for img_ref in opts.image_overrides.values():
            validate_image_override_ref(img_ref, require_digest=True)
    return {
        "selected_services": list(opts.selected_services),
        "compose_profiles": list(opts.compose_profiles),
        "image_overrides": dict(sorted(opts.image_overrides.items())),
    }


class EnvironmentCreate(Input):
    name: str = Field(min_length=1, max_length=80)
    require_manual_approval: bool
    protection_level: ProtectionLevel | None = None
    minimum_evidence_trust: EvidenceTrustLevel = "UNVERIFIED"
    require_evaluation: bool = False
    allow_skipped_gate: bool | None = None
    deploy_mode: DeployMode = "MANAGED_IMAGE"
    target_type: TargetType = "LOCAL_COMPOSE"
    compose_file: str = Field(default="docker-compose.yml", min_length=1, max_length=255)
    entry_service: str | None = Field(default=None, max_length=120)
    container_port: PortNum = 8080
    probe_mode: ProbeMode = "HTTP"
    health_path: str = Field(default="/health", min_length=1, max_length=255)
    ready_path: str | None = Field(default=None, max_length=255)
    env_vars: dict[str, str] | None = None
    allowed_bind_prefixes: list[str] = Field(default_factory=list)
    ssh_host: str | None = Field(default=None, max_length=255)
    ssh_port: PortNum = 22
    ssh_user: str | None = Field(default=None, max_length=120)
    ssh_credential_id: UUID | None = None
    ssh_known_hosts: str | None = None
    remote_deploy_dir: str | None = Field(default=None, max_length=512)
    persistence_policy: PersistencePolicy | None = None
    compose_options: ComposeDeploymentOptions | None = None

    def _apply_protection_defaults(self) -> None:
        is_prod = self.name.strip().lower() in {"prod", "production"}
        if is_prod:
            self.require_manual_approval = True
            self.protection_level = "PROTECTED"
        elif self.protection_level is None:
            self.protection_level = (
                "PROTECTED" if self.require_manual_approval else "STANDARD"
            )
        if self.allow_skipped_gate is None:
            self.allow_skipped_gate = (
                False
                if (self.protection_level == "PROTECTED" or self.require_evaluation)
                else True
            )
        if self.require_evaluation and self.allow_skipped_gate:
            raise ValueError(
                "require_evaluation cannot be combined with allow_skipped_gate"
            )

    @model_validator(mode="after")
    def validate_config(self):
        ready_explicit = "ready_path" in self.model_fields_set
        self.compose_file = validate_compose_relpath(self.compose_file)
        hp = validate_probe_path(self.health_path)
        if not hp:
            raise ValueError("health_path is required")
        self.health_path = hp
        if ready_explicit:
            self.ready_path = validate_probe_path(self.ready_path)
        elif self.deploy_mode == "MANAGED_IMAGE" and self.probe_mode == "HTTP":
            self.ready_path = "/ready"
        else:
            self.ready_path = None
        if self.entry_service is not None and self.entry_service.strip():
            self.entry_service = validate_service_name(self.entry_service)
        else:
            self.entry_service = None
        if self.deploy_mode == "REPO_COMPOSE" and not self.entry_service:
            raise ValueError("entry_service is required in REPO_COMPOSE mode")
        self.allowed_bind_prefixes = normalize_bind_prefixes(self.allowed_bind_prefixes)
        if self.env_vars is not None:
            self.env_vars = validate_env_vars(self.env_vars)
        if self.remote_deploy_dir is not None and self.remote_deploy_dir.strip():
            self.remote_deploy_dir = validate_remote_dir(self.remote_deploy_dir)
        else:
            self.remote_deploy_dir = None
        if self.target_type == "REMOTE_SSH_COMPOSE":
            if (
                not self.ssh_host
                or not self.ssh_user
                or not self.ssh_credential_id
                or not self.ssh_known_hosts
            ):
                raise ValueError(
                    "ssh_host, ssh_user, ssh_credential_id, and ssh_known_hosts are required for REMOTE_SSH_COMPOSE"
                )
            h, u, kh = validate_ssh_target(
                self.ssh_host, self.ssh_user, self.ssh_known_hosts
            )
            self.ssh_host, self.ssh_user, self.ssh_known_hosts = h, u, kh
        self._apply_protection_defaults()
        if self.persistence_policy is not None:
            normalize_persistence_policy(
                self.persistence_policy, self.allowed_bind_prefixes
            )
        normalize_compose_options(
            self.compose_options,
            deploy_mode=self.deploy_mode,
            entry_service=self.entry_service,
            protection_level=self.protection_level or "STANDARD",
        )
        return self


class EnvironmentPatch(Input):
    version_no: Version
    require_manual_approval: bool | None = None
    protection_level: ProtectionLevel | None = None
    minimum_evidence_trust: EvidenceTrustLevel | None = None
    require_evaluation: bool | None = None
    allow_skipped_gate: bool | None = None
    deploy_mode: DeployMode | None = None
    target_type: TargetType | None = None
    compose_file: str | None = Field(default=None, max_length=255)
    entry_service: str | None = Field(default=None, max_length=120)
    container_port: PortNum | None = None
    probe_mode: ProbeMode | None = None
    health_path: str | None = Field(default=None, max_length=255)
    ready_path: str | None = Field(default=None, max_length=255)
    env_vars: dict[str, str] | None = None
    env_vars_mode: EnvVarsMode = "MERGE"
    remove_env_keys: list[str] | None = None
    allowed_bind_prefixes: list[str] | None = None
    ssh_host: str | None = Field(default=None, max_length=255)
    ssh_port: PortNum | None = None
    ssh_user: str | None = Field(default=None, max_length=120)
    ssh_credential_id: UUID | None = None
    ssh_known_hosts: str | None = None
    remote_deploy_dir: str | None = Field(default=None, max_length=512)
    persistence_policy: PersistencePolicy | None = None
    compose_options: ComposeDeploymentOptions | None = None


class ReleaseCreate(Input):
    environment_id: UUID
    pipeline_run_id: UUID
    image_tag: str | None = Field(default=None, max_length=255)
    image_digest: str | None = Field(default=None, pattern=rf"^{DIGEST}$")

    @field_validator("image_tag")
    @classmethod
    def valid_reference(cls, value):
        if value is not None and not re.fullmatch(IMAGE, value):
            raise ValueError("Invalid image tag")
        return value


class Approval(Input):
    version_no: Version


class ReleaseCancel(Input):
    version_no: Version
    reason: str | None = Field(default=None, max_length=256)


class RollbackRequest(Input):
    confirm_schema_compatibility: bool = False
    reason: str | None = Field(default=None, max_length=256)


class ReleaseRecover(Input):
    version_no: Version
    reason: str = Field(min_length=3, max_length=256)
    confirm_quiescent: bool = False


class EnvironmentDecommission(Input):
    version_no: Version
    reason: str = Field(min_length=3, max_length=256)
    confirm_external_stopped: bool = False


class EnvironmentView(Resource):
    workspace_id: str
    project_id: str
    name: str
    deploy_mode: str = "MANAGED_IMAGE"
    target_type: str = "LOCAL_COMPOSE"
    compose_file: str = "docker-compose.yml"
    entry_service: str | None = None
    container_port: int = 8080
    probe_mode: str = "HTTP"
    health_path: str = "/health"
    ready_path: str | None = None
    env_credential_id: str | None = None
    env_keys: list[str] = Field(default_factory=list)
    allowed_bind_prefixes_json: list[str] = Field(default_factory=list)
    ssh_host: str | None = None
    ssh_port: int = 22
    ssh_user: str | None = None
    ssh_credential_id: str | None = None
    remote_deploy_dir: str | None = None
    require_manual_approval: bool
    protection_level: ProtectionLevel = "STANDARD"
    minimum_evidence_trust: EvidenceTrustLevel = "UNVERIFIED"
    require_evaluation: bool = False
    allow_skipped_gate: bool = True
    persistence_policy_json: dict | None = None
    compose_options: ComposeDeploymentOptions | None = None
    compose_project_name: str
    locked_by_release_id: str | None
    locked_by_bootstrap_job_id: str | None = None
    locked_until: datetime | None
    current_healthy_release_id: str | None
    version_no: int


_PUBLIC_HEALTH_KEYS = frozenset(
    {
        "smoke",
        "health",
        "recovery",
        "rollback_release_id",
        "schema_compatibility_warning",
        "migration",
    }
)


class ReleaseView(Resource):
    workspace_id: str
    project_id: str
    environment_id: str
    pipeline_run_id: str
    commit_sha: str
    image_tag: str
    image_digest: str
    is_rollback: bool
    rollback_target_release_id: str | None
    rollback_of_release_id: str | None
    status: str
    health_check_json: dict | None
    migration_command_sha256: str | None = None
    migration_result_json: dict | None = None
    approved_by: str | None
    started_at: datetime | None
    finished_at: datetime | None
    version_no: int

    @field_validator("health_check_json", mode="before")
    @classmethod
    def _filter_public_health(cls, value: object) -> dict | None:
        if not isinstance(value, dict):
            return None
        filtered = {k: v for k, v in value.items() if k in _PUBLIC_HEALTH_KEYS}
        return filtered or None


DataBootstrapSourceKind = Literal["HOST_PATH", "DIRECT_UPLOAD"]
DataBootstrapPayloadKind = Literal["SQLITE_DB", "DIRECTORY_ARCHIVE", "SQL_DUMP"]
DataBootstrapMode = Literal["IF_EMPTY", "BACKUP_AND_REPLACE"]


class DataBootstrapCreate(Input):
    source_kind: DataBootstrapSourceKind = "HOST_PATH"
    payload_kind: DataBootstrapPayloadKind = "SQLITE_DB"
    mode: DataBootstrapMode = "IF_EMPTY"
    target_service: str = Field(min_length=1, max_length=120)
    target_path: str = Field(min_length=1, max_length=512)
    source_relative_path: str | None = Field(default=None, max_length=512)
    binding_id: UUID | None = None
    confirm_environment_name: str | None = Field(default=None, max_length=80)
    reason: str | None = Field(default=None, max_length=256)


class DataBootstrapView(Resource):
    workspace_id: str
    project_id: str
    environment_id: str
    source_kind: str
    payload_kind: str
    mode: str
    target_service: str
    target_path: str
    source_relative_path: str | None = None
    host_command_id: str | None = None
    payload_sha256: str | None = None
    payload_bytes: int = 0
    backup_ref: str | None = None
    status: str
    result_json: dict | None = None
    initiated_by: str | None = None
    reason: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    version_no: int
