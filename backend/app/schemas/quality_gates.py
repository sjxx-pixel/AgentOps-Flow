from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from pydantic import BaseModel, Field, JsonValue, StrictInt, StringConstraints, model_validator
from app.schemas.governance import Input, Resource

SUPPORTED_TEST_METRICS: tuple[str, ...] = (
    "passed",
    "failed",
    "skipped",
    "errors",
    "duration_ms",
)


class Rule(Input):
    id: str = Field(min_length=1)
    source: Literal["TEST", "EVAL", "BASELINE_DELTA"]
    delta_mode: Literal["ABSOLUTE", "RELATIVE"] = "ABSOLUTE"
    metric: str = Field(min_length=1)
    comparison: Literal["GE", "LE"]
    threshold: Decimal = Field(max_digits=12, decimal_places=6, allow_inf_nan=False)
    severity: Literal["BLOCK", "WARN"]

    @model_validator(mode="after")
    def normalize_fields(self):
        self.id = self.id.strip()
        self.metric = self.metric.strip()
        if not self.id or not self.metric:
            raise ValueError("Rule id and metric must not be empty")
        return self


class PolicyInput(Input):
    expected_revision: int = Field(ge=1)
    enabled: bool
    block_warning: bool
    allow_skipped_eval: bool = False
    risk_tier: Literal["DEV_EXPLORATORY", "STANDARD_PRODUCTION", "HIGH_RISK_PRODUCTION"] | None = None
    human_review_timeout_minutes: Annotated[StrictInt, Field(ge=1, le=43200)] | None = None
    rules: list[Rule]

    @model_validator(mode="after")
    def unique_rules(self):
        if len({r.id for r in self.rules}) != len(self.rules):
            raise ValueError("Duplicate rule ID")
        if self.enabled and not self.rules:
            raise ValueError("Enabled Quality Gate Policy requires at least one rule")
        return self


class WaiverInput(Input):
    reason: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1)]


class GateHumanReviewView(Resource):
    workspace_id: str
    project_id: str
    pipeline_run_id: str
    policy_id: str
    eval_run_id: str | None = None
    version_no: int
    status: Literal["PENDING", "APPROVED", "REJECTED", "TIMED_OUT"]
    trigger_reasons_json: list[str]
    pending_cases_json: list[dict[str, JsonValue]]
    due_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_note: str | None = None


class AdjudicateGateReviewInput(Input):
    decision: Literal["APPROVE", "REJECT"]
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    version_no: Annotated[StrictInt, Field(ge=1)]


CaseDiffTransitionFilter = Literal[
    "ALL",
    "REGRESSED",
    "PASS_TO_FAIL",
    "PASS_TO_ERROR",
    "PASS_TO_UNKNOWN",
    "IMPROVED",
    "FAIL_TO_PASS",
    "UNKNOWN_TO_PASS",
    "CHANGED",
    "UNCHANGED",
    "ADDED_OR_REMOVED",
]
CaseDiffSortBy = Literal[
    "regression_first",
    "case_key",
    "metric_delta",
    "latency_delta",
    "tokens_delta",
    "cost_delta",
]
CaseDiffSortDir = Literal["asc", "desc"]


class MetricPolarityView(BaseModel):
    higher_is_better: bool
    owner_engine: str | None = None
    binary: bool = False


class CaseTransitionCountsView(BaseModel):
    total_cases: int
    pass_to_fail: int
    pass_to_error: int
    pass_to_unknown: int
    fail_to_pass: int
    unknown_to_pass: int
    unchanged_pass: int
    unchanged_non_pass: int
    other_changed: int
    added_in_target: int
    removed_in_target: int
    modified_case_spec: int
    critical_regressions: int


class GateRuleSummaryView(BaseModel):
    id: str
    source: Literal["EVAL", "BASELINE_DELTA"]
    metric: str
    comparison: str
    threshold: str
    delta_mode: str = "ABSOLUTE"
    severity: str
    observed: str | None = None
    outcome: str
    reason: str | None = None


