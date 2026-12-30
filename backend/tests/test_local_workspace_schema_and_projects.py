"""P10-A migration, shared project identity, and local execution invariants."""

from dataclasses import FrozenInstanceError
from datetime import timedelta
from io import StringIO
from itertools import product
import json

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext

from app.core.context import AccessContext, Principal
from app.core.db import create_db_engine
from app.core.errors import ServiceError
from app.domains.local_workspace import (
    LocalWorkspace,
    normalize_relative_path,
    set_health,
    transition,
    validate_launch_profile,
)
from app.models import (
    AuditEntry,
    AuthorizedRoot,
    Base,
    Credential,
    DevelopmentHost,
    DevelopmentRuntime,
    DevelopmentService,
    LocalProjectBinding,
    PortLease,
    Project,
    QualityGatePolicy,
    User,
    Workspace,
)
from app.models.base import new_id, utcnow
from app.schemas.projects import ProjectView
from test_projects_and_blueprints import initialize
from test_migration_0003_eval_cache_remediation import INI, seed_0001

TABLES = {
    "development_hosts",
    "authorized_roots",
    "local_project_bindings",
    "development_services",
    "development_runtimes",
    "port_leases",
    "development_host_commands",
}
PROJECTS = "/api/v1/projects"
PROFILE = {"executable": "node", "args": ["server.js"], "shell": False, "port": 8000}


def test_populated_round_trip_and_refusal(tmp_path):
    url = f"sqlite:///{tmp_path}/p10a.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0007")
        with engine.begin() as conn:
            conn.execute(sa.text("UPDATE projects SET webhook_blueprint_id = 'bp'"))
            original = conn.execute(sa.text("SELECT * FROM projects")).mappings().one()
            original_checks = sa.inspect(conn).get_check_constraints("projects")
        for version in ("0008", "0007", "0008"):
            if version == "0007":
                command.downgrade(cfg, version)
            else:
                command.upgrade(cfg, version)
            with engine.connect() as conn:
                assert (
                    MigrationContext.configure(conn).get_current_revision() == version
                )
                inspector = sa.inspect(conn)
                assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
                assert (
                    conn.execute(sa.text("SELECT * FROM projects")).mappings().one()
                    == original
                )
                assert (
                    conn.scalar(
                        sa.text(
                            "SELECT project_id FROM pipeline_blueprints WHERE id='bp'"
                        )
                    )
                    == "project"
                )
                assert TABLES.intersection(inspector.get_table_names()) == (
                    TABLES if version == "0008" else set()
                )
                for column in inspector.get_columns("projects"):
                    if column["name"] in {
                        "provider",
                        "repository_url",
                        "default_branch",
                    }:
                        assert column["nullable"] == (version == "0008")
                if version == "0007":
                    assert (
                        inspector.get_check_constraints("projects") == original_checks
                    )
                    continue
                for table in TABLES | {"projects"}:
                    checks = {c["name"] for c in inspector.get_check_constraints(table)}
                    assert checks == {
                        c.name
                        for c in Base.metadata.tables[table].constraints
                        if isinstance(c, sa.CheckConstraint)
                    }
                row_data = {
                    k: (json.loads(v) if k.endswith("_json") and isinstance(v, str) else v)
                    for k, v in conn.execute(
                        sa.text("SELECT * FROM projects WHERE id = 'project'")
                    )
                    .mappings()
                    .one()
                    .items()
                }
                assert ProjectView.model_validate(row_data).source_kind == "GIT_BOUND"

        for table_name, insert_sql, delete_sql in (
            (
                "projects",
                "INSERT INTO projects (id, created_at, workspace_id, version_no, slug, name, status, stack_overrides_json) "
                "VALUES ('unbound', '2026-01-01T00:00:00+00:00', 'ws', 1, 'local', 'Local', 'ACTIVE', '{}')",
                "DELETE FROM projects WHERE id = 'unbound'",
            ),
            (
                "development_hosts",
                "INSERT INTO development_hosts (id, created_at, workspace_id, version_no, name, os_family, status) "
                "VALUES ('host', '2026-01-01T00:00:00+00:00', 'ws', 1, 'Dev', 'WINDOWS', 'PENDING_PAIRING')",
                "DELETE FROM development_hosts WHERE id = 'host'",
            ),
        ):
            with engine.begin() as conn:
                conn.execute(sa.text(insert_sql))
            with pytest.raises(
                RuntimeError,
                match="Cannot downgrade migration 0008 while LOCAL_ONLY projects or local_workspace records exist",
            ):
                command.downgrade(cfg, "0007")
            with engine.begin() as conn:
                assert MigrationContext.configure(conn).get_current_revision() == "0008"
                assert TABLES <= set(sa.inspect(conn).get_table_names())
                assert conn.execute(sa.text(delete_sql)).rowcount == 1
                del table_name
    finally:
        engine.dispose()


