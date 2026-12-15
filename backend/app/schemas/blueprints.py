from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue

from app.adapters.git.files import SHA_PATTERN
from app.schemas.governance import Input, Resource
from app.schemas.projects import BranchName

JenkinsfileMode = Literal["GENERATED", "EXISTING"]
CommitSha = Annotated[str, Field(pattern=f"^{SHA_PATTERN}$")]
Cron = Annotated[
    str, Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9*H/(),?@ \t-]+$")
]


class StageInput(Input):
    key: str
    enabled: Annotated[bool, Field(strict=True)]
    parameters: dict[str, JsonValue]


class BlueprintInput(Input):
    existing_jenkinsfile_mode: JenkinsfileMode
    stages: list[StageInput] = Field(max_length=14)
    schedule_cron: Cron | None = None
    poll_scm_cron: Cron | None = None
    commit_sha: CommitSha | None = None
    branch: BranchName | None = None


class SaveBlueprint(BlueprintInput):
    expected_revision: int = Field(strict=True, ge=0)


class BlueprintPreview(BaseModel):
    stage_config_json: dict[str, JsonValue]
    template_version: str
    rendered_jenkinsfile: str
    existing_jenkinsfile_detected: bool
    commit_sha: str


class BlueprintView(Resource):
    workspace_id: str
    project_id: str
    revision: int
    version_no: int
    stage_config_json: dict[str, JsonValue]
    template_version: str
    rendered_jenkinsfile: str
    existing_jenkinsfile_mode: JenkinsfileMode
    schedule_cron: str | None
    poll_scm_cron: str | None
