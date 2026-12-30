"""Slice 1 backend tests: Alembic 0009, discovery curation, batch registration, and service/binding edits."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext

from app.core.db import create_db_engine
from app.models import Project
from test_migration_0003_eval_cache_remediation import INI, seed_0001
from test_local_workspace_schema_and_projects import PROFILE
from test_local_workspace_runtime import API, Workspace


def test_migration_0009_round_trip(tmp_path):
    url = f"sqlite:///{tmp_path}/p10_0009.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0008")
        with engine.begin() as conn:
            wid = conn.scalar(sa.text("SELECT id FROM workspaces LIMIT 1"))
            pid = conn.scalar(sa.text("SELECT id FROM projects LIMIT 1"))
            conn.execute(
                sa.text(
                    "INSERT INTO development_hosts "
                    "(id, created_at, workspace_id, version_no, name, os_family, status) "
                    "VALUES ('h1', '2026-01-01 00:00:00', :wid, 1, 'win', 'WINDOWS', 'ONLINE')"
                ),
                {"wid": wid},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO authorized_roots "
                    "(id, created_at, workspace_id, version_no, host_id, opaque_root_key, display_label) "
                    "VALUES ('r1', '2026-01-01 00:00:00', :wid, 1, 'h1', 'code', 'Code')"
                ),
                {"wid": wid},
            )
            # S03: Seed referencing binding so downgrade proves FK safety
            conn.execute(
                sa.text(
                    "INSERT INTO local_project_bindings "
                    "(id, created_at, workspace_id, version_no, project_id, host_id, authorized_root_id, relative_path) "
                    "VALUES ('b1', '2026-01-01 00:00:00', :wid, 1, :pid, 'h1', 'r1', 'app')"
                ),
                {"wid": wid, "pid": pid},
            )
        command.upgrade(cfg, "0009")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0009"
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            cols = {c["name"] for c in sa.inspect(conn).get_columns("authorized_roots")}
            assert "discovery_curation_json" in cols
            assert (
                conn.scalar(
                    sa.text("SELECT display_label FROM authorized_roots WHERE id='r1'")
                )
                == "Code"
            )
        command.downgrade(cfg, "0008")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0008"
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            cols = {c["name"] for c in sa.inspect(conn).get_columns("authorized_roots")}
            assert "discovery_curation_json" not in cols
            assert (
                conn.scalar(
                    sa.text("SELECT relative_path FROM local_project_bindings WHERE id='b1'")
                )
                == "app"
            )
        command.upgrade(cfg, "0009")
    finally:
        engine.dispose()


def test_root_curation_persists_and_injects_into_discover_payload(authenticated):
    ws = Workspace(authenticated)
    roots = ws.get(f"/hosts/{ws.host}/roots")
    root = roots[0]
    assert root["discovery_curation_json"] is None

    # Reject excluding root itself
    res_bad = ws.client.put(
        f"{API}/roots/{ws.root}/curation",
        headers=ws.headers,
        json={"version_no": root["version_no"], "excluded_paths": ["."]},
    )
    assert res_bad.status_code == 422

    # Save valid curation
    res_ok = ws.client.put(
        f"{API}/roots/{ws.root}/curation",
        headers=ws.headers,
        json={
            "version_no": root["version_no"],
            "excluded_paths": ["refs", "tmp/old", "refs"],
            "pinned_roots": ["apps/custom"],
            "merged_groups": {"apps/main": ["apps/main/sub"]},
        },
    )
    assert res_ok.status_code == 200
    updated = res_ok.json()
    assert updated["version_no"] == root["version_no"] + 1
    assert updated["discovery_curation_json"] == {
        "excluded_paths": ["refs", "tmp/old"],
        "pinned_roots": ["apps/custom"],
        "merged_groups": {"apps/main": ["apps/main/sub"]},
    }

    # S05: Reject oversized merged_groups (>32 members) instead of silently truncating
    res_oversized = ws.client.put(
        f"{API}/roots/{ws.root}/curation",
        headers=ws.headers,
        json={
            "version_no": updated["version_no"],
            "merged_groups": {"apps/main": [f"apps/svc-{i}" for i in range(33)]},
        },
    )
    assert res_oversized.status_code == 422

    # Stale version rejected
    res_stale = ws.client.put(
        f"{API}/roots/{ws.root}/curation",
        headers=ws.headers,
        json={"version_no": root["version_no"], "excluded_paths": []},
    )
    assert res_stale.status_code == 409

    # Discover injects persisted exclusions and pinned roots + supports browse/inspect modes
    cmd = ws.post(
        f"/roots/{ws.root}/discover",
        {"mode": "projects", "max_depth": 5, "relative_path": "sub"},
    )
    assert cmd["payload_json"]["mode"] == "projects"
    assert cmd["payload_json"]["max_depth"] == 5
    assert cmd["payload_json"]["relative_path"] == "sub"
    assert cmd["payload_json"]["excluded_paths"] == ["refs", "tmp/old"]
    assert cmd["payload_json"]["pinned_roots"] == ["apps/custom"]

    browse_cmd = ws.post(
        f"/roots/{ws.root}/discover",
        {"mode": "browse", "relative_path": "apps"},
    )
    assert browse_cmd["payload_json"]["mode"] == "browse"
    assert browse_cmd["payload_json"]["relative_path"] == "apps"


def test_batch_registration_atomic_and_service_binding_crud(authenticated):
    ws = Workspace(authenticated)

    # Atomic rollback if second item conflicts (duplicate slug)
    conflict = ws.client.post(
        f"{API}/bindings/batch",
        headers=ws.headers,
        json={
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "items": [
                {
                    "relative_path": "app-one",
                    "name": "App One",
                    "slug": "dup-slug",
                    "discovery_digest": "a" * 64,
                    "services": [],
                },
                {
                    "relative_path": "app-two",
                    "name": "App Two",
                    "slug": "dup-slug",
                    "discovery_digest": "b" * 64,
                    "services": [],
                },
            ],
        },
    )
    assert conflict.status_code == 409
    with ws.state.sessions() as db:
        assert db.scalar(sa.select(Project).where(Project.slug == "dup-slug")) is None

    # Valid batch registration of two independent projects
    batch = ws.post(
        "/bindings/batch",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "items": [
                {
                    "relative_path": "proj-alpha",
                    "name": "Project Alpha",
                    "slug": "proj-alpha",
                    "discovery_digest": "a" * 64,
                    "local_stack_evidence_json": {
                        "languages": ["Python", "TypeScript"],
                        "frameworks": ["FastAPI", "Vue"],
                        "package_managers": ["pip", "npm"],
                        "external_dependencies": [
                            {"name": "mysql", "kind": "COMPOSE_SERVICE", "source": "docker-compose.yml"},
                            {"name": "redis", "kind": "COMPOSE_SERVICE", "source": "docker-compose.yml"},
                        ],
                    },
                    "services": [
                        {
                            "name": "backend",
                            "service_kind": "BACKEND",
                            "relative_root": ".",
                            "launch_profile_json": {
                                "executable": "python",
                                "args": ["-m", "uvicorn", "api.main:app"],
                                "port": 8000,
                                "shell": False,
                            },
                            "health_probe_json": {"kind": "HTTP", "path": "/health"},
                        }
                    ],
                },
                {
                    "relative_path": "proj-beta",
                    "name": "Project Beta",
                    "slug": "proj-beta",
                    "discovery_digest": "b" * 64,
                    "services": [
                        {
                            "name": "web",
                            "service_kind": "FRONTEND",
                            "relative_root": ".",
                            "launch_profile_json": PROFILE,
                        }
                    ],
                },
            ],
        },
    )
    assert len(batch["registered"]) == 2
    p1 = batch["registered"][0]
    p2 = batch["registered"][1]
    assert p1["project_id"] != p2["project_id"]

    # ProjectContext v1 includes external dependencies and package managers
    ctx_resp = ws.client.get(
        f"/api/v1/projects/{p1['project_id']}/context", headers=ws.headers
    )
    assert ctx_resp.status_code == 200
    binding_ctx = ctx_resp.json()["projection"]["local_bindings"][0]
    assert binding_ctx["detected_package_managers"] == ["pip", "npm"]
    assert [d["name"] for d in binding_ctx["external_dependencies"]] == ["mysql", "redis"]

    # Confirm service, then PATCH relative_root -> resets confirmation
    svc = p1["services"][0]
    confirmed = ws.post(f"/services/{svc['id']}/confirm", {"version_no": svc["version_no"]})
    assert confirmed["confirmed_at"] is not None

    patch_resp = ws.client.patch(
        f"{API}/services/{svc['id']}",
        headers=ws.headers,
        json={
            "version_no": confirmed["version_no"],
            "name": "api-backend",
            "relative_root": "backend",
        },
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["name"] == "api-backend"
    assert patched["relative_root"] == "backend"
    assert patched["confirmed_at"] is None

    # Delete service and delete binding cleanly
    del_svc = ws.client.delete(f"{API}/services/{svc['id']}", headers=ws.headers)
    assert del_svc.status_code == 204
    del_bind = ws.client.delete(
        f"{API}/bindings/{p2['binding']['id']}", headers=ws.headers
    )
    assert del_bind.status_code == 204
    # Project itself remains intact after unbinding
    proj_resp = ws.client.get(f"/api/v1/projects/{p2['project_id']}", headers=ws.headers)
    assert proj_resp.status_code == 200
