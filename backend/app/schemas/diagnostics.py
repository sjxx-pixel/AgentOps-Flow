from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, StrictBool

from app.schemas.governance import Input, Resource


class NewDiagnostic(Input):
    eval_run_id: UUID | None = None
    use_model: StrictBool = False


class DiagnosticFeedback(Input):
    feedback_status: Literal["HELPFUL", "UNHELPFUL"]
    feedback_note: str | None = Field(default=None, max_length=4096)


class DiagnosticView(Resource):
    workspace_id: str
    pipeline_run_id: str
    eval_run_id: str | None
    facts_json: dict[str, JsonValue]
    hypotheses_json: list[str]
    root_cause_category: str | None
    confidence: Decimal | None
    recommended_fixes_json: list[str]
    suggested_cases_json: list[dict[str, JsonValue]]
    feedback_status: Literal["UNRATED", "HELPFUL", "UNHELPFUL"]
    feedback_note: str | None


class ModelReadinessProfileView(BaseModel):
    id: str
    label: str
    vendor: str
    model: str
    is_local: bool


class DiagnosticModelReadinessView(BaseModel):
    status: Literal["LOCAL_READY", "CLOUD_READY", "UNCONFIGURED"]
    recommended_profile: ModelReadinessProfileView | None
    local_profiles: list[ModelReadinessProfileView] = Field(default_factory=list)
    cloud_profiles: list[ModelReadinessProfileView] = Field(default_factory=list)
    has_local_model: bool
    has_cloud_model: bool
    external_llm_allowed: bool


class ErrorExplainRequest(Input):
    error_code: str | None = Field(default=None, max_length=120)
    title: str = Field(min_length=1, max_length=500)
    detail: str | None = Field(default=None, max_length=2000)
    source: Literal[
        "local_runtime",
        "pipeline",
        "deployment",
        "knowledge",
        "snapshot",
        "api",
        "other",
    ] = "api"
    project_id: UUID | None = None
    profile_id: str | None = Field(default=None, max_length=120)
    allow_cloud_send: StrictBool = False
    preview_only: StrictBool = False
    context_json: dict[str, JsonValue] = Field(default_factory=dict)
    log_lines: list[str] = Field(default_factory=list, max_length=120)


class ErrorExplainView(BaseModel):
    mode: Literal["PREVIEW", "LOCAL_LLM", "CLOUD_LLM"]
    profile_id: str | None
    profile_label: str | None
    model: str | None
    is_local: bool
    root_cause_category: str | None = None
    confidence: Decimal | None = None
    hypotheses: list[str] = Field(default_factory=list)
    recommended_fixes: list[str] = Field(default_factory=list)
    redacted_payload_preview: dict[str, JsonValue] = Field(default_factory=dict)