def test_postgres_offline_ddl():
    sql = StringIO()
    cfg = Config(str(INI), output_buffer=sql)
    cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.upgrade(cfg, "0007:0008", sql=True)
    ddl = sql.getvalue()
    for table in TABLES:
        assert f"CREATE TABLE {table}" in ddl
    assert "unsupported projects.provider values exist" in ddl
    assert "ALTER COLUMN provider DROP NOT NULL" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    assert (
        "FOREIGN KEY(workspace_id, log_artifact_id) REFERENCES artifacts (workspace_id, id)"
        in ddl
    )
    assert "UNIQUE (host_fingerprint, bind_address, port, protocol)" in ddl
    assert all(
        word not in ddl.upper()
        for word in ("DATETIME", "PRAGMA", "AUTOINCREMENT", "_ALEMBIC_TMP")
    )
    down = StringIO()
    cfg.output_buffer = down
    command.downgrade(cfg, "0008:0007", sql=True)
    down_sql = down.getvalue()
    assert "LOCK TABLE projects, development_hosts" in down_sql
    assert "IN ACCESS EXCLUSIVE MODE" in down_sql
    assert (
        down_sql.index("IN ACCESS EXCLUSIVE MODE")
        < down_sql.index("RAISE EXCEPTION")
        < down_sql.index("DROP TABLE")
    )


def test_migration_0008_upgrade_preflight_rejects_legacy_provider(tmp_path):
    url = f"sqlite:///{tmp_path}/legacy_provider.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0007")
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE projects SET provider = 'git' WHERE id = 'project'")
            )
        with pytest.raises(
            RuntimeError, match="unsupported projects.provider values exist: git"
        ):
            command.upgrade(cfg, "0008")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0007"
            assert (
                conn.execute(
                    sa.text("SELECT provider FROM projects WHERE id = 'project'")
                ).scalar_one()
                == "git"
            )
    finally:
        engine.dispose()


def test_reserve_port_uses_shared_parent_locks_and_refreshes_stale_orm(platform):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import sessionmaker

    app, _, _ = platform
    stale_sessions = sessionmaker(app.state.engine, expire_on_commit=False)
    with stale_sessions() as db1:
        ctx, runtime, service, _, _ = _runtime(db1, "stale-refresh")
        db1.commit()
        assert service.launch_profile_json["port"] == 8000
        assert service.version_no == 1

        # Another session commits an updated confirmed port & version_no.
        with app.state.sessions.begin() as db2:
            fresh = db2.get(DevelopmentService, service.id)
            assert fresh is not None
            fresh.launch_profile_json = PROFILE | {"port": 8910}
            fresh.version_no += 1

        # Reusing db1 (with expire_on_commit=False) MUST refresh stale ORM state!
        spec = LocalWorkspace(db1).reserve_port(
            ctx, runtime.id, utcnow() + timedelta(minutes=5)
        )
        db1.commit()
        assert spec.port == 8910
        assert spec.service_version == 2

    with app.state.sessions() as db3:
        lease = db3.scalar(
            sa.select(PortLease).where(PortLease.runtime_id == runtime.id)
        )
        assert lease is not None and lease.port == 8910

    # Verify PostgreSQL parent-row lock compilation emits FOR SHARE (no FOR UPDATE deadlock).
    pg_sql = str(
        sa.select(DevelopmentService)
        .where(DevelopmentService.id == service.id)
        .with_for_update(read=True)
        .compile(dialect=postgresql.dialect())
    )
    assert pg_sql.endswith("FOR SHARE")


