"""Slice 2 backend tests: python_env profiles, package_script sha256 validation, check-ports, and ProjectContext."""

from __future__ import annotations

import hashlib

import pytest

from app.core.errors import ServiceError
from app.domains.local_workspace import validate_launch_profile, validate_launch_profile_full
from test_local_workspace_runtime import API, Workspace


def test_validate_launch_profile_python_envs_and_package_script():
    # Valid project_venv
    exe, args, port, meta = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "api.main:app"],
            "port": 8000,
            "shell": False,
            "python_env": {"kind": "project_venv", "relative_dir": ".venv"},
        }
    )
    assert exe == "python" and args == ("-m", "uvicorn", "api.main:app") and port == 8000
    assert meta["python_env_kind"] == "project_venv"
    assert meta["python_env_target"] == ".venv"

    # Valid conda env
    _, _, _, meta_conda = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["main.py"],
            "port": 8001,
            "shell": False,
            "python_env": {"kind": "conda", "env_name": "langchain_env"},
        }
    )
    assert meta_conda["python_env_kind"] == "conda"
    assert meta_conda["python_env_target"] == "langchain_env"

    # Valid uv env
    _, _, _, meta_uv = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["main.py"],
            "port": 8002,
            "shell": False,
            "python_env": {"kind": "uv"},
        }
    )
    assert meta_uv["python_env_kind"] == "uv"

    # Reject absolute path or traversal in python_env
    for bad_env in (
        {"kind": "project_venv", "relative_dir": r"C:\Python311"},
        {"kind": "project_venv", "relative_dir": "../other"},
        {"kind": "project_venv", "relative_dir": "."},
        {"kind": "conda", "env_name": "../evil"},
        {"kind": "custom_path", "path": "/usr/bin/python"},
    ):
        with pytest.raises(ServiceError):
            validate_launch_profile(
                {
                    "executable": "python",
                    "args": ["main.py"],
                    "port": 8000,
                    "shell": False,
                    "python_env": bad_env,
                }
            )

    # Valid governed package_script
    cmd = "vite"
    sha = hashlib.sha256(cmd.encode("utf-8")).hexdigest()
    exe, args, port, meta_pkg = validate_launch_profile_full(
        {
            "kind": "package_script",
            "executable": "pnpm",
            "script_name": "dev",
            "script_command": cmd,
            "script_sha256": sha,
            "port": 5173,
            "shell": False,
        }
    )
    assert exe == "pnpm" and args == ("run", "dev") and port == 5173
    assert meta_pkg["kind"] == "package_script"
    assert meta_pkg["script_sha256"] == sha

    # S01: Reject explicit vite --port conflicting with reserved port
    cmd_port = "vite --port 4100"
    sha_port = hashlib.sha256(cmd_port.encode("utf-8")).hexdigest()
    with pytest.raises(ServiceError):
        validate_launch_profile(
            {
                "kind": "package_script",
                "executable": "npm",
                "script_name": "dev",
                "script_command": cmd_port,
                "script_sha256": sha_port,
                "port": 5173,
                "shell": False,
            }
        )
    exe_p, _, port_p, _ = validate_launch_profile_full(
        {
            "kind": "package_script",
            "executable": "npm",
            "script_name": "dev",
            "script_command": cmd_port,
            "script_sha256": sha_port,
            "port": 4100,
            "shell": False,
        }
    )
    assert exe_p == "npm" and port_p == 4100

    # Reject mismatched script_sha256 or shell=True or unsupported runner
    with pytest.raises(ServiceError):
        validate_launch_profile(
            {
                "kind": "package_script",
                "executable": "npm",
                "script_name": "dev",
                "script_command": "vite",
                "script_sha256": "0" * 64,
                "port": 5173,
                "shell": False,
            }
        )
    with pytest.raises(ServiceError):
        validate_launch_profile(
            {
                "kind": "package_script",
                "executable": "bash",
                "script_name": "dev",
                "script_command": "vite",
                "script_sha256": sha,
                "port": 5173,
                "shell": False,
            }
        )


