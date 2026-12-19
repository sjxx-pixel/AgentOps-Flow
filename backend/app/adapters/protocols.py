from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import BinaryIO, Generic, Literal, Protocol, TypeVar
from pydantic import JsonValue, SecretBytes
from app.core.context import AccessContext, Principal

JsonObject = dict[str, JsonValue]
MetricMap = dict[str, Decimal | None]
T = TypeVar("T")


@dataclass(frozen=True)
class Page(Generic[T]):
    items: tuple[T, ...]
    total: int
    page: int
    page_size: int


@dataclass(frozen=True)
class RepoRef:
    url: str
    credential_id: str | None


@dataclass(frozen=True)
class ConnectionStatus:
    connected: bool


@dataclass(frozen=True)
class PageRequest:
    page: int
    page_size: int


@dataclass(frozen=True)
class Branch:
    name: str
    head_sha: str


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    time: datetime


@dataclass(frozen=True)
class SourceFile:
    path: str
    content: bytes = field(repr=False)


@dataclass(frozen=True)
class ExecutionSpec:
    project_id: str
    commit_sha: str
    blueprint_revision: int
    parameters: JsonObject


@dataclass(frozen=True)
class ExecutionRef:
    controller_id: str
    client_run_token: str
    queue_id: str | None
    build_number: int | None
    controller_identity_sha256: str | None = None


@dataclass(frozen=True)
class LookupResult:
    status: Literal["FOUND", "ABSENT", "UNKNOWN"]
    ref: ExecutionRef | None


@dataclass(frozen=True)
class ExecutionSnapshot:
    status: str
    stages: tuple[JsonObject, ...]
    started_at: datetime | None
    finished_at: datetime | None


@dataclass(frozen=True)
class LogPage:
    content: bytes = field(repr=False)
    next_cursor: int


@dataclass(frozen=True)
class EvalBinding:
    pipeline_run_id: str
    dataset_version_id: str
    trial_index: int


@dataclass(frozen=True)
class AttestationPayload:
    execution_id: str
    challenge: str
    dataset_input_sha256: str
    dataset_full_sha256: str
    authoritative_config_sha256: str
    observations_sha256: str
    report_payload_sha256: str
    algorithm: str
    key_id: str
    signature: str
    signed_at: str


@dataclass(frozen=True)
class ObservationRecord:
    case_key: str
    trial_index: int
    input_hash: str
    request_sha256: str
    response_sha256: str
    observed_latency_ms: Decimal
    status_code: int | None = None
    actual_output: JsonValue = None
    actual_tools: tuple[JsonObject, ...] | None = None
    retrieved_contexts: tuple[str, ...] | None = None
    error: str | None = None


@dataclass(frozen=True)
class CallRecord:
    call_role: str
    trial_index: int = 1
    sequence_no: int = 0
    case_key: str | None = None
    model_profile_id: str | None = None
    model_name: str | None = None
    resolved_model_revision: str | None = None
    protocol: str | None = None
    status: str = "OK"
    latency_ms: Decimal | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: Decimal | None = None
    request_sha256: str | None = None
    response_sha256: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class EvalReport:
    schema_version: int
    run: RunResult
    cases: tuple[CaseResult, ...]
    attestation: AttestationPayload | None = None
    observations: tuple[ObservationRecord, ...] = ()
    call_records: tuple[CallRecord, ...] = ()


@dataclass(frozen=True)
class ReleaseSpec:
    release_id: str
    environment_id: str
    rollback_target_release_id: str | None
    image_digest: str


@dataclass(frozen=True)
class DeploymentSnapshot:
    status: str
    smoke: JsonObject | None
    health: JsonObject | None


@dataclass(frozen=True)
class SealedSecret:
    ciphertext: str = field(repr=False)
    key_version: str


@dataclass(frozen=True)
class ArtifactRef:
    workspace_id: str
    sha256: str
    size_bytes: int
    storage_key: str


@dataclass(frozen=True)
class LoginProof:
    subject: str
    password: SecretBytes


@dataclass(frozen=True)
class TokenGrant:
    access_token: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class RedactedEvent:
    event_id: str
    name: str
    timestamp: datetime
    attributes: JsonObject


@dataclass(frozen=True)
class StackProfile:
    languages: tuple[str, ...]
    frameworks: tuple[str, ...]
    package_managers: tuple[str, ...]
    test_runners: tuple[str, ...]
    container_manifests: tuple[str, ...]
    evidence: tuple[JsonObject, ...]
    compose_files: tuple[str, ...] = ()
    compose_services: tuple[str, ...] = ()
    detected_port: int = 8080
    entry_service: str | None = None


@dataclass(frozen=True)
class BlueprintSpec:
    stages: tuple[JsonObject, ...]
    jenkinsfile_mode: str
    template_revision: str


