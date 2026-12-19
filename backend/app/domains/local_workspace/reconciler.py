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


def _reconcile_offline_host_runtimes(db: Session, ctx: AccessContext) -> None:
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
    for runtime in rows:
        transition(runtime, "UNKNOWN")
        set_health(runtime, "UNKNOWN")
        append(db, ctx, "runtime.disconnected", "development_runtime", runtime.id)


def reconcile_local_runtimes(state, ctx: AccessContext) -> None:
    now = utcnow()
    cutoff = now - timedelta(seconds=state.settings.host_offline_timeout)
    with state.sessions() as db, immediate_write_transaction(db):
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
        db.flush()
        _reconcile_offline_host_runtimes(db, ctx)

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
            append(db, ctx, "command.expired", "development_host_command", command.id)
        db.commit()
