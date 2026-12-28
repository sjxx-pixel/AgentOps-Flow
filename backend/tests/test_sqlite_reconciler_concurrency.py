"""Controlled SQLite concurrency tests distinguishing idle reconciler contention from active write contention."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.domains.local_workspace.reconciler import reconcile_local_runtimes
from app.main import create_app
from app.models import DevelopmentHost, DevelopmentHostCommand, User, Workspace
from app.models.base import new_id, utcnow


def _bootstrap_client(tmp_path, *, enable_reconciler: bool = True, interval: float = 0.02):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/concurrency.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=enable_reconciler,
        reconcile_interval_seconds=interval,
    )
    app = create_app(settings)
    client = TestClient(app)
    client.__enter__()
    wid = app.state.bootstrap_workspace_id
    password = (settings.secret_key_file.parent / "bootstrap_admin_secret.txt").read_text()
    headers = {"X-Workspace-Id": wid}
    login = client.post(
        "/api/v1/auth/login",
        headers=headers,
        json={"subject": settings.bootstrap_admin_subject, "password": password},
    )
    assert login.status_code == 200, login.text
    headers["Authorization"] = "Bearer " + login.json()["access_token"]
    return app, client, headers


def test_idle_reconciler_acquires_zero_write_locks_even_with_scrubbed_history(tmp_path):
    """Idle ticks (including already-scrubbed historical knowledge_read rows) must never open BEGIN IMMEDIATE."""
    app, client, headers = _bootstrap_client(tmp_path, enable_reconciler=False)
    try:
        wid = app.state.bootstrap_workspace_id
        now = utcnow()
        with app.state.sessions.begin() as db:
            actor_id = db.scalar(
                select(User.id).where(
                    User.workspace_id == wid,
                    User.subject == "system-reconciler",
                )
            )
            host = DevelopmentHost(
                workspace_id=wid,
                name="idle-host",
                os_family="LINUX",
                status="ONLINE",
                last_seen_at=now,
            )
            db.add(host)
            db.flush()
            # Already-scrubbed historical knowledge_read command older than 5 minutes.
            db.add(
                DevelopmentHostCommand(
                    workspace_id=wid,
                    host_id=host.id,
                    command_type="DISCOVER",
                    target_type="AUTHORIZED_ROOT",
                    target_id=new_id(),
                    status="SUCCEEDED",
                    client_run_token=f"tok-{uuid4().hex}",
                    payload_json={"mode": "knowledge_read", "query": None, "item_ids": None},
                    result_json={"mode": "knowledge_read", "scrubbed": True, "reason": "ttl_expired"},
                    expires_at=now - timedelta(minutes=10),
                    finished_at=now - timedelta(minutes=10),
                )
            )

        ctx = AccessContext(Principal(actor_id, wid, machine=True), wid, "admin", new_id())
        begin_statements: list[str] = []

        @event.listens_for(app.state.engine, "before_cursor_execute")
        def _capture_sql(_conn, _cursor, statement, *_args):
            upper = statement.strip().upper()
            if upper.startswith("BEGIN"):
                begin_statements.append(upper)

        try:
            for _ in range(5):
                reconcile_local_runtimes(app.state, ctx)
        finally:
            event.remove(app.state.engine, "before_cursor_execute", _capture_sql)

        assert not any("IMMEDIATE" in stmt for stmt in begin_statements), begin_statements
    finally:
        client.__exit__(None, None, None)


def test_idle_background_reconciler_does_not_block_deferred_read_then_write(tmp_path):
    """With the real background reconciler ticking at 10ms while idle, deferred read-then-write succeeds reliably."""
    app, client, _headers = _bootstrap_client(tmp_path, enable_reconciler=True, interval=0.01)
    try:
        wid = app.state.bootstrap_workspace_id
        for idx in range(25):
            with app.state.sessions.begin() as session:
                foreign_id = session.scalars(
                    select(User.id).where(User.workspace_id == wid)
                ).first()
                assert foreign_id is not None
                ws = Workspace(name=f"Tenant {idx}", slug=f"tenant-{idx}")
                session.add(ws)
                session.flush()
    finally:
        client.__exit__(None, None, None)


def test_active_reconciler_writes_vs_concurrent_api_writes(tmp_path):
    """Controlled contention test: real reconciler write ticks running concurrently with API mutations."""
    app, client, headers = _bootstrap_client(tmp_path, enable_reconciler=True, interval=0.01)
    try:
        wid = app.state.bootstrap_workspace_id
        proj_res = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"slug": "conc-proj", "name": "Concurrency Project"},
        )
        assert proj_res.status_code == 201, proj_res.text
        proj_id = proj_res.json()["id"]

        ds_res = client.post(
            "/api/v1/datasets",
            headers=headers,
            json={
                "project_id": proj_id,
                "name": "conc-ds",
                "sensitivity_level": "INTERNAL",
                "allow_external_llm": False,
            },
        )
        assert ds_res.status_code == 201, ds_res.text
        ds_id = ds_res.json()["id"]

        gate_proj_ids = []
        for idx in range(5):
            gp = client.post(
                "/api/v1/projects",
                headers=headers,
                json={"slug": f"gate-proj-{idx}", "name": f"Gate Proj {idx}"},
            )
            assert gp.status_code == 201, gp.text
            gate_proj_ids.append(gp.json()["id"])

        with app.state.sessions.begin() as db:
            host = DevelopmentHost(
                workspace_id=wid,
                name="busy-host",
                os_family="LINUX",
                status="ONLINE",
                last_seen_at=utcnow(),
            )
            db.add(host)
            db.flush()
            host_id = host.id

        stop_seeding = threading.Event()
        seeder_errors: list[str] = []

        def _seed_expired_commands():
            # Continuously feed expired commands so the real background reconciler executes genuine writes.
            while not stop_seeding.is_set():
                try:
                    with app.state.sessions.begin() as db:
                        now = utcnow()
                        db.add(
                            DevelopmentHostCommand(
                                workspace_id=wid,
                                host_id=host_id,
                                command_type="DISCOVER",
                                target_type="AUTHORIZED_ROOT",
                                target_id=new_id(),
                                status="PENDING",
                                client_run_token=f"tok-{uuid4().hex}",
                                payload_json={"mode": "scan"},
                                expires_at=now - timedelta(seconds=5),
                            )
                        )
                except Exception as exc:
                    seeder_errors.append(f"{type(exc).__name__}: {exc}")
                stop_seeding.wait(0.015)

        seeder = threading.Thread(target=_seed_expired_commands, daemon=True)
        seeder.start()
        try:
            def _run_api_write(i: int) -> tuple[str, int]:
                kind = i % 5
                if kind == 0:
                    r = client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={
                            "slug": f"p-{i}-{uuid4().hex[:5]}",
                            "name": f"Proj {i}",
                        },
                    )
                    return ("create_project", r.status_code)
                if kind == 1:
                    r = client.post(
                        "/api/v1/datasets",
                        headers=headers,
                        json={
                            "project_id": proj_id,
                            "name": f"ds-{i}-{uuid4().hex[:5]}",
                            "sensitivity_level": "INTERNAL",
                            "allow_external_llm": False,
                        },
                    )
                    return ("create_dataset", r.status_code)
                if kind == 2:
                    r = client.post(
                        f"/api/v1/datasets/{ds_id}/versions/import",
                        headers=headers,
                        json={
                            "version_tag": f"v-{i}-{uuid4().hex[:5]}",
                            "cases": [
                                {
                                    "case_key": f"c-{i}",
                                    "category": "general",
                                    "tags_json": [],
                                    "is_critical": False,
                                    "input_json": {"q": f"hi {i}"},
                                    "expected_output_json": {"a": "ok"},
                                    "expected_tools_json": None,
                                    "expected_contexts_json": None,
                                }
                            ],
                        },
                    )
                    return ("import_version", r.status_code)
                if kind == 3:
                    r = client.post(
                        "/api/v1/credentials",
                        headers=headers,
                        json={"name": f"cred-{i}-{uuid4().hex[:5]}", "kind": "git", "secret": "tok-123"},
                    )
                    return ("create_credential", r.status_code)
                gate_proj_id = gate_proj_ids[i // 5]
                r = client.put(
                    f"/api/v1/projects/{gate_proj_id}/quality-gate-policy",
                    headers=headers,
                    json={
                        "expected_revision": 1,
                        "enabled": True,
                        "block_warning": False,
                        "rules": [
                            {
                                "id": f"r-{i}",
                                "source": "EVAL",
                                "metric": "CriticalCasePassRate",
                                "comparison": "GE",
                                "threshold": "1",
                                "severity": "BLOCK",
                            }
                        ],
                    },
                )
                return ("put_quality_gate", r.status_code)

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_run_api_write, range(25)))
        finally:
            stop_seeding.set()
            seeder.join(timeout=5)

        failures = [(op, code) for op, code in results if code not in (200, 201)]
        assert not failures, f"Concurrent API write failures under active reconciler: {failures} (seeder_errors={seeder_errors})"
    finally:
        client.__exit__(None, None, None)