@dataclass(frozen=True)
class RenderedBlueprint:
    stage_config: JsonObject
    text: str


@dataclass(frozen=True)
class DiagnosticInput:
    facts: JsonObject
    quoted_evidence: tuple[str, ...]


@dataclass(frozen=True)
class EgressPolicy:
    destination_class: str
    allow_external_llm: bool


@dataclass(frozen=True)
class DiagnosticSuggestions:
    hypotheses: tuple[str, ...]
    recommended_fixes: tuple[str, ...]
    suggested_cases: tuple[JsonObject, ...]


@dataclass(frozen=True)
class PatchProposalInput:
    model_profile_id: str
    base_commit_sha: str
    diagnostic: DiagnosticInput = field(repr=False)
    source_files: tuple[SourceFile, ...] = field(repr=False)


@dataclass(frozen=True)
class PatchProposalOutput:
    patch_unified_diff: str = field(repr=False)
    summary: str = field(repr=False)


@dataclass(frozen=True)
class PreparedCandidate:
    branch_name: str
    commit_sha: str
    repo_path: str | None
    tree_sha: str
    touched_files: tuple[str, ...]


@dataclass(frozen=True)
class RunResult:
    pipeline_run_id: str
    commit_sha: str | None
    dataset_version_id: str
    prompt_version: str | None
    evaluator_type: str
    evaluator_version: str
    eval_config_hash: str
    model_config_json: JsonObject | None
    env_fingerprint_json: JsonObject | None
    trial_index: int
    total_trials: int
    metrics_json: MetricMap | None
    p50_latency_ms: Decimal | None
    p95_latency_ms: Decimal | None
    prompt_tokens: int | None
    completion_tokens: int | None
    estimated_cost_usd: Decimal | None
    status: str
    failure_reason: str | None


@dataclass(frozen=True)
class CaseResult:
    case_key: str
    input_hash: str
    status: str
    actual_output_artifact_id: str | None
    metric_scores_json: MetricMap
    actual_tools_json: tuple[JsonObject, ...] | None
    latency_ms: Decimal | None
    tokens: int | None
    cost_usd: Decimal | None
    failure_reason: str | None
    evidence_json: JsonObject | None


class GitProvider(Protocol):
    def test_connection(
        self, ctx: AccessContext, repo: RepoRef
    ) -> ConnectionStatus: ...
    def branches(
        self, ctx: AccessContext, repo: RepoRef, page: PageRequest
    ) -> Page[Branch]: ...
    def commits(
        self, ctx: AccessContext, repo: RepoRef, branch: str, page: PageRequest
    ) -> Page[Commit]: ...
    def manifests(
        self, ctx: AccessContext, repo: RepoRef, sha: str
    ) -> tuple[SourceFile, ...]: ...


class RemediationGitProvider(Protocol):
    def read_source_files(
        self, ctx: AccessContext, repo: RepoRef, commit_sha: str, paths: tuple[str, ...]
    ) -> tuple[SourceFile, ...]: ...

    def prepare_local_candidate(
        self,
        ctx: AccessContext,
        repo: RepoRef,
        *,
        base_commit_sha: str,
        branch_name: str,
        patch_unified_diff: str,
        preparation_token: str,
    ) -> PreparedCandidate: ...

    def verify_remote_candidate(
        self,
        ctx: AccessContext,
        repo: RepoRef,
        *,
        base_commit_sha: str,
        branch_name: str,
        commit_sha: str,
        patch_unified_diff: str,
    ) -> PreparedCandidate: ...


@dataclass(frozen=True)
class DiscoveryRequest:
    host_id: str
    opaque_root_key: str
    relative_path: str = "."


@dataclass(frozen=True)
class DiscoveredServiceCandidate:
    name: str
    service_kind: str
    relative_root: str


@dataclass(frozen=True)
class DiscoveryCandidate:
    relative_path: str
    discovery_digest: str
    services: tuple[DiscoveredServiceCandidate, ...]
    evidence_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveryResult:
    candidates: tuple[DiscoveryCandidate, ...]
    truncated: bool


@dataclass(frozen=True)
class RuntimeLaunchSpec:
    host_id: str
    opaque_root_key: str
    relative_path: str
    service_id: str
    service_version: int
    relative_root: str
    executable: str
    args: tuple[str, ...] = field(repr=False)
    port: int
    bind_address: str = "127.0.0.1"
    shell: Literal[False] = False
    kind: str = "direct"
    python_env_kind: str | None = None
    python_env_target: str | None = None
    script_name: str | None = None
    script_sha256: str | None = None


@dataclass(frozen=True)
class RuntimeProcessIdentity:
    os_pid: int
    process_started_at: datetime
    os_group_id: str


