from base64 import b64decode, b64encode
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Literal
from uuid import UUID
from cryptography.exceptions import InvalidTag
from pydantic import SecretBytes
from sqlalchemy import or_, select, func
from sqlalchemy.orm import Session
from app.adapters.observability.langfuse import (
    LANGFUSE_CREDENTIAL_KIND,
    parse_langfuse_credential,
)
from app.adapters.protocols import ObservabilityProvider, SealedSecret, SecretProvider
from app.core.config import Settings
from app.core.context import AccessContext
from app.core.errors import ServiceError, forbidden, missing
from app.core.eval_policy import is_local_endpoint
from app.core.redaction import TOKENS, StreamingRedactor
from app.core.security_guards import (
    GitNetworkPolicy,
    extract_endpoint_host_port,
    jail_path,
    validate_ca_bundle_pem,
    validate_git_ssh_private_key,
    validate_outbound_url,
)
from app.domains.audit import append
from app.models import AuditEntry, Credential, DeploymentEnvironment, Project, Workspace
from app.models.base import new_id, utcnow
from app.schemas.governance import (
    CredentialView,
    GitSettings,
    NewCredential,
    Rotation,
    JenkinsSettings,
    ModelSettings,
    ObservabilityConnectionView,
    ObservabilitySettings,
    WorkspaceView,
    Page,
    AuditView,
)


MODEL_CREDENTIAL_KINDS: frozenset[str] = frozenset({"model", "llm"})
JENKINS_CREDENTIAL_KINDS: frozenset[str] = frozenset({"jenkins"})
OBSERVABILITY_CREDENTIAL_KINDS: frozenset[str] = frozenset({LANGFUSE_CREDENTIAL_KIND})
GIT_HTTP_CREDENTIAL_KINDS: frozenset[str] = frozenset(
    {"git", "github", "gitee", "gitlab", "gitea"}
)
GIT_SSH_CREDENTIAL_KINDS: frozenset[str] = frozenset({"git_ssh"})
GIT_CREDENTIAL_KINDS: frozenset[str] = (
    GIT_HTTP_CREDENTIAL_KINDS | GIT_SSH_CREDENTIAL_KINDS
)


_history_lock = Lock()

_SENSITIVE_KEY_SUBSTRINGS = (
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "TOKEN",
    "APIKEY",
    "PRIVATE",
    "CREDENTIAL",
    "COOKIE",
    "SIGNING",
    "PASSPHRASE",
    "PWD",
)
_SENSITIVE_KEY_TOKENS = frozenset({"KEY", "PASS", "AUTH", "DSN", "CERT", "PEM"})
_NON_SECRET_LITERALS = frozenset(
    {"true", "false", "null", "none", "yes", "no", "on", "off", "0", "1"}
)


def _is_sensitive_env_key(key: str) -> bool:
    upper = key.strip().upper()
    if any(marker in upper for marker in _SENSITIVE_KEY_SUBSTRINGS):
        return True
    tokens = {part for part in re.split(r"[^A-Z0-9]+", upper) if part}
    return bool(tokens & _SENSITIVE_KEY_TOKENS)


def _looks_like_secret_value(value: str) -> bool:
    if TOKENS.search(value) or "-----BEGIN " in value:
        return True
    if "://" in value and "@" in value:
        return True
    if (
        len(value) < 20
        or any(ch.isspace() for ch in value)
        or value.startswith(("/", "http://", "https://"))
    ):
        return False
    classes = sum(
        (
            any(ch.islower() for ch in value),
            any(ch.isupper() for ch in value),
            any(ch.isdigit() for ch in value),
            any(not ch.isalnum() for ch in value),
        )
    )
    return classes >= 2


def _is_sensitive_env_entry(key: str, value: str) -> bool:
    if len(value) < 4 or value.strip().lower() in _NON_SECRET_LITERALS:
        return False
    return _is_sensitive_env_key(key) or _looks_like_secret_value(value)