def test_slice2_start_command_payload_check_ports_and_context(authenticated):
    ws = Workspace(authenticated)
    # Mark host ONLINE via companion poll
    ws.post("/companion/poll", {"observations": []})

    cmd_str = "vite"
    sha = hashlib.sha256(cmd_str.encode("utf-8")).hexdigest()
    batch = ws.post(
        "/bindings/batch",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "items": [
                {
                    "relative_path": "fullstack-app",
                    "name": "Fullstack App",
                    "slug": "fullstack-app",
                    "discovery_digest": "c" * 64,
                    "services": [
                        {
                            "name": "backend",
                            "service_kind": "BACKEND",
                            "relative_root": ".",
                            "launch_profile_json": {
                                "executable": "python",
                                "args": ["-m", "uvicorn", "api.main:app"],
                                "port": 8008,
                                "shell": False,
                                "python_env": {"kind": "project_venv", "relative_dir": ".venv"},
                            },
                        },
                        {
                            "name": "frontend",
                            "service_kind": "FRONTEND",
                            "relative_root": "frontend",
                            "launch_profile_json": {
                                "kind": "package_script",
                                "executable": "npm",
                                "script_name": "dev",
                                "script_command": cmd_str,
                                "script_sha256": sha,
                                "port": 5173,
                                "shell": False,
                            },
                        },
                    ],
                }
            ],
        },
    )
    reg = batch["registered"][0]
    pid = reg["project_id"]
    be, fe = reg["services"]

    # Confirm both services and verify START payloads carry python_env & script_sha256
    ws.post(f"/services/{be['id']}/confirm", {"version_no": be["version_no"]})
    ws.post(f"/services/{fe['id']}/confirm", {"version_no": fe["version_no"]})

    ws.post(f"/services/{be['id']}/start", {"bind_address": "127.0.0.1"}, key="start-be-s2")
    ws.post(f"/services/{fe['id']}/start", {"bind_address": "127.0.0.1"}, key="start-fe-s2")
    polled = ws.post("/companion/poll", {"observations": []})
    start_cmds = {c["payload_json"]["service_id"]: c["payload_json"] for c in polled["commands"]}
    assert start_cmds[be["id"]]["python_env_kind"] == "project_venv"
    assert start_cmds[be["id"]]["python_env_target"] == ".venv"
    assert start_cmds[fe["id"]]["kind"] == "package_script"
    assert start_cmds[fe["id"]]["executable"] == "npm"
    assert start_cmds[fe["id"]]["script_name"] == "dev"
    assert start_cmds[fe["id"]]["script_sha256"] == sha

    # Read-only check-ports dispatches mode=check_ports command
    check_cmds = ws.post(f"/projects/{pid}/check-ports", {"bind_address": "127.0.0.1"})
    assert len(check_cmds) == 1
    assert check_cmds[0]["payload_json"]["mode"] == "check_ports"
    assert check_cmds[0]["payload_json"]["ports"] == [5173, 8008]

    # ProjectContext v1 summarizes python_env & package_script with zero host absolute paths
    ctx_resp = ws.client.get(f"/api/v1/projects/{pid}/context", headers=ws.headers)
    assert ctx_resp.status_code == 200
    svcs_ctx = {
        s["name"]: s["launch_profile"]
        for s in ctx_resp.json()["projection"]["local_bindings"][0]["services"]
    }
    assert svcs_ctx["backend"]["python_env"] == {"kind": "project_venv", "relative_dir": ".venv"}
    assert svcs_ctx["frontend"]["kind"] == "package_script"
    assert svcs_ctx["frontend"]["script_name"] == "dev"
    assert svcs_ctx["frontend"]["args"] == ["run", "dev"]


def test_check_project_ports_chunks_over_32_ports_s04(authenticated):
    ws = Workspace(authenticated)
    ws.post("/companion/poll", {"observations": []})
    binding1 = ws.post(
        "/bindings",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "relative_path": "p1",
            "name": "Many Ports",
            "slug": "many-ports",
            "discovery_digest": "d" * 64,
        },
    )
    pid = binding1["project_id"]
    binding2 = ws.post(
        "/bindings",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "relative_path": "p2",
            "project_id": pid,
            "discovery_digest": "e" * 64,
        },
    )
    for i in range(33):
        bid = binding1["id"] if i < 20 else binding2["id"]
        ws.post(
            f"/bindings/{bid}/services",
            {
                "name": f"svc-{i}",
                "service_kind": "BACKEND",
                "relative_root": ".",
                "launch_profile_json": {
                    "executable": "python",
                    "args": ["main.py"],
                    "port": 8000 + i,
                    "shell": False,
                },
            },
        )
    cmds = ws.post(f"/projects/{pid}/check-ports", {"bind_address": "127.0.0.1"})
    assert len(cmds) == 2
    all_checked = [p for c in cmds for p in c["payload_json"]["ports"]]
    assert all_checked == list(range(8000, 8033))