@dataclass(frozen=True)
class RuntimeHandle:
    host_id: str
    client_run_token: str
    process: RuntimeProcessIdentity


@dataclass(frozen=True)
class RuntimeLookupResult:
    status: Literal["FOUND", "ABSENT", "UNKNOWN"]
    handle: RuntimeHandle | None


@dataclass(frozen=True)
class RuntimeObservation:
    status: Literal[
        "STARTING", "RUNNING", "STOPPING", "STOPPED", "EXITED", "FAILED", "UNKNOWN"
    ]
    health_status: Literal["UNKNOWN", "HEALTHY", "UNHEALTHY"] = "UNKNOWN"
    failure_reason: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RuntimeLogChunk:
    content: bytes = field(repr=False)
    next_cursor: int


class DevelopmentRuntimeProvider(Protocol):
    """Execution-side operations. Only the host resolves opaque root keys."""

    def discover(self, ctx: AccessContext, request: DiscoveryRequest) -> DiscoveryResult: ...
    def inspect(
        self, ctx: AccessContext, host_id: str, opaque_root_key: str, relative_path: str
    ) -> DiscoveryCandidate: ...
    def start(
        self, ctx: AccessContext, spec: RuntimeLaunchSpec, client_run_token: str
    ) -> RuntimeHandle: ...
    def find(
        self, ctx: AccessContext, host_id: str, client_run_token: str
    ) -> RuntimeLookupResult: ...
    def observe(self, ctx: AccessContext, handle: RuntimeHandle) -> RuntimeObservation: ...
    def stop(self, ctx: AccessContext, handle: RuntimeHandle) -> RuntimeObservation: ...
    def logs(
        self, ctx: AccessContext, handle: RuntimeHandle, cursor: int
    ) -> RuntimeLogChunk: ...


class CIEngine(Protocol):
    def dispatch(
        self, ctx: AccessContext, spec: ExecutionSpec, client_run_token: str
    ) -> ExecutionRef: ...
    def find(self, ctx: AccessContext, client_run_token: str) -> LookupResult: ...
    def observe(self, ctx: AccessContext, ref: ExecutionRef) -> ExecutionSnapshot: ...
    def cancel(self, ctx: AccessContext, ref: ExecutionRef) -> None: ...
    def logs(self, ctx: AccessContext, ref: ExecutionRef, offset: int) -> LogPage: ...
    def report(self, ctx: AccessContext, ref: ExecutionRef, name: str) -> BinaryIO: ...


class EvalProvider(Protocol):
    def import_report(
        self, ctx: AccessContext, source: BinaryIO, binding: EvalBinding
    ) -> EvalReport: ...


class DeploymentProvider(Protocol):
    def start(
        self, ctx: AccessContext, spec: ReleaseSpec, client_run_token: str
    ) -> ExecutionRef: ...
    def find(self, ctx: AccessContext, client_run_token: str) -> LookupResult: ...
    def observe(self, ctx: AccessContext, ref: ExecutionRef) -> DeploymentSnapshot: ...


class SecretProvider(Protocol):
    def seal(
        self, ctx: AccessContext, credential_id: str, value: SecretBytes
    ) -> SealedSecret: ...
    def open(
        self, ctx: AccessContext, credential_id: str, sealed: SealedSecret
    ) -> SecretBytes: ...


class ArtifactStore(Protocol):
    def put(
        self, ctx: AccessContext, content: BinaryIO, sha256: str
    ) -> ArtifactRef: ...
    def read(self, ctx: AccessContext, ref: ArtifactRef) -> BinaryIO: ...
    def delete(self, ctx: AccessContext, sha256: str) -> str: ...


class IdentityProvider(Protocol):
    def login(self, workspace_id: str, proof: LoginProof) -> TokenGrant: ...
    def verify(self, bearer: SecretBytes) -> Principal: ...


class ObservabilityProvider(Protocol):
    def emit(self, ctx: AccessContext, event: RedactedEvent) -> None: ...


class ProjectDetector(Protocol):
    def detect(
        self, ctx: AccessContext, files: tuple[SourceFile, ...]
    ) -> StackProfile: ...


class PipelineGenerator(Protocol):
    def render(self, ctx: AccessContext, spec: BlueprintSpec) -> RenderedBlueprint: ...


class LLMProvider(Protocol):
    def diagnose(
        self, ctx: AccessContext, evidence: DiagnosticInput, policy: EgressPolicy
    ) -> DiagnosticSuggestions: ...


class RemediationLLMProvider(Protocol):
    def propose_patch(
        self, ctx: AccessContext, proposal: PatchProposalInput, policy: EgressPolicy
    ) -> PatchProposalOutput: ...
