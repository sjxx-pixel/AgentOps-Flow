from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, StrictBool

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