def test_project_checks(platform):
    app, _, _ = platform
    wid = app.state.bootstrap_workspace_id
    with app.state.sessions.begin() as db:
        credential = Credential(
            workspace_id=wid,
            name="demo",
            kind="git",
            ciphertext="unused",
            key_version="1",
        )
        db.add(credential)
        db.flush()
        for fields, check in (
            ({"provider": "github"}, "git_binding_all_or_none"),
            (
                {"repository_url": "repo", "default_branch": "main"},
                "git_binding_all_or_none",
            ),
            ({"credential_id": credential.id}, "local_only_no_git_links"),
            ({"webhook_branch_filter": "main"}, "local_only_no_git_links"),
            (
                {"provider": "git", "repository_url": "repo", "default_branch": "main"},
                "provider_values",
            ),
        ):
            with (
                pytest.raises(sa.exc.IntegrityError, match="ck_projects_" + check),
                db.begin_nested(),
            ):
                db.add(
                    Project(workspace_id=wid, name="Invalid", slug="invalid", **fields)
                )
                db.flush()


def _runtime(db, slug):
    def persist(row):
        db.add(row)
        db.flush()
        return row

    wid = persist(Workspace(name=slug, slug=slug)).id
    actor = persist(
        User(
            workspace_id=wid,
            identity_provider="local",
            subject="user",
            display_name="User",
            enabled=True,
        )
    )
    ctx = AccessContext(Principal(actor.id, wid), wid, "operator", new_id())
    project = persist(Project(workspace_id=wid, name="Local", slug="local"))
    host = persist(
        DevelopmentHost(
            workspace_id=wid,
            name="PC",
            os_family="WINDOWS",
            status="ONLINE",
            host_fingerprint="a" * 64,
        )
    )
    root = persist(
        AuthorizedRoot(
            workspace_id=wid,
            host_id=host.id,
            opaque_root_key="opaque",
            display_label="Dev",
        )
    )
    binding = persist(
        LocalProjectBinding(
            workspace_id=wid,
            project_id=project.id,
            host_id=host.id,
            authorized_root_id=root.id,
            relative_path="project",
        )
    )
    service = persist(
        DevelopmentService(
            workspace_id=wid,
            binding_id=binding.id,
            name="Web",
            service_kind="FRONTEND",
            relative_root=".",
            launch_profile_json=PROFILE,
            confirmed_by=actor.id,
            confirmed_at=utcnow(),
        )
    )
    runtime = persist(
        DevelopmentRuntime(
            workspace_id=wid,
            service_id=service.id,
            host_id=host.id,
            client_run_token=new_id(),
            status="STARTING",
        )
    )
    return ctx, runtime, service, host, root


