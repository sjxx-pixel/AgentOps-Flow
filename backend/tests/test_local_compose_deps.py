"""HTTP & companion contract tests for Local Dev Workspace Docker dependency management."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
import sqlalchemy as sa
from test_v15_p10b_local_workspace_runtime import API, Workspace


def test_compose_deps_config_persists_across_redetect_and_dispatches_commands(authenticated):
    ws = Workspace(authenticated)
    binding = ws.post(
        "/bindings",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "relative_path": "agent-app",
            "slug": "agent-app",
            "name": "Agent App",
            "discovery_digest": "d" * 64,
            "local_stack_evidence_json": {
                "external_dependencies": [
                    {"name": "redis", "source": "requirements.txt"},
                    {"name": "qdrant", "source": "requirements.txt"},
                ]
            },
        },
    )
    binding_id = binding["id"]
    assert binding["compose_deps_config_json"] is None

    svc = ws.post(
        f"/bindings/{binding_id}/services",
        {
            "name": "backend",
            "service_kind": "BACKEND",
            "relative_root": ".",
            "launch_profile_json": {
                "executable": "python",
                "args": ["-m", "uvicorn", "main:app"],
                "port": 8000,
                "shell": False,
            },
        },
    )
    assert svc["id"]

    # 1. Save per-binding Compose dependency config (optimistic concurrency version_no)
    cfg_resp = ws.client.patch(
        f"{API}/bindings/{binding_id}/compose-deps-config",
        headers=ws.headers,
        json={
            "version_no": binding["version_no"],
            "auto_start": True,
            "compose_file": "docker-compose.dev.yml",
            "selected_services": ["redis", "qdrant", "temporal"],
        },
    )
    assert cfg_resp.status_code == 200, cfg_resp.text
    updated = cfg_resp.json()
    assert updated["version_no"] == binding["version_no"] + 1
    assert updated["compose_deps_config_json"] == {
        "auto_start": True,
        "compose_file": "docker-compose.dev.yml",
        "selected_services": ["redis", "qdrant", "temporal"],
    }

    # Stale version_no rejected with 409 STALE_VERSION
    stale_resp = ws.client.patch(
        f"{API}/bindings/{binding_id}/compose-deps-config",
        headers=ws.headers,
        json={
            "version_no": binding["version_no"],
            "auto_start": False,
        },
    )
    assert stale_resp.status_code == 409
    assert stale_resp.json()["error"]["code"] == "STALE_VERSION"

    # 2. Updating local_stack_evidence_json (Re-detect) NEVER wipes compose_deps_config_json
    ev_resp = ws.client.patch(
        f"{API}/bindings/{binding_id}/evidence",
        headers=ws.headers,
        json={
            "version_no": updated["version_no"],
            "discovery_digest": "e" * 64,
            "local_stack_evidence_json": {
                "external_dependencies": [{"name": "redis", "source": "pyproject.toml"}]
            },
        },
    )
    assert ev_resp.status_code == 200, ev_resp.text
    after_ev = ev_resp.json()
    assert after_ev["compose_deps_config_json"] == updated["compose_deps_config_json"]

    # 3. Inspect command dispatches DISCOVER(mode='compose_deps_inspect') with local_service_ports
    insp_resp = ws.client.post(
        f"{API}/bindings/{binding_id}/compose-deps/inspect",
        headers=ws.headers,
        json={},
    )
    assert insp_resp.status_code == 202, insp_resp.text
    insp_cmd = insp_resp.json()
    assert insp_cmd["command_type"] == "DISCOVER"
    assert insp_cmd["payload_json"]["mode"] == "compose_deps_inspect"
    assert insp_cmd["payload_json"]["compose_file"] == "docker-compose.dev.yml"
    assert insp_cmd["payload_json"]["selected_services"] == ["redis", "qdrant", "temporal"]
    assert insp_cmd["payload_json"]["local_service_ports"] == [8000]

    polled = ws.post("/companion/poll", {"observations": []})["commands"]
    assert [c["id"] for c in polled] == [insp_cmd["id"]]
    ws.post(
        f"/companion/commands/{insp_cmd['id']}/result",
        {
            "status": "SUCCEEDED",
            "result_json": {
                "mode": "compose_deps_inspect",
                "has_compose": True,
                "compose_file": "docker-compose.dev.yml",
                "docker_status": "READY",
                "services": [],
                "code_dependencies": [],
                "summary": {
                    "selected_count": 3,
                    "ready_count": 1,
                    "to_start_count": 2,
                    "conflict_count": 0,
                    "all_selected_ready": False,
                },
            },
        },
    )

    # 4. Start & Stop commands enforce Idempotency-Key and dispatch COMPOSE_DEPS
    start_headers = {**ws.headers, "Idempotency-Key": "idem-compose-start-1"}
    start_r1 = ws.client.post(
        f"{API}/bindings/{binding_id}/compose-deps/start",
        headers=start_headers,
        json={},
    )
    assert start_r1.status_code == 202, start_r1.text
    start_cmd = start_r1.json()
    assert start_cmd["command_type"] == "COMPOSE_DEPS"
    assert start_cmd["payload_json"]["action"] == "START"
    assert start_cmd["payload_json"]["services"] == ["redis", "qdrant", "temporal"]
    assert start_cmd["payload_json"]["local_service_ports"] == [8000]

    # Duplicate Idempotency-Key returns identical command without double-queueing
    start_r2 = ws.client.post(
        f"{API}/bindings/{binding_id}/compose-deps/start",
        headers=start_headers,
        json={},
    )
    assert start_r2.status_code == 202
    assert start_r2.json()["id"] == start_cmd["id"]

    polled_start = ws.post("/companion/poll", {"observations": []})["commands"]
    assert [c["id"] for c in polled_start] == [start_cmd["id"]]
    ws.post(
        f"/companion/commands/{start_cmd['id']}/result",
        {
            "status": "SUCCEEDED",
            "result_json": {
                "action": "START",
                "started_services": ["qdrant", "temporal"],
                "already_running_services": ["redis"],
                "skipped_external_services": [],
            },
        },
    )

    stop_r = ws.client.post(
        f"{API}/bindings/{binding_id}/compose-deps/stop",
        headers={**ws.headers, "Idempotency-Key": "idem-compose-stop-1"},
        json={},
    )
    assert stop_r.status_code == 202, stop_r.text
    stop_cmd = stop_r.json()
    assert stop_cmd["command_type"] == "COMPOSE_DEPS"
    assert stop_cmd["payload_json"]["action"] == "STOP"


def test_compose_deps_rejects_unsafe_compose_file_and_cancels_when_root_revoked(authenticated):
    ws = Workspace(authenticated)
    binding = ws.post(
        "/bindings",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "relative_path": "svc",
            "slug": "svc",
            "name": "Svc",
            "discovery_digest": "d" * 64,
        },
    )
    bad = ws.client.patch(
        f"{API}/bindings/{binding['id']}/compose-deps-config",
        headers=ws.headers,
        json={
            "version_no": binding["version_no"],
            "compose_file": "../docker-compose.yml",
        },
    )
    assert bad.status_code == 422

    queued = ws.client.post(
        f"{API}/bindings/{binding['id']}/compose-deps/start",
        headers={**ws.headers, "Idempotency-Key": "idem-revoked-check"},
        json={"services": ["redis"]},
    )
    assert queued.status_code == 202
    cmd_id = queued.json()["id"]

    # Revoke root before companion polls -> command is cancelled on poll with AUTHORIZATION_CHANGED
    roots = ws.get(f"/hosts/{ws.host}/roots")
    root_ver = next(r["version_no"] for r in roots if r["id"] == ws.root)
    ws.post(f"/roots/{ws.root}/revoke", {"version_no": root_ver})

    polled = ws.post("/companion/poll", {"observations": []})["commands"]
    assert polled == []
    after_cmd = ws.get(f"/commands/{cmd_id}")
    assert after_cmd["status"] == "FAILED"
    assert after_cmd["error_code"] == "AUTHORIZATION_CHANGED"


def test_alembic_0023_upgrade_and_downgrade_round_trip(tmp_path: Path):
    backend_dir = Path(__file__).resolve().parents[1]
    db_file = tmp_path / "mig_0023.sqlite3"
    cfg = AlembicConfig(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    command.upgrade(cfg, "0022")
    command.upgrade(cfg, "0023")

    eng = sa.create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        cols = {c["name"] for c in sa.inspect(eng).get_columns("local_project_bindings")}
        assert "compose_deps_config_json" in cols
    finally:
        eng.dispose()

    command.downgrade(cfg, "0022")
    eng2 = sa.create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        cols2 = {c["name"] for c in sa.inspect(eng2).get_columns("local_project_bindings")}
        assert "compose_deps_config_json" not in cols2
    finally:
        eng2.dispose()

    command.upgrade(cfg, "0023")
