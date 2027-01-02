from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Annotated, Literal
from uuid import UUID
from pydantic import BaseModel, Field, JsonValue, StrictBool, StrictInt, computed_field, model_validator
from app.schemas.governance import Input, Resource

Tag = Annotated[str, Field(min_length=1, max_length=80)]
CaseKey = Annotated[str, Field(min_length=1, max_length=160)]
EvaluationMode = Literal["DETERMINISTIC_COMPONENT", "HYBRID", "SEMANTIC_OR_HUMAN"]
SemanticVerifier = Literal["NONE", "JUDGE", "HUMAN_REVIEW"]
_RUBRIC_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_BINARY_RUBRICS = 32
_ALLOWED_RUBRIC_KEYS = frozenset({"id", "statement", "evidence_anchor", "weight", "required"})
_ALLOWED_TRAJECTORY_KEYS = frozenset(
    {"max_steps", "forbid_identical_retries", "require_error_recovery", "allow_extra_tools"}
)


class NewDataset(Input):
    project_id: UUID
    name: CaseKey
    sensitivity_level: Literal["PUBLIC", "INTERNAL", "RESTRICTED"]
    allow_external_llm: StrictBool = False

    @model_validator(mode="after")
    def validate_policy(self):
        if self.sensitivity_level == "RESTRICTED" and self.allow_external_llm:
            raise ValueError("Restricted datasets require local evaluation")
        return self


class ExpectedTool(Input):
    name: str
    arguments: dict[str, JsonValue]


def _validate_rubric_weight(weight: JsonValue, idx: int) -> None:
    if weight is None:
        return
    msg = f"binary_rubrics[{idx}].weight must be a finite number in (0, 100]"
    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        raise ValueError(msg)
    w_str = str(weight)
    if len(w_str) > 32:
        raise ValueError(msg)
    try:
        w_dec = Decimal(w_str)
    except (InvalidOperation, ValueError):
        raise ValueError(msg) from None
    if not w_dec.is_finite() or not (Decimal("0") < w_dec <= Decimal("100")):
        raise ValueError(msg)


def _validate_binary_rubric_item(item: JsonValue, idx: int, seen_ids: set[str]) -> None:
    if not isinstance(item, dict):
        raise ValueError(f"binary_rubrics[{idx}] must be an object")
    extra_keys = set(item.keys()) - _ALLOWED_RUBRIC_KEYS
    if extra_keys:
        raise ValueError(f"binary_rubrics[{idx}] has unsupported keys: {sorted(extra_keys)}")
    rid = item.get("id")
    if not isinstance(rid, str) or not _RUBRIC_ID_RE.fullmatch(rid):
        raise ValueError(f"binary_rubrics[{idx}].id must match ^[A-Za-z0-9_.-]{{1,64}}$")
    if rid in seen_ids:
        raise ValueError(f"Duplicate binary_rubrics id '{rid}'")
    seen_ids.add(rid)
    stmt = item.get("statement")
    if not isinstance(stmt, str) or not stmt.strip() or len(stmt) > 500:
        raise ValueError(f"binary_rubrics[{idx}].statement must be a 1..500 char string")
    anchor = item.get("evidence_anchor")
    if anchor is not None and (
        not isinstance(anchor, str) or not anchor.strip() or len(anchor) > 500
    ):
        raise ValueError(f"binary_rubrics[{idx}].evidence_anchor must be a 1..500 char string")
    _validate_rubric_weight(item.get("weight"), idx)
    req = item.get("required")
    if req is not None and type(req) is not bool:
        raise ValueError(f"binary_rubrics[{idx}].required must be a boolean")