def test_temporary_override_port_lifecycle_and_unsupported_rejection(authenticated):
    ws = Workspace(authenticated)
    ws.post("/companion/poll", {"observations": []})

    cmd_vite_fixed = 'vite --port "4100"'
    sha_fixed = hashlib.sha256(cmd_vite_fixed.encode("utf-8")).hexdigest()
    cmd_vue_cli = "vue-cli-service serve"
    sha_vue = hashlib.sha256(cmd_vue_cli.encode("utf-8")).hexdigest()

    batch = ws.post(
        "/bindings/batch",
        {
            "host_id": ws.host,
            "authorized_root_id": ws.root,
            "items": [
                {
                    "relative_path": "port-loop",
                    "name": "Port Loop",
                    "slug": "port-loop",
                    "discovery_digest": "f" * 64,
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
                        },
                        {
                            "name": "vue-fe",
                            "service_kind": "FRONTEND",
                            "relative_root": "web",
                            "launch_profile_json": {
                                "kind": "package_script",
                                "executable": "npm",
                                "script_name": "dev",
                                "script_command": cmd_vue_cli,
                                "script_sha256": sha_vue,
                                "port": 8080,
                                "shell": False,
                            },
                        },
                        {
                            "name": "fixed-vite",
                            "service_kind": "FRONTEND",
                            "relative_root": "fixed",
                            "launch_profile_json": {
                                "kind": "package_script",
                                "executable": "npm",
                                "script_name": "dev",
                                "script_command": cmd_vite_fixed,
                                "script_sha256": sha_fixed,
                                "port": 4100,
                                "shell": False,
                            },
                        },
                    ],
                }
            ],
        },
    )
    reg = batch["registered"][0]
    pid = reg["project_id"]
    svcs = {s["name"]: s for s in reg["services"]}
    for svc in svcs.values():
        ws.post(f"/services/{svc['id']}/confirm", {"version_no": svc["version_no"]})

    # Workspace view exposes port_override capability & downstream impact hint
    wview = ws.client.get(f"{API}/projects/{pid}/workspace", headers=ws.headers).json()
    by_name = {item["service"]["name"]: item for item in wview["bindings"][0]["services"]}
    assert by_name["backend"]["port_override"]["mode"] == "CLI_FLAG"
    assert by_name["backend"]["port_override"]["downstream_impact_hint"] is True
    assert by_name["vue-fe"]["port_override"]["mode"] == "CLI_FLAG"
    assert by_name["vue-fe"]["port_override"]["downstream_impact_hint"] is False
    assert by_name["fixed-vite"]["port_override"]["mode"] == "UNSUPPORTED"
    assert by_name["fixed-vite"]["port_override"]["supported"] is False

    # Fixed-port Vite script rejects temporary override_port != configured port
    bad_resp = ws.client.post(
        f"{API}/services/{svcs['fixed-vite']['id']}/start",
        headers={**ws.headers, "Idempotency-Key": "override-fixed-bad"},
        json={"bind_address": "127.0.0.1", "override_port": 4105},
    )
    assert bad_resp.status_code == 422
    assert bad_resp.json()["error"]["code"] == "PORT_OVERRIDE_UNSUPPORTED"

    # F07: Strict integer port validation rejects bool/string/float coercion
    for invalid_port in (True, "9528", 9528.0):
        resp_bad_type = ws.client.post(
            f"{API}/services/{svcs['vue-fe']['id']}/start",
            headers={**ws.headers, "Idempotency-Key": f"bad-port-{type(invalid_port).__name__}"},
            json={"bind_address": "127.0.0.1", "override_port": invalid_port},
        )
        assert resp_bad_type.status_code == 422

    # Start vue-fe on temporary override_port 9528 (default 8080 untouched)
    rt = ws.post(
        f"/services/{svcs['vue-fe']['id']}/start",
        {"bind_address": "127.0.0.1", "override_port": 9528},
        key="start-vue-override",
    )
    assert rt["configured_port"] == 8080
    assert rt["target_port"] == 9528
    assert rt["is_temporary_port"] is True
    assert rt["port_lease"]["port"] == 9528

    # Default service launch_profile_json remains 8080
    svc_after = ws.client.get(f"{API}/services/{svcs['vue-fe']['id']}", headers=ws.headers).json()
    assert svc_after["launch_profile_json"]["port"] == 8080

    # check-ports excludes currently leased override port 9528
    chk = ws.post(f"/projects/{pid}/check-ports", {"bind_address": "127.0.0.1"})
    assert 9528 in chk[0]["payload_json"]["exclude_ports"]

    # Companion claims START and reports observed_port=9528
    polled = ws.post("/companion/poll", {"observations": []})
    start_cmd = next(c for c in polled["commands"] if c["command_type"] == "START")
    assert start_cmd["payload_json"]["port"] == 9528
    assert start_cmd["payload_json"]["configured_port"] == 8080
    ws.post(
        f"/companion/commands/{start_cmd['id']}/result",
        {
            "status": "SUCCEEDED",
            "observation": {
                "runtime_id": rt["id"],
                "client_run_token": rt["client_run_token"],
                "status": "RUNNING",
                "health_status": "HEALTHY",
                "os_pid": 4242,
                "process_started_at": "2026-12-16T06:00:00Z",
                "os_group_id": "Local\\aof-" + "a" * 32,
                "observed_port": 9528,
            },
        },
    )
    active = ws.get("/companion/runtimes/active")
    assert active[0]["port"] == 9528
    assert active[0]["configured_port"] == 8080
    assert active[0]["observed_port"] == 9528

    wview2 = ws.client.get(f"{API}/projects/{pid}/workspace", headers=ws.headers).json()
    assert "http://127.0.0.1:9528" in wview2["summary"]["active_endpoints"]

    # F03 (probe-less): PORT_NOT_LISTENING with health_status=UNKNOWN clears observed_port & suppresses endpoint
    ws.post(
        f"/companion/runtimes/{rt['id']}/observe",
        {
            "runtime_id": rt["id"],
            "client_run_token": rt["client_run_token"],
            "status": "RUNNING",
            "health_status": "UNKNOWN",
            "os_pid": 4242,
            "process_started_at": "2026-12-16T06:00:00Z",
            "os_group_id": "Local\\aof-" + "a" * 32,
            "failure_reason": "PORT_NOT_LISTENING",
        },
    )
    wview_lost = ws.client.get(f"{API}/projects/{pid}/workspace", headers=ws.headers).json()
    assert "http://127.0.0.1:9528" not in wview_lost["summary"]["active_endpoints"]
    vue_item = next(
        s for s in wview_lost["bindings"][0]["services"] if s["service"]["name"] == "vue-fe"
    )
    assert vue_item["latest_runtime"]["observed_port"] is None
    assert vue_item["latest_runtime"]["failure_reason"] == "PORT_NOT_LISTENING"

    # Stop releases temporary PortLease; next default Start uses configured 8080 again
    ws.post(f"/runtimes/{rt['id']}/stop", {}, key="stop-vue-override")
    polled2 = ws.post("/companion/poll", {"observations": []})
    stop_cmd = next(c for c in polled2["commands"] if c["command_type"] == "STOP")
    ws.post(
        f"/companion/commands/{stop_cmd['id']}/result",
        {
            "status": "SUCCEEDED",
            "observation": {
                "runtime_id": rt["id"],
                "client_run_token": rt["client_run_token"],
                "status": "STOPPED",
                "health_status": "UNKNOWN",
                "os_pid": 4242,
                "process_started_at": "2026-12-16T06:00:00Z",
                "os_group_id": "Local\\aof-" + "a" * 32,
            },
        },
    )
    rt_default = ws.post(
        f"/services/{svcs['vue-fe']['id']}/start",
        {"bind_address": "127.0.0.1"},
        key="start-vue-default-again",
    )
    assert rt_default["configured_port"] == 8080
    assert rt_default["target_port"] == 8080
    assert rt_default["is_temporary_port"] is False


def test_migration_0010_roundtrip_and_postgres_ddl(tmp_path):
    from io import StringIO

    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config
    from alembic.migration import MigrationContext

    from app.core.db import create_db_engine
    from test_migration_0003_eval_cache_remediation import INI, seed_0001

    url = f"sqlite:///{tmp_path}/m0010.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0010")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0010"
            cols = {c["name"] for c in sa.inspect(conn).get_columns("development_runtimes")}
            assert {"target_port", "observed_port"} <= cols
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        command.downgrade(cfg, "0009")
        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0009"
            cols = {c["name"] for c in sa.inspect(conn).get_columns("development_runtimes")}
            assert "target_port" not in cols and "observed_port" not in cols
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()

    sql = StringIO()
    pg_cfg = Config(str(INI), output_buffer=sql)
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.upgrade(pg_cfg, "0009:0010", sql=True)
    ddl = sql.getvalue()
    assert "ADD COLUMN target_port INTEGER" in ddl
    assert "ADD COLUMN observed_port INTEGER" in ddl
    assert "PRAGMA" not in ddl.upper() and "_ALEMBIC_TMP" not in ddl.upper()
