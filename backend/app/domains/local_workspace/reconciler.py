"""Only reconcile database facts. Lost contact never proves process absence."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext
from app.core.db import immediate_write_transaction, scoped
from app.domains.audit import append
from app.models import DevelopmentHost, DevelopmentHostCommand, DevelopmentRuntime
from app.models.base import utcnow

from .state_machine import set_health, transition


_KNOWLEDGE_SENSITIVE_PAYLOAD_KEYS = ("query", "item_ids")


def scrub_knowledge_command_payload(command: DevelopmentHostCommand) -> bool:
    """Clear sensitive retrieval parameters from terminal knowledge_read commands while preserving audit/scope keys (F-13)."""
    if not isinstance(command.payload_json, dict) or command.payload_json.get("mode") != "knowledge_read":
        return False
    cleaned = dict(command.payload_json)
    changed = False
    for key in _KNOWLEDGE_SENSITIVE_PAYLOAD_KEYS:
        if cleaned.get(key) is not None:
            cleaned[key] = None
            changed = True
    if changed:
        command.payload_json = cleaned
    return changed


def disconnected(db: Session, ctx: AccessContext, host: DevelopmentHost) -> None:
    rows = db.scalars(
        scoped(ctx, DevelopmentRuntime)
        .where(
            DevelopmentRuntime.host_id == host.id,
            DevelopmentRuntime.status.in_(("RUNNING", "STARTING", "STOPPING")),
        )
        .with_for_update(skip_locked=True)
    )
    for runtime in rows:
        transition(runtime, "UNKNOWN")
        set_health(runtime, "UNKNOWN")
        append(db, ctx, "runtime.disconnected", "development_runtime", runtime.id)


def _command_needs_knowledge_scrub(command: DevelopmentHostCommand) -> bool:
    payload = command.payload_json if isinstance(command.payload_json, dict) else None
    if not payload or payload.get("mode") != "knowledge_read":
        return False
    if any(payload.get(key) is not None for key in _KNOWLEDGE_SENSITIVE_PAYLOAD_KEYS):
        return True
    res = command.result_json if isinstance(command.result_json, dict) else None
    already_clean = (
        isinstance(res, dict)
        and res.get("mode") == "knowledge_read"
        and (res.get("scrubbed") is True or res.get("consumed") is True)
    )
    return not already_clean


def _has_pending_local_reconciliation_work(
    db: Session, ctx: AccessContext, *, now, cutoff, scrub_cutoff
) -> bool:
    """Read-only pre-check so idle reconciliation ticks acquire no SQLite write lock."""
    if (
        db.scalar(
            scoped(ctx, DevelopmentHost)
            .where(
                DevelopmentHost.status == "ONLINE",
                DevelopmentHost.last_seen_at <= cutoff,
            )
            .with_only_columns(DevelopmentHost.id)
            .limit(1)
        )
        is not None
    ):
        return True

    offline_host_ids = select(DevelopmentHost.id).where(
        DevelopmentHost.workspace_id == ctx.workspace_id,
        DevelopmentHost.status == "OFFLINE",
    )
    if (
        db.scalar(
            scoped(ctx, DevelopmentRuntime)
            .where(
                DevelopmentRuntime.host_id.in_(offline_host_ids),
                DevelopmentRuntime.status.in_(("RUNNING", "STARTING", "STOPPING")),
            )
            .with_only_columns(DevelopmentRuntime.id)
            .limit(1)
        )
        is not None
    ):
        return True

    if (
        db.scalar(
            scoped(ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                DevelopmentHostCommand.expires_at <= now,
            )
            .with_only_columns(DevelopmentHostCommand.id)
            .limit(1)
        )
        is not None
    ):
        return True

    stale_kb_cmds = db.scalars(
        scoped(ctx, DevelopmentHostCommand).where(
            DevelopmentHostCommand.command_type == "DISCOVER",
            DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
            DevelopmentHostCommand.status.in_(("SUCCEEDED", "FAILED", "EXPIRED")),
            DevelopmentHostCommand.finished_at.is_not(None),
            DevelopmentHostCommand.finished_at <= scrub_cutoff,
        )
    )
    return any(_command_needs_knowledge_scrub(cmd) for cmd in stale_kb_cmds)


def _reconcile_offline_host_runtimes(db: Session, ctx: AccessContext) -> bool:
    """Re-sweep active runtimes on OFFLINE hosts so skipped locked rows always converge."""
    offline_host_ids = select(DevelopmentHost.id).where(
        DevelopmentHost.workspace_id == ctx.workspace_id,
        DevelopmentHost.status == "OFFLINE",
    )
    rows = db.scalars(
        scoped(ctx, DevelopmentRuntime)
        .where(
            DevelopmentRuntime.host_id.in_(offline_host_ids),
            DevelopmentRuntime.status.in_(("RUNNING", "STARTING", "STOPPING")),
        )
        .with_for_update(skip_locked=True)
    )
    mutated = False
    for runtime in rows:
        transition(runtime, "UNKNOWN")
        set_health(runtime, "UNKNOWN")
        append(db, ctx, "runtime.disconnected", "development_runtime", runtime.id)
        mutated = True
    return mutated


def reconcile_local_runtimes(state, ctx: AccessContext) -> None:
    now = utcnow()
    cutoff = now - timedelta(seconds=state.settings.host_offline_timeout)
    scrub_cutoff = now - timedelta(minutes=5)
    with state.sessions() as db:
        if not _has_pending_local_reconciliation_work(
            db, ctx, now=now, cutoff=cutoff, scrub_cutoff=scrub_cutoff
        ):
            return

    with state.sessions() as db, immediate_write_transaction(db):
        mutated = False
        hosts = db.scalars(
            scoped(ctx, DevelopmentHost)
            .where(
                DevelopmentHost.status == "ONLINE",
                DevelopmentHost.last_seen_at <= cutoff,
            )
            .with_for_update(skip_locked=True)
        )
        for host in hosts:
            host.status = "OFFLINE"
            append(db, ctx, "host.offline", "development_host", host.id)
            mutated = True
        if mutated:
            db.flush()
        if _reconcile_offline_host_runtimes(db, ctx):
            mutated = True

        commands = db.scalars(
            scoped(ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.status.in_(("PENDING", "CLAIMED")),
                DevelopmentHostCommand.expires_at <= now,
            )
            .with_for_update(skip_locked=True)
        )
        for command in commands:
            if command.command_type in {"START", "STOP"}:
                expected_status = (
                    "STARTING" if command.command_type == "START" else "STOPPING"
                )
                runtime_filter = (
                    DevelopmentRuntime.id == command.target_id,
                    DevelopmentRuntime.host_id == command.host_id,
                    DevelopmentRuntime.client_run_token == command.client_run_token,
                    DevelopmentRuntime.status == expected_status,
                )
                runtime = db.scalar(
                    scoped(ctx, DevelopmentRuntime)
                    .where(*runtime_filter)
                    .with_for_update(skip_locked=True)
                )
                if runtime is not None:
                    transition(runtime, "UNKNOWN")
                    set_health(runtime, "UNKNOWN")
                else:
                    # If the runtime still matches expected_status without a lock,
                    # skip_locked bypassed a concurrently locked row: defer expiring
                    # the command until the next tick so reconciliation cannot be lost.
                    still_pending = db.scalar(
                        select(DevelopmentRuntime.id).where(
                            DevelopmentRuntime.workspace_id == ctx.workspace_id,
                            *runtime_filter,
                        )
                    )
                    if still_pending is not None:
                        continue
            command.status = "EXPIRED"
            command.finished_at = now
            if (
                command.command_type == "DISCOVER"
                and isinstance(command.payload_json, dict)
                and command.payload_json.get("mode") == "knowledge_read"
            ):
                scrub_knowledge_command_payload(command)
                command.result_json = {
                    "mode": "knowledge_read",
                    "scrubbed": True,
                    "reason": "expired",
                }
            append(db, ctx, "command.expired", "development_host_command", command.id)
            mutated = True

        # Scrub any unconsumed or residual knowledge_read command payloads/results older than 5 minutes.
        stale_kb_cmds = db.scalars(
            scoped(ctx, DevelopmentHostCommand)
            .where(
                DevelopmentHostCommand.command_type == "DISCOVER",
                DevelopmentHostCommand.target_type == "AUTHORIZED_ROOT",
                DevelopmentHostCommand.status.in_(("SUCCEEDED", "FAILED", "EXPIRED")),
                DevelopmentHostCommand.finished_at.is_not(None),
                DevelopmentHostCommand.finished_at <= scrub_cutoff,
            )
            .with_for_update(skip_locked=True)
        )
        for kb_cmd in stale_kb_cmds:
            if not _command_needs_knowledge_scrub(kb_cmd):
                continue
            if scrub_knowledge_command_payload(kb_cmd):
                mutated = True
            res = kb_cmd.result_json if isinstance(kb_cmd.result_json, dict) else None
            already_clean = (
                isinstance(res, dict)
                and res.get("mode") == "knowledge_read"
                and (res.get("scrubbed") is True or res.get("consumed") is True)
            )
            if not already_clean:
                kb_cmd.result_json = {
                    "mode": "knowledge_read",
                    "scrubbed": True,
                    "reason": "ttl_expired",
                }
                mutated = True
        if mutated:
            db.commit()
        else:
            db.rollback()