def _validate_binary_rubrics(rubrics: JsonValue, evaluation_mode: EvaluationMode) -> None:
    if evaluation_mode == "DETERMINISTIC_COMPONENT":
        raise ValueError(
            "binary_rubrics requires evaluation_mode 'HYBRID' or 'SEMANTIC_OR_HUMAN'"
        )
    if not isinstance(rubrics, list) or not 1 <= len(rubrics) <= _MAX_BINARY_RUBRICS:
        raise ValueError(
            f"case_verification_spec_json.binary_rubrics must be a list of 1..{_MAX_BINARY_RUBRICS} items"
        )
    seen_ids: set[str] = set()
    for idx, item in enumerate(rubrics):
        _validate_binary_rubric_item(item, idx, seen_ids)


def _validate_trajectory_policy(tpol: JsonValue) -> None:
    if not isinstance(tpol, dict) or not tpol:
        raise ValueError("case_verification_spec_json.trajectory_policy must be a non-empty object")
    extra_tkeys = set(tpol.keys()) - _ALLOWED_TRAJECTORY_KEYS
    if extra_tkeys:
        raise ValueError(
            f"case_verification_spec_json.trajectory_policy has unsupported keys: {sorted(extra_tkeys)}"
        )
    if "max_steps" in tpol:
        ms = tpol["max_steps"]
        if type(ms) is not int or not 1 <= ms <= 100:
            raise ValueError("trajectory_policy.max_steps must be an integer in 1..100")
    for bkey in ("forbid_identical_retries", "require_error_recovery", "allow_extra_tools"):
        if bkey in tpol and type(tpol[bkey]) is not bool:
            raise ValueError(f"trajectory_policy.{bkey} must be a boolean")


def _validate_case_verification_spec(
    spec: dict[str, JsonValue],
    *,
    evaluation_mode: EvaluationMode,
    requires_authoritative_verification: bool,
) -> None:
    if "spec_version" in spec and spec["spec_version"] is not None:
        spec_ver = spec["spec_version"]
        if type(spec_ver) is not int or spec_ver != 1:
            raise ValueError("case_verification_spec_json.spec_version must be 1")
    spec_mode = spec.get("evaluation_mode")
    if spec_mode is not None and spec_mode != evaluation_mode:
        raise ValueError("case_verification_spec_json.evaluation_mode conflicts with evaluation_mode")
    spec_verifier = spec.get("semantic_verifier")
    if spec_verifier is not None:
        if evaluation_mode == "DETERMINISTIC_COMPONENT" and spec_verifier != "NONE":
            raise ValueError("DETERMINISTIC_COMPONENT requires semantic_verifier='NONE'")
        if evaluation_mode in ("HYBRID", "SEMANTIC_OR_HUMAN") and spec_verifier not in (
            "JUDGE",
            "HUMAN_REVIEW",
        ):
            raise ValueError(
                f"evaluation_mode '{evaluation_mode}' requires semantic_verifier 'JUDGE' or 'HUMAN_REVIEW'"
            )
    if "requires_authoritative_verification" in spec:
        spec_req = spec["requires_authoritative_verification"]
        if not isinstance(spec_req, bool):
            raise ValueError(
                "case_verification_spec_json.requires_authoritative_verification must be a boolean"
            )
        if spec_req != requires_authoritative_verification:
            raise ValueError(
                "case_verification_spec_json.requires_authoritative_verification conflicts with requires_authoritative_verification"
            )
    for text_field in ("rule_statement", "design_rationale"):
        val = spec.get(text_field)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"case_verification_spec_json.{text_field} must be a string")
    if spec.get("binary_rubrics") is not None:
        _validate_binary_rubrics(spec["binary_rubrics"], evaluation_mode)
    if spec.get("trajectory_policy") is not None:
        _validate_trajectory_policy(spec["trajectory_policy"])


