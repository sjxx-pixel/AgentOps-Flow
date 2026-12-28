"""Pydantic schemas for external read-only knowledge sources, snapshots, and authority checks (v1.6-A)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

from .governance import Input, Resource

ConnectorKind = Literal["LOCAL_FILE", "HTTP_API", "MYSQL_VIEW", "MILVUS_REST"]
AuthorityTier = Literal["T1", "T2", "T3", "T4", "T5"]
SensitivityLevel = Literal["PUBLIC", "INTERNAL", "RESTRICTED"]
SourceStatus = Literal["ACTIVE", "DISABLED"]
VersionStrength = Literal[
    "IMMUTABLE", "CONSISTENT_SNAPSHOT", "OBSERVED_HASH", "WEAK", "UNKNOWN"
]
CoverageStatus = Literal["COMPLETE", "SAMPLED", "UNKNOWN"]
FileBoundaryKind = Literal["CONTROL_PLANE_ROOT", "HOST_COMPANION_ROOT"]
KnowledgeCapabilityName = Literal[
    "TEST_CONNECTION", "READ_ITEMS", "SEARCH", "RESOLVE_IDS", "DETECT_VERSION"
]

ALL_KNOWLEDGE_CAPABILITIES: tuple[str, ...] = (
    "TEST_CONNECTION",
    "READ_ITEMS",
    "SEARCH",
    "RESOLVE_IDS",
    "DETECT_VERSION",
)

SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
MILVUS_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _validate_ident(value: str, pattern: re.Pattern[str], label: str) -> str:
    cleaned = value.strip()
    if not pattern.fullmatch(cleaned):
        raise ValueError(f"Invalid {label}")
    return cleaned


class ReadBudgetInput(Input):
    max_items: int = Field(default=50, ge=1, le=200)
    max_bytes: int = Field(default=512 * 1024, ge=1024, le=2 * 1024 * 1024)
    max_item_bytes: int = Field(default=32 * 1024, ge=512, le=64 * 1024)
    timeout_seconds: float = Field(default=10.0, gt=0.5, le=15.0)


class LocalFileSourceConfig(Input):
    file_boundary_kind: FileBoundaryKind
    root_name: str | None = Field(default=None, min_length=1, max_length=128)
    host_id: UUID | None = None
    authorized_root_id: UUID | None = None
    relative_path: str = Field(default=".", min_length=1, max_length=512)
    allowed_extensions: list[str] = Field(
        default_factory=lambda: [".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".csv"],
        max_length=24,
    )
    max_depth: int = Field(default=3, ge=0, le=4)

    @field_validator("allowed_extensions")
    @classmethod
    def _clean_extensions(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for ext in value:
            norm = ext.strip().lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,12}", norm):
                raise ValueError(f"Invalid file extension: {ext}")
            if norm not in cleaned:
                cleaned.append(norm)
        if not cleaned:
            raise ValueError("At least one allowed file extension is required")
        return cleaned

    @model_validator(mode="after")
    def _check_boundary_fields(self) -> "LocalFileSourceConfig":
        if self.file_boundary_kind == "CONTROL_PLANE_ROOT":
            if self.host_id is not None or self.authorized_root_id is not None:
                raise ValueError(
                    "CONTROL_PLANE_ROOT cannot specify host_id or authorized_root_id"
                )
        else:
            if self.host_id is None or self.authorized_root_id is None:
                raise ValueError(
                    "HOST_COMPANION_ROOT requires both host_id and authorized_root_id"
                )
            if self.root_name is not None:
                raise ValueError("HOST_COMPANION_ROOT cannot specify root_name")
        return self


def _validate_base_url(raw: str, *, require_origin_only: bool = False) -> str:
    cleaned = raw.strip()
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "\\" in cleaned
        or any(ord(c) < 33 or ord(c) == 127 for c in cleaned)
    ):
        raise ValueError(
            "Invalid base_url (must be http/https without embedded credentials, query, or fragment)"
        )
    if require_origin_only and parsed.path not in {"", "/"}:
        raise ValueError("Milvus base_url must be a root origin without a custom path prefix")
    if ".." in parsed.path.split("/"):
        raise ValueError("base_url path cannot contain '..'")
    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    norm_path = "" if require_origin_only else parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), netloc, norm_path, "", ""))


class HttpApiSourceConfig(Input):
    base_url: Annotated[str, Field(min_length=8, max_length=1024)]
    allow_local_or_private_network: StrictBool = False
    allowed_paths: list[str] = Field(min_length=1, max_length=16)
    default_path: str = Field(min_length=1, max_length=256)
    item_by_id_path_template: str | None = Field(default=None, max_length=256)
    search_param_name: str | None = Field(default="q", max_length=64)
    limit_param_name: str | None = Field(default="limit", max_length=64)
    items_json_path: str | None = Field(default="items", max_length=128)
    total_json_path: str | None = Field(default="total", max_length=128)
    id_field: str = Field(default="id", min_length=1, max_length=64)
    title_field: str | None = Field(default="title", max_length=64)
    content_field: str = Field(default="content", min_length=1, max_length=64)
    auth_scheme: Literal["none", "bearer", "header"] = "none"
    auth_header_name: str = Field(default="Authorization", min_length=1, max_length=64)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return _validate_base_url(value, require_origin_only=False)

    @field_validator("allowed_paths")
    @classmethod
    def _check_paths(cls, paths: list[str]) -> list[str]:
        result: list[str] = []
        for raw in paths:
            p = raw.strip()
            if not p.startswith("/") or ".." in p or "?" in p or "#" in p or "\\" in p:
                raise ValueError(f"Invalid allowed path: {raw}")
            if p not in result:
                result.append(p)
        return result

    @field_validator("auth_header_name")
    @classmethod
    def _check_header(cls, value: str) -> str:
        if not HEADER_NAME_RE.fullmatch(value.strip()):
            raise ValueError("Invalid auth_header_name")
        return value.strip()

    @model_validator(mode="after")
    def _check_default_path(self) -> "HttpApiSourceConfig":
        if self.default_path not in self.allowed_paths:
            raise ValueError("default_path must be included in allowed_paths")
        if self.item_by_id_path_template:
            tpl = self.item_by_id_path_template.strip()
            if not tpl.startswith("/") or "{id}" not in tpl or ".." in tpl or "?" in tpl:
                raise ValueError(
                    "item_by_id_path_template must start with '/' and include '{id}'"
                )
        return self


class MysqlViewSourceConfig(Input):
    host: Annotated[str, Field(min_length=1, max_length=255)]
    port: int = Field(default=3306, ge=1, le=65535)
    database: str = Field(min_length=1, max_length=64)
    view_name: str = Field(min_length=1, max_length=64)
    id_column: str = Field(min_length=1, max_length=64)
    title_column: str | None = Field(default=None, max_length=64)
    content_columns: list[str] = Field(min_length=1, max_length=16)
    filter_columns: list[str] = Field(default_factory=list, max_length=12)
    order_by_column: str | None = Field(default=None, max_length=64)
    allow_local_or_private_network: StrictBool = False
    use_tls: StrictBool = False

    @field_validator("database", "view_name", "id_column")
    @classmethod
    def _check_core_ident(cls, value: str) -> str:
        return _validate_ident(value, SQL_IDENT_RE, "SQL identifier")

    @field_validator("title_column", "order_by_column")
    @classmethod
    def _check_opt_ident(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_ident(value, SQL_IDENT_RE, "SQL identifier")

    @field_validator("content_columns", "filter_columns")
    @classmethod
    def _check_col_list(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for col in values:
            ident = _validate_ident(col, SQL_IDENT_RE, "SQL column identifier")
            if ident not in out:
                out.append(ident)
        return out


class MilvusRestSourceConfig(Input):
    base_url: Annotated[str, Field(min_length=8, max_length=1024)]
    allow_local_or_private_network: StrictBool = False
    db_name: str | None = Field(default=None, max_length=128)
    collection_name: str = Field(min_length=1, max_length=128)
    partition_names: list[str] = Field(default_factory=list, max_length=16)
    id_field: str = Field(default="id", min_length=1, max_length=128)
    title_field: str | None = Field(default=None, max_length=128)
    content_field: str = Field(default="text", min_length=1, max_length=128)
    output_fields: list[str] = Field(default_factory=list, max_length=24)
    allowed_filter_fields: list[str] = Field(default_factory=list, max_length=12)

    @field_validator("base_url")
    @classmethod
    def _check_milvus_base_url(cls, value: str) -> str:
        return _validate_base_url(value, require_origin_only=True)

    @field_validator("collection_name", "id_field", "content_field")
    @classmethod
    def _check_milvus_ident(cls, value: str) -> str:
        return _validate_ident(value, MILVUS_IDENT_RE, "Milvus identifier")

    @field_validator("db_name", "title_field")
    @classmethod
    def _check_opt_milvus_ident(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_ident(value, MILVUS_IDENT_RE, "Milvus identifier")

    @field_validator("partition_names", "output_fields", "allowed_filter_fields")
    @classmethod
    def _check_milvus_list(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for item in values:
            ident = _validate_ident(item, MILVUS_IDENT_RE, "Milvus identifier")
            if ident not in out:
                out.append(ident)
        return out


def validate_connector_config(
    kind: ConnectorKind, raw: dict[str, Any]
) -> dict[str, Any]:
    if kind == "LOCAL_FILE":
        return LocalFileSourceConfig.model_validate(raw).model_dump(mode="json")
    if kind == "HTTP_API":
        return HttpApiSourceConfig.model_validate(raw).model_dump(mode="json")
    if kind == "MYSQL_VIEW":
        return MysqlViewSourceConfig.model_validate(raw).model_dump(mode="json")
    if kind == "MILVUS_REST":
        return MilvusRestSourceConfig.model_validate(raw).model_dump(mode="json")
    raise ValueError(f"Unsupported connector_kind: {kind}")


class KnowledgeSourceCreate(Input):
    project_id: UUID | None = None
    name: str = Field(min_length=1, max_length=160)
    connector_kind: ConnectorKind
    authority_tier: AuthorityTier
    sensitivity_level: SensitivityLevel = "INTERNAL"
    allow_external_llm: StrictBool = False
    credential_id: UUID | None = None
    config_json: dict[str, Any]
    enabled_capabilities: list[KnowledgeCapabilityName] | None = None
    read_budget: ReadBudgetInput = Field(default_factory=ReadBudgetInput)


class KnowledgeSourceUpdate(Input):
    version_no: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    authority_tier: AuthorityTier | None = None
    sensitivity_level: SensitivityLevel | None = None
    allow_external_llm: StrictBool | None = None
    credential_id: UUID | None = None
    clear_credential: StrictBool = False
    config_json: dict[str, Any] | None = None
    enabled_capabilities: list[KnowledgeCapabilityName] | None = None
    read_budget: ReadBudgetInput | None = None
    status: SourceStatus | None = None


class KnowledgeSourceView(Resource):
    workspace_id: str
    project_id: str | None
    ownership_scope: Literal["WORKSPACE_SHARED", "PROJECT_EXCLUSIVE"]
    version_no: int
    name: str
    connector_kind: ConnectorKind
    authority_tier: AuthorityTier
    sensitivity_level: SensitivityLevel
    allow_external_llm: bool
    credential_id: str | None
    config_json: dict[str, Any]
    enabled_capabilities_json: list[str]
    effective_capabilities: list[str]
    read_budget_json: dict[str, Any]
    status: SourceStatus


class KnowledgeConnectionTestView(BaseModel):
    source_id: str
    ok: bool
    version_strength: VersionStrength
    source_version_label: str | None = None
    observed_total_items: int | None = None
    detail: str | None = None
    provenance_json: dict[str, Any] = Field(default_factory=dict)


class KnowledgeSnapshotCaptureRequest(Input):
    project_id: UUID | None = None
    query: str | None = Field(default=None, max_length=512)
    item_ids: list[str] | None = Field(default=None, max_length=100)
    path: str | None = Field(default=None, max_length=256)
    filters: dict[str, str | int | float | bool] | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=100_000)


class KnowledgeSnapshotItemView(Resource):
    snapshot_id: str
    item_index: int
    external_id: str
    title: str | None
    locator: str
    content_text: str
    content_sha256: str
    byte_size: int
    metadata_json: dict[str, Any]


class KnowledgeSnapshotView(Resource):
    workspace_id: str
    source_id: str
    project_id: str | None
    ownership_scope: Literal["WORKSPACE_SHARED", "PROJECT_EXCLUSIVE"]
    connector_kind: ConnectorKind
    authority_tier: AuthorityTier
    sensitivity_level: SensitivityLevel
    allow_external_llm: bool
    version_strength: VersionStrength
    coverage_status: CoverageStatus
    observed_total_items: int | None
    captured_item_count: int
    captured_bytes: int
    truncated: bool
    source_version_label: str | None
    retrieval_config_json: dict[str, Any]
    retrieval_config_sha256: str
    content_sha256: str
    limitation_badges_json: list[str]
    provenance_json: dict[str, Any]


class KnowledgeSnapshotDetailView(KnowledgeSnapshotView):
    items: list[KnowledgeSnapshotItemView]


class AuthorityConflictCheckRequest(Input):
    reference_snapshot_id: UUID
    comparison_snapshot_id: UUID


class AuthorityConflictFindingView(BaseModel):
    code: str
    severity: Literal["BLOCKING", "WARNING", "INFO"]
    external_id: str | None = None
    authoritative_tier: AuthorityTier
    comparison_tier: AuthorityTier
    authoritative_sha256: str | None = None
    comparison_sha256: str | None = None
    message: str


class AuthorityConflictReportView(BaseModel):
    reference_snapshot_id: str
    comparison_snapshot_id: str
    reference_authority_tier: AuthorityTier
    comparison_authority_tier: AuthorityTier
    authoritative_winner: Literal["REFERENCE", "UNRESOLVED_CONFLICT"]
    has_blocking_conflict: bool
    limitation_badges: list[str]
    findings: list[AuthorityConflictFindingView]
