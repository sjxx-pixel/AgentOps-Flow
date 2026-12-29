from datetime import datetime
import ipaddress
import re
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from app.schemas.governance import Input, Resource
from app.schemas.projects import Name, ProjectCreate, Version

OS = Literal["WINDOWS", "WSL2", "LINUX", "MACOS", "UNKNOWN"]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Code = Annotated[str, Field(pattern=r"^[A-Z0-9_]{1,80}$")]


class VersionedResource(Resource):
    workspace_id: str
    version_no: int


class PairingTokenCreate(Input):
    name: Name
    os_family: OS = "UNKNOWN"


class PairingTokenView(BaseModel):
    host_id: str
    name: str
    pairing_token: str = Field(repr=False)
    expires_at: datetime
    version_no: int


class HostView(VersionedResource):
    name: str
    os_family: OS
    host_fingerprint: str | None
    device_key_id: str | None
    status: str
    last_seen_at: datetime | None


class HostRevoke(Input):
    version_no: Version


class AuthorizedRootCreate(Input):
    opaque_root_key: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    display_label: Name


class AuthorizedRootView(VersionedResource):
    host_id: str
    opaque_root_key: str
    display_label: str
    revoked_at: datetime | None
    discovery_curation_json: dict | None = None


class AuthorizedRootCurationUpdate(Input):
    version_no: Version
    excluded_paths: list[str] = Field(default_factory=list, max_length=256)
    pinned_roots: list[str] = Field(default_factory=list, max_length=256)
    merged_groups: dict[str, list[str]] = Field(default_factory=dict)


class AuthorizedRootRevoke(Input):
    version_no: Version


class DiscoverRootRequest(Input):
    max_depth: int = Field(default=4, ge=1, le=6)
    relative_path: str = Field(default=".", max_length=512)
    mode: Literal["projects", "browse", "inspect", "legacy"] = "projects"


class HostCommandView(VersionedResource):
    host_id: str
    command_type: str
    target_type: str
    target_id: str
    client_run_token: str
    payload_json: dict
    status: str
    expires_at: datetime
    claimed_at: datetime | None
    finished_at: datetime | None
    result_json: dict | None
    error_code: str | None


class LocalProjectBindingCreate(Input):
    host_id: UUID
    authorized_root_id: UUID
    relative_path: str
    project_id: UUID | None = None
    slug: str | None = None
    name: Name | None = None
    discovery_digest: Digest | None = None
    discovery_command_id: UUID | None = None
    local_stack_evidence_json: dict | None = None

    @model_validator(mode="after")
    def project_identity(self) -> Self:
        if self.project_id is None:
            ProjectCreate.model_validate({"slug": self.slug, "name": self.name})
        elif self.slug is not None or self.name is not None:
            raise ValueError("Choose one project identity")
        return self