class CaseInput(Input):
    case_key: CaseKey
    category: Tag
    tags_json: list[str]
    is_critical: StrictBool
    requires_authoritative_verification: StrictBool = False
    input_json: JsonValue
    expected_output_json: JsonValue
    expected_tools_json: list[ExpectedTool] | None
    expected_contexts_json: list[str] | None
    evaluation_mode: EvaluationMode | None = None
    case_verification_spec_json: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def validate_case(self):
        if not self.case_key.strip() or self.input_json is None or len(self.tags_json) != len(set(self.tags_json)):
            raise ValueError("Invalid case")
        if self.evaluation_mode is None:
            if self.case_verification_spec_json is not None:
                raise ValueError("case_verification_spec_json requires explicit evaluation_mode")
            return self
        has_traj = (
            isinstance(self.case_verification_spec_json, dict)
            and isinstance(self.case_verification_spec_json.get("trajectory_policy"), dict)
            and len(self.case_verification_spec_json["trajectory_policy"]) > 0
        )
        has_det = (
            self.expected_output_json not in (None, {})
            or self.expected_tools_json is not None
            or self.expected_contexts_json is not None
            or has_traj
        )
        if self.evaluation_mode in ("DETERMINISTIC_COMPONENT", "HYBRID") and not has_det:
            raise ValueError(
                f"evaluation_mode '{self.evaluation_mode}' requires at least one deterministic expectation"
            )
        if self.case_verification_spec_json is not None:
            _validate_case_verification_spec(
                self.case_verification_spec_json,
                evaluation_mode=self.evaluation_mode,
                requires_authoritative_verification=self.requires_authoritative_verification,
            )
        return self


class VersionImport(Input):
    version_tag: Tag
    cases: list[CaseInput] | None = Field(default=None, max_length=10000)
    jsonl: str | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.cases is None) == (self.jsonl is None):
            raise ValueError("Supply one case source")
        return self


class Review(Input):
    review_status: Literal["UNREVIEWED", "ACCEPTED", "DISMISSED"]


class EngineExecutionBlock(BaseModel):
    provider: Literal["deterministic", "deepeval", "promptfoo"]
    version: str
    version_source: Literal["pinned_default", "user_override"]
    status: Literal["COMPLETED", "ERROR", "SKIPPED"]
    config_sha256: str
    failure_reason: str | None = None


class EngineCaseResultView(BaseModel):
    status: Literal["PASS", "FAIL", "ERROR", "SKIPPED"]
    metrics: dict[str, Decimal | None] = Field(default_factory=dict)
    findings: list[dict[str, JsonValue]] = Field(default_factory=list)
    failure_reason: str | None = None


class ImportLangfuseTracesRequest(Input):
    limit: Annotated[StrictInt, Field(ge=1, le=50)] = 20
    since: datetime | None = None
    tag: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    max_score: Annotated[
        Decimal, Field(ge=0, le=1, max_digits=12, decimal_places=6, allow_inf_nan=False)
    ] | None = None


FailureLogFormat = Literal["otlp_json", "openinference_json", "jsonl"]
FailureLogFormatHint = Literal["auto", "otlp_json", "openinference_json", "jsonl"]
FailureRecordStatus = Literal["ERROR", "FAILED", "LOW_SCORE", "OK"]
FailureSkipReason = Literal["EMPTY_TRACE_INPUT", "DUPLICATE_CANDIDATE"]


class ParseFailureLogsRequest(Input):
    payload: str | None = Field(default=None, max_length=4 * 1024 * 1024)
    records: list[dict[str, JsonValue]] | None = Field(default=None, max_length=2000)
    format_hint: FailureLogFormatHint = "auto"
    failed_only: StrictBool = False
    tag: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    max_score: Annotated[
        Decimal, Field(ge=0, le=1, max_digits=12, decimal_places=6, allow_inf_nan=False)
    ] | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=200)] = 100

    @model_validator(mode="after")
    def validate_source(self):
        has_payload = bool(self.payload and self.payload.strip())
        has_records = self.records is not None
        if has_payload == has_records:
            raise ValueError("Supply exactly one of non-empty payload or records")
        return self


