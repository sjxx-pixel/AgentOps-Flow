from datetime import timedelta
import json
from pathlib import Path
import re
from uuid import UUID

from cryptography.exceptions import InvalidTag
from pydantic import SecretBytes
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.adapters.deploy.compose_guard import (
    normalize_bind_prefixes,
    validate_compose_relpath,
    validate_env_vars,
    validate_probe_path,
    validate_remote_dir,
    validate_service_name,
    validate_ssh_target,
)
from app.adapters.protocols import SealedSecret, SecretProvider
from app.core.context import AccessContext
from app.core.db import immediate_write_transaction, one, page_rows, scoped
from app.core.errors import ServiceError, forbidden, missing
from app.core.redaction import Redactor
from app.domains.audit import append
from app.domains.projects import load_project
from app.domains.workspaces.governance import retire_credential
from app.models import Credential, DeploymentEnvironment, Release
from app.models.base import new_id, utcnow
from app.schemas.deployments import (
    EnvironmentCreate,
    EnvironmentDecommission,
    EnvironmentPatch,
    EnvironmentView,
    normalize_compose_options,
)
from app.domains.deployments.persistence_policy import (
    extract_migration_digest,
    normalize_persistence_policy,
)
from .cleanup import ACTIVE_RELEASE_STATUSES


def environment(db, ctx, identifier):
    return one(
        db,
        scoped(ctx, DeploymentEnvironment).where(
            DeploymentEnvironment.id == identifier
        ),
    )


def _open_env_bundle(
    db: Session,
    ctx: AccessContext,
    secrets: SecretProvider | None,
    env_credential_id: str | None,
) -> dict[str, str]:
    if not env_credential_id or secrets is None:
        return {}
    row = db.execute(
        select(Credential.ciphertext, Credential.key_version).where(
            Credential.workspace_id == ctx.workspace_id,
            Credential.id == env_credential_id,
            Credential.kind == "env_bundle",
        )
    ).one_or_none()
    if not row:
        return {}
    try:
        raw = (
            secrets.open(ctx, env_credential_id, SealedSecret(*row))
            .get_secret_value()
            .decode("utf-8")
        )
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except (InvalidTag, ValueError):
        return {}
    return {}


def _env_keys_for(
    db: Session,
    ctx: AccessContext,
    secrets: SecretProvider | None,
    env_credential_id: str | None,
) -> list[str]:
    return sorted(_open_env_bundle(db, ctx, secrets, env_credential_id).keys())


def _merge_env_bundle_update(
    existing: dict[str, str],
    *,
    env_vars: dict[str, str] | None,
    mode: str,
    remove_env_keys: list[str] | None,
) -> dict[str, str]:
    remove_set: set[str] = set()
    if remove_env_keys is not None:
        for raw_key in remove_env_keys:
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError("remove_env_keys must contain non-empty variable names")
            remove_set.add(raw_key.strip())
    incoming = validate_env_vars(env_vars) if env_vars is not None else {}
    overlap = sorted(remove_set.intersection(incoming.keys()))
    if overlap:
        raise ValueError(
            f"Environment variable(s) cannot be both updated and removed: {', '.join(overlap)}"
        )
    merged = dict(incoming) if mode == "REPLACE" else dict(existing)
    for key in remove_set:
        merged.pop(key, None)
    if mode != "REPLACE":
        merged.update(incoming)
    return validate_env_vars(merged)


def _apply_compose_options_patch(
    row: DeploymentEnvironment, data: EnvironmentPatch, fields: set[str]
) -> None:
    candidate = (
        data.compose_options if "compose_options" in fields else row.compose_options_json
    )
    try:
        row.compose_options_json = normalize_compose_options(
            candidate,
            deploy_mode=row.deploy_mode,
            entry_service=row.entry_service,
            protection_level=row.protection_level,
        )
    except ValueError as exc:
        raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None


