from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID
from pydantic import Field, JsonValue, StrictBool, StrictInt, model_validator
from app.schemas.governance import Input, Resource

Tag = Annotated[str, Field(min_length=1, max_length=80)]
CaseKey = Annotated[str, Field(min_length=1, max_length=160)]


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


class CaseInput(Input):
    case_key: CaseKey
    category: Tag
    tags_json: list[str]
    is_critical: StrictBool
    input_json: JsonValue
    expected_output_json: JsonValue
    expected_tools_json: list[ExpectedTool] | None
    expected_contexts_json: list[str] | None

    @model_validator(mode="after")
    def validate_case(self):
        if not self.case_key.strip() or self.input_json is None or len(self.tags_json) != len(set(self.tags_json)):
            raise ValueError("Invalid case")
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


class Promotion(Input):
    case_result_ids: list[UUID] = Field(min_length=1, max_length=10000)
    dataset_id: UUID
    base_version_tag: Tag
    version_tag: Tag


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
        "LEGACY", "MANUAL_IMPORT", "REPOSITORY_RUNNER", "PLATFORM_RUNNER", "CACHE"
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
    judge_calibration_id: str | None = None
    judge_fingerprint_sha256: str | None = None
    raw_llm_metrics_json: dict[str, JsonValue] | None = None
    citation_summary_json: dict[str, JsonValue] | None = None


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
    raw_evidence_artifact_id: str | None = None
    citation_verification_json: dict[str, JsonValue] | None = None
    judge_assessment_status: Literal["PASS", "FAIL", "UNKNOWN", "ERROR"] | None = None


class EvalCallRecordView(Resource):
    workspace_id: str
    eval_run_id: str
    case_result_id: str | None = None
    trial_index: int
    call_role: Literal["TARGET", "JUDGE", "VERIFIER", "TOOL", "RETRIEVAL"]
    sequence_no: int
    model_profile_id: str | None = None
    model_name: str | None = None
    resolved_model_revision: str | None = None
    protocol: str | None = None
    status: Literal["OK", "ERROR", "TIMEOUT"]
    latency_ms: Decimal | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: Decimal | None = None
    request_sha256: str | None = None
    response_sha256: str | None = None
    raw_artifact_id: str | None = None
    error_code: str | None = None


class CalibrationSampleInput(Input):
    case_key: CaseKey
    business_case_group_id: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    is_critical: StrictBool = False
    human_verdict: Literal["PASS", "FAIL"]
    raw_judge_verdict: Literal["PASS", "FAIL", "UNKNOWN", "ERROR"] | None = None
    hybrid_judge_verdict: Literal["PASS", "FAIL", "UNKNOWN", "ERROR"] | None = None
    citation_existence_passed: StrictBool | None = None
    citation_integrity_passed: StrictBool | None = None
    citation_support_passed: StrictBool | None = None
    is_cache_copy: StrictBool = False


class CreateJudgeCalibrationInput(Input):
    risk_tier: Literal["DEV_EXPLORATORY", "STANDARD_PRODUCTION", "HIGH_RISK_PRODUCTION"] = (
        "STANDARD_PRODUCTION"
    )
    judge_model: Annotated[str, Field(min_length=1, max_length=160)]
    resolved_model_revision: Annotated[str, Field(min_length=1, max_length=160)]
    scoring_prompt_sha256: Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")]
    rubric_sha256: Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")]
    sampling_decoding_params_sha256: Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")]
    calibration_dataset_version_id: UUID
    evidence_dependency_sha256: Annotated[str, Field(pattern=r"^[a-fA-F0-9]{64}$")] | None = None
    source_eval_run_id: UUID | None = None
    valid_days: Annotated[StrictInt, Field(ge=1, le=3650)] | None = 90
    preset_overrides: dict[str, JsonValue] | None = None
    platform_qa_certificate: dict[str, JsonValue] | None = None
    adjudications: list[CalibrationSampleInput] = Field(min_length=1, max_length=20000)


class InvalidateCalibrationInput(Input):
    version_no: Annotated[StrictInt, Field(ge=1)]
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


class JudgeCalibrationView(Resource):
    workspace_id: str
    project_id: str
    version_no: int
    risk_tier: Literal["DEV_EXPLORATORY", "STANDARD_PRODUCTION", "HIGH_RISK_PRODUCTION"]
    preset_version: str
    preset_snapshot_json: dict[str, JsonValue]
    status: Literal[
        "PENDING",
        "QUALIFIED",
        "FAILED",
        "INSUFFICIENT_EVIDENCE",
        "INVALIDATED",
        "EXPIRED",
    ]
    judge_model: str
    resolved_model_revision: str
    scoring_prompt_sha256: str
    rubric_sha256: str
    sampling_decoding_params_sha256: str
    calibration_dataset_version_id: str
    evidence_dependency_sha256: str | None = None
    fingerprint_sha256: str
    independent_family_count: int
    human_fail_count: int
    false_pass_count: int
    human_pass_count: int
    false_block_count: int
    critical_human_fail_count: int
    critical_false_pass_count: int
    unknown_count: int
    raw_llm_agreement: Decimal | None = None
    hybrid_agreement: Decimal | None = None
    observed_fpr: Decimal | None = None
    fpr_ci95_upper: Decimal | None = None
    critical_observed_fpr: Decimal | None = None
    critical_fpr_ci95_upper: Decimal | None = None
    observed_fbr: Decimal | None = None
    citation_existence_rate: Decimal | None = None
    citation_integrity_rate: Decimal | None = None
    citation_support_rate: Decimal | None = None
    stats_method_version: str
    details_json: dict[str, JsonValue]
    source_eval_run_id: str | None = None
    expires_at: datetime | None = None
    invalidated_reason: str | None = None
    calibrated_by: str | None = None