class NormalizedFailureRecordView(BaseModel):
    record_id: str
    trace_id: str | None = None
    span_id: str | None = None
    source_format: FailureLogFormat
    name: str | None = None
    status: FailureRecordStatus
    is_failure: bool
    failure_summary: str | None = None
    input_payload: JsonValue = None
    observed_output: JsonValue = None
    observed_tools: list[dict[str, JsonValue]] = Field(default_factory=list)
    retrieved_contexts: list[str] = Field(default_factory=list)
    score: Decimal | None = None
    latency_ms: Decimal | None = None
    tags: list[str] = Field(default_factory=list)
    timestamp: datetime | None = None
    external_trace_url: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    selectable: bool = True
    skip_reason: FailureSkipReason | None = None


class ParseFailureLogsResponse(BaseModel):
    detected_format: FailureLogFormat
    total_parsed: int
    failed_count: int
    matched_count: int
    truncated: bool = False
    records: list[NormalizedFailureRecordView] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ImportFailureLogsRequest(Input):
    payload: str | None = Field(default=None, max_length=4 * 1024 * 1024)
    records: list[dict[str, JsonValue]] | None = Field(default=None, max_length=2000)
    format_hint: FailureLogFormatHint = "auto"
    failed_only: StrictBool = True
    tag: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    max_score: Annotated[
        Decimal, Field(ge=0, le=1, max_digits=12, decimal_places=6, allow_inf_nan=False)
    ] | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=200)] = 100
    selected_record_ids: list[Annotated[str, Field(min_length=1, max_length=160)]] | None = (
        Field(default=None, max_length=200)
    )

    @model_validator(mode="after")
    def validate_source(self):
        has_payload = bool(self.payload and self.payload.strip())
        has_records = self.records is not None
        if has_payload == has_records:
            raise ValueError("Supply exactly one of non-empty payload or records")
        if self.selected_record_ids is not None and not self.selected_record_ids:
            raise ValueError("selected_record_ids must not be empty when specified")
        return self


class MetricStats(Input):
    count: int = Field(ge=0)
    mean: Decimal | None
    stddev: Decimal | None = Field(default=None, ge=0)
    min: Decimal | None = None
    max: Decimal | None = None


class TrialStats(Input):
    total_trials: int = Field(ge=1)
    metrics: dict[str, MetricStats]


class EvalRunView(Resource):
    workspace_id: str
    project_id: str
    pipeline_run_id: str
    commit_sha: str | None
    dataset_version_id: str
    prompt_version: str | None
    evaluator_type: str
    evaluator_version: str
    eval_config_hash: str
    model_config_json: dict[str, JsonValue] | None
    env_fingerprint_json: dict[str, JsonValue] | None
    trial_index: int
    total_trials: int
    metrics_json: dict[str, Decimal | None] | None
    p50_latency_ms: Decimal | None
    p95_latency_ms: Decimal | None
    prompt_tokens: int | None
    completion_tokens: int | None
    estimated_cost_usd: Decimal | None
    status: Literal["PENDING", "RUNNING", "COMPLETED", "ERROR"]
    failure_reason: str | None
    report_sha256: str | None
    trial_stats_json: TrialStats | None = None
    cache_source_eval_run_id: str | None = None
    cache_status: Literal["HIT", "MISS", "BYPASS", "DISABLED"] | None = None
    origin: Literal[
        "LEGACY",
        "MANUAL_IMPORT",
        "LOCAL_SDK",
        "REPOSITORY_RUNNER",
        "PLATFORM_RUNNER",
        "CACHE",
    ] = "LEGACY"
    trust_level: Literal["UNVERIFIED", "SELF_REPORTED", "OBSERVED", "ATTESTED"] = (
        "UNVERIFIED"
    )
    integrity_status: Literal["UNKNOWN", "VERIFIED", "FAILED"] = "UNKNOWN"
    integrity_reasons_json: list[str] | None = None
    execution_id: str | None = None
    wire_version: int = 1
    authoritative_config_sha256: str | None = None
    evidence_manifest_sha256: str | None = None
    verified_at: datetime | None = None
    metric_registry_version: str | None = None
    sut_artifact_sha256: str | None = None
    engines_json: list[EngineExecutionBlock] | None = None
    engine_versions_json: dict[str, str] | None = None
    reference_knowledge_snapshot_id: str | None = None
    runtime_knowledge_snapshot_id: str | None = None
    retrieval_config_sha256: str | None = None