def test_scoped_authorization_confirmation_and_physical_port_exclusion(platform):
    app, _, _ = platform
    with app.state.sessions.begin() as db:
        ctx, runtime, service, host, root = _runtime(db, "alpha")
        other, second, _, other_host, _ = _runtime(db, "beta")
        assert (
            host.id != other_host.id
            and host.host_fingerprint == other_host.host_fingerprint
        )
        assert runtime.version_no == 1 and runtime.health_status == "UNKNOWN"
        local = LocalWorkspace(db)
        until = utcnow() + timedelta(minutes=2)
        with (
            pytest.raises(
                sa.exc.IntegrityError, match="ck_development_services_confirmation"
            ),
            db.begin_nested(),
        ):
            service.confirmed_at = None
            db.flush()
        with (
            pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"),
            db.begin_nested(),
        ):
            runtime.host_id = other_host.id
            db.flush()
        with pytest.raises(ServiceError) as exc:
            local.reserve_port(other, runtime.id, until)
        assert exc.value.status == 404
        for obj, changes, code in (
            (
                service,
                {"confirmed_at": None, "confirmed_by": None},
                "SERVICE_UNCONFIRMED",
            ),
            (host, {"status": "OFFLINE"}, "HOST_UNAVAILABLE"),
            (host, {"host_fingerprint": None}, "HOST_UNAVAILABLE"),
            (root, {"revoked_at": utcnow()}, "ROOT_REVOKED"),
            (runtime, {"status": "UNKNOWN"}, "INVALID_RUNTIME"),
        ):
            with pytest.raises(ServiceError) as exc, db.begin_nested():
                for key, value in changes.items():
                    setattr(obj, key, value)
                db.flush()
                local.reserve_port(ctx, runtime.id, until)
            assert exc.value.code == code

        spec = local.reserve_port(ctx, runtime.id, until)
        assert spec.port == 8000 and spec.args == ("server.js",) and spec.shell is False
        with pytest.raises(FrozenInstanceError):
            spec.port = 9999
        with (
            pytest.raises(sa.exc.IntegrityError, match="port_leases.host_fingerprint"),
            db.begin_nested(),
        ):
            local.reserve_port(other, second.id, until)
        lease = db.scalars(sa.select(PortLease)).one()
        assert (
            lease.runtime_id == runtime.id
            and lease.host_fingerprint == host.host_fingerprint
        )
        transition(runtime, "RUNNING")
        db.flush()
        assert runtime.version_no == 2
        transition(runtime, "RUNNING")
        db.flush()
        assert runtime.version_no == 2


def _assert_conflict(response, code="GIT_REPOSITORY_REQUIRED"):
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == code


def _create_local(client, headers):
    response = client.post(
        PROJECTS, headers=headers, json={"name": "Local", "slug": "local"}
    )
    assert response.status_code == 201, response.text
    project = response.json()
    assert project["source_kind"] == "LOCAL_ONLY"
    assert (
        project["provider"]
        is project["repository_url"]
        is project["default_branch"]
        is None
    )
    return project


def test_local_only_registration_and_git_guards(authenticated):
    app, client, headers = authenticated
    for partial in (
        {"provider": "github"},
        {"credential_id": new_id()},
        {"repository_url": "repo", "default_branch": "main"},
    ):
        response = client.post(
            PROJECTS,
            headers=headers,
            json={"name": "Local", "slug": "local", **partial},
        )
        assert response.status_code == 422
    project = _create_local(client, headers)
    pid = project["id"]
    with app.state.sessions() as db:
        policy = db.scalars(
            sa.select(QualityGatePolicy).where(QualityGatePolicy.project_id == pid)
        ).one()
        assert policy.enabled is False
        audit = db.scalars(
            sa.select(AuditEntry).where(
                AuditEntry.resource_id == pid, AuditEntry.operation == "POST /projects"
            )
        ).one()
        assert audit.workspace_id == headers["X-Workspace-Id"]

    path = f"{PROJECTS}/{pid}"
    bp = {"existing_jenkinsfile_mode": "GENERATED", "stages": []}
    _assert_conflict(
        client.post(
            f"{path}/test-connection",
            headers=headers | {"Idempotency-Key": new_id()},
            json={},
        ),
        "GIT_REPOSITORY_REQUIRED",
    )
    for suffix, body in (
        ("detect-stack", {"version_no": 1, "branch": "main"}),
        ("pipeline-blueprints/preview", bp),
        ("pipeline-blueprints", bp | {"expected_revision": 0}),
        ("runs", {"blueprint_id": new_id()}),
        ("runs", {"blueprint_id": new_id(), "branch": "main"}),
    ):
        _assert_conflict(
            client.post(
                f"{path}/{suffix}",
                headers=headers | {"Idempotency-Key": new_id()},
                json=body,
            ),
            "SOURCE_SNAPSHOT_REQUIRED",
        )
    assert (
        client.post(
            f"{path}/releases",
            headers=headers | {"Idempotency-Key": new_id()},
            json={"environment_id": new_id(), "pipeline_run_id": new_id()},
        ).status_code
        == 404
    )
    for suffix in ("branches", "commits", "commits?branch=other"):
        _assert_conflict(client.get(f"{path}/{suffix}", headers=headers))
    for field, value in (
        ("credential_id", new_id()),
        ("webhook_credential_id", None),
        ("webhook_blueprint_id", new_id()),
        ("webhook_branch_filter", "main"),
        ("auto_deploy_environment_id", new_id()),
        ("default_branch", "main"),
    ):
        _assert_conflict(
            client.patch(path, headers=headers, json={"version_no": 1, field: value})
        )
    _assert_conflict(client.post(f"/api/v1/webhooks/github/{pid}", json={}))
    assert client.get(path, headers=headers).json() == project


