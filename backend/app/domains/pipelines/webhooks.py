"""Cryptographically verified Gitee and GitHub inbound Webhooks."""

from __future__ import annotations

import base64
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
from app.core.context import Principal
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


def _unauthenticated(message: str = "Invalid webhook signature") -> ServiceError:
    return ServiceError(401, "UNAUTHENTICATED", message)


def verify_github_signature(secret: bytes, raw_body: bytes, signature_header: str | None) -> None:
    if not signature_header or not signature_header.startswith("sha256="):
        raise _unauthenticated("Missing X-Hub-Signature-256 header")
    expected = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature_header.strip(), expected):
        raise _unauthenticated("GitHub webhook HMAC mismatch")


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
    if event_name == "ping":
        return None, None, "pong"
    if event_name == "push":
        if payload.get("deleted") is True:
            return None, None, "Branch deletion ignored"
        ref = str(payload.get("ref") or "")
        after = str(payload.get("after") or "")
        if not ref.startswith("refs/heads/") or not after or set(after) == {"0"}:
            return None, None, "Non-branch or empty push ignored"
        return ref.removeprefix("refs/heads/"), after.lower(), None
    if event_name == "pull_request":
        pr = payload.get("pull_request")
        if payload.get("action") == "closed" and isinstance(pr, dict) and pr.get("merged") is True:
            base = pr.get("base") or {}
            branch = str(base.get("ref") or "")
            sha = str(pr.get("merge_commit_sha") or (pr.get("head") or {}).get("sha") or "")
            if branch and sha:
                return branch, sha.lower(), None
        return None, None, "Unmerged pull_request event ignored"
    return None, None, f"Unsupported GitHub event '{event_name}'"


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
            payload.get("target_branch")
            or (pr.get("base") or {}).get("ref")
            or ""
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
    _, url, default_branch = require_git_binding(project)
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
        raise ServiceError(503, "DEPENDENCY_UNAVAILABLE", "Workspace machine principal missing")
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

    lower_headers = {k.lower(): v for k, v in headers.items()}
    gitee_ping = False
    gitee_ts_raw: str | None = None
    if provider == "github":
        verify_github_signature(
            secret_bytes, raw_body, lower_headers.get("x-hub-signature-256")
        )
        event_name = lower_headers.get("x-github-event", "")
    elif provider == "gitee":
        gitee_ping = lower_headers.get("x-gitee-ping", "").lower() == "true"
        gitee_ts_raw = (lower_headers.get("x-gitee-timestamp") or "").strip() or None
        verify_gitee_signature(
            secret_bytes,
            lower_headers.get("x-gitee-token"),
            gitee_ts_raw,
        )
        event_name = "ping" if gitee_ping else lower_headers.get("x-gitee-event", "Push Hook")
    else:
        raise missing()

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else ({} if gitee_ping else None)
    except (UnicodeDecodeError, ValueError):
        raise ServiceError(422, "VALIDATION_ERROR", "Malformed webhook JSON") from None
    if not isinstance(payload, dict):
        raise ServiceError(422, "VALIDATION_ERROR", "Webhook JSON root must be an object")

    if provider == "github":
        branch, commit_sha, skip_reason = _extract_github_event(event_name, payload)
        delivery_id = lower_headers.get("x-github-delivery") or hashlib.sha256(raw_body).hexdigest()
    else:
        if gitee_ping:
            branch, commit_sha, skip_reason = None, None, "pong"
        else:
            branch, commit_sha, skip_reason = _extract_gitee_event(event_name, payload)
        delivery_id = (
            lower_headers.get("x-gitee-delivery")
            or str(payload.get("hook_id") or "") + ":" + hashlib.sha256(raw_body).hexdigest()[:32]
        )

    operation = f"POST /webhooks/{provider}/{{project_id}}"
    idem_key = re_safe_key(delivery_id)
    idem_body = {
        "provider": provider,
        "project_id": project.id,
        "event_name": event_name,
        "payload": payload,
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
        def _unexpected():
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

    if skip_reason or not branch or not commit_sha:
        return 200, {"triggered": False, "reason": skip_reason or "Ignored event"}
    if branch.startswith("aof-remediation/"):
        return 200, {"triggered": False, "reason": "Reserved remediation branch"}

    if project.status == "ARCHIVED":
        return 200, {"triggered": False, "reason": "Project is archived"}

    expected_branch = project.webhook_branch_filter or default_branch
    if branch != expected_branch:
        return 200, {
            "triggered": False,
            "reason": f"Branch '{branch}' does not match configured branch '{expected_branch}'",
        }
    if len(commit_sha) not in {40, 64} or any(c not in "0123456789abcdef" for c in commit_sha):
        raise ServiceError(422, "VALIDATION_ERROR", "Invalid commit SHA in webhook payload")

    bp_query = select(PipelineBlueprint).where(
        PipelineBlueprint.workspace_id == ctx.workspace_id,
        PipelineBlueprint.project_id == project.id,
    )
    if project.webhook_blueprint_id:
        bp_query = bp_query.where(PipelineBlueprint.id == project.webhook_blueprint_id)
    else:
        bp_query = bp_query.order_by(PipelineBlueprint.revision.desc()).limit(1)
    blueprint = db.scalar(bp_query)
    if blueprint is None:
        return 200, {"triggered": False, "reason": "No Pipeline Blueprint configured"}

    need_gitee_commit_verify = provider == "gitee" and git is not None
    need_existing_verify = blueprint.existing_jenkinsfile_mode == "EXISTING"
    initial_project_id = project.id
    initial_workspace_id = project.workspace_id
    initial_version = project.version_no
    initial_webhook_cred = project.webhook_credential_id
    initial_webhook_cred_sha = credential_digest(db, ctx, project.webhook_credential_id)
    initial_bp_id = blueprint.id
    if need_gitee_commit_verify or need_existing_verify:
        repo = RepoRef(url, project.credential_id)
        authority_input = authority_input_for(blueprint)
        # Close transaction BEFORE external Git I/O and use frozen value objects only (F15).
        db.commit()
        if need_gitee_commit_verify and git is not None:
            # Gitee's native webhook token/timestamp does not sign the HTTP body (F18):
            # require the claimed commit to match the authoritative branch HEAD (no historical replay).
            try:
                head = git.branch_head(ctx, repo, branch)
                if head != commit_sha:
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Gitee webhook commit SHA does not match authoritative branch head",
                    )
            except ServiceError as exc:
                if exc.status == 404:
                    raise ServiceError(
                        422,
                        "VALIDATION_ERROR",
                        "Webhook commit SHA could not be verified against repository",
                    ) from None
                raise
        if need_existing_verify:
            validate_execution_authority(
                git, ctx, repo, authority_input, commit_sha, allow_existing=True
            )

    created = False

    def accept():
        nonlocal created
        from app.domains.evaluations.dispatch import parameters

        # Re-verify enabled machine principal membership AND credential revision post-Git (F16).
        enabled_actor = db.scalar(
            select(User.id).where(
                User.workspace_id == initial_workspace_id,
                User.id == actor_id,
                User.enabled.is_(True),
            )
        )
        if not enabled_actor:
            raise forbidden()
        refreshed_ctx = resolve_membership(
            db,
            initial_workspace_id,
            Principal(actor_id, initial_workspace_id, machine=True),
            correlation_id,
        )
        if refreshed_ctx.role not in {"operator", "admin"}:
            raise forbidden()

        current_project = db.scalar(
            select(Project)
            .where(
                Project.workspace_id == refreshed_ctx.workspace_id,
                Project.id == initial_project_id,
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
            or current_project.version_no != initial_version
            or current_project.webhook_credential_id != initial_webhook_cred
            or current_cred_sha != initial_webhook_cred_sha
            or (current_project.webhook_branch_filter or current_branch) != branch
        ):
            raise ServiceError(
                409,
                "AUTHORIZATION_DRIFT",
                "Project webhook configuration or credential changed during admission",
            )
        current_bp_query = select(PipelineBlueprint).where(
            PipelineBlueprint.workspace_id == refreshed_ctx.workspace_id,
            PipelineBlueprint.project_id == current_project.id,
        )
        if current_project.webhook_blueprint_id:
            current_bp_query = current_bp_query.where(
                PipelineBlueprint.id == current_project.webhook_blueprint_id
            )
        else:
            current_bp_query = current_bp_query.order_by(PipelineBlueprint.revision.desc()).limit(1)
        current_bp = db.scalar(current_bp_query)
        if current_bp is None or current_bp.id != initial_bp_id:
            raise ServiceError(
                409,
                "AUTHORIZATION_DRIFT",
                "Webhook Pipeline Blueprint changed during admission",
            )
        # Bind Gitee HMAC timestamp one-time to this accepted delivery (F18):
        # reusing the same valid timestamp with a second distinct delivery ID fails with 409.
        if provider == "gitee" and gitee_ts_raw:
            ts_key = re_safe_key(f"{current_project.id}:{gitee_ts_raw}")
            service.execute(
                refreshed_ctx,
                "WEBHOOK_GITEE_TS",
                ts_key,
                f"/webhooks/gitee/{current_project.id}/ts",
                {"delivery_id": idem_key, "idem_body": idem_body},
                {},
                lambda: Acceptance(idem_key, 200, {"delivery_id": idem_key}),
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
            db, refreshed_ctx, current_project, current_bp, operation=operation, trigger_type="WEBHOOK",
            branch=branch, commit_sha=commit_sha, parameters={},
            automation_policy_sha256=auto_policy_sha,
        )
        created = True
        resp_payload = {
            "triggered": True,
            "run_id": run.id,
            "run": RunView.model_validate(run).model_dump(mode="json"),
        }
        return Acceptance(run.id, 202, resp_payload)

    result = service.execute(
        ctx,
        operation,
        idem_key,
        f"/webhooks/{provider}/{initial_project_id}",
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