def _apply_env_bundle_patch(
    db: Session,
    ctx: AccessContext,
    row: DeploymentEnvironment,
    data: EnvironmentPatch,
    fields: set[str],
    secrets: SecretProvider | None,
    artifacts_root: Path | None,
) -> None:
    has_env_vars = "env_vars" in fields and data.env_vars is not None
    has_remove_keys = "remove_env_keys" in fields and bool(data.remove_env_keys)
    if not has_env_vars and not has_remove_keys:
        return
    if secrets is None:
        raise ServiceError(500, "INTERNAL_ERROR", "SecretProvider unavailable")
    try:
        existing = _open_env_bundle(db, ctx, secrets, row.env_credential_id)
        merged = _merge_env_bundle_update(
            existing,
            env_vars=data.env_vars if has_env_vars else None,
            mode=data.env_vars_mode,
            remove_env_keys=data.remove_env_keys if has_remove_keys else None,
        )
        row.env_credential_id = _seal_env_bundle(
            db,
            ctx,
            secrets,
            artifacts_root,
            row.compose_project_name[-20:],
            row.env_credential_id,
            merged,
        )
    except ValueError as exc:
        raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None


def environment_view(
    db: Session,
    ctx: AccessContext,
    row: DeploymentEnvironment,
    secrets: SecretProvider | None = None,
) -> EnvironmentView:
    view = EnvironmentView.model_validate(row)
    view.env_keys = _env_keys_for(db, ctx, secrets, row.env_credential_id)
    return view


def list_environments(
    db, ctx, project_id, page, size, secrets: SecretProvider | None = None
):
    load_project(db, ctx, project_id)
    query = scoped(ctx, DeploymentEnvironment).where(
        DeploymentEnvironment.project_id == project_id
    )
    return page_rows(
        db,
        query.order_by(DeploymentEnvironment.name),
        page,
        size,
        lambda row: environment_view(db, ctx, row, secrets),
    )


def _verify_ssh_credential(db: Session, ctx: AccessContext, ssh_cred_id: str | None):
    if ssh_cred_id is None:
        return
    kind = db.scalar(
        select(Credential.kind).where(
            Credential.workspace_id == ctx.workspace_id,
            Credential.id == ssh_cred_id,
        )
    )
    if kind is None:
        raise missing()
    if kind != "ssh":
        raise ServiceError(
            422, "VALIDATION_ERROR", "ssh_credential_id must reference an 'ssh' Credential"
        )


def _seal_env_bundle(
    db: Session,
    ctx: AccessContext,
    secrets: SecretProvider,
    artifacts_root: Path | None,
    env_name: str,
    existing_cred_id: str | None,
    env_vars: dict[str, str],
) -> str | None:
    cleaned = validate_env_vars(env_vars)
    if not cleaned and not existing_cred_id:
        return None
    payload = json.dumps(cleaned, sort_keys=True).encode("utf-8")
    now = utcnow()
    if existing_cred_id:
        cred = db.scalar(
            select(Credential).where(
                Credential.workspace_id == ctx.workspace_id,
                Credential.id == existing_cred_id,
                Credential.kind == "env_bundle",
            )
        )
        if cred is None:
            existing_cred_id = None
        else:
            if artifacts_root is not None:
                retire_credential(artifacts_root, ctx.workspace_id, cred)
            sealed = secrets.seal(ctx, cred.id, SecretBytes(payload))
            cred.ciphertext = sealed.ciphertext
            cred.key_version = sealed.key_version
            cred.updated_at = now
            db.flush()
            return cred.id
    cred_id = new_id()
    sealed = secrets.seal(ctx, cred_id, SecretBytes(payload))
    cred = Credential(
        id=cred_id,
        workspace_id=ctx.workspace_id,
        name=f"env-bundle-{env_name}-{cred_id[:8]}",
        kind="env_bundle",
        ciphertext=sealed.ciphertext,
        key_version=sealed.key_version,
        updated_at=now,
    )
    db.add(cred)
    db.flush()
    return cred.id


def _normalize_protection_policy(
    name: str,
    protection_level: str,
    require_manual_approval: bool,
    require_evaluation: bool,
    allow_skipped_gate: bool,
    *,
    promoted_to_protected: bool = False,
    explicit_allow_skipped: bool = False,
) -> tuple[str, bool, bool, bool]:
    is_prod = name.strip().lower() in {"prod", "production"}
    if is_prod:
        require_manual_approval = True
        if protection_level != "PROTECTED":
            raise ServiceError(
                422, "VALIDATION_ERROR", "Production environments must remain PROTECTED"
            )
    if promoted_to_protected and not explicit_allow_skipped:
        allow_skipped_gate = False
    if require_evaluation and allow_skipped_gate:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "require_evaluation cannot be combined with allow_skipped_gate",
        )
    return protection_level, require_manual_approval, require_evaluation, allow_skipped_gate