class IssueExecutionRequest(Input):
    pipeline_run_id: UUID
    dataset_version_id: UUID
    execution_mode: Literal["LEGACY_INLINE", "PLATFORM_ATTESTED"] = "PLATFORM_ATTESTED"
    ttl_seconds: Annotated[StrictInt, Field(ge=60, le=86400)] = 3600


class EvalExecutionView(Resource):
    workspace_id: str
    project_id: str
    pipeline_run_id: str
    dataset_version_id: str
    execution_mode: Literal["LEGACY_INLINE", "PLATFORM_ATTESTED"]
    status: Literal["ISSUED", "CONSUMED", "EXPIRED", "REVOKED", "FAILED"]
    dataset_input_sha256: str
    dataset_full_sha256: str
    dataset_artifact_id: str | None = None
    authoritative_config_sha256: str
    verifier_key_id: str | None = None
    expires_at: datetime
    consumed_at: datetime | None = None
    manifest_sha256: str | None = None


class IssuedExecutionView(EvalExecutionView):
    challenge: str
    input_fetch_token: str


class EvalCaseResultView(Resource):
    workspace_id: str
    eval_run_id: str
    case_id: str
    input_hash: str
    status: Literal["PASS", "FAIL", "ERROR", "SKIPPED"]
    actual_output_artifact_id: str | None
    metric_scores_json: dict[str, Decimal | None]
    actual_tools_json: list[dict[str, JsonValue]] | None
    latency_ms: Decimal | None
    tokens: int | None
    cost_usd: Decimal | None
    failure_reason: str | None
    evidence_json: dict[str, JsonValue] | None
    review_status: Literal["UNREVIEWED", "ACCEPTED", "DISMISSED"]
    trial_stats_json: TrialStats | None = None
    derived_status: Literal["PASS", "FAIL", "ERROR", "SKIPPED", "UNKNOWN"] | None = None
    engine_results_json: dict[str, EngineCaseResultView] | None = None
    external_trace_id: str | None = None
    external_trace_url: str | None = None

    @model_validator(mode="after")
    def project_engine_results(self):
        if self.engine_results_json is not None or not isinstance(self.evidence_json, dict):
            return self
        raw = self.evidence_json.get("engine_results") or self.evidence_json.get("engines")
        if not isinstance(raw, dict):
            return self
        projected: dict[str, EngineCaseResultView] = {}
        for provider, payload in raw.items():
            if isinstance(provider, str) and isinstance(payload, dict):
                try:
                    projected[provider] = EngineCaseResultView.model_validate(payload)
                except ValueError:
                    continue
        if projected:
            self.engine_results_json = projected
        return self


class EvalCaseRowView(BaseModel):
    case_key: str
    category: str
    is_critical: bool
    requires_authoritative_verification: bool
    evaluation_mode: EvaluationMode | None = None
    case_verification_spec_json: dict[str, JsonValue] | None = None
    input: JsonValue = None
    expected_output: JsonValue = None
    expected_tools: list[dict[str, JsonValue]] | None = None
    expected_contexts: list[str] | None = None
    actual_output: JsonValue = None
    output_truncated: bool = False
    result: EvalCaseResultView


class PlaybookProbeView(Input):
    probe_id: str
    title: str
    methodology_tags: list[str]
    required_inputs: list[str]
    preferred_grader: str
    defect_strategy: str


class PlaybookView(Input):
    playbook_id: str
    version: str
    name: str
    description: str
    schema_version: int
    version_sha256: str
    source_attribution: list[dict[str, str]]
    methodology_tags: list[str]
    required_inputs: list[str]
    allowed_operations: list[str]
    grader_selection_rules: dict[str, JsonValue]
    anti_circularity_checks: list[str]
    probes: list[PlaybookProbeView]
    bundled_files: dict[str, str]


