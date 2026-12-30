from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, StrictBool, StrictInt, model_validator

from app.adapters.eval.sut_protocol import validate_sut_protocol_config
from app.adapters.git.files import SHA_PATTERN
from app.core.eval_policy import EvalIngestionError, SEMVER_PATTERN
from app.schemas.governance import Input, Resource
from app.schemas.projects import BranchName

JenkinsfileMode = Literal["GENERATED", "EXISTING"]
EvalProviderId = Literal["deterministic", "deepeval", "promptfoo"]
PromptfooSuite = Literal[
    "blackbox_e2e",
    "redteam_prompt_injection",
    "redteam_pii",
    "redteam_jailbreak",
]
_VALID_PROMPTFOO_SUITES = frozenset(
    {
        "blackbox_e2e",
        "redteam_prompt_injection",
        "redteam_pii",
        "redteam_jailbreak",
    }
)
CommitSha = Annotated[str, Field(pattern=f"^{SHA_PATTERN}$")]
Cron = Annotated[
    str, Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9*H/(),?@ \t-]+$")
]
SemverVersion = Annotated[str, Field(pattern=SEMVER_PATTERN)]
DigestHex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MetricName = Annotated[str, Field(min_length=1, max_length=80)]


def _validate_engine_config_dict(provider: EvalProviderId, cfg: dict[str, JsonValue]) -> None:
    if len(cfg) > 32:
        raise ValueError("Engine config has too many entries")
    for profile_key in ("judge_profile_id", "target_profile_id"):
        val = cfg.get(profile_key)
        if val is not None and (not isinstance(val, str) or not 1 <= len(val) <= 64):
            raise ValueError(f"Invalid {profile_key}")
    timeout = cfg.get("timeout_seconds")
    if timeout is not None and (type(timeout) is not int or not 1 <= timeout <= 300):
        raise ValueError("Invalid engine timeout_seconds")
    cfg_path = cfg.get("config_path")
    if cfg_path is not None:
        if (
            not isinstance(cfg_path, str)
            or not 1 <= len(cfg_path) <= 256
            or "\0" in cfg_path
            or cfg_path.startswith(("/", "\\"))
            or ".." in cfg_path.replace("\\", "/").split("/")
        ):
            raise ValueError("Invalid config_path")
    if provider == "promptfoo":
        suites = cfg.get("suites")
        if suites is not None:
            if (
                not isinstance(suites, list)
                or not all(isinstance(s, str) and s in _VALID_PROMPTFOO_SUITES for s in suites)
                or len(suites) != len(set(suites))
            ):
                raise ValueError("Invalid promptfoo suites")
        plugins = cfg.get("plugins")
        if plugins is not None:
            if (
                not isinstance(plugins, list)
                or len(plugins) > 64
                or not all(isinstance(p, str) and 1 <= len(p) <= 80 for p in plugins)
            ):
                raise ValueError("Invalid promptfoo plugins")
    try:
        validate_sut_protocol_config(cfg, provider=provider)
    except EvalIngestionError as exc:
        raise ValueError(str(exc)) from None


class EvalEngineConfig(Input):
    provider: EvalProviderId
    enabled: StrictBool = True
    version: SemverVersion | None = None
    metrics: list[MetricName] = Field(default_factory=list, max_length=64)
    config: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_engine(self):
        if len(self.metrics) != len(set(self.metrics)):
            raise ValueError("Duplicate metric in evaluation engine configuration")
        _validate_engine_config_dict(self.provider, self.config)
        return self


class EvalStageConfig(Input):
    dataset_version_id: UUID | None = None
    engines: list[EvalEngineConfig] | None = Field(default=None, max_length=3)
    script: Annotated[str, Field(min_length=1, max_length=8192)] | None = None
    timeout_minutes: Annotated[StrictInt, Field(ge=1, le=1440)] = 10
    eval_concurrency: Annotated[StrictInt, Field(ge=1, le=16)] | None = None
    total_trials: Annotated[StrictInt, Field(ge=1, le=5)] = 1
    allow_cache: StrictBool = False
    aggregation_policy: Literal["strict-v1"] = "strict-v1"
    trial_index: Annotated[StrictInt, Field(ge=1, le=2147483647)] | None = None
    execution_mode: Literal["LEGACY_INLINE", "PLATFORM_ATTESTED"] | None = None
    evaluator_type: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    eval_config_hash: DigestHex64 | None = None
    model_config_json: dict[str, JsonValue] | None = None
    sut_artifact_sha256: DigestHex64 | None = None
    reference_knowledge_snapshot_id: UUID | None = None
    runtime_knowledge_snapshot_id: UUID | None = None
    retrieval_config_sha256: DigestHex64 | None = None

    @model_validator(mode="after")
    def validate_stage(self):
        if self.script is not None and (not self.script.strip() or "\0" in self.script):
            raise ValueError("Invalid stage script")
        if self.engines is not None:
            providers = [e.provider for e in self.engines]
            if len(providers) != len(set(providers)):
                raise ValueError("Duplicate evaluation engine provider")
            enabled = [e for e in self.engines if e.enabled]
            if not enabled:
                raise ValueError("At least one evaluation engine must be enabled")
            claimed: dict[str, str] = {}
            for engine in enabled:
                for metric in engine.metrics:
                    if metric in claimed:
                        raise ValueError(
                            f"METRIC_OWNERSHIP_CONFLICT: '{metric}' claimed by both "
                            f"'{claimed[metric]}' and '{engine.provider}'"
                        )
                    claimed[metric] = engine.provider
        return self

    def effective_engines(self) -> list[EvalEngineConfig]:
        if self.engines is not None:
            return [e for e in self.engines if e.enabled]
        if self.script is not None:
            return []
        return [EvalEngineConfig(provider="deterministic", enabled=True)]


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
    source_snapshot_id: UUID | None = None


class SaveBlueprint(BlueprintInput):
    expected_revision: int = Field(strict=True, ge=0)


class BlueprintPreview(BaseModel):
    stage_config_json: dict[str, JsonValue]
    template_version: str
    rendered_jenkinsfile: str
    existing_jenkinsfile_detected: bool
    commit_sha: str
    source_snapshot_id: str | None = None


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
