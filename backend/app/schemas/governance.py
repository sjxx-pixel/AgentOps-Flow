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


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    subject: str = Field(min_length=1, max_length=200)
    password: SecretStr = Field(min_length=1, max_length=4096)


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
    input_cost_per_1m_usd: Price | None = None
    output_cost_per_1m_usd: Price | None = None


class DiagnosticRouting(Input):
    fast_profile_id: str | None = None
    deep_profile_id: str | None = None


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