NATIVE_TEMPLATE_DEFAULT_MAX_CANDIDATES = 12
NATIVE_TEMPLATE_MAX_CANDIDATES_LIMIT = 50
NATIVE_LLM_DEFAULT_MAX_CANDIDATES = 4
NATIVE_LLM_MAX_CANDIDATES_LIMIT = 12
NATIVE_LLM_DEFAULT_MAX_TOKENS = 8192
NATIVE_LLM_MIN_MAX_TOKENS = 512
NATIVE_LLM_MAX_MAX_TOKENS = 16384
NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS = 120
NATIVE_LLM_MIN_TIMEOUT_SECONDS = 15
NATIVE_LLM_MAX_TIMEOUT_SECONDS = 300


class GenerateCandidatesRequest(Input):
    producer: Literal["NATIVE_TEMPLATE", "NATIVE_LLM"] = "NATIVE_TEMPLATE"
    playbook_id: str = Field(default="core-agent-eval", min_length=1, max_length=80)
    playbook_version: str = Field(default="1.0.1", min_length=1, max_length=32)
    probe_ids: list[str] | None = Field(default=None, max_length=10)
    knowledge_snapshot_ids: list[UUID] = Field(default_factory=list, max_length=16)
    runtime_knowledge_snapshot_id: UUID | None = None
    source_eval_run_id: UUID | None = None
    model_profile_id: str | None = Field(default=None, max_length=80)
    thinking_mode: Literal["enabled", "disabled"] | None = None
    max_candidates: StrictInt | None = Field(
        default=None, ge=1, le=NATIVE_TEMPLATE_MAX_CANDIDATES_LIMIT
    )
    max_tokens: StrictInt | None = Field(
        default=None, ge=NATIVE_LLM_MIN_MAX_TOKENS, le=NATIVE_LLM_MAX_MAX_TOKENS
    )
    timeout_seconds: StrictInt | None = Field(
        default=None,
        ge=NATIVE_LLM_MIN_TIMEOUT_SECONDS,
        le=NATIVE_LLM_MAX_TIMEOUT_SECONDS,
    )
    focus_notes: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_generation_parameters(self):
        if self.producer == "NATIVE_LLM":
            if self.max_candidates is None:
                self.max_candidates = NATIVE_LLM_DEFAULT_MAX_CANDIDATES
            elif self.max_candidates > NATIVE_LLM_MAX_CANDIDATES_LIMIT:
                raise ValueError(
                    f"max_candidates for NATIVE_LLM must be between 1 and {NATIVE_LLM_MAX_CANDIDATES_LIMIT}"
                )
            if self.max_tokens is None:
                self.max_tokens = NATIVE_LLM_DEFAULT_MAX_TOKENS
            if self.timeout_seconds is None:
                self.timeout_seconds = NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS
        elif self.max_candidates is None:
            self.max_candidates = NATIVE_TEMPLATE_DEFAULT_MAX_CANDIDATES
        return self


class RejectedDraftView(Input):
    case_key: str
    reason: str


class TestGenerationRunView(Resource):
    workspace_id: str
    project_id: str
    dataset_id: str
    version_no: int
    requested_by: str
    producer: Literal["HUMAN", "NATIVE_TEMPLATE", "NATIVE_LLM"]
    status: Literal["RUNNING", "SUCCEEDED", "FAILED"]
    playbook_id: str | None = None
    playbook_version: str | None = None
    playbook_sha256: str | None = None
    context_sha256: str
    generation_config_json: dict[str, JsonValue]
    source_manifest_json: dict[str, JsonValue]
    probe_applicability_json: list[dict[str, JsonValue]]
    egress_json: dict[str, JsonValue]
    request_sha256: str
    candidate_count: int
    rejected_draft_count: int
    cost_usd: Decimal | None = None
    error_message: str | None = None
    finished_at: datetime | None = None

    @computed_field
    def rejected_drafts(self) -> list[RejectedDraftView]:
        raw = self.source_manifest_json.get("rejected_drafts")
        if not isinstance(raw, list):
            return []
        out: list[RejectedDraftView] = []
        for item in raw:
            if isinstance(item, dict) and "case_key" in item and "reason" in item:
                out.append(
                    RejectedDraftView(
                        case_key=str(item["case_key"]),
                        reason=str(item["reason"]),
                    )
                )
        return out


