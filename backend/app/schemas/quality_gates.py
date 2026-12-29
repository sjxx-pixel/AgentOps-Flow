from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from pydantic import Field, JsonValue, StrictInt, StringConstraints, model_validator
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
