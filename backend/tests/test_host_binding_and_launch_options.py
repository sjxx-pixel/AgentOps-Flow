"""Tests for bind_address (--host), dev launch options, overlapping port leases, and binding evidence sync."""

from __future__ import annotations

import pytest

from app.core.errors import ServiceError
from app.domains.local_workspace import validate_launch_profile_full


def test_validate_launch_profile_accepts_bind_address_reload_extra_args_and_env_vars():
    exe, args, port, meta = validate_launch_profile_full(
        {
            "executable": "python",
            "args": ["-m", "uvicorn", "demo_web.app:create_app", "--factory"],
            "port": 20001,
            "bind_address": "100.64.0.10",
            "shell": False,
            "python_env": {"kind": "project_venv", "relative_dir": ".venv"},
            "reload": True,
            "extra_args": ["--log-level", "debug"],
            "env_vars": {"LOG_LEVEL": "debug"},
        }
    )
    assert exe == "python"
    assert args == ("-m", "uvicorn", "demo_web.app:create_app", "--factory")
    assert port == 20001
    assert meta["bind_address"] == "100.64.0.10"
    assert meta["reload"] is True
    assert meta["extra_args"] == ("--log-level", "debug")
    assert meta["env_vars"] == (("LOG_LEVEL", "debug"),)

    # Rejects invalid bind_address, shell metacharacters, and blocked env vars
    with pytest.raises(ServiceError) as exc1:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["-m", "demo_web"],
                "port": 8080,
                "bind_address": "224.0.0.1",
                "shell": False,
            }
        )
    assert exc1.value.code == "INVALID_ADDRESS"

    with pytest.raises(ServiceError) as exc2:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["-m", "demo_web"],
                "port": 8080,
                "shell": False,
                "extra_args": ["--config", "a;rm"],
            }
        )
    assert exc2.value.code == "INVALID_LAUNCH_PROFILE"

    with pytest.raises(ServiceError) as exc3:
        validate_launch_profile_full(
            {
                "executable": "python",
                "args": ["-m", "demo_web"],
                "port": 8080,
                "shell": False,
                "env_vars": {"AOF_TOKEN": "nope"},
            }
        )
    assert exc3.value.code == "INVALID_LAUNCH_PROFILE"


def test_start_uses_service_bind_address_conflicts_wildcard_and_updates_evidence(
    authenticated,
):
    _app, client, auth_headers = authenticated
    # Create paired host + authorized root + project binding via API
    pair_res = client.post(
        "/api/v1/local-workspace/hosts/pairing-token",
        headers=auth_headers,
        json={"name": "win-dev", "os_family": "WINDOWS"},
    )
    assert pair_res.status_code == 201
    host_id = pair_res.json()["host_id"]
    token = pair_res.json()["pairing_token"]

    paired = client.post(
        "/api/v1/local-workspace/companion/pair",
        json={
            "pairing_token": token,
            "host_fingerprint": "a" * 64,
            "os_family": "WINDOWS",
        },
    )
    assert paired.status_code == 200

    root_res = client.post(
        f"/api/v1/local-workspace/hosts/{host_id}/roots",
        headers=auth_headers,
        json={"opaque_root_key": "demo-app-root", "display_label": "Demo-App"},
    )
    assert root_res.status_code == 201
    root_id = root_res.json()["id"]

    bind_res = client.post(
        "/api/v1/local-workspace/bindings",
        headers=auth_headers,
        json={
            "host_id": host_id,
            "authorized_root_id": root_id,
            "relative_path": ".",
            "slug": "demo-app",
            "name": "Demo-App",
        },
    )
    assert bind_res.status_code == 201
    binding_id = bind_res.json()["id"]
    binding_ver = bind_res.json()["version_no"]

    # Update binding evidence (Re-detect persistence)
    ev_res = client.patch(
        f"/api/v1/local-workspace/bindings/{binding_id}/evidence",
        headers=auth_headers,
        json={
            "version_no": binding_ver,
            "discovery_digest": "b" * 64,
            "local_stack_evidence_json": {
                "host_environments": {
                    "conda_envs": ["ml-dev"],
                    "network_addresses": {"tailscale_ips": ["100.64.0.10"], "lan_ips": ["192.168.1.20"]},
                },
                "python_envs_detected": [{"kind": "project_venv", "relative_dir": ".venv"}],
            },
        },
    )
    assert ev_res.status_code == 200
    assert ev_res.json()["local_stack_evidence_json"]["host_environments"]["network_addresses"]["tailscale_ips"] == ["100.64.0.10"]

    # Create two services: svc1 bound to 0.0.0.0:20001, svc2 bound to 100.64.0.10:20001
    svc1 = client.post(
        f"/api/v1/local-workspace/bindings/{binding_id}/services",
        headers=auth_headers,
        json={
            "name": "demo-web",
            "service_kind": "BACKEND",
            "relative_root": ".",
            "launch_profile_json": {
                "executable": "python",
                "args": ["-m", "uvicorn", "demo_web.app:create_app", "--factory"],
                "port": 20001,
                "bind_address": "0.0.0.0",
                "reload": True,
                "extra_args": ["--log-level", "info"],
                "env_vars": {"APP_DEBUG": "1"},
                "shell": False,
                "python_env": {"kind": "project_venv", "relative_dir": ".venv"},
            },
            "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
        },
    )
    assert svc1.status_code == 201
    svc1_id = svc1.json()["id"]
    c1 = client.post(
        f"/api/v1/local-workspace/services/{svc1_id}/confirm",
        headers=auth_headers,
        json={"version_no": svc1.json()["version_no"]},
    )
    assert c1.status_code == 200

    svc2 = client.post(
        f"/api/v1/local-workspace/bindings/{binding_id}/services",
        headers=auth_headers,
        json={
            "name": "demo-web-ts",
            "service_kind": "BACKEND",
            "relative_root": ".",
            "launch_profile_json": {
                "executable": "python",
                "args": ["-m", "demo_web"],
                "port": 20001,
                "bind_address": "100.64.0.10",
                "shell": False,
            },
            "health_probe_json": {"kind": "TCP", "interval_seconds": 5, "timeout_seconds": 2},
        },
    )
    assert svc2.status_code == 201
    svc2_id = svc2.json()["id"]
    c2 = client.post(
        f"/api/v1/local-workspace/services/{svc2_id}/confirm",
        headers=auth_headers,
        json={"version_no": svc2.json()["version_no"]},
    )
    assert c2.status_code == 200

    # Start svc1 WITHOUT passing bind_address -> inherits 0.0.0.0 from launch_profile_json
    st1 = client.post(
        f"/api/v1/local-workspace/services/{svc1_id}/start",
        headers={**auth_headers, "Idempotency-Key": "start-svc1-wild"},
        json={},
    )
    assert st1.status_code == 202
    assert st1.json()["port_lease"]["bind_address"] == "0.0.0.0"

    # Starting svc2 on 100.64.0.10:20001 conflicts with active 0.0.0.0:20001 lease!
    st2 = client.post(
        f"/api/v1/local-workspace/services/{svc2_id}/start",
        headers={**auth_headers, "Idempotency-Key": "start-svc2-conflict"},
        json={},
    )
    assert st2.status_code == 409
    assert st2.json()["error"]["code"] == "PORT_LEASE_CONFLICT"