def _expand_pem_redaction_secret(value: str) -> list[str]:
    items = [value]
    stripped = value.strip()
    if stripped and stripped != value:
        items.append(stripped)
    items.append(b64encode(value.encode("utf-8")).decode("ascii"))
    normalized = stripped + "\n"
    items.append(b64encode(normalized.encode("utf-8")).decode("ascii"))
    body_lines = [
        line.strip()
        for line in normalized.splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    for line in body_lines:
        if len(line) >= 16:
            items.append(line)
    joined = "".join(body_lines)
    if len(joined) >= 16:
        items.append(joined)
    return items


def _expand_redaction_secret(value: str) -> list[str]:
    if "-----BEGIN " in value and "PRIVATE KEY-----" in value:
        return _expand_pem_redaction_secret(value)
    items = [value]
    if value.startswith("{") and value.endswith("}"):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if isinstance(k, str) and isinstance(v, str) and _is_sensitive_env_entry(k, v):
                    items.append(v)
            return items
    _, sep, rhs = value.partition(":")
    if sep and rhs:
        items.append(rhs)
    return items


def _validate_git_token_secret(kind: str, raw_secret: str) -> str:
    if not raw_secret or len(raw_secret) > 4096:
        raise ValueError(f"{kind} token must be 1..4096 ASCII characters")
    if any(not 33 <= ord(char) <= 126 for char in raw_secret):
        raise ValueError(f"{kind} token must contain printable non-whitespace ASCII only")
    if ":" in raw_secret:
        user, _, token = raw_secret.partition(":")
        if not user or not token:
            raise ValueError(f"{kind} credential in 'user:token' format requires both parts")
    return raw_secret


def _validate_credential_secret(kind: str, raw_secret: str) -> str:
    try:
        if kind == "env_bundle":
            from app.adapters.deploy.compose_guard import validate_env_vars

            parsed = json.loads(raw_secret)
            if not isinstance(parsed, dict):
                raise ValueError("env_bundle secret must be a JSON object")
            validate_env_vars(parsed)
            return raw_secret
        if kind == LANGFUSE_CREDENTIAL_KIND:
            parse_langfuse_credential(raw_secret)
            return raw_secret
        if kind == "git_ssh":
            return validate_git_ssh_private_key(raw_secret)
        if kind in {"gitlab", "gitea"}:
            return _validate_git_token_secret(kind, raw_secret)
    except ValueError as exc:
        raise ServiceError(
            422, "VALIDATION_ERROR", f"Invalid {kind} credential: {exc}"
        ) from None
    return raw_secret


def _combine_ca_bundles(
    workspace_pem: str | None, extra_path: Path | None
) -> str | None:
    parts: list[str] = []
    if workspace_pem:
        parts.append(workspace_pem)
    if extra_path is not None:
        try:
            extra_pem = extra_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ServiceError(
                500, "MISCONFIGURED", f"Cannot read AOF_EXTRA_CA_BUNDLE_PATH: {exc}"
            ) from None
        if extra_pem.strip():
            parts.append(extra_pem)
    if not parts:
        return None
    try:
        return validate_ca_bundle_pem("\n".join(parts))
    except ValueError as exc:
        raise ServiceError(
            500, "MISCONFIGURED", f"Invalid configured CA bundle: {exc}"
        ) from None


def load_git_network_policy(
    db: Session, ctx: AccessContext, *, settings: Settings | None = None
) -> GitNetworkPolicy:
    row = db.execute(
        select(Workspace.git_settings_json, Workspace.jenkins_settings_json).where(
            Workspace.id == ctx.workspace_id
        )
    ).one_or_none()
    git_raw = row[0] if row else None
    jenkins_raw = row[1] if row else None
    parsed = GitSettings.model_validate(git_raw or {})
    cfg = settings or Settings()
    jenkins_ep = extract_endpoint_host_port(
        jenkins_raw.get("url") if isinstance(jenkins_raw, dict) else None
    )
    blocked = (jenkins_ep,) if jenkins_ep is not None else ()
    ca_bundle = _combine_ca_bundles(parsed.ca_bundle_pem, cfg.aof_extra_ca_bundle_path)
    return GitNetworkPolicy(
        allowed_hosts=tuple(parsed.allowed_hosts),
        allow_insecure_http_hosts=tuple(parsed.allow_insecure_http_hosts),
        ssh_known_hosts=parsed.ssh_known_hosts,
        ca_bundle_pem=ca_bundle,
        allow_private_networks=cfg.git_allow_private_networks,
        blocked_endpoints=blocked,
    )


def credential_digest(
    db: Session, ctx: AccessContext, credential_id: str | None
) -> str | None:
    if not credential_id:
        return None
    row = db.execute(
        select(Credential.key_version, Credential.ciphertext).where(
            Credential.workspace_id == ctx.workspace_id,
            Credential.id == credential_id,
        )
    ).one_or_none()
    if row is None:
        return "MISSING"
    return hashlib.sha256(f"{credential_id}:{row[0]}:{row[1]}".encode("utf-8")).hexdigest()


def redactor_for(state, ctx):
    with state.sessions() as db:
        rows = db.execute(
            select(Credential.id, Credential.ciphertext, Credential.key_version).where(
                Credential.workspace_id == ctx.workspace_id
            )
        ).all()
    values = []
    for identifier, ciphertext, version in rows:
        value = (
            state.secrets.open(ctx, identifier, SealedSecret(ciphertext, version))
            .get_secret_value()
            .decode()
        )
        values.extend(_expand_redaction_secret(value))
    path = jail_path(state.artifacts.root, f"{ctx.workspace_id}/redaction/retired.jsonl")
    if path.exists():
        for line in path.read_text(encoding="utf8").splitlines():
            entry = json.loads(line)
            sealed = SealedSecret(
                b64decode(entry["ciphertext"]).decode(), entry["key_version"]
            )
            try:
                value = state.secrets.open(ctx, entry["id"], sealed).get_secret_value().decode()
            except InvalidTag:
                continue
            values.extend(_expand_redaction_secret(value))
    return StreamingRedactor(values)


def retire_credential(root: Path, workspace_id: str, record: Credential):
    path = jail_path(root, f"{workspace_id}/redaction/retired.jsonl")
    entry = json.dumps({"id": record.id, "ciphertext": b64encode(record.ciphertext.encode()).decode(),
                        "key_version": record.key_version})
    with _history_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = path.read_text(encoding="utf8").splitlines() if path.exists() else []
        with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf8") as tmp:
            tmp.write("\n".join([*lines[-63:], entry]) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        Path(tmp.name).replace(path)


class Governance:
    def __init__(self, session: Session, secrets: SecretProvider):
        self.db = session
        self.secrets = secrets

    def _admin(self, ctx: AccessContext):
        if ctx.role != "admin":
            raise forbidden()

    def _page(self, query, table, view, page, size):
        total = self.db.execute(
            select(func.count()).select_from(query.subquery())
        ).scalar_one()
        rows = self.db.scalars(
            query.order_by(table.created_at.desc(), table.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
        return Page(
            items=[view.model_validate(r) for r in rows],
            total=total,
            page=page,
            page_size=size,
        )

    def workspaces(self, ctx: AccessContext, page: int, size: int):
        return self._page(
            select(Workspace).where(Workspace.id == ctx.workspace_id),
            Workspace,
            WorkspaceView,
            page,
            size,
        )

    def credentials(self, ctx: AccessContext, page: int, size: int):
        self._admin(ctx)
        return self._page(
            select(Credential).where(Credential.workspace_id == ctx.workspace_id),
            Credential,
            CredentialView,
            page,
            size,
        )

    def audit(
        self,
        ctx: AccessContext,
        page: int,
        size: int,
        operation: str | None,
        correlation_id: UUID | None,
        resource_id: UUID | None,
    ):
        self._admin(ctx)
        q = select(AuditEntry).where(AuditEntry.workspace_id == ctx.workspace_id)
        for column, value in (
            (AuditEntry.operation, operation),
            (AuditEntry.correlation_id, correlation_id),
            (AuditEntry.resource_id, resource_id),
        ):
            if value is not None:
                q = q.where(column == str(value))
        return self._page(q, AuditEntry, AuditView, page, size)

    def _credential(self, ctx: AccessContext, identifier: str) -> Credential:
        record = self.db.scalar(
            select(Credential).where(
                Credential.workspace_id == ctx.workspace_id, Credential.id == identifier
            )
        )
        if record is None:
            raise missing()
        return record

    def save_credential(
        self, ctx: AccessContext, data: Rotation, identifier: str | None = None, *, artifacts_root: Path | None = None
    ) -> CredentialView:
        self._admin(ctx)
        if isinstance(data, NewCredential) and identifier is None:
            record = Credential(
                id=new_id(),
                workspace_id=ctx.workspace_id,
                name=data.name,
                kind=data.kind,
            )
            self.db.add(record)
            operation = "POST /credentials"
        elif identifier:
            record = self._credential(ctx, identifier)
            # Fence active deployments against mid-flight credential rotation (F10).
            locked_env = self.db.scalar(
                select(DeploymentEnvironment.id)
                .outerjoin(
                    Project,
                    (Project.workspace_id == DeploymentEnvironment.workspace_id)
                    & (Project.id == DeploymentEnvironment.project_id),
                )
                .where(
                    DeploymentEnvironment.workspace_id == ctx.workspace_id,
                    DeploymentEnvironment.locked_by_release_id.is_not(None),
                    or_(
                        DeploymentEnvironment.env_credential_id == record.id,
                        DeploymentEnvironment.ssh_credential_id == record.id,
                        Project.credential_id == record.id,
                        Project.webhook_credential_id == record.id,
                    ),
                )
                .limit(1)
            )
            if locked_env is not None:
                raise ServiceError(
                    409,
                    "ENVIRONMENT_LOCKED",
                    "Cannot rotate credential while an active deployment holds an environment lock",
                )
            operation = "PUT /credentials/{id}"
        else:
            raise ValueError("Missing credential identifier")
        raw_secret = _validate_credential_secret(
            record.kind, data.secret.get_secret_value()
        )
        sealed = self.secrets.seal(
            ctx, record.id, SecretBytes(raw_secret.encode())
        )
        if identifier:
            if artifacts_root is None:
                raise ValueError("Artifact root required for rotation")
            retire_credential(artifacts_root, ctx.workspace_id, record)
        record.ciphertext, record.key_version = sealed.ciphertext, sealed.key_version
        record.updated_at = utcnow()
        append(self.db, ctx, operation, "credential", record.id)
        self.db.flush()
        response = CredentialView.model_validate(record)
        self.db.commit()
        return response

    def _validate_observability_settings(
        self, ctx: AccessContext, data: ObservabilitySettings
    ) -> None:
        if data.enabled and data.provider == "langfuse":
            if not data.base_url or not data.credential_id:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "Enabled Langfuse integration requires base_url and a 'langfuse' credential",
                )
        if data.base_url:
            try:
                validate_outbound_url(data.base_url, allow_operator_local=True)
            except ValueError:
                raise ServiceError(
                    422, "VALIDATION_ERROR", "Invalid observability endpoint"
                ) from None
        if data.credential_id:
            credential = self._credential(ctx, str(data.credential_id))
            if credential.kind not in OBSERVABILITY_CREDENTIAL_KINDS:
                raise ServiceError(422, "VALIDATION_ERROR", "Incompatible credential kind")

    def _validate_jenkins_or_model_settings(
        self,
        ctx: AccessContext,
        kind: Literal["jenkins", "models"],
        data: JenkinsSettings | ModelSettings,
    ) -> None:
        if isinstance(data, ModelSettings):
            seen_names: set[str] = set()
            for profile in data.profiles or []:
                normalized_name = profile.name.strip().casefold()
                if not normalized_name:
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Model profile name is required"
                    )
                if normalized_name in seen_names:
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Duplicate model profile name"
                    )
                seen_names.add(normalized_name)
        integrations = [data] if isinstance(data, JenkinsSettings) else (data.profiles or [])
        for integration in integrations:
            endpoint = (
                integration.url
                if isinstance(integration, JenkinsSettings)
                else integration.endpoint
            )
            if endpoint:
                if getattr(integration, "is_local", False) and not is_local_endpoint(endpoint):
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Local model profile requires a loopback or private LAN endpoint",
                    )
                try:
                    validate_outbound_url(
                        endpoint,
                        allow_operator_local=True,
                        model_endpoint=(
                            not isinstance(integration, JenkinsSettings)
                            and not getattr(integration, "is_local", False)
                        ),
                    )
                except ValueError:
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Invalid integration endpoint"
                    ) from None
        allowed = JENKINS_CREDENTIAL_KINDS if kind == "jenkins" else MODEL_CREDENTIAL_KINDS
        for integration in integrations:
            if integration.credential_id:
                credential = self._credential(ctx, str(integration.credential_id))
                if credential.kind not in allowed:
                    raise ServiceError(422, "VALIDATION_ERROR", "Incompatible credential kind")

    def _validate_git_settings(
        self, workspace: Workspace, data: GitSettings
    ) -> None:
        jenkins_raw = workspace.jenkins_settings_json
        jenkins_ep = extract_endpoint_host_port(
            jenkins_raw.get("url") if isinstance(jenkins_raw, dict) else None
        )
        if jenkins_ep is None:
            return
        j_host, j_port = jenkins_ep
        exact_target = f"[{j_host}]:{j_port}" if ":" in j_host else f"{j_host}:{j_port}"
        for entry in data.allowed_hosts:
            if entry == exact_target or (entry == j_host and j_port in {80, 443, 22}):
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "Allowed Git hosts cannot target the configured Jenkins endpoint",
                )

    def _handle_git_settings(
        self,
        ctx: AccessContext,
        workspace: Workspace,
        data: GitSettings | None,
    ):
        if isinstance(data, GitSettings):
            if ctx.principal.machine:
                raise forbidden()
            self._validate_git_settings(workspace, data)
            workspace.git_settings_json = data.model_dump(mode="json")
            append(
                self.db,
                ctx,
                "PUT /settings/git",
                "workspace",
                ctx.workspace_id,
                {
                    "allowed_hosts_count": len(data.allowed_hosts),
                    "allow_insecure_http_count": len(data.allow_insecure_http_hosts),
                    "has_ssh_known_hosts": bool(data.ssh_known_hosts),
                    "has_ca_bundle_pem": bool(data.ca_bundle_pem),
                },
            )
            self.db.commit()
            return data
        return GitSettings.model_validate(
            workspace.git_settings_json or {}
        ).model_dump(mode="json")

    def settings(
        self,
        ctx: AccessContext,
        kind: Literal["jenkins", "models", "observability", "git"],
        data: JenkinsSettings | ModelSettings | ObservabilitySettings | GitSettings | None = None,
    ):
        self._admin(ctx)
        workspace = self.db.scalars(
            select(Workspace).where(Workspace.id == ctx.workspace_id)
        ).one()
        if kind == "git":
            return self._handle_git_settings(
                ctx, workspace, data if isinstance(data, GitSettings) else None
            )
        if kind == "observability":
            if isinstance(data, ObservabilitySettings):
                self._validate_observability_settings(ctx, data)
                workspace.observability_settings_json = data.model_dump(mode="json")
                append(self.db, ctx, "PUT /settings/observability", "workspace", ctx.workspace_id)
                self.db.commit()
                return data
            return ObservabilitySettings.model_validate(
                workspace.observability_settings_json or {}
            ).model_dump(mode="json")
        if (
            isinstance(data, ModelSettings)
            and "diagnostic_routing" not in data.model_fields_set
        ):
            routing = (workspace.model_settings_json or {}).get("diagnostic_routing")
            if routing is not None:
                try:
                    data = ModelSettings.model_validate(
                        {**data.model_dump(mode="json"), "diagnostic_routing": routing}
                    )
                except ValueError:
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Invalid saved diagnostic model routing"
                    ) from None
        if isinstance(data, (JenkinsSettings, ModelSettings)):
            self._validate_jenkins_or_model_settings(ctx, kind, data)
        attr = "jenkins_settings_json" if kind == "jenkins" else "model_settings_json"
        if data:
            setattr(workspace, attr, data.model_dump(mode="json"))
            append(self.db, ctx, "PUT /settings/" + kind, "workspace", ctx.workspace_id)
            self.db.commit()
            return data
        if kind == "models":
            return ModelSettings.model_validate(workspace.model_settings_json or {}).model_dump(mode="json")
        return getattr(workspace, attr)

    def test_observability(
        self, ctx: AccessContext, observability: ObservabilityProvider
    ) -> ObservabilityConnectionView:
        self._admin(ctx)
        current = ObservabilitySettings.model_validate(
            self.settings(ctx, "observability") or {}
        )
        self.db.commit()
        status = observability.test_connection(ctx)
        append(self.db, ctx, "POST /settings/observability/test", "workspace", ctx.workspace_id)
        self.db.commit()
        return ObservabilityConnectionView(
            connected=status.connected,
            provider=current.provider,
            checked_at=utcnow(),
            detail=status.detail,
        )