_COMPOSE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.ya?ml$", re.IGNORECASE)
_COMPOSE_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _clean_compose_filename(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned or not _COMPOSE_FILENAME_RE.fullmatch(cleaned):
        raise ValueError("compose_file must be a safe Compose YAML filename in the project root")
    return cleaned


def _clean_compose_services(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    if len(values) > 32:
        raise ValueError("At most 32 Compose services may be selected")
    out: list[str] = []
    for raw in values:
        cleaned = str(raw).strip()
        if not _COMPOSE_SERVICE_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid Compose service name '{raw}'")
        if cleaned not in out:
            out.append(cleaned)
    return out


class ComposeDepsConfig(BaseModel):
    auto_start: bool = True
    compose_file: str | None = None
    selected_services: list[str] | None = None

    @field_validator("compose_file")
    @classmethod
    def _validate_file(cls, value: str | None) -> str | None:
        return _clean_compose_filename(value)

    @field_validator("selected_services")
    @classmethod
    def _validate_services(cls, value: list[str] | None) -> list[str] | None:
        return _clean_compose_services(value)


class LocalBindingComposeDepsConfigUpdate(Input):
    version_no: Version
    auto_start: bool = True
    compose_file: str | None = None
    selected_services: list[str] | None = None

    @field_validator("compose_file")
    @classmethod
    def _validate_file(cls, value: str | None) -> str | None:
        return _clean_compose_filename(value)

    @field_validator("selected_services")
    @classmethod
    def _validate_services(cls, value: list[str] | None) -> list[str] | None:
        return _clean_compose_services(value)


class ComposeDepsInspectInput(Input):
    compose_file: str | None = None
    selected_services: list[str] | None = None

    @field_validator("compose_file")
    @classmethod
    def _validate_file(cls, value: str | None) -> str | None:
        return _clean_compose_filename(value)

    @field_validator("selected_services")
    @classmethod
    def _validate_services(cls, value: list[str] | None) -> list[str] | None:
        return _clean_compose_services(value)


class ComposeDepsActionInput(Input):
    compose_file: str | None = None
    services: list[str] | None = None

    @field_validator("compose_file")
    @classmethod
    def _validate_file(cls, value: str | None) -> str | None:
        return _clean_compose_filename(value)

    @field_validator("services")
    @classmethod
    def _validate_services(cls, value: list[str] | None) -> list[str] | None:
        return _clean_compose_services(value)


class LocalProjectBindingView(VersionedResource):
    host_id: str
    authorized_root_id: str
    relative_path: str
    project_id: str
    project_name: str | None = None
    project_status: str | None = None
    discovery_digest: str | None
    local_stack_evidence_json: dict | None
    compose_deps_config_json: ComposeDepsConfig | None = None


class LocalBindingEvidenceUpdate(Input):
    version_no: Version
    discovery_digest: Digest | None = None
    local_stack_evidence_json: dict


class HealthProbeSpec(Input):
    kind: Literal["HTTP", "TCP"]
    path: str | None = Field(default="/health", max_length=2048)
    interval_seconds: int = Field(default=5, ge=2, le=60)
    timeout_seconds: int = Field(default=2, ge=1, le=5)

    @model_validator(mode="after")
    def local_path(self) -> Self:
        path = self.path or ""
        if self.kind == "HTTP" and (
            not path.startswith("/")
            or path.startswith("//")
            or "://" in path
            or "\\" in path
            or any(not 33 <= ord(c) <= 126 for c in path)
        ):
            raise ValueError("Expected a local HTTP path")
        return self


class DevelopmentServiceCreate(Input):
    name: str = Field(min_length=1, max_length=120)
    service_kind: Literal[
        "FRONTEND", "BACKEND", "WORKER", "AGENT", "FULLSTACK", "OTHER"
    ]
    relative_root: str
    launch_profile_json: dict
    health_probe_json: HealthProbeSpec | None = None


class DevelopmentServiceConfirm(Input):
    version_no: Version
    launch_profile_json: dict | None = None
    health_probe_json: HealthProbeSpec | None = None


class DevelopmentServiceUpdate(Input):
    version_no: Version
    name: str | None = Field(default=None, min_length=1, max_length=120)
    service_kind: (
        Literal["FRONTEND", "BACKEND", "WORKER", "AGENT", "FULLSTACK", "OTHER"] | None
    ) = None
    relative_root: str | None = None
    launch_profile_json: dict | None = None
    health_probe_json: HealthProbeSpec | None = None


class DevelopmentServiceView(VersionedResource):
    binding_id: str
    name: str
    service_kind: str
    relative_root: str
    launch_profile_json: dict
    health_probe_json: HealthProbeSpec | None
    confirmed_by: str | None
    confirmed_at: datetime | None


class BatchProjectRegisterItem(Input):
    relative_path: str
    project_id: UUID | None = None
    slug: str | None = None
    name: Name | None = None
    discovery_digest: Digest | None = None
    discovery_command_id: UUID | None = None
    local_stack_evidence_json: dict | None = None
    services: list[DevelopmentServiceCreate] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def project_identity(self) -> Self:
        if self.project_id is None:
            ProjectCreate.model_validate({"slug": self.slug, "name": self.name})
        elif self.slug is not None or self.name is not None:
            raise ValueError("Choose one project identity")
        return self


class BatchProjectRegisterRequest(Input):
    host_id: UUID
    authorized_root_id: UUID
    discovery_command_id: UUID | None = None
    items: list[BatchProjectRegisterItem] = Field(min_length=1, max_length=32)


class DirectoryConflictItem(BaseModel):
    binding_id: str
    project_id: str
    project_name: str
    project_status: str
    authorized_root_id: str
    relative_path: str
    relation: Literal["EXACT", "INSIDE_BOUND_PARENT", "CONTAINS_BOUND_CHILD"]


class DirectoryConflictCheckRequest(Input):
    relative_paths: list[str] = Field(min_length=1, max_length=256)
    discovery_command_id: UUID | None = None


class DirectoryPathStatusView(BaseModel):
    relative_path: str
    status: Literal[
        "UNBOUND",
        "BOUND_ACTIVE",
        "BOUND_ARCHIVED",
        "CONTAINS_BOUND_CHILD",
        "INSIDE_BOUND_PARENT",
    ]
    conflicts: list[DirectoryConflictItem] = Field(default_factory=list)


class DirectoryConflictCheckResponse(BaseModel):
    statuses: dict[str, DirectoryPathStatusView] = Field(default_factory=dict)


class BatchProjectRegisterResult(BaseModel):
    project_id: str
    binding: LocalProjectBindingView
    services: list[DevelopmentServiceView] = Field(default_factory=list)


class BatchProjectRegisterResponse(BaseModel):
    registered: list[BatchProjectRegisterResult] = Field(default_factory=list)


StrictPort = Annotated[int, Field(strict=True, ge=1, le=65535)]


def _validate_ip_literal(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 64 or "%" in cleaned or "/" in cleaned:
        raise ValueError("Expected a valid IPv4 or IPv6 bind address")
    addr = ipaddress.ip_address(cleaned)
    if addr.is_multicast:
        raise ValueError("Multicast bind addresses are not allowed")
    return str(addr)


class RuntimeActionInput(Input):
    bind_address: str | None = None
    override_port: StrictPort | None = None

    @model_validator(mode="after")
    def validate_address(self) -> Self:
        if self.bind_address is not None:
            self.bind_address = _validate_ip_literal(self.bind_address)
        return self


class ForceReleaseRuntimeInput(Input):
    version_no: Version
    reason: str = Field(
        default="Operator forced release of UNKNOWN runtime",
        min_length=3,
        max_length=256,
    )

    @model_validator(mode="after")
    def _clean_reason(self) -> Self:
        cleaned = self.reason.strip()
        if len(cleaned) < 3:
            raise ValueError("Reason must contain at least 3 non-whitespace characters")
        self.reason = cleaned
        return self


class CheckPortsInput(Input):
    bind_address: str = "127.0.0.1"
    extra_ports: list[StrictPort] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def validate_address(self) -> Self:
        self.bind_address = _validate_ip_literal(self.bind_address)
        return self


class PortOverrideCapabilityView(BaseModel):
    mode: Literal["CLI_FLAG", "ENV_PORT", "UNSUPPORTED"]
    supported: bool
    reason_code: str
    downstream_impact_hint: bool = False


class LeaseView(Resource):
    bind_address: str
    port: int
    protocol: str
    leased_until: datetime


class DevelopmentRuntimeView(VersionedResource):
    service_id: str
    host_id: str
    client_run_token: str
    status: str
    health_status: str
    os_pid: int | None
    process_started_at: datetime | None
    os_group_id: str | None
    started_at: datetime | None
    finished_at: datetime | None
    failure_reason: str | None
    configured_port: int | None = None
    target_port: int | None = None
    observed_port: int | None = None
    is_temporary_port: bool = False
    port_lease: LeaseView | None = None


class CompanionPairRequest(Input):
    pairing_token: str = Field(min_length=1, max_length=128, repr=False)
    host_fingerprint: Digest
    os_family: OS


class CompanionPairResponse(BaseModel):
    host_id: str
    workspace_id: str
    device_key_id: str
    device_secret: str = Field(repr=False)
    poll_interval_seconds: float = 1.0


class CompanionRuntimeObservationInput(Input):
    runtime_id: UUID
    client_run_token: UUID
    status: Literal[
        "STARTING", "RUNNING", "STOPPING", "EXITED", "STOPPED", "UNKNOWN", "FAILED"
    ]
    health_status: Literal["UNKNOWN", "HEALTHY", "UNHEALTHY"]
    os_pid: int | None = Field(default=None, ge=1, le=2147483647)
    process_started_at: AwareDatetime | None = None
    os_group_id: str | None = Field(default=None, min_length=1, max_length=128)
    failure_reason: Code | None = None
    observed_port: StrictPort | None = None

    @model_validator(mode="after")
    def complete_identity(self) -> Self:
        parts = (self.os_pid, self.process_started_at, self.os_group_id)
        if None in parts and (any(parts) or self.status == "RUNNING"):
            raise ValueError("Incomplete process identity")
        return self


class CompanionPollRequest(Input):
    observations: list[CompanionRuntimeObservationInput] = Field(
        default_factory=list, max_length=256
    )


class CompanionPollResponse(BaseModel):
    server_time: datetime
    host_status: str
    commands: list[HostCommandView]


class CompanionCommandResultRequest(Input):
    status: Literal["SUCCEEDED", "FAILED"]
    result_json: dict | None = None
    error_code: Code | None = None
    observation: CompanionRuntimeObservationInput | None = None


class CompanionActiveRuntimeView(BaseModel):
    runtime_id: str
    service_id: str
    client_run_token: str
    status: str
    os_pid: int | None
    process_started_at: datetime | None
    os_group_id: str | None
    bind_address: str
    port: int
    configured_port: int | None = None
    observed_port: int | None = None
    health_probe_json: HealthProbeSpec | None


class LocalServiceStatusView(BaseModel):
    service: DevelopmentServiceView
    latest_runtime: DevelopmentRuntimeView | None = None
    port_override: PortOverrideCapabilityView | None = None


class LocalBindingRuntimeView(BaseModel):
    binding: LocalProjectBindingView
    host_name: str
    host_status: str
    host_os_family: OS
    root_display_label: str
    root_revoked_at: datetime | None = None
    services: list[LocalServiceStatusView] = Field(default_factory=list)


class ProjectLocalSummaryView(BaseModel):
    project_id: str
    host_name: str | None = None
    host_status: str | None = None
    total_services: int = 0
    confirmed_services: int = 0
    running_services: int = 0
    healthy_services: int = 0
    unhealthy_services: int = 0
    unknown_services: int = 0
    overall_status: str = "UNCONFIGURED"
    active_endpoints: list[str] = Field(default_factory=list)


class ProjectLocalWorkspaceView(BaseModel):
    project_id: str
    summary: ProjectLocalSummaryView
    bindings: list[LocalBindingRuntimeView] = Field(default_factory=list)
    local_runtime_logs_enabled: bool = True


MAX_RUNTIME_LOG_LINES = 500
MAX_RUNTIME_LOG_BYTES = 256 * 1024
MAX_RUNTIME_LOG_LINE_CHARS = 4096


class CompanionRuntimeLogLineInput(Input):
    stream: Literal["stdout", "stderr", "system"] = "stdout"
    text: str = Field(max_length=MAX_RUNTIME_LOG_LINE_CHARS)
    ts: AwareDatetime | None = None


class CompanionRuntimeLogsInput(Input):
    client_run_token: UUID
    lines: list[CompanionRuntimeLogLineInput] = Field(
        default_factory=list, max_length=MAX_RUNTIME_LOG_LINES
    )
    dropped_lines: int = Field(default=0, ge=0)
    dropped_bytes: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def bounded_payload(self) -> Self:
        total = sum(len(line.text.encode("utf-8")) for line in self.lines)
        if total > MAX_RUNTIME_LOG_BYTES:
            raise ValueError("Runtime log batch exceeds maximum byte budget")
        return self


class CompanionRuntimeLogsAckView(BaseModel):
    runtime_id: str
    accepted_lines: int
    last_seq: int
    truncated: bool


class RuntimeLogLineView(BaseModel):
    seq: int
    ts: datetime
    stream: Literal["stdout", "stderr", "system"]
    text: str


class RuntimeLogsView(BaseModel):
    runtime_id: str
    status: str
    lines: list[RuntimeLogLineView] = Field(default_factory=list)
    next_cursor: int = 0
    first_seq: int = 0
    total_retained_lines: int = 0
    total_retained_bytes: int = 0
    truncated: bool = False
    dropped_lines: int = 0
    dropped_bytes: int = 0
    max_lines: int = MAX_RUNTIME_LOG_LINES
    max_bytes: int = MAX_RUNTIME_LOG_BYTES


class CompanionSnapshotChunkAckView(BaseModel):
    command_id: str
    chunk_index: int
    received_bytes: int
    total_staged_bytes: int


class CompanionSnapshotCompleteRequest(Input):
    total_chunks: int = Field(ge=0, le=128)
    content_sha256: Digest
    archive_sha256: Digest | None = None
    label: str | None = Field(default=None, max_length=160)
    file_count: int = Field(ge=1)
    size_bytes: int = Field(ge=1)
    excluded_counts: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list, max_length=64)
    dedup_reuse: bool = False


class CompanionSnapshotCompleteResponse(BaseModel):
    snapshot_id: str
    content_sha256: str
    size_bytes: int
    file_count: int
    deduplicated: bool = False
    warnings: list[str] = Field(default_factory=list)
