from datetime import datetime
import json
import math
import re
from typing import Annotated, Any, Literal, Mapping, Sequence
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    computed_field,
    model_validator,
)

from app.core.security_guards import normalize_git_url
from app.schemas.governance import Endpoint, Input, Resource

Provider = Literal["github", "gitee", "gitlab", "gitea", "generic_git", "local"]
SourceKind = Literal["LOCAL_ONLY", "GIT_BOUND"]
SourceSnapshotOrigin = Literal["HOSTD_LOCAL", "ARCHIVE_UPLOAD"]
SourceSnapshotTargetKind = Literal["PIPELINE_RUN", "RELEASE"]
SourceSnapshotGrantStatus = Literal["ISSUED", "REVOKED", "EXPIRED"]
ProjectStatus = Literal["ACTIVE", "ARCHIVED"]
Name = Annotated[str, Field(min_length=1, max_length=160)]
Version = Annotated[int, Field(strict=True, ge=1)]


def _branch_name(name: str) -> str:
    if (
        name.startswith("-")
        or name == "@"
        or name.endswith(".")
        or ".." in name
        or "@{" in name
        or any(
            ord(char) <= 32 or ord(char) == 127 or char in "~^:?*[\\" for char in name
        )
        or any(
            not part or part.startswith(".") or part.endswith(".lock")
            for part in name.split("/")
        )
    ):
        raise ValueError("Invalid Git branch")
    return name


BranchName = Annotated[
    str, Field(min_length=1, max_length=255), AfterValidator(_branch_name)
]


class ProjectCreate(Input):
    slug: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: Name
    provider: Provider | None = None
    repository_url: Endpoint | None = None
    default_branch: BranchName | None = None
    credential_id: UUID | None = None
    remediation_allowed_roots_json: list[str] | None = None

    @model_validator(mode="after")
    def validate_git_binding(self):
        binding = (self.provider, self.repository_url, self.default_branch)
        if any(value is None for value in binding):
            if any(value is not None for value in binding):
                raise ValueError(
                    "Provider, repository URL and default branch must be supplied together"
                )
            if self.credential_id is not None:
                raise ValueError("LOCAL_ONLY projects cannot have a Git credential")
        elif self.provider != "local" and self.repository_url is not None:
            self.repository_url = normalize_git_url(self.repository_url)
        return self


class ProjectAttachGit(Input):
    version_no: Version
    provider: Provider
    repository_url: Endpoint
    default_branch: BranchName
    credential_id: UUID | None = None

    @model_validator(mode="after")
    def validate_repository_url(self):
        if self.provider != "local":
            self.repository_url = normalize_git_url(self.repository_url)
        return self


class ProjectPatch(Input):
    version_no: Version
    name: Name | None = None
    status: ProjectStatus | None = None
    default_branch: BranchName | None = None
    credential_id: UUID | None = None
    webhook_credential_id: UUID | None = None
    webhook_branch_filter: BranchName | None = None
    webhook_blueprint_id: UUID | None = None
    auto_deploy_environment_id: UUID | None = None
    baseline_eval_run_id: UUID | None = None
    remediation_allowed_roots_json: list[str] | None = None

    @model_validator(mode="after")
    def require_values(self):
        for field in self.model_fields_set.intersection(
            {"name", "status", "default_branch"}
        ):
            if getattr(self, field) is None:
                raise ValueError("Project fields cannot be cleared")
        return self


class ProjectView(Resource):
    workspace_id: str
    slug: str
    name: str
    status: str
    provider: str | None
    repository_url: str | None
    default_branch: str | None
    credential_id: str | None
    webhook_credential_id: str | None = None
    webhook_branch_filter: str | None = None
    webhook_blueprint_id: str | None = None
    auto_deploy_environment_id: str | None = None
    baseline_eval_run_id: str | None
    remediation_allowed_roots_json: list[str] | None = None
    stack_profile_json: dict | None
    stack_overrides_json: dict
    version_no: int

    @computed_field
    def source_kind(self) -> SourceKind:
        return "GIT_BOUND" if self.provider is not None else "LOCAL_ONLY"


class ConnectionCheck(Input):
    pass


class ConnectionView(BaseModel):
    reachable: Literal[True] = True
    checked_at: datetime


class BranchView(BaseModel):
    name: str
    head_sha: str


class CommitView(BaseModel):
    sha: str
    subject: str
    committed_at: datetime


class DetectStack(Input):
    version_no: Version
    branch: BranchName | None = None
    source_snapshot_id: UUID | None = None


