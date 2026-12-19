"""Application composition-root periodic reconciliation entrypoint.

Coordinates domain reconcilers (`deployments`, `remediations`, `pipelines`) per workspace
without coupling any domain reconciler to another domain's reconciler.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from app.core.context import Principal
from app.domains.deployments.reconciler import reconcile_releases
from app.domains.local_workspace.reconciler import reconcile_local_runtimes
from app.domains.pipelines.reconciler import reconcile_pipelines
from app.domains.remediations.reconciler import reconcile_remediations
from app.domains.workspaces.membership import resolve
from app.models import User, Workspace
from app.models.base import new_id


def reconcile_once(app) -> None:
    """Run one locked cross-domain reconciliation sweep across all active workspaces."""
    state = app.state
    with state.reconcile_lock:
        interrupted = False
        with state.sessions() as db:
            workspaces = db.scalars(select(Workspace.id)).all()
        for wid in workspaces:
            with state.sessions() as db:
                actor = db.scalar(
                    select(User.id).where(
                        User.workspace_id == wid,
                        User.identity_provider == "machine",
                        User.enabled.is_(True),
                        User.subject == "system-reconciler",
                    )
                )
                if not actor:
                    continue
                ctx = resolve(db, wid, Principal(actor, wid, machine=True), new_id())
                if ctx.role == "viewer":
                    continue
            try:
                reconcile_local_runtimes(state, ctx)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Local workspace reconciliation interrupted for workspace %s", wid
                )
            reconcile_releases(state, ctx)
            reconcile_remediations(state, ctx)
            if reconcile_pipelines(state, ctx):
                interrupted = True
        state.recover_journals = interrupted