class ComparisonGateAttributionView(BaseModel):
    policy_id: str | None = None
    policy_revision: int | None = None
    policy_enabled: bool = False
    risk_tier: str | None = None
    source: Literal["RECORDED_DECISION", "POLICY_PREVIEW", "NONE"] = "NONE"
    verdict: str | None = None
    error_classification: str | None = None
    rules: list[GateRuleSummaryView] = Field(default_factory=list)


class CaseMetricDiffView(BaseModel):
    name: str
    base: str | None = None
    target: str | None = None
    delta: str | None = None
    higher_is_better: bool = True
    owner_engine: str | None = None


class CaseDecimalDeltaView(BaseModel):
    base: str | None = None
    target: str | None = None
    delta: str | None = None


class CaseIntDeltaView(BaseModel):
    base: int | None = None
    target: int | None = None
    delta: int | None = None


class CaseResourcesDiffView(BaseModel):
    latency_ms: CaseDecimalDeltaView
    tokens: CaseIntDeltaView
    cost_usd: CaseDecimalDeltaView


class RubricCriterionDiffView(BaseModel):
    id: str
    statement: str
    evidence_anchor: str | None = None
    required: bool = False
    weight: str | None = None
    base_passed: bool | None = None
    target_passed: bool | None = None
    flip_kind: Literal[
        "PASS_TO_FAIL",
        "FAIL_TO_PASS",
        "UNCHANGED_PASS",
        "UNCHANGED_FAIL",
        "ADDED_IN_TARGET",
        "REMOVED_IN_TARGET",
    ]
    base_reason: str | None = None
    target_reason: str | None = None


class CaseToolsDiffView(BaseModel):
    changed: bool
    expected_tools: list[dict[str, JsonValue]] | None = None
    base_tools: list[dict[str, JsonValue]] | None = None
    target_tools: list[dict[str, JsonValue]] | None = None
    base_trajectory: dict[str, JsonValue] | None = None
    target_trajectory: dict[str, JsonValue] | None = None
    steps_delta: int | None = None


class CaseGateRuleAttributionView(BaseModel):
    rule_id: str
    source: Literal["EVAL", "BASELINE_DELTA", "POLICY_INVARIANT"]
    metric: str
    comparison: str
    threshold: str
    severity: Literal["BLOCK", "WARN"]
    rule_outcome: str
    case_value: str | None = None
    attribution_reason: Literal[
        "CRITICAL_CASE_NOT_PASSED",
        "CASE_THRESHOLD_BREACH",
        "CASE_DELTA_BREACH",
        "UNKNOWN_REQUIRED_CASE",
    ]


class CaseDiffSideView(BaseModel):
    case_result_id: str
    case_id: str
    status: str
    derived_status: str | None = None
    effective_status: str
    review_status: str
    actual_output: JsonValue = None
    failure_reason: str | None = None
    derived_reasons: list[str] = Field(default_factory=list)
    verification_stages: dict[str, JsonValue] | None = None
    external_trace_url: str | None = None
    output_truncated: bool = False


class CaseDiffRowView(BaseModel):
    case_key: str
    category: str
    is_critical: bool
    requires_authoritative_verification: bool
    evaluation_mode: str | None = None
    rule_statement: str | None = None
    pairing_status: Literal["MATCHED", "MODIFIED_CASE", "TARGET_ONLY", "BASE_ONLY"]
    transition_kind: str
    base_status: str | None = None
    target_status: str | None = None
    output_changed: bool | None = None
    metrics: list[CaseMetricDiffView]
    resources: CaseResourcesDiffView
    rubric_diffs: list[RubricCriterionDiffView]
    tools_diff: CaseToolsDiffView
    gate_attributions: list[CaseGateRuleAttributionView]
    input: JsonValue = None
    expected_output: JsonValue = None
    output_truncated: bool = False
    base_side: CaseDiffSideView | None = None
    target_side: CaseDiffSideView | None = None