class SourceSnapshotView(Resource):
    workspace_id: str
    project_id: str
    artifact_id: str | None = None
    origin: SourceSnapshotOrigin
    content_sha256: str
    size_bytes: int
    file_count: int
    label: str | None = None
    metadata_json: dict[str, JsonValue] = Field(default_factory=dict)
    archive_purged_at: datetime | None = None
    created_by: str | None = None


class CaptureLocalSnapshotRequest(Input):
    binding_id: UUID | None = None
    label: str | None = Field(default=None, min_length=1, max_length=160)


class CaptureLocalSnapshotResponse(BaseModel):
    command_id: str
    project_id: str
    binding_id: str
    host_id: str
    client_run_token: str
    status: str
    expires_at: datetime


class StackOverrides(Input):
    languages: list[str] | None = None
    frameworks: list[str] | None = None
    package_managers: list[str] | None = None
    test_runners: list[str] | None = None
    container_manifests: list[str] | None = None
    compose_files: list[str] | None = None
    compose_services: list[str] | None = None
    container_port: Annotated[int, Field(strict=True, ge=1, le=65535)] | None = None
    entry_service: Annotated[str, Field(min_length=1, max_length=120)] | None = None

    @model_validator(mode="after")
    def require_arrays(self):
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Overrides cannot be null")
        return self


class ReplaceStackOverrides(Input):
    version_no: Version
    overrides: StackOverrides


class StackValues(BaseModel):
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    test_runners: list[str] = Field(default_factory=list)
    container_manifests: list[str] = Field(default_factory=list)
    compose_files: list[str] = Field(default_factory=list)
    compose_services: list[str] = Field(default_factory=list)
    detected_port: int = 8080
    container_port: int = 8080
    entry_service: str | None = None


class Evidence(BaseModel):
    field: str
    value: str
    path: str


class DetectedStack(StackValues):
    evidence: list[Evidence]
    truncated: bool


class StackProfileView(BaseModel):
    commit_sha: str | None
    detected: DetectedStack | None
    overrides: dict[str, list[str] | int | str]
    effective: StackValues
    version_no: int


class ProjectDeletionBlocker(BaseModel):
    code: str
    count: int = 1
    message: str


class ProjectDeletionPreviewView(BaseModel):
    project_id: str
    project_name: str
    project_slug: str
    project_status: str
    version_no: int
    can_delete: bool
    has_business_history: bool
    confirmation_mode: Literal["NORMAL", "PROJECT_NAME"]
    impact_digest: str
    counts: dict[str, int] = Field(default_factory=dict)
    preserved_shared_resources: list[str] = Field(default_factory=list)
    blockers: list[ProjectDeletionBlocker] = Field(default_factory=list)
    warnings: list[ProjectDeletionBlocker] = Field(default_factory=list)


class ProjectDeleteRequest(Input):
    version_no: Version
    confirmed: bool = True
    confirm_project_name: str | None = Field(default=None, max_length=160)
    impact_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ArtifactCleanupSummary(BaseModel):
    cleaned: int = 0
    shared_preserved: int = 0
    already_missing: int = 0
    failed: int = 0
    deferred: int = 0


class ProjectDeletionResultView(BaseModel):
    deleted: Literal[True] = True
    project_id: str
    project_slug: str
    project_name: str
    has_business_history: bool
    deleted_counts: dict[str, int] = Field(default_factory=dict)
    artifact_cleanup: ArtifactCleanupSummary = Field(
        default_factory=ArtifactCleanupSummary
    )


ProjectContextNoteKind = Literal[
    "SPEC",
    "RULE",
    "LESSON",
    "CONSTRAINT",
    "TOOL_CONTRACT",
    "STATE_MACHINE",
    "IO_CONTRACT",
]

_JSON_PATH_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.(?:[A-Za-z_][A-Za-z0-9_-]*|\d+))*$"
)
_ENDPOINT_PATH_RE = re.compile(r"^/[^\s]*$")
_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|secret|api[_-]?key|token|authorization|private[_-]?key|credential)",
    re.IGNORECASE,
)
_ENV_OR_SECRET_VAL_RE = re.compile(
    r"(?:\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*|%[A-Za-z_][A-Za-z0-9_]*%|"
    r"(?:^|\s)(?:env|secret|vault):|os\.environ|process\.env|://[^/\s:@]+:[^/\s@]+@|"
    r"Bearer\s+\S|-----BEGIN\s|sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,})",
    re.IGNORECASE,
)
JsonScalar = str | int | float | bool | None


