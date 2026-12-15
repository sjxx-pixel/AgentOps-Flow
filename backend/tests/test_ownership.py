from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from io import StringIO
from pathlib import Path
from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy.exc import IntegrityError
from app.core.context import AccessContext, Principal
from app.core.idempotency import Acceptance, IdempotencyService
from app.models import Workspace, WorkspaceMembership, User
from app.models.base import new_id
from sqlalchemy import select


def test_postgresql_migration_sql():
    output = StringIO()
    cfg = Config(
        str(Path(__file__).resolve().parents[1] / "alembic.ini"), output_buffer=output
    )
    cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/offline")
    command.upgrade(cfg, "head", sql=True)
    command.downgrade(cfg, "head:base", sql=True)
    sql = output.getvalue()
    assert "ALTER TABLE projects ADD CONSTRAINT fk_projects_baseline_eval_run_id" in sql
    assert "NUMERIC(12, 6)" in sql and "TIMESTAMP WITH TIME ZONE" in sql
    assert "DROP TABLE workspaces" in sql


def test_database_rejects_cross_workspace_reference(platform):
    app, _, _ = platform
    with app.state.sessions.begin() as session:
        foreign_id = session.scalars(
            select(User.id).where(User.workspace_id == app.state.bootstrap_workspace_id)
        ).first()
        workspace = Workspace(name="Second", slug="second")
        session.add(workspace)
        session.flush()
        with pytest.raises(IntegrityError), session.begin_nested():
            session.add(
                WorkspaceMembership(
                    workspace_id=workspace.id, user_id=foreign_id, role="admin"
                )
            )
            session.flush()


def test_concurrent_reservation(platform):
    app, _, _ = platform
    wid = app.state.bootstrap_workspace_id
    ctx = AccessContext(Principal(new_id(), wid), wid, "operator", new_id())
    barrier = Barrier(2)
    intents = []

    def accept():
        result = Acceptance(new_id(), 202, {"accepted": True})
        intents.append(result)
        return result

    def submit():
        with app.state.sessions.begin() as session:
            barrier.wait(timeout=5)
            return IdempotencyService(session).execute(
                ctx, "POST /runs", "unique", "/runs", {}, {}, accept
            )

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(submit), pool.submit(submit)
        assert first.result(timeout=10) == second.result(timeout=10)
    assert len(intents) == 1
