from datetime import datetime
from typing import Literal

from pydantic import Field, JsonValue, StrictBool

from app.schemas.governance import Input, Resource
from app.schemas.projects import BranchName, Version
from app.schemas.runs import CommitSha


class CreateRemediationInput(Input):
    source_paths: list[str] = Field(min_length=1, max_length=8)


class VerifyRemediationInput(Input):
    version_no: Version
    branch: BranchName | None = None
    commit_sha: CommitSha | None = None
    verification_mode: Literal[
        "REGRESSION_REPLAY", "CURRENT_POLICY_VERIFICATION", "DUAL_MODE"
    ] = "DUAL_MODE"


class ApproveRemediationInput(Input):
    version_no: Version
    patch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision_note: str = Field(min_length=1)
    review_only: StrictBool = False


class RejectRemediationInput(Input):
    version_no: Version
    decision_note: str = Field(min_length=1)


class CancelRemediationInput(Input):
    version_no: Version
    decision_note: str | None = None


class RemediationView(Resource):
    workspace_id: str
    version_no: int
    status: Literal[
        "DRAFT",
        "PROPOSED",
        "VERIFYING",
        "VERIFIED_PASS",
        "VERIFIED_BLOCKED",
        "APPROVED",
        "REJECTED",
        "FAILED",
        "CANCELLED",
    ]
    routing_tier: Literal["FAST", "DEEP"]
    project_id: str
    source_run_id: str
    diagnostic_report_id: str
    requested_by: str
    model_profile_id: str
    target_branch: str
    proposal_branch: str
    base_commit_sha: str
    source_paths_json: list[str]
    patch_sha256: str | None
    touched_files_json: list[str] | None
    summary: str | None
    generation_started_at: datetime | None
    candidate_commit_sha: str | None
    verification_run_id: str | None
    review_only: bool
    approved_by: str | None
    approved_at: datetime | None
    decision_note: str | None
    failure_code: str | None
    cancel_requested_at: datetime | None
    verification_mode: Literal[
        "REGRESSION_REPLAY", "CURRENT_POLICY_VERIFICATION", "DUAL_MODE"
    ] = "DUAL_MODE"
    replay_policy_id: str | None = None
    replay_summary_json: dict[str, JsonValue] | None = None
    allowed_source_roots_json: list[str] | None = None
    failure_details_json: dict[str, JsonValue] | None = None