class EvaluationCandidateView(Resource):
    workspace_id: str
    project_id: str
    dataset_id: str
    generation_run_id: str | None = None
    version_no: int
    case_key: str
    case_json: dict[str, JsonValue]
    provenance_json: dict[str, JsonValue]
    content_sha256: str
    approval_status: Literal["DRAFT", "APPROVED", "REJECTED", "SUPERSEDED"]
    approved_content_sha256: str | None = None
    approved_by: str | None = None
    reviewed_at: datetime | None = None
    review_reason: str | None = None
    published_dataset_version_id: str | None = None


class GenerateCandidatesResponse(Input):
    generation_run: TestGenerationRunView
    candidates: list[EvaluationCandidateView]
    rejected: list[RejectedDraftView] = Field(default_factory=list)


class StageCandidatesResponse(Input):
    candidates: list[EvaluationCandidateView]
    rejected: list[RejectedDraftView] = Field(default_factory=list)


class CandidateEditRequest(Input):
    version_no: int = Field(ge=1)
    case: CaseInput
    defect_hypothesis: str | None = Field(default=None, max_length=500)
    human_adjudication_note: str | None = Field(default=None, max_length=1000)
    oracle_note_ids: list[UUID] | None = Field(default=None, max_length=16)
    grader_preference: Literal["DETERMINISTIC", "HYBRID", "JUDGE", "HUMAN_REVIEW"] | None = None


class CandidateReviewRequest(Input):
    version_no: int = Field(ge=1)
    expected_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: Literal["APPROVED", "REJECTED"]
    reason: str | None = Field(default=None, max_length=1000)
    confirm_oracle_support: StrictBool = False
    evaluation_mode: EvaluationMode | None = None
    semantic_verifier: SemanticVerifier | None = None


class StageFromDiagnosticRequest(Input):
    diagnostic_report_id: UUID


class StageFromFailureRequest(Input):
    eval_run_id: UUID
    case_result_ids: list[UUID] = Field(min_length=1, max_length=100)


class PublishApprovedRequest(Input):
    version_tag: Tag
    candidate_ids: list[UUID] = Field(min_length=1, max_length=500)
    base_version_tag: Tag | None = None


class LocalSdkDatasetSpec(Input):
    name: CaseKey
    version_tag: Tag | None = None
    cases: list[CaseInput] = Field(min_length=1, max_length=10000)


class LocalEvalRunSubmitRequest(Input):
    suite_name: CaseKey
    branch: Annotated[str, Field(min_length=1, max_length=255)] = "local"
    commit_sha: Annotated[
        str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    ] | None = None
    dataset_version_id: UUID | None = None
    dataset: LocalSdkDatasetSpec | None = None
    base_eval_run_id: UUID | None = None
    report: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_dataset_binding(self):
        if (self.dataset_version_id is None) == (self.dataset is None):
            raise ValueError("Supply exactly one of dataset_version_id or dataset")
        if not self.branch.strip() or "\0" in self.branch:
            raise ValueError("Invalid branch name")
        return self


class LocalEvalRunSubmitResponse(BaseModel):
    eval_run: EvalRunView
    pipeline_run_id: str
    dataset_id: str
    dataset_version_id: str
    dataset_version_tag: str
    comparison_base_eval_run_id: str | None = None
    comparability: Literal["DIRECT", "LIMITED", "INCOMPATIBLE", "NO_BASELINE"]
    gate_preview: dict[str, JsonValue]
    workbench_path: str
