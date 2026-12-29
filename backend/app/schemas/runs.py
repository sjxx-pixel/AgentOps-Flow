from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, computed_field, field_validator

from app.schemas.governance import Input, Resource
from app.schemas.projects import BranchName, Version


CommitSha = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
RunSourceKind = Literal["GIT", "SNAPSHOT"]


class TriggerRun(Input):
    blueprint_id: UUID
    branch: BranchName | None = None
    commit_sha: CommitSha | None = None
    source_snapshot_id: UUID | None = None
    parameters: dict[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")], Annotated[str, Field(max_length=4096)]] = Field(default_factory=dict, max_length=64)
    run_eval: bool | None = None

    @field_validator("parameters")
    @classmethod
    def validate_parameters(cls, params):
        if any(key.upper().startswith("AOF_") or key.upper() in {"CLIENT_RUN_TOKEN", "GIT_COMMIT_SHA", "GIT_BRANCH"}
               for key in params) or any("\0" in value for value in params.values()):
            raise ValueError("Invalid run parameter")
        return params


class CancelRun(Input):
    version_no: Version


class RunView(Resource):
    workspace_id: str
    project_id: str
    blueprint_id: str
    policy_id: str
    baseline_eval_run_id: str | None
    retry_of_run_id: str | None
    source_snapshot_id: str | None = None
    cancel_requested_at: datetime | None
    commit_sha: str | None
    branch: str
    parameters_json: dict
    status: str
    trigger_type: str
    external_queue_id: str | None
    external_build_number: int | None
    queued_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    failure_reason: str | None = None
    version_no: int

    @computed_field
    def source_kind(self) -> RunSourceKind:
        return "SNAPSHOT" if self.source_snapshot_id is not None else "GIT"


class StageView(Resource):
    stage_key: str
    ordinal: int
    status: str
    started_at: datetime | None
    finished_at: datetime | None


class RunDetail(BaseModel):
    run: RunView
    stages: list[StageView]


class DecisionView(Resource):
    pipeline_run_id: str
    policy_id: str
    baseline_eval_run_id: str | None
    eval_run_id: str | None
    verdict: str
    comparability: str
    rule_results_json: list
    error_classification: str | None


class WaiverView(Resource):
    decision_id: str
    actor_id: str
    reason: str