def create_environment(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    data: EnvironmentCreate,
    secrets: SecretProvider | None = None,
    artifacts_root: Path | None = None,
):
    if ctx.role != "admin":
        raise forbidden()
    load_project(db, ctx, project_id)
    name = data.name.strip()
    slug = re.sub("[^a-z0-9]+", "-", name.lower()).strip("-")[:20]
    if not slug:
        raise ServiceError(
            422, "VALIDATION_ERROR", "Name needs a Compose-compatible slug"
        )
    ssh_cred_str = str(data.ssh_credential_id) if data.ssh_credential_id else None
    _verify_ssh_credential(db, ctx, ssh_cred_str)
    compose_project_name = (
        f"aof-target-{UUID(ctx.workspace_id).hex[:8]}-{UUID(project_id).hex[:8]}-{slug}"
    )
    remote_dir = data.remote_deploy_dir
    if data.target_type == "REMOTE_SSH_COMPOSE" and not remote_dir:
        remote_dir = f"/opt/agentopsflow/{compose_project_name}"
    env_cred_id = None
    if data.env_vars:
        if secrets is None:
            raise ServiceError(500, "INTERNAL_ERROR", "SecretProvider unavailable")
        env_cred_id = _seal_env_bundle(
            db, ctx, secrets, artifacts_root, slug, None, data.env_vars
        )
    ready_path = data.ready_path
    if (
        data.deploy_mode == "MANAGED_IMAGE"
        and "ready_path" not in data.model_fields_set
        and data.probe_mode == "HTTP"
    ):
        ready_path = "/ready"
    protection_level, require_manual_approval, require_evaluation, allow_skipped_gate = (
        _normalize_protection_policy(
            name,
            data.protection_level or "STANDARD",
            data.require_manual_approval,
            data.require_evaluation,
            bool(data.allow_skipped_gate),
        )
    )
    persistence_policy_json = None
    if data.persistence_policy is not None:
        try:
            persistence_policy_json = normalize_persistence_policy(
                data.persistence_policy, data.allowed_bind_prefixes
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
        if extract_migration_digest(persistence_policy_json) and ctx.principal.machine:
            raise forbidden()
    try:
        compose_options_json = normalize_compose_options(
            data.compose_options,
            deploy_mode=data.deploy_mode,
            entry_service=data.entry_service,
            protection_level=protection_level,
        )
    except ValueError as exc:
        raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    row = DeploymentEnvironment(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        name=name,
        deploy_mode=data.deploy_mode,
        target_type=data.target_type,
        compose_file=data.compose_file,
        entry_service=data.entry_service,
        container_port=data.container_port,
        probe_mode=data.probe_mode,
        health_path=data.health_path,
        ready_path=ready_path,
        env_credential_id=env_cred_id,
        allowed_bind_prefixes_json=data.allowed_bind_prefixes,
        ssh_host=data.ssh_host,
        ssh_port=data.ssh_port,
        ssh_user=data.ssh_user,
        ssh_credential_id=ssh_cred_str,
        ssh_known_hosts=data.ssh_known_hosts,
        remote_deploy_dir=remote_dir,
        require_manual_approval=require_manual_approval,
        protection_level=protection_level,
        minimum_evidence_trust=data.minimum_evidence_trust,
        require_evaluation=require_evaluation,
        allow_skipped_gate=allow_skipped_gate,
        persistence_policy_json=persistence_policy_json,
        compose_options_json=compose_options_json,
        compose_project_name=compose_project_name,
    )
    db.add(row)
    db.flush()
    append(db, ctx, "POST /projects/{id}/environments", "deployment_environment", row.id)
    db.commit()
    return environment_view(db, ctx, row, secrets)


def patch_environment(
    db: Session,
    ctx: AccessContext,
    identifier: str,
    data: EnvironmentPatch,
    secrets: SecretProvider | None = None,
    artifacts_root: Path | None = None,
) -> EnvironmentView:
    if ctx.role != "admin":
        raise forbidden()
    row = environment(db, ctx, identifier)
    if row.version_no != data.version_no:
        raise ServiceError(409, "STALE_VERSION", "Environment version has changed")
    check_owner(row, None)
    fields = data.model_fields_set
    previous_protection = row.protection_level
    next_manual = (
        data.require_manual_approval
        if "require_manual_approval" in fields and data.require_manual_approval is not None
        else row.require_manual_approval
    )
    next_protection = (
        data.protection_level
        if "protection_level" in fields and data.protection_level is not None
        else row.protection_level
    )
    next_require_eval = (
        data.require_evaluation
        if "require_evaluation" in fields and data.require_evaluation is not None
        else row.require_evaluation
    )
    explicit_allow_skipped = (
        "allow_skipped_gate" in fields and data.allow_skipped_gate is not None
    )
    next_allow_skipped = (
        bool(data.allow_skipped_gate)
        if explicit_allow_skipped
        else row.allow_skipped_gate
    )
    (
        row.protection_level,
        row.require_manual_approval,
        row.require_evaluation,
        row.allow_skipped_gate,
    ) = _normalize_protection_policy(
        row.name,
        next_protection,
        next_manual,
        next_require_eval,
        next_allow_skipped,
        promoted_to_protected=(
            previous_protection != "PROTECTED" and next_protection == "PROTECTED"
        ),
        explicit_allow_skipped=explicit_allow_skipped,
    )
    if "minimum_evidence_trust" in fields and data.minimum_evidence_trust is not None:
        row.minimum_evidence_trust = data.minimum_evidence_trust
    if "deploy_mode" in fields and data.deploy_mode is not None:
        row.deploy_mode = data.deploy_mode
    if "target_type" in fields and data.target_type is not None:
        row.target_type = data.target_type
    if "compose_file" in fields and data.compose_file is not None:
        try:
            row.compose_file = validate_compose_relpath(data.compose_file)
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    if "entry_service" in fields:
        try:
            row.entry_service = (
                validate_service_name(data.entry_service)
                if data.entry_service and data.entry_service.strip()
                else None
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    if "container_port" in fields and data.container_port is not None:
        row.container_port = data.container_port
    if "probe_mode" in fields and data.probe_mode is not None:
        row.probe_mode = data.probe_mode
    if "health_path" in fields and data.health_path is not None:
        try:
            hp = validate_probe_path(data.health_path)
            if not hp:
                raise ValueError("health_path cannot be empty")
            row.health_path = hp
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    if "ready_path" in fields:
        try:
            row.ready_path = validate_probe_path(data.ready_path)
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    if "allowed_bind_prefixes" in fields and data.allowed_bind_prefixes is not None:
        try:
            row.allowed_bind_prefixes_json = normalize_bind_prefixes(
                data.allowed_bind_prefixes
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    if "ssh_host" in fields:
        row.ssh_host = data.ssh_host
    if "ssh_port" in fields and data.ssh_port is not None:
        row.ssh_port = data.ssh_port
    if "ssh_user" in fields:
        row.ssh_user = data.ssh_user
    if "ssh_credential_id" in fields:
        ssh_cred_str = str(data.ssh_credential_id) if data.ssh_credential_id else None
        _verify_ssh_credential(db, ctx, ssh_cred_str)
        row.ssh_credential_id = ssh_cred_str
    if "ssh_known_hosts" in fields:
        row.ssh_known_hosts = data.ssh_known_hosts
    if "remote_deploy_dir" in fields:
        try:
            row.remote_deploy_dir = (
                validate_remote_dir(data.remote_deploy_dir)
                if data.remote_deploy_dir and data.remote_deploy_dir.strip()
                else None
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    if row.deploy_mode == "REPO_COMPOSE" and not row.entry_service:
        raise ServiceError(
            422, "VALIDATION_ERROR", "entry_service is required in REPO_COMPOSE mode"
        )
    if row.target_type == "REMOTE_SSH_COMPOSE":
        if (
            not row.ssh_host
            or not row.ssh_user
            or not row.ssh_credential_id
            or not row.ssh_known_hosts
        ):
            raise ServiceError(
                422,
                "VALIDATION_ERROR",
                "ssh_host, ssh_user, ssh_credential_id, and ssh_known_hosts are required for REMOTE_SSH_COMPOSE",
            )
        try:
            h, u, kh = validate_ssh_target(
                row.ssh_host, row.ssh_user, row.ssh_known_hosts
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
        row.ssh_host, row.ssh_user, row.ssh_known_hosts = h, u, kh
        if not row.remote_deploy_dir:
            row.remote_deploy_dir = f"/opt/agentopsflow/{row.compose_project_name}"
    if "persistence_policy" in fields:
        try:
            normalized_policy = normalize_persistence_policy(
                data.persistence_policy,
                list(row.allowed_bind_prefixes_json or []),
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
        old_mig = extract_migration_digest(row.persistence_policy_json)
        new_mig = extract_migration_digest(normalized_policy)
        if old_mig != new_mig and ctx.principal.machine:
            raise forbidden()
        row.persistence_policy_json = normalized_policy
    elif row.persistence_policy_json is not None and "allowed_bind_prefixes" in fields:
        try:
            row.persistence_policy_json = normalize_persistence_policy(
                row.persistence_policy_json,
                list(row.allowed_bind_prefixes_json or []),
            )
        except ValueError as exc:
            raise ServiceError(422, "VALIDATION_ERROR", str(exc)) from None
    _apply_compose_options_patch(row, data, fields)
    _apply_env_bundle_patch(db, ctx, row, data, fields, secrets, artifacts_root)
    row.version_no += 1
    append(db, ctx, "PATCH /environments/{id}", "deployment_environment", row.id)
    db.flush()
    db.commit()
    return environment_view(db, ctx, row, secrets)


def decommission_environment(
    db: Session,
    ctx: AccessContext,
    identifier: str,
    data: EnvironmentDecommission,
    secrets: SecretProvider | None = None,
) -> EnvironmentView:
    """Explicit human-admin decommission clearing the active healthy release pointer."""
    if ctx.role != "admin" or ctx.principal.machine:
        raise forbidden()
    cleaned_reason = data.reason.strip()
    if not data.confirm_external_stopped or len(cleaned_reason) < 3:
        raise ServiceError(
            422,
            "VALIDATION_ERROR",
            "Environment decommissioning requires confirm_external_stopped=True and an explicit audit reason",
        )
    safe_reason = Redactor().redact(cleaned_reason[:256])
    try:
        with immediate_write_transaction(db):
            row = one(
                db,
                scoped(ctx, DeploymentEnvironment)
                .where(DeploymentEnvironment.id == identifier)
                .with_for_update(),
            )
            if row.version_no != data.version_no:
                raise ServiceError(
                    409, "STALE_VERSION", "Environment version has changed"
                )
            check_owner(row, None)
            active_release = db.scalar(
                scoped(ctx, Release)
                .where(
                    Release.environment_id == row.id,
                    Release.status.in_(ACTIVE_RELEASE_STATUSES),
                )
                .limit(1)
            )
            if active_release is not None:
                raise ServiceError(
                    409,
                    "ACTIVE_RELEASE",
                    "Cannot decommission environment while an in-progress or pending-approval release exists",
                )
            if row.current_healthy_release_id is None:
                raise ServiceError(
                    409,
                    "ALREADY_DECOMMISSIONED",
                    "Environment has no active healthy release to decommission",
                )
            previous_release_id = row.current_healthy_release_id
            row.current_healthy_release_id = None
            append(
                db,
                ctx,
                "POST /environments/{id}/decommission",
                "deployment_environment",
                row.id,
                details={
                    "project_id": row.project_id,
                    "environment_name": row.name,
                    "previous_healthy_release_id": previous_release_id,
                    "reason": safe_reason,
                    "confirm_external_stopped": True,
                },
            )
            db.flush()
            view = environment_view(db, ctx, row, secrets)
            db.commit()
            return view
    except StaleDataError as exc:
        db.rollback()
        raise ServiceError(
            409, "STALE_VERSION", "Environment version has changed"
        ) from exc


def locked():
    return ServiceError(
        409, "ENVIRONMENT_LOCKED", "Environment has an active deployment"
    )


def check_owner(env, expected):
    if env.locked_by_bootstrap_job_id is not None or env.locked_by_release_id != expected:
        raise locked()


def set_owner(env, expected, owner):
    # SQLAlchemy's version_id_col adds the observed version to this row's UPDATE.
    check_owner(env, expected)
    env.locked_by_release_id = owner
    env.locked_until = utcnow() + timedelta(seconds=60) if owner else None


def check_bootstrap_owner(env, expected):
    if env.locked_by_release_id is not None or env.locked_by_bootstrap_job_id != expected:
        raise locked()


def set_bootstrap_owner(env, expected, owner):
    check_bootstrap_owner(env, expected)
    env.locked_by_bootstrap_job_id = owner
    env.locked_until = utcnow() + timedelta(seconds=120) if owner else None
