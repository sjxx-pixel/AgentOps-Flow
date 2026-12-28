"""Cryptographically verified GitHub, Gitee, GitLab, and Gitea inbound Webhooks."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import time
from typing import Any

from cryptography.exceptions import InvalidTag
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.git import ProjectGitProvider
from app.adapters.protocols import RepoRef, SealedSecret, SecretProvider
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError, forbidden, missing
from app.core.idempotency import Acceptance, IdempotencyService
from app.domains.deployments.releases import resolve_effective_automation_policy
from app.domains.pipelines.authority import (
    authority_input_for,
    validate_execution_authority,
)
from app.domains.pipelines.runs import create_run_intent
from app.domains.projects import require_git_binding
from app.domains.workspaces.governance import credential_digest
from app.domains.workspaces.membership import resolve as resolve_membership
from app.models import (
    Credential,
    IdempotencyRecord,
    PipelineBlueprint,
    Project,
    User,
)
from app.models.base import new_id
from app.schemas.runs import RunView

MAX_WEBHOOK_BYTES = 1024 * 1024
GITEE_MAX_TIMESTAMP_SKEW_SECONDS = 300


@dataclass(frozen=True)
class _ParsedWebhook:
    event_name: str
    payload: dict[str, Any]
    branch: str | None
    commit_sha: str | None
    skip_reason: str | None
    delivery_id: str
    gitee_ts_raw: str | None = None


def _unauthenticated(message: str = "Invalid webhook signature") -> ServiceError:
    return ServiceError(401, "UNAUTHENTICATED", message)


def verify_github_signature(
    secret: bytes, raw_body: bytes, signature_header: str | None
) -> None:
    if not signature_header or not signature_header.startswith("sha256="):
        raise _unauthenticated("Missing X-Hub-Signature-256 header")
    expected = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature_header.strip(), expected):
        raise _unauthenticated("GitHub webhook HMAC mismatch")


def verify_gitea_signature(
    secret: bytes,
    raw_body: bytes,
    gitea_signature: str | None,
    hub_signature: str | None = None,
) -> None:
    expected_hex = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    if gitea_signature:
        sig = gitea_signature.strip().removeprefix("sha256=").lower()
        if hmac.compare_digest(sig, expected_hex):
            return
        raise _unauthenticated("Gitea webhook HMAC mismatch")
    if hub_signature and hub_signature.strip().startswith("sha256="):
        if hmac.compare_digest(
            hub_signature.strip().lower(), "sha256=" + expected_hex
        ):
            return
        raise _unauthenticated("Gitea webhook HMAC mismatch")
    raise _unauthenticated("Missing X-Gitea-Signature header")


def verify_gitlab_signature(secret: bytes, token_header: str | None) -> None:
    if not token_header or not token_header.strip():
        raise _unauthenticated("Missing X-Gitlab-Token header")
    secret_str = secret.decode("utf-8", errors="replace")
    if not hmac.compare_digest(token_header.strip(), secret_str):
        raise _unauthenticated("GitLab webhook token mismatch")


def verify_gitee_signature(
    secret: bytes, token_header: str | None, timestamp_header: str | None
) -> None:
    if not token_header:
        raise _unauthenticated("Missing X-Gitee-Token header")
    token = token_header.strip()
    secret_str = secret.decode("utf-8", errors="replace")
    # Mode 1: Gitee HMAC-SHA256 signing key (timestamp + "\n" + secret)
    if timestamp_header and timestamp_header.strip():
        ts_raw = timestamp_header.strip()
        try:
            ts_val = int(ts_raw)
            # Gitee sends milliseconds or seconds depending on API version
            ts_sec = ts_val / 1000.0 if ts_val > 10_000_000_000 else float(ts_val)
            if abs(time.time() - ts_sec) <= GITEE_MAX_TIMESTAMP_SKEW_SECONDS:
                sign_payload = f"{ts_raw}\n{secret_str}".encode("utf-8")
                expected_b64 = base64.b64encode(
                    hmac.new(secret, sign_payload, hashlib.sha256).digest()
                ).decode("ascii")
                if hmac.compare_digest(token, expected_b64):
                    return
        except ValueError:
            pass
    # Mode 2: Gitee WebHook password/token exact match
    if hmac.compare_digest(token, secret_str):
        return
    raise _unauthenticated("Gitee webhook signature/token mismatch")


def _extract_github_event(
    event_name: str, payload: dict[str, Any]
) -> tuple[str | None, str | None, str | None]:
    norm = event_name.strip().lower()
    if norm == "ping":
        return None, None, "pong"
    if norm == "push":
        if payload.get("deleted") is True:
            return None, None, "Branch deletion ignored"
        ref = str(payload.get("ref") or "")
        after = str(payload.get("after") or "")
        if not ref.startswith("refs/heads/") or not after or set(after) == {"0"}:
            return None, None, "Non-branch or empty push ignored"
        return ref.removeprefix("refs/heads/"), after.lower(), None
    if norm == "pull_request":
        pr = payload.get("pull_request")
        if (
            payload.get("action") == "closed"
            and isinstance(pr, dict)
            and pr.get("merged") is True
        ):
            base = pr.get("base") or {}
            branch = str(base.get("ref") or "")
            sha = str(
                pr.get("merge_commit_sha")
                or pr.get("merged_commit_id")
                or (pr.get("head") or {}).get("sha")
                or ""
            )
            if branch and sha:
                return branch, sha.lower(), None
        return None, None, "Unmerged pull_request event ignored"
    return None, None, f"Unsupported webhook event '{event_name}'"


def _extract_gitee_event(
    event_name: str, payload: dict[str, Any]
) -> tuple[str | None, str | None, str | None]:
    norm = event_name.strip().lower()
    if norm in {"ping", "note hook"}:
        return None, None, "pong"
    if "push" in norm:
        ref = str(payload.get("ref") or "")
        after = str(payload.get("after") or "")
        if not ref.startswith("refs/heads/") or not after or set(after) == {"0"}:
            return None, None, "Non-branch or deleted push ignored"
        return ref.removeprefix("refs/heads/"), after.lower(), None
    if "merge request" in norm or "pull_request" in norm:
        action = str(payload.get("action") or "").lower()
        state = str(payload.get("state") or payload.get("merge_status") or "").lower()
        pr = payload.get("pull_request")
        if not isinstance(pr, dict):
            pr = {}
        merged = action == "merge" or state == "merged" or pr.get("merged") is True
        if not merged:
            return None, None, "Unmerged Merge Request event ignored"
        branch = str(
            payload.get("target_branch") or (pr.get("base") or {}).get("ref") or ""
        )
        sha = str(
            payload.get("merge_commit_sha")
            or pr.get("merge_commit_sha")
            or (pr.get("head") or {}).get("sha")
            or ""
        )
        if branch and sha:
            return branch, sha.lower(), None
        return None, None, "Merge Request payload missing target branch or commit SHA"
    return None, None, f"Unsupported Gitee event '{event_name}'"


def _extract_gitlab_event(
    event_name: str, payload: dict[str, Any]
) -> tuple[str | None, str | None, str | None]:
    norm = event_name.strip().lower()
    object_kind = str(payload.get("object_kind") or "").strip().lower()
    if norm == "push hook" or (not norm and object_kind == "push"):
        ref = str(payload.get("ref") or "")
        after = str(payload.get("after") or "")
        if not ref.startswith("refs/heads/") or not after or set(after) == {"0"}:
            return None, None, "Non-branch or deleted push ignored"
        return ref.removeprefix("refs/heads/"), after.lower(), None
    if norm == "merge request hook" or (not norm and object_kind == "merge_request"):
        attrs = payload.get("object_attributes")
        if not isinstance(attrs, dict):
            return None, None, "Unmerged Merge Request event ignored"
        action = str(attrs.get("action") or "").lower()
        state = str(attrs.get("state") or "").lower()
        if action != "merge" and state != "merged":
            return None, None, "Unmerged Merge Request event ignored"
        branch = str(attrs.get("target_branch") or "")
        last_commit = attrs.get("last_commit")
        last_commit_id = (
            last_commit.get("id") if isinstance(last_commit, dict) else ""
        )
        sha = str(attrs.get("merge_commit_sha") or last_commit_id or "")
        if branch and sha:
            return branch, sha.lower(), None
        return None, None, "Merge Request payload missing target branch or commit SHA"
    return None, None, f"Unsupported GitLab event '{event_name}'"


def _parse_json_object(raw_body: bytes, *, allow_empty: bool = False) -> dict[str, Any]:
    try:
        payload = (
            json.loads(raw_body.decode("utf-8"))
            if raw_body.strip()
            else ({} if allow_empty else None)
        )
    except (UnicodeDecodeError, ValueError):
        raise ServiceError(422, "VALIDATION_ERROR", "Malformed webhook JSON") from None
    if not isinstance(payload, dict):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Webhook JSON root must be an object"
        )
    return payload


def _authenticate_and_parse(
    provider: str,
    secret_bytes: bytes,
    raw_body: bytes,
    lower_headers: dict[str, str],
) -> _ParsedWebhook:
    body_sha = hashlib.sha256(raw_body).hexdigest()
    if provider == "github":
        verify_github_signature(
            secret_bytes, raw_body, lower_headers.get("x-hub-signature-256")
        )
        event_name = lower_headers.get("x-github-event", "")
        payload = _parse_json_object(raw_body)
        branch, commit_sha, skip_reason = _extract_github_event(event_name, payload)
        delivery_id = lower_headers.get("x-github-delivery") or body_sha
        return _ParsedWebhook(
            event_name, payload, branch, commit_sha, skip_reason, delivery_id
        )

    if provider == "gitea":
        verify_gitea_signature(
            secret_bytes,
            raw_body,
            lower_headers.get("x-gitea-signature"),
            lower_headers.get("x-hub-signature-256"),
        )
        event_name = lower_headers.get("x-gitea-event", "")
        payload = _parse_json_object(raw_body)
        branch, commit_sha, skip_reason = _extract_github_event(event_name, payload)
        delivery_id = (
            lower_headers.get("x-gitea-delivery")
            or lower_headers.get("x-github-delivery")
            or body_sha
        )
        return _ParsedWebhook(
            event_name, payload, branch, commit_sha, skip_reason, delivery_id
        )

    if provider == "gitlab":
        verify_gitlab_signature(secret_bytes, lower_headers.get("x-gitlab-token"))
        event_name = lower_headers.get("x-gitlab-event", "")
        payload = _parse_json_object(raw_body)
        branch, commit_sha, skip_reason = _extract_gitlab_event(event_name, payload)
        webhook_uuid = lower_headers.get("x-gitlab-webhook-uuid")
        delivery_id = (
            lower_headers.get("x-gitlab-event-uuid")
            or (f"{webhook_uuid}:{body_sha[:32]}" if webhook_uuid else body_sha)
        )
        return _ParsedWebhook(
            event_name, payload, branch, commit_sha, skip_reason, delivery_id
        )

    if provider == "gitee":
        gitee_ping = lower_headers.get("x-gitee-ping", "").lower() == "true"
        gitee_ts_raw = (lower_headers.get("x-gitee-timestamp") or "").strip() or None
        verify_gitee_signature(
            secret_bytes, lower_headers.get("x-gitee-token"), gitee_ts_raw
        )
        event_name = (
            "ping" if gitee_ping else lower_headers.get("x-gitee-event", "Push Hook")
        )
        payload = _parse_json_object(raw_body, allow_empty=gitee_ping)
        if gitee_ping:
            branch, commit_sha, skip_reason = None, None, "pong"
        else:
            branch, commit_sha, skip_reason = _extract_gitee_event(event_name, payload)
        delivery_id = (
            lower_headers.get("x-gitee-delivery")
            or f"{payload.get('hook_id') or ''}:{body_sha[:32]}"
        )
        return _ParsedWebhook(
            event_name,
            payload,
            branch,
            commit_sha,
            skip_reason,
            delivery_id,
            gitee_ts_raw=gitee_ts_raw,
        )

    raise missing()


def _select_webhook_blueprint(
    db: Session, workspace_id: str, project: Project
) -> PipelineBlueprint | None:
    query = select(PipelineBlueprint).where(
        PipelineBlueprint.workspace_id == workspace_id,
        PipelineBlueprint.project_id == project.id,
    )
    if project.webhook_blueprint_id:
        query = query.where(PipelineBlueprint.id == project.webhook_blueprint_id)
    else:
        query = query.order_by(PipelineBlueprint.revision.desc()).limit(1)
    return db.scalar(query)


def _verify_live_git_commit(
    db: Session,
    git: ProjectGitProvider | None,
    ctx: AccessContext,
    *,
    webhook_provider: str,
    repo: RepoRef,
    blueprint: PipelineBlueprint,
    branch: str,
    commit_sha: str,
) -> None:
    need_live_head = webhook_provider in {"gitee", "gitlab"} and git is not None
    need_existing = blueprint.existing_jenkinsfile_mode == "EXISTING"
    if not need_live_head and not need_existing:
        return
    authority_input = authority_input_for(blueprint)
    # Close transaction BEFORE external Git I/O and use frozen value objects only (F15).
    db.commit()
    if need_live_head and git is not None:
        # Gitee/GitLab token headers do not cryptographically sign the HTTP body (F18):
        # require the claimed commit to match the authoritative live branch HEAD.
        try:
            head = git.branch_head(ctx, repo, branch)
            if head != commit_sha:
                label = "GitLab" if webhook_provider == "gitlab" else "Gitee"
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    f"{label} webhook commit SHA does not match authoritative branch head",
                )
        except ServiceError as exc:
            if exc.status == 404:
                raise ServiceError(
                    422,
                    "VALIDATION_ERROR",
                    "Webhook commit SHA could not be verified against repository",
                ) from None
            raise
    if need_existing:
        validate_execution_authority(
            git, ctx, repo, authority_input, commit_sha, allow_existing=True
        )


def _resolve_webhook_context(
    db: Session,
    secrets: SecretProvider,
    project: Project,
    correlation_id: str,
) -> tuple[str, AccessContext, bytes]:
    if not project.webhook_credential_id:
        raise forbidden()
    actor_id = db.scalar(
        select(User.id).where(
            User.workspace_id == project.workspace_id,
            User.subject == "system-reconciler",
            User.identity_provider == "machine",
            User.enabled.is_(True),
        )
    )
    if not actor_id:
        raise ServiceError(
            503, "DEPENDENCY_UNAVAILABLE", "Workspace machine principal missing"
        )
    ctx = resolve_membership(
        db,
        project.workspace_id,
        Principal(actor_id, project.workspace_id, machine=True),
        correlation_id,
    )
    if ctx.role not in {"operator", "admin"}:
        raise forbidden()
    cred_row = db.execute(
        select(Credential.ciphertext, Credential.key_version).where(
            Credential.workspace_id == ctx.workspace_id,
            Credential.id == project.webhook_credential_id,
            Credential.kind == "webhook",
        )
    ).one_or_none()
    if not cred_row:
        raise forbidden()
    try:
        secret_bytes = secrets.open(
            ctx, project.webhook_credential_id, SealedSecret(*cred_row)
        ).get_secret_value()
    except InvalidTag:
        raise forbidden() from None
    return actor_id, ctx, secret_bytes


@dataclass(frozen=True)
class _WebhookAdmission:
    provider: str
    operation: str
    idem_key: str
    idem_body: dict[str, Any]
    actor_id: str
    correlation_id: str
    workspace_id: str
    project_id: str
    project_version: int
    webhook_cred_id: str | None
    webhook_cred_sha: str | None
    blueprint_id: str
    branch: str
    commit_sha: str
    gitee_ts_raw: str | None


def _prefilter_webhook(
    project: Project,
    default_branch: str,
    parsed: _ParsedWebhook,
) -> dict[str, Any] | None:
    branch, commit_sha = parsed.branch, parsed.commit_sha
    if parsed.skip_reason or not branch or not commit_sha:
        return {"triggered": False, "reason": parsed.skip_reason or "Ignored event"}
    if branch.startswith("aof-remediation/"):
        return {"triggered": False, "reason": "Reserved remediation branch"}
    if project.status == "ARCHIVED":
        return {"triggered": False, "reason": "Project is archived"}
    expected_branch = project.webhook_branch_filter or default_branch
    if branch != expected_branch:
        return {
            "triggered": False,
            "reason": f"Branch '{branch}' does not match configured branch '{expected_branch}'",
        }
    if len(commit_sha) not in {40, 64} or any(
        c not in "0123456789abcdef" for c in commit_sha
    ):
        raise ServiceError(
            422, "VALIDATION_ERROR", "Invalid commit SHA in webhook payload"
        )
    return None


def _admit_webhook_run(
    db: Session,
    service: IdempotencyService,
    admission: _WebhookAdmission,
) -> Acceptance:
    from app.domains.evaluations.dispatch import parameters

    # Re-verify enabled machine principal membership AND credential revision post-Git (F16).
    enabled_actor = db.scalar(
        select(User.id).where(
            User.workspace_id == admission.workspace_id,
            User.id == admission.actor_id,
            User.enabled.is_(True),
        )
    )
    if not enabled_actor:
        raise forbidden()
    refreshed_ctx = resolve_membership(
        db,
        admission.workspace_id,
        Principal(admission.actor_id, admission.workspace_id, machine=True),
        admission.correlation_id,
    )
    if refreshed_ctx.role not in {"operator", "admin"}:
        raise forbidden()

    current_project = db.scalar(
        select(Project)
        .where(
            Project.workspace_id == refreshed_ctx.workspace_id,
            Project.id == admission.project_id,
        )
        .with_for_update()
    )
    if current_project is None:
        raise missing()
    _, _, current_branch = require_git_binding(current_project)
    current_cred_sha = credential_digest(
        db, refreshed_ctx, current_project.webhook_credential_id
    )
    if (
        current_project.status == "ARCHIVED"
        or current_project.version_no != admission.project_version
        or current_project.webhook_credential_id != admission.webhook_cred_id
        or current_cred_sha != admission.webhook_cred_sha
        or (current_project.webhook_branch_filter or current_branch) != admission.branch
    ):
        raise ServiceError(
            409,
            "AUTHORIZATION_DRIFT",
            "Project webhook configuration or credential changed during admission",
        )
    current_bp = _select_webhook_blueprint(
        db, refreshed_ctx.workspace_id, current_project
    )
    if current_bp is None or current_bp.id != admission.blueprint_id:
        raise ServiceError(
            409,
            "AUTHORIZATION_DRIFT",
            "Webhook Pipeline Blueprint changed during admission",
        )
    # Bind Gitee HMAC timestamp one-time to this accepted delivery (F18):
    # reusing the same valid timestamp with a second distinct delivery ID fails with 409.
    if admission.provider == "gitee" and admission.gitee_ts_raw:
        ts_key = re_safe_key(f"{current_project.id}:{admission.gitee_ts_raw}")
        service.execute(
            refreshed_ctx,
            "WEBHOOK_GITEE_TS",
            ts_key,
            f"/webhooks/gitee/{current_project.id}/ts",
            {"delivery_id": admission.idem_key, "idem_body": admission.idem_body},
            {},
            lambda: Acceptance(
                admission.idem_key, 200, {"delivery_id": admission.idem_key}
            ),
        )
    auto_policy_sha = None
    if current_bp.existing_jenkinsfile_mode == "GENERATED":
        resolved_digest, resolved_bp, _ = resolve_effective_automation_policy(
            db, refreshed_ctx, current_project
        )
        if resolved_bp is not None and resolved_bp.id == current_bp.id:
            auto_policy_sha = resolved_digest
    parameters(
        db,
        refreshed_ctx,
        current_project.id,
        current_bp.stage_config_json,
        preflight=True,
    )
    run = create_run_intent(
        db,
        refreshed_ctx,
        current_project,
        current_bp,
        operation=admission.operation,
        trigger_type="WEBHOOK",
        branch=admission.branch,
        commit_sha=admission.commit_sha,
        parameters={},
        automation_policy_sha256=auto_policy_sha,
    )
    resp_payload = {
        "triggered": True,
        "run_id": run.id,
        "run": RunView.model_validate(run).model_dump(mode="json"),
    }
    return Acceptance(run.id, 202, resp_payload)


def handle_webhook(
    db: Session,
    secrets: SecretProvider,
    provider: str,
    project_id: str,
    raw_body: bytes,
    headers: dict[str, str],
    correlation_id: str,
    *,
    git: ProjectGitProvider | None = None,
) -> tuple[int, dict[str, Any]]:
    if len(raw_body) > MAX_WEBHOOK_BYTES:
        raise ServiceError(413, "TOO_LARGE", "Webhook payload exceeds 1 MiB limit")
    project = db.scalar(select(Project).where(Project.id == project_id))
    if project is None:
        raise missing()
    project_provider, url, default_branch = require_git_binding(project)
    actor_id, ctx, secret_bytes = _resolve_webhook_context(
        db, secrets, project, correlation_id
    )
    lower_headers = {k.lower(): v for k, v in headers.items()}
    parsed = _authenticate_and_parse(provider, secret_bytes, raw_body, lower_headers)

    operation = f"POST /webhooks/{provider}/{{project_id}}"
    idem_key = re_safe_key(parsed.delivery_id)
    idem_body = {
        "provider": provider,
        "project_id": project.id,
        "event_name": parsed.event_name,
        "payload": parsed.payload,
    }
    service = IdempotencyService(db)
    # Resolve existing delivery records BEFORE ping or mutable filtering so reused delivery IDs
    # with altered branch/event/ping payloads fail with 409 and identical replays stay stable (F17).
    existing_idem = db.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.workspace_id == ctx.workspace_id,
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == idem_key,
        )
    )
    if existing_idem is not None:

        def _unexpected() -> Acceptance:
            raise RuntimeError("Committed webhook idempotency record disappeared")

        replayed = service.execute(
            ctx,
            operation,
            idem_key,
            f"/webhooks/{provider}/{project.id}",
            idem_body,
            {},
            _unexpected,
        )
        return replayed.status, {**replayed.body, "replayed": True}

    ignored = _prefilter_webhook(project, default_branch, parsed)
    if ignored is not None:
        return 200, ignored
    assert parsed.branch is not None and parsed.commit_sha is not None

    blueprint = _select_webhook_blueprint(db, ctx.workspace_id, project)
    if blueprint is None:
        return 200, {"triggered": False, "reason": "No Pipeline Blueprint configured"}

    admission = _WebhookAdmission(
        provider=provider,
        operation=operation,
        idem_key=idem_key,
        idem_body=idem_body,
        actor_id=actor_id,
        correlation_id=correlation_id,
        workspace_id=project.workspace_id,
        project_id=project.id,
        project_version=project.version_no,
        webhook_cred_id=project.webhook_credential_id,
        webhook_cred_sha=credential_digest(db, ctx, project.webhook_credential_id),
        blueprint_id=blueprint.id,
        branch=parsed.branch,
        commit_sha=parsed.commit_sha,
        gitee_ts_raw=parsed.gitee_ts_raw,
    )
    repo = RepoRef(url, project.credential_id, provider=project_provider)
    _verify_live_git_commit(
        db,
        git,
        ctx,
        webhook_provider=provider,
        repo=repo,
        blueprint=blueprint,
        branch=admission.branch,
        commit_sha=admission.commit_sha,
    )

    created = False

    def accept() -> Acceptance:
        nonlocal created
        acceptance = _admit_webhook_run(db, service, admission)
        created = True
        return acceptance

    result = service.execute(
        ctx,
        operation,
        idem_key,
        f"/webhooks/{provider}/{admission.project_id}",
        idem_body,
        {},
        accept,
    )
    db.commit()
    body = result.body if created else {**result.body, "replayed": True}
    return result.status, body


def re_safe_key(raw: str) -> str:
    cleaned = "".join(c if 33 <= ord(c) <= 126 else "_" for c in raw.strip())
    if not cleaned:
        return new_id()
    if len(cleaned) > 128:
        return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return cleaned
