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
from app.adapters.deploy.compose_guard import validate_env_vars
from app.adapters.protocols import SealedSecret, SecretProvider
from app.core.context import AccessContext
from app.core.errors import ServiceError, forbidden, missing
from app.core.eval_policy import is_local_endpoint
from app.core.redaction import TOKENS, StreamingRedactor
from app.core.security_guards import jail_path, validate_outbound_url
from app.domains.audit import append
from app.models import AuditEntry, Credential, DeploymentEnvironment, Project, Workspace
from app.models.base import new_id, utcnow
from app.schemas.governance import (
    CredentialView,
    NewCredential,
    Rotation,
    JenkinsSettings,
    ModelSettings,
    WorkspaceView,
    Page,
    AuditView,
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


def _expand_redaction_secret(value: str) -> list[str]:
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
        raw_secret = data.secret.get_secret_value()
        if record.kind == "env_bundle":
            try:
                parsed = json.loads(raw_secret)
                if not isinstance(parsed, dict):
                    raise ValueError("env_bundle secret must be a JSON object")
                validate_env_vars(parsed)
            except ValueError as exc:
                raise ServiceError(
                    422, "VALIDATION_ERROR", f"Invalid env_bundle credential: {exc}"
                ) from None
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

    def settings(
        self,
        ctx: AccessContext,
        kind: Literal["jenkins", "models"],
        data: JenkinsSettings | ModelSettings | None = None,
    ):
        self._admin(ctx)
        workspace = self.db.scalars(
            select(Workspace).where(Workspace.id == ctx.workspace_id)
        ).one()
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
        integrations = [data] if isinstance(data, JenkinsSettings) else (data.profiles if data else [])
        for integration in integrations or []:
            endpoint = integration.url if isinstance(integration, JenkinsSettings) else integration.endpoint
            if endpoint:
                if getattr(integration, "is_local", False) and not is_local_endpoint(
                    endpoint
                ):
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Local model profile requires a loopback or private LAN endpoint",
                    )
                try:
                    validate_outbound_url(
                        endpoint, allow_operator_local=True
                    )
                except ValueError:
                    raise ServiceError(
                        422, "VALIDATION_ERROR", "Invalid integration endpoint"
                    ) from None
        for integration in integrations or []:
            if integration.credential_id:
                credential = self._credential(ctx, str(integration.credential_id))
                allowed = {'jenkins'} if kind == 'jenkins' else {'model', 'llm'}
                if credential.kind not in allowed:
                    raise ServiceError(422, 'VALIDATION_ERROR', 'Incompatible credential kind')
        attr = "jenkins_settings_json" if kind == "jenkins" else "model_settings_json"
        if data:
            setattr(workspace, attr, data.model_dump(mode="json"))
            append(self.db, ctx, "PUT /settings/" + kind, "workspace", ctx.workspace_id)
            self.db.commit()
            return data
        if kind == "models":
            return ModelSettings.model_validate(workspace.model_settings_json or {}).model_dump(mode="json")
        return getattr(workspace, attr)