def test_attach_git_retains_identity_stack_and_audit(authenticated, tmp_path):
    app, client, headers = authenticated
    repo = tmp_path / "repo"
    initialize(repo)
    app.state.git.roots += (repo.parent,)
    project = _create_local(client, headers)
    pid = project["id"]
    path = f"{PROJECTS}/{pid}"
    overrides = {"languages": ["Python"], "container_port": 8000}
    response = client.put(
        path + "/stack-profile",
        headers=headers,
        json={"version_no": 1, "overrides": overrides},
    )
    assert response.status_code == 200
    attach = path + "/attach-git"
    body = {
        "version_no": 2,
        "provider": "local",
        "repository_url": repo.as_uri(),
        "default_branch": "main",
    }
    invalid = client.post(
        attach, headers=headers, json=body | {"credential_id": new_id()}
    )
    assert invalid.status_code == 422
    result = client.post(attach, headers=headers, json=body)
    assert result.status_code == 200, result.text
    bound = result.json()
    assert bound["id"] == pid and bound["version_no"] == 3
    assert bound["source_kind"] == "GIT_BOUND" and bound["provider"] == "local"
    assert bound["stack_overrides_json"] == overrides
    assert bound["stack_profile_json"] == project["stack_profile_json"]
    _assert_conflict(client.post(attach, headers=headers, json=body), "STALE_VERSION")
    _assert_conflict(
        client.post(attach, headers=headers, json=body | {"version_no": 3}),
        "ALREADY_GIT_BOUND",
    )
    with app.state.sessions() as db:
        audit = db.scalars(
            sa.select(AuditEntry).where(
                AuditEntry.resource_id == pid,
                AuditEntry.operation == "POST /projects/{id}/attach-git",
            )
        ).one()
        assert audit.details_json == {"provider": "local", "default_branch": "main"}
        assert (
            ProjectView.model_validate(db.get(Project, pid)).source_kind == "GIT_BOUND"
        )
        assert (
            db.scalars(
                sa.select(QualityGatePolicy).where(QualityGatePolicy.project_id == pid)
            )
            .one()
            .enabled
            is False
        )


def test_attach_rechecks_version_after_repository_validation(
    authenticated, monkeypatch
):
    app, client, headers = authenticated
    project = _create_local(client, headers)
    path = PROJECTS + "/" + project["id"]

    def archive(ctx, provider, repo):
        del ctx, provider, repo
        with app.state.sessions.begin() as db:
            db.get(Project, project["id"]).status = "ARCHIVED"

    monkeypatch.setattr(app.state.git, "validate_repository", archive)
    body = {
        "provider": "github",
        "repository_url": "https://github.com/example/repo",
        "default_branch": "main",
    }
    for version, code in [(1, "STALE_VERSION"), (2, "PROJECT_ARCHIVED")]:
        _assert_conflict(
            client.post(
                path + "/attach-git",
                headers=headers,
                json=body | {"version_no": version},
            ),
            code,
        )
    assert client.get(path, headers=headers).json()["source_kind"] == "LOCAL_ONLY"