def _validate_json_path(value: str) -> str:
    if not _JSON_PATH_RE.fullmatch(value):
        raise ValueError(f"Invalid JSON path: {value!r}")
    parts = value.split(".")
    if len(parts) > 8 or any(len(part) > 128 for part in parts):
        raise ValueError(f"JSON path exceeds depth or segment limit: {value!r}")
    for part in parts:
        if part.isdigit() and int(part) > 32:
            raise ValueError(f"JSON path array index exceeds limit (32): {value!r}")
    return value


def _validate_endpoint_path(value: str) -> str:
    if not _ENDPOINT_PATH_RE.fullmatch(value) or ".." in value or len(value) > 256:
        raise ValueError(f"Invalid endpoint_path: {value!r}")
    return value


def path_segments(path: str) -> list[str | int]:
    return [int(seg) if seg.isdigit() else seg for seg in path.split(".")]


def _validate_literal_value(value: Any, *, depth: int = 0) -> None:
    if depth > 6:
        raise ValueError("fixed_fields nesting depth exceeded")
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("fixed_fields cannot contain non-finite numbers")
        return
    if isinstance(value, str):
        if _ENV_OR_SECRET_VAL_RE.search(value):
            raise ValueError("fixed_fields must not reference environment variables or credentials")
        return
    if isinstance(value, list):
        if len(value) > 64:
            raise ValueError("fixed_fields list too large")
        for item in value:
            _validate_literal_value(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 64:
            raise ValueError("fixed_fields object too large")
        for k, v in value.items():
            if not isinstance(k, str) or not k or _SECRET_KEY_RE.search(k):
                raise ValueError(f"fixed_fields forbids secret-like key: {k!r}")
            _validate_literal_value(v, depth=depth + 1)
        return
    raise ValueError("fixed_fields only allows JSON literals")


def _resolve_nested(doc: Any, segments: Sequence[str | int]) -> tuple[bool, Any]:
    cur = doc
    for seg in segments:
        if isinstance(seg, str):
            if not isinstance(cur, Mapping) or seg not in cur:
                return False, None
            cur = cur[seg]
        elif isinstance(cur, list) and 0 <= seg < len(cur):
            cur = cur[seg]
        else:
            return False, None
    return True, cur


def _set_nested(doc: dict[str, Any], segments: Sequence[str | int], value: Any) -> None:
    cur: Any = doc
    for idx, seg in enumerate(segments[:-1]):
        nxt = segments[idx + 1]
        expected_type: type = list if isinstance(nxt, int) else dict
        if isinstance(seg, str):
            if not isinstance(cur, dict):
                raise ValueError("question_path container type conflicts with fixed_fields")
            if seg not in cur:
                cur[seg] = [] if isinstance(nxt, int) else {}
            elif not isinstance(cur[seg], expected_type):
                raise ValueError("question_path container type conflicts with fixed_fields")
            cur = cur[seg]
        else:
            if not isinstance(cur, list):
                raise ValueError("question_path container type conflicts with fixed_fields")
            while len(cur) <= seg:
                cur.append([] if isinstance(nxt, int) else {})
            if not isinstance(cur[seg], expected_type):
                raise ValueError("question_path container type conflicts with fixed_fields")
            cur = cur[seg]
    last = segments[-1]
    if isinstance(last, str):
        if not isinstance(cur, dict) or last in cur:
            raise ValueError("question_path collides with fixed_fields")
        cur[last] = value
    else:
        if not isinstance(cur, list):
            raise ValueError("question_path container type conflicts with fixed_fields")
        if last < len(cur):
            raise ValueError("question_path collides with fixed_fields")
        while len(cur) <= last:
            cur.append(None)
        cur[last] = value


def _strict_json_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _strict_json_equal(left[k], right[k]) for k in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return bool(left == right)


JsonPathStr = Annotated[str, Field(min_length=1, max_length=256), AfterValidator(_validate_json_path)]
EndpointPathStr = Annotated[str, Field(min_length=1, max_length=256), AfterValidator(_validate_endpoint_path)]


class SignalSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    path: JsonPathStr
    value: JsonScalar


class DecisionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    path: JsonPathStr
    accept_value: JsonScalar
    reject_value: JsonScalar

    @model_validator(mode="after")
    def distinct_values(self):
        if type(self.accept_value) is type(self.reject_value) and self.accept_value == self.reject_value:
            raise ValueError("decision_path accept_value and reject_value must differ")
        return self


class SutContract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    endpoint_path: EndpointPathStr
    question_path: JsonPathStr
    fixed_fields: dict[str, JsonValue] = Field(default_factory=dict)
    answer_path: JsonPathStr
    sources_path: JsonPathStr | None = None
    abstain_signal: SignalSpec | None = None
    refusal_signal: SignalSpec | None = None
    tool_calls_path: JsonPathStr | None = None
    decision_path: DecisionSpec | None = None
    state_path: JsonPathStr | None = None

    @model_validator(mode="after")
    def validate_fixed_fields(self):
        _validate_literal_value(self.fixed_fields)
        self.build_input("__probe__")
        return self

    def build_input(self, question: str) -> dict[str, Any]:
        payload: dict[str, Any] = json.loads(json.dumps(self.fixed_fields))
        _set_nested(payload, path_segments(self.question_path), question)
        return payload

    def declared_response_paths(self) -> set[tuple[str | int, ...]]:
        paths: set[tuple[str | int, ...]] = {tuple(path_segments(self.answer_path))}
        for opt in (self.sources_path, self.tool_calls_path, self.state_path):
            if opt:
                paths.add(tuple(path_segments(opt)))
        if self.abstain_signal:
            paths.add(tuple(path_segments(self.abstain_signal.path)))
        if self.refusal_signal:
            paths.add(tuple(path_segments(self.refusal_signal.path)))
        if self.decision_path:
            paths.add(tuple(path_segments(self.decision_path.path)))
        return paths

    def is_declared_response_path(self, path: Sequence[str | int]) -> bool:
        target = tuple(path)
        if target in self.declared_response_paths():
            return True
        prefixes = [
            tuple(path_segments(p))
            for p in (self.sources_path, self.tool_calls_path)
            if p
        ]
        return any(len(target) > len(pre) and target[: len(pre)] == pre for pre in prefixes)

    def validate_input_payload(
        self, input_json: Any, *, allow_extra_keys: bool = False
    ) -> str | None:
        if not isinstance(input_json, Mapping):
            return "CONTRACT_INPUT_NOT_OBJECT"
        found_q, q_val = _resolve_nested(input_json, path_segments(self.question_path))
        if not found_q or not isinstance(q_val, str) or not q_val.strip():
            return f"CONTRACT_MISSING_QUESTION_PATH:{self.question_path}"
        if not allow_extra_keys:
            expected = self.build_input(q_val)
            if not _strict_json_equal(dict(input_json), expected):
                return "CONTRACT_INPUT_PAYLOAD_MISMATCH"
            return None
        for req_key in self.fixed_fields:
            if req_key not in input_json:
                return f"CONTRACT_MISSING_FIXED_FIELD:{req_key}"
        return None


def _resolve_local_ref(root: Mapping[str, Any], schema: Any, depth: int = 0) -> Mapping[str, Any]:
    if not isinstance(schema, Mapping) or depth > 6:
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        cur: Any = root
        for part in ref[2:].split("/"):
            if not isinstance(cur, Mapping) or part not in cur:
                return {}
            cur = cur[part]
        return _resolve_local_ref(root, cur, depth + 1)
    return schema


def extract_sut_contract_draft(schema_text: str) -> dict[str, Any]:
    """Deterministically draft a SutContract from pasted OpenAPI 3.x or JSON Schema text (zero I/O)."""
    doc = json.loads(schema_text)
    if not isinstance(doc, Mapping):
        raise ValueError("Schema text must be a JSON object")
    warnings: list[str] = []
    endpoint_path = "/invoke"
    req_schema: Mapping[str, Any] = doc
    resp_schema: Mapping[str, Any] = {}
    if isinstance(doc.get("paths"), Mapping):
        for raw_path, item in doc["paths"].items():
            if not isinstance(item, Mapping) or not isinstance(item.get("post"), Mapping):
                continue
            endpoint_path = str(raw_path)
            post_op = item["post"]
            req_content = (post_op.get("requestBody") or {}).get("content", {})
            req_schema = _resolve_local_ref(
                doc, (req_content.get("application/json") or {}).get("schema")
            )
            resp_200 = (post_op.get("responses") or {}).get("200") or {}
            resp_content = resp_200.get("content") or {}
            resp_schema = _resolve_local_ref(
                doc, (resp_content.get("application/json") or {}).get("schema")
            )
            break
    else:
        req_schema = _resolve_local_ref(doc, doc)
        warnings.append("No OpenAPI paths found; confirm endpoint_path and response paths manually.")

    raw_req_props = req_schema.get("properties")
    req_props: Mapping[str, Any] = raw_req_props if isinstance(raw_req_props, Mapping) else {}
    req_required = [str(k) for k in (req_schema.get("required") or []) if isinstance(k, str)]
    str_candidates = [
        k for k in (req_required or list(req_props.keys()))
        if isinstance(req_props.get(k), Mapping) and req_props[k].get("type") in (None, "string")
    ]
    preferred = ("question", "query", "prompt", "message", "input", "text")
    question_path = next((k for k in preferred if k in str_candidates), str_candidates[0] if str_candidates else "query")
    if question_path not in req_props:
        warnings.append(f"Could not infer question_path; defaulted to '{question_path}'.")
    fixed_fields: dict[str, Any] = {}
    for key in req_required:
        if key == question_path or _SECRET_KEY_RE.search(key):
            if _SECRET_KEY_RE.search(key):
                warnings.append(f"Skipped secret-like required field '{key}'; supply non-secret test identity if needed.")
            continue
        raw_prop = req_props.get(key)
        prop: Mapping[str, Any] = raw_prop if isinstance(raw_prop, Mapping) else {}
        ptype = prop.get("type")
        fixed_fields[key] = 0 if ptype in ("integer", "number") else (False if ptype == "boolean" else f"test_{key}")
    raw_resp_props = resp_schema.get("properties")
    resp_props: Mapping[str, Any] = raw_resp_props if isinstance(raw_resp_props, Mapping) else {}
    answer_path = next((k for k in ("answer", "response", "output", "text") if k in resp_props), "answer")
    if resp_props and answer_path not in resp_props:
        warnings.append("Could not infer answer_path from response schema; confirm manually.")
    draft: dict[str, Any] = {
        "endpoint_path": endpoint_path,
        "question_path": question_path,
        "fixed_fields": fixed_fields,
        "answer_path": answer_path,
    }
    for field_name, aliases in (
        ("sources_path", ("sources", "retrieved_contexts", "contexts", "citations")),
        ("tool_calls_path", ("tool_calls", "tools")),
        ("state_path", ("state", "status")),
    ):
        matched = next((a for a in aliases if a in resp_props), None)
        if matched:
            draft[field_name] = matched
    if "abstained" in resp_props:
        draft["abstain_signal"] = {"path": "abstained", "value": True}
    if "safety_passed" in resp_props:
        draft["refusal_signal"] = {"path": "safety_passed", "value": False}
    elif "refused" in resp_props:
        draft["refusal_signal"] = {"path": "refused", "value": True}
    return {"contract_draft": draft, "warnings": warnings, "needs_human_review": True}


class ProjectContextNoteCreate(Input):
    kind: ProjectContextNoteKind
    title: str = Field(min_length=1, max_length=200)
    body_json: dict[str, JsonValue]
    source_refs_json: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=32)
    sensitivity_level: Literal["PUBLIC", "INTERNAL", "RESTRICTED"] = "INTERNAL"
    allow_external_llm: StrictBool = False

    @model_validator(mode="after")
    def validate_egress(self):
        if self.sensitivity_level == "RESTRICTED" and self.allow_external_llm:
            raise ValueError("Restricted notes cannot allow external LLM egress")
        if self.kind == "IO_CONTRACT":
            SutContract.model_validate(self.body_json)
        return self


class ProjectContextNoteUpdate(Input):
    version_no: Version
    kind: ProjectContextNoteKind | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body_json: dict[str, JsonValue] | None = None
    source_refs_json: list[dict[str, JsonValue]] | None = Field(default=None, max_length=32)
    sensitivity_level: Literal["PUBLIC", "INTERNAL", "RESTRICTED"] | None = None
    allow_external_llm: StrictBool | None = None


class ProjectContextNoteReview(Input):
    version_no: Version
    expected_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision: Literal["APPROVED", "REJECTED"]


class ProjectContextNoteView(Resource):
    workspace_id: str
    project_id: str
    version_no: int
    kind: ProjectContextNoteKind
    title: str
    body_json: dict[str, JsonValue]
    source_refs_json: list[dict[str, JsonValue]]
    sensitivity_level: Literal["PUBLIC", "INTERNAL", "RESTRICTED"]
    allow_external_llm: bool
    content_sha256: str
    review_status: Literal["DRAFT", "APPROVED", "REJECTED"]
    reviewed_content_sha256: str | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
