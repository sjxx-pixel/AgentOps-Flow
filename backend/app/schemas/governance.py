from datetime import datetime
from decimal import Decimal
from typing import Generic, Literal, TypeVar, Annotated
from uuid import UUID
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    model_validator,
)

from app.core.security_guards import (
    MAX_CA_BUNDLE_BYTES,
    MAX_KNOWN_HOSTS_BYTES,
    validate_ca_bundle_pem,
    validate_git_allowlist_entry,
    validate_ssh_known_hosts,
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    subject: str = Field(min_length=1, max_length=200)
    password: SecretStr = Field(min_length=1, max_length=4096)


class PasswordChange(Input):
    current_password: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    new_password: SecretStr = Field(min_length=8, max_length=128)


class PasswordChangeResult(BaseModel):
    updated: Literal[True] = True


class Grant(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_at: datetime


class PrincipalView(BaseModel):
    id: str
    display_name: str


class Me(BaseModel):
    principal: PrincipalView
    workspace_id: str
    role: str


class Rotation(Input):
    secret: SecretStr = Field(min_length=1, max_length=65536)


class NewCredential(Rotation):
    name: str = Field(min_length=1, max_length=160)
    kind: str = Field(min_length=1, max_length=40)


class Resource(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    created_at: datetime


class WorkspaceView(Resource):
    slug: str
    name: str


class CredentialView(Resource):
    workspace_id: str
    name: str
    kind: str
    updated_at: datetime
    mask: Literal["********"] = "********"


class AuditView(Resource):
    workspace_id: str
    actor_id: str
    operation: str
    resource_type: str
    resource_id: str | None
    correlation_id: str
    details_json: dict


AgentTokenRole = Literal["viewer", "operator"]


class AgentTokenCreate(Input):
    name: str = Field(min_length=1, max_length=120)
    role: AgentTokenRole = "operator"
    expires_in_days: int | None = Field(default=90, ge=1, le=365)


class AgentTokenView(Resource):
    workspace_id: str
    created_by_user_id: str
    name: str
    role: AgentTokenRole
    token_prefix: str
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class AgentTokenIssuedView(AgentTokenView):
    token: str


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


Endpoint = Annotated[str, Field(min_length=1, max_length=2048)]


class JenkinsSettings(Input):
    url: Endpoint | None = None
    credential_id: UUID | None = None

    @model_validator(mode="after")
    def complete(self):
        if self.credential_id and not self.url:
            raise ValueError("Endpoint required")
        return self


ProtocolKind = Literal[
    "openai_compatible", "anthropic_messages", "gemini_generate_content"
]
ThinkingMode = Literal["default", "enabled", "disabled"]
BillingCurrency = Literal["USD", "CNY"]
Price = Annotated[
    Decimal, Field(ge=0, max_digits=12, decimal_places=6, allow_inf_nan=False)
]


class ModelProfile(Input):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")]
    name: Annotated[str, Field(min_length=1, max_length=120)]
    vendor: Annotated[str, Field(min_length=1, max_length=40)] = "custom"
    protocol: ProtocolKind = "openai_compatible"
    endpoint: Endpoint
    model: Annotated[str, Field(min_length=1, max_length=160)]
    credential_id: UUID | None = None
    is_local: StrictBool = False
    supports_json_mode: StrictBool = True
    thinking_mode: ThinkingMode = "default"
    billing_currency: BillingCurrency = "USD"
    input_cost_per_1m: Price | None = None
    output_cost_per_1m: Price | None = None
    tiered_pricing_enabled: StrictBool = False
    off_peak_input_cost_per_1m: Price | None = None
    off_peak_output_cost_per_1m: Price | None = None
    peak_hours_window: Annotated[str, Field(max_length=120)] | None = None
    input_cost_per_1m_usd: Price | None = None
    output_cost_per_1m_usd: Price | None = None

    @model_validator(mode="after")
    def normalize_pricing(self):
        if self.peak_hours_window is not None:
            cleaned = self.peak_hours_window.strip()
            self.peak_hours_window = cleaned or None

        if self.billing_currency == "USD":
            for canonical, legacy in (
                ("input_cost_per_1m", "input_cost_per_1m_usd"),
                ("output_cost_per_1m", "output_cost_per_1m_usd"),
            ):
                cur_val = getattr(self, canonical)
                leg_val = getattr(self, legacy)
                if cur_val is not None and leg_val is not None and cur_val != leg_val:
                    raise ValueError(f"Conflicting USD pricing fields: {canonical} vs {legacy}")
                resolved = cur_val if cur_val is not None else leg_val
                setattr(self, canonical, resolved)
                setattr(self, legacy, resolved)
        elif (
            self.input_cost_per_1m_usd is not None
            or self.output_cost_per_1m_usd is not None
        ):
            raise ValueError(
                "USD-specific cost fields cannot be set when billing_currency is CNY"
            )

        if not self.tiered_pricing_enabled:
            self.off_peak_input_cost_per_1m = None
            self.off_peak_output_cost_per_1m = None
            self.peak_hours_window = None
        return self


class DiagnosticRouting(Input):
    fast_profile_id: str | None = None
    deep_profile_id: str | None = None


class ModelConnectionTestRequest(Input):
    profile_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")] | None = None
    protocol: ProtocolKind | None = None
    provider: ProtocolKind | None = None
    endpoint: Endpoint | None = None
    model: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    credential_id: UUID | None = None
    api_key_credential_id: UUID | None = None
    is_local: StrictBool | None = None
    vendor: Annotated[str, Field(min_length=1, max_length=40)] | None = None

    @model_validator(mode="after")
    def validate_target(self) -> "ModelConnectionTestRequest":
        if (
            self.protocol is not None
            and self.provider is not None
            and self.protocol != self.provider
        ):
            raise ValueError("Conflicting protocol and provider values")
        if (
            self.credential_id is not None
            and self.api_key_credential_id is not None
            and self.credential_id != self.api_key_credential_id
        ):
            raise ValueError("Conflicting credential_id and api_key_credential_id values")
        if self.profile_id is None and not self.endpoint:
            raise ValueError("Either profile_id or endpoint is required")
        return self


class ModelConnectionTestView(BaseModel):
    ok: bool
    status_code: int | None = None
    latency_ms: int
    message: str
    resolved_endpoint: str


class ModelSettings(Input):
    endpoint: Endpoint | None = None
    model: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    credential_id: UUID | None = None
    default_profile_id: str | None = None
    profiles: list[ModelProfile] | None = Field(default=None, max_length=32)
    diagnostic_routing: DiagnosticRouting | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def by_id(self) -> dict[str, ModelProfile]:
        return {p.id: p for p in self.profiles or []}

    @model_validator(mode="after")
    def complete(self):
        if self.profiles is None and self.endpoint and self.model:
            self.profiles = [
                ModelProfile(
                    id="default",
                    name="Default Model",
                    endpoint=self.endpoint,
                    model=self.model,
                    credential_id=self.credential_id,
                )
            ]
            self.default_profile_id = "default"
        profiles = self.by_id
        routing = self.diagnostic_routing
        if routing is not None:
            for profile_id in (routing.fast_profile_id, routing.deep_profile_id):
                if profile_id is not None and profile_id not in profiles:
                    raise ValueError("Unknown diagnostic model profile")
        if not self.profiles:
            if self.endpoint or self.model or self.credential_id:
                raise ValueError("Endpoint and model required for a profile")
            self.profiles = []
            self.default_profile_id = None
            return self
        if len(profiles) != len(self.profiles):
            raise ValueError("Duplicate model profile")
        if self.default_profile_id is None:
            self.default_profile_id = self.profiles[0].id
        if self.default_profile_id not in profiles:
            raise ValueError("Unknown default model profile")
        default = profiles[self.default_profile_id]
        self.endpoint, self.model = default.endpoint, default.model
        self.credential_id = default.credential_id
        return self


ObservabilityProviderKind = Literal["none", "langfuse"]
ProjectSlug = Annotated[
    str, Field(min_length=1, max_length=120, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$")
]


class ObservabilitySettings(Input):
    provider: ObservabilityProviderKind = "none"
    enabled: StrictBool = False
    base_url: Endpoint | None = None
    credential_id: UUID | None = None
    project_slug: ProjectSlug | None = None
    emit_eval_scores: StrictBool = True
    enable_trace_import: StrictBool = False

    @model_validator(mode="after")
    def validate_observability(self):
        if self.provider == "none":
            if self.enabled:
                raise ValueError("Cannot enable observability with provider 'none'")
            return self
        if self.enabled and (not self.base_url or not self.credential_id):
            raise ValueError("Langfuse requires base_url and credential_id when enabled")
        if self.credential_id and not self.base_url:
            raise ValueError("base_url required when credential_id is set")
        return self


class ObservabilityConnectionView(BaseModel):
    connected: bool
    provider: ObservabilityProviderKind
    checked_at: datetime
    detail: str | None = None


class GitSettings(Input):
    allowed_hosts: list[str] = Field(default_factory=list, max_length=64)
    allow_insecure_http_hosts: list[str] = Field(default_factory=list, max_length=64)
    ssh_known_hosts: str | None = Field(default=None, max_length=MAX_KNOWN_HOSTS_BYTES)
    ca_bundle_pem: str | None = Field(default=None, max_length=MAX_CA_BUNDLE_BYTES)

    @model_validator(mode="after")
    def validate_git_settings(self) -> "GitSettings":
        normalized_hosts: list[str] = []
        seen_hosts: set[str] = set()
        for raw in self.allowed_hosts:
            entry = validate_git_allowlist_entry(raw)
            if entry not in seen_hosts:
                seen_hosts.add(entry)
                normalized_hosts.append(entry)
        self.allowed_hosts = normalized_hosts

        normalized_http: list[str] = []
        seen_http: set[str] = set()
        for raw in self.allow_insecure_http_hosts:
            entry = validate_git_allowlist_entry(raw)
            if entry not in seen_hosts:
                raise ValueError(
                    f"allow_insecure_http_hosts entry '{entry}' must also be in allowed_hosts"
                )
            if entry not in seen_http:
                seen_http.add(entry)
                normalized_http.append(entry)
        self.allow_insecure_http_hosts = normalized_http

        if self.ssh_known_hosts is not None:
            self.ssh_known_hosts = (
                validate_ssh_known_hosts(self.ssh_known_hosts)
                if self.ssh_known_hosts.strip()
                else None
            )
        if self.ca_bundle_pem is not None:
            self.ca_bundle_pem = (
                validate_ca_bundle_pem(self.ca_bundle_pem)
                if self.ca_bundle_pem.strip()
                else None
            )
        return self