ALLOWED = {
    "STARTING": {"RUNNING", "FAILED", "UNKNOWN"},
    "RUNNING": {"STOPPING", "EXITED", "UNKNOWN"},
    "STOPPING": {"STOPPED", "UNKNOWN"},
    "UNKNOWN": {"RUNNING", "EXITED", "STOPPED"},
    "FAILED": set(),
    "STOPPED": set(),
    "EXITED": set(),
}


@pytest.mark.parametrize(("before", "after"), product(ALLOWED, repeat=2))
def test_runtime_transition_matrix(before, after):
    runtime = DevelopmentRuntime(status=before, health_status="UNHEALTHY")
    if before != after and after not in ALLOWED[before]:
        with pytest.raises(ServiceError) as exc:
            transition(runtime, after)
        assert (
            exc.value.status == 409 and exc.value.code == "INVALID_RUNTIME_TRANSITION"
        )
        assert runtime.status == before
    else:
        transition(runtime, after)
        assert runtime.status == after
        times = (runtime.started_at, runtime.finished_at)
        transition(runtime, after)
        assert (runtime.started_at, runtime.finished_at) == times
    assert runtime.health_status == "UNHEALTHY"


def test_health_independent_from_process_lifecycle():
    runtime = DevelopmentRuntime(status="STARTING")
    transition(runtime, "RUNNING")
    started = runtime.started_at
    for health in ("HEALTHY", "UNKNOWN", "UNHEALTHY"):
        set_health(runtime, health)
        assert runtime.status == "RUNNING" and runtime.health_status == health
    with pytest.raises(ServiceError):
        set_health(runtime, "RUNNING")
    transition(runtime, "UNKNOWN")
    transition(runtime, "RUNNING")
    assert runtime.started_at == started and started is not None
    transition(runtime, "EXITED")
    assert runtime.finished_at >= started


def test_relative_paths_and_direct_entrypoints():
    assert normalize_relative_path(".") == "."
    assert normalize_relative_path("./web//src/") == "web/src"
    for path in (
        "",
        "/tmp",
        "//server/path",
        "D:/repo",
        "d:file",
        "..",
        "a/../b",
        "a/.. /b",
        "a\\b",
        "a\0b",
        "a\nb",
        "a\rb",
        "x" * 513,
    ):
        with pytest.raises(ServiceError):
            normalize_relative_path(path)
    python = PROFILE | {"executable": "python", "args": ["-m", "uvicorn", "api:app"]}
    assert validate_launch_profile(python) == (
        "python",
        ("-m", "uvicorn", "api:app"),
        8000,
    )
    for changes in (
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "api:app", "--port", "9001"],
        },
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "api:app", "--host=0.0.0.0"],
        },
        {"executable": "python", "args": ["-m", "uvicorn", "api"]},
        {"args": ["server.js", "--port=9001"]},
        {"shell": True},
        {"shell": 0},
        {"args": "server.js"},
        {"port": True},
        {"port": 65536},
        {"args": ["../server.js"]},
        {"args": ["server.js", "--shell"]},
        {"args": ["server.js", "-c"]},
        {"executable": "cmd.exe"},
        {"executable": "powershell"},
        {"executable": "/bin/sh"},
        {"executable": "npm", "args": ["run", "dev"]},
        {"executable": "python", "args": ["-c", "print(1)"]},
    ):
        with pytest.raises(ServiceError):
            validate_launch_profile(PROFILE | changes)
