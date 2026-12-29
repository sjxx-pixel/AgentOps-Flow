"""Regression tests for Batch 2 CD backend closures (P0-04, P0-05, P0-06, P0-07, P0-08, P0-09)."""

from __future__ import annotations

import json
import subprocess
import sys
from uuid import uuid4

from sqlalchemy import select

from app.adapters.ci import DispatchRejected
from app.adapters.deploy import WORKER_DRIVER_PY
from app.adapters.deploy import compose_guard
from app.adapters.deploy.compose_guard import (
    find_compose_env_files,
    find_relative_bind_mounts,
)
from app.core.context import AccessContext, Principal
from app.domains.deployments.environments import _open_env_bundle
from app.domains.pipelines.journal import redactor_for
from app.models import AuditEntry, DeploymentEnvironment
from app.models.base import new_id
import test_phase2_eval_and_gates as phase2
import test_phase3_delivery_and_rollback as phase3

pytest_plugins = ["test_pipeline_runs_and_jenkins", "test_phase3_delivery_and_rollback"]
api = phase2.api
delivery = phase3.delivery
API = "/api/v1"


def test_p0_04_reconciler_preserves_redacted_dispatch_rejected_reason(api, delivery):
    """P0-04: DispatchRejected failure reason is preserved (and redacted) on Release."""
    app, request, _, _, _, _ = api
    root, body, post, sweep, _ = delivery

    secret_token = "sk-SensitiveDispatchSecret998877"

    class RejectingProvider:
        def start(self, ctx, spec, token):
            raise DispatchRejected(
                f"Trusted CD agent is offline; enable Compose profile cd (token={secret_token})"
            )

        def find(self, ctx, token):
            raise AssertionError("find should not be called after DispatchRejected")

        def observe(self, ctx, ref):
            raise AssertionError("observe should not be called after DispatchRejected")

    # Store secret in workspace vault so redactor_for picks it up
    cred = request(
        "POST",
        "/credentials",
        201,
        json={"name": "leak-test", "kind": "llm", "secret": secret_token},
    ).json()
    assert cred["id"]

    app.state.deployment_provider = RejectingProvider()
    rel = post(root + "/releases", body)
    sweep(2)

    updated = request("GET", f"/releases/{rel['id']}").json()
    assert updated["status"] == "FAILED"
    recovery = (updated["health_check_json"] or {}).get("recovery", "")
    assert "Trusted CD agent is offline; enable Compose profile cd" in recovery
    assert secret_token not in recovery
    assert "Submission rejected before deployment" not in recovery

    # Lock must be released
    envs = request("GET", root + "/environments").json()["items"]
    assert envs[0]["locked_by_release_id"] is None

    # Empty DispatchRejected falls back to generic message
    class EmptyRejectProvider(RejectingProvider):
        def start(self, ctx, spec, token):
            raise DispatchRejected()

    app.state.deployment_provider = EmptyRejectProvider()
    rel2 = post(root + "/releases", body)
    sweep(2)
    updated2 = request("GET", f"/releases/{rel2['id']}").json()
    assert updated2["status"] == "FAILED"
    assert updated2["health_check_json"]["recovery"] == "Submission rejected before deployment"


def test_p0_05_compose_guard_helpers_and_worker_driver_dood_guard(tmp_path):
    """P0-05 & P0-06: Compose guard helpers + WORKER_DRIVER_PY DooD staging check."""
    compose_yaml = """
services:
  db:
    image: mysql:8.0
    volumes:
      - ./deploy/db/my.cnf:/etc/mysql/conf.d/custom.cnf:ro
      - db_data:/var/lib/mysql
      - /opt/shared/models:/models:ro
  api:
    build: .
    env_file:
      - path: ${ENV_FILE:-.env.prod}
        required: true
      - path: .env.optional
        required: false
    volumes:
      - type: bind
        source: ./config/app.yaml
        target: /app/config/app.yaml
volumes:
  db_data: {}
"""
    binds = find_relative_bind_mounts(compose_yaml)
    assert binds == [
        {
            "service": "db",
            "source": "./deploy/db/my.cnf",
            "target": "/etc/mysql/conf.d/custom.cnf",
        },
        {
            "service": "api",
            "source": "./config/app.yaml",
            "target": "/app/config/app.yaml",
        },
    ]

    env_files = find_compose_env_files(compose_yaml)
    assert env_files == [
        {
            "service": "db" if False else "api",
            "raw_path": "${ENV_FILE:-.env.prod}",
            "default_path": ".env.prod",
            "var_name": "ENV_FILE",
            "required": True,
        },
        {
            "service": "api",
            "raw_path": ".env.optional",
            "default_path": ".env.optional",
            "var_name": None,
            "required": False,
        },
    ]

    # Exercise WORKER_DRIVER_PY in an isolated directory:
    # 1) Without AOF_RELEASE_STAGING_DIR -> fails fast before docker-compose up
    # 2) With AOF_RELEASE_STAGING_DIR -> stages under configured dir and invokes docker-compose
    import inspect

    work = tmp_path / "work"
    work.mkdir()
    (work / "compose_guard.py").write_text(
        inspect.getsource(compose_guard), encoding="utf-8"
    )
    (work / "driver.py").write_text(WORKER_DRIVER_PY, encoding="utf-8")

    # Local bare git repo with the compose file
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    (repo / "docker-compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    image: python:3.12-slim\n"
        "    volumes:\n"
        "      - ./cfg.ini:/app/cfg.ini:ro\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    spec = {
        "release_id": new_id(),
        "workspace_id": new_id(),
        "compose_project_name": "aof-target-11111111-22222222-test",
        "commit_sha": sha,
        "deploy_mode": "REPO_COMPOSE",
        "target_type": "LOCAL_COMPOSE",
        "compose_file": "docker-compose.yml",
        "entry_service": "api",
        "container_port": 8080,
        "probe_mode": "HTTP",
        "health_path": "/health",
        "ready_path": None,
        "source_mode": "GIT",
        "source_snapshot_id": None,
        "repository_url": str(repo),
        "branch": "main",
        "git_auth_mode": "NONE",
        "git_ssh_known_hosts": None,
        "git_ca_bundle_pem": None,
        "allowed_bind_prefixes": [],
        "expected_compose_sha256": None,
        "no_build": False,
    }
    (work / "aof_spec.json").write_text(json.dumps(spec), encoding="utf-8")

    # Harness script imports driver, stubs checkout_snapshot & run, and tests both modes
    harness = (
        "import os, shutil, sys\n"
        "from pathlib import Path\n"
        "import driver\n"
        f"repo_compose = Path({str(repo / 'docker-compose.yml')!r}).read_bytes()\n"
        "calls = []\n"
        "def fake_checkout(cfg, dest):\n"
        "    dest.mkdir(parents=True, exist_ok=True)\n"
        "    (dest / 'docker-compose.yml').write_bytes(repo_compose)\n"
        "    return None\n"
        "def fake_run(cmd, **kwargs):\n"
        "    calls.append((cmd, str(kwargs.get('cwd', ''))))\n"
        "driver.checkout_snapshot = fake_checkout\n"
        "driver.run = fake_run\n"
        "sys.argv = ['driver.py', 'deploy']\n"
        "mode = os.environ['TEST_MODE']\n"
        "if mode == 'blocked':\n"
        "    os.environ.pop('AOF_RELEASE_STAGING_DIR', None)\n"
        "    try:\n"
        "        driver.main()\n"
        "        raise SystemExit(2)\n"
        "    except RuntimeError as exc:\n"
        "        assert 'AOF_RELEASE_STAGING_DIR' in str(exc), str(exc)\n"
        "        assert calls == [], calls\n"
        "else:\n"
        "    driver.main()\n"
        "    assert len(calls) == 1, calls\n"
        "    assert calls[0][0][0] == 'docker-compose'\n"
        "    assert os.environ['AOF_RELEASE_STAGING_DIR'] in calls[0][1]\n"
    )

    import os

    env_blocked = {**os.environ, "TEST_MODE": "blocked"}
    res_blocked = subprocess.run(
        [sys.executable, "-c", harness],
        cwd=work,
        env=env_blocked,
        text=True,
        capture_output=True,
    )
    assert res_blocked.returncode == 0, res_blocked.stderr + res_blocked.stdout

    staging_dir = tmp_path / "shared-staging"
    env_shared = {
        **os.environ,
        "TEST_MODE": "shared",
        "AOF_RELEASE_STAGING_DIR": str(staging_dir),
    }
    res_shared = subprocess.run(
        [sys.executable, "-c", harness],
        cwd=work,
        env=env_shared,
        text=True,
        capture_output=True,
    )
    assert res_shared.returncode == 0, res_shared.stderr + res_shared.stdout


def test_p0_08_env_bundle_merge_delete_replace_and_redaction(authenticated):
    """P0-08: Key-level merge (default), explicit key removal, overlap 422, and explicit REPLACE."""
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    me = client.get(f"{API}/auth/me", headers=headers).json()
    ctx = AccessContext(Principal(me["principal"]["id"], wid), wid, "admin", new_id())

    proj = client.post(
        f"{API}/projects",
        headers=headers,
        json={"slug": f"env-merge-{uuid4().hex[:6]}", "name": "Env Merge Project"},
    ).json()
    pid = proj["id"]

    sec_a = "SecretValueAlpha_111222"
    sec_b = "SecretValueBeta_333444"
    sec_c = "SecretValueGamma_555666"

    env = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "staging",
            "require_manual_approval": True,
            "protection_level": "STANDARD",
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "api",
            "env_vars": {"KEY_A": sec_a, "KEY_B": sec_b},
        },
    )
    assert env.status_code == 201, env.text
    env_body = env.json()
    env_id = env_body["id"]
    assert env_body["env_keys"] == ["KEY_A", "KEY_B"]
    assert env_body["protection_level"] == "STANDARD"
    assert env_body["require_manual_approval"] is True

    # 1. Default PATCH with 1 new key MUST merge (preserving KEY_A and KEY_B!)
    p1 = client.patch(
        f"{API}/environments/{env_id}",
        headers=headers,
        json={"version_no": env_body["version_no"], "env_vars": {"ENV_FILE": ".aof.env"}},
    )
    assert p1.status_code == 200, p1.text
    assert p1.json()["env_keys"] == ["ENV_FILE", "KEY_A", "KEY_B"]
    with app.state.sessions() as db:
        row = db.get(DeploymentEnvironment, env_id)
        assert row is not None
        bundle = _open_env_bundle(db, ctx, app.state.secrets, row.env_credential_id)
        assert bundle == {"ENV_FILE": ".aof.env", "KEY_A": sec_a, "KEY_B": sec_b}

    # 2. Explicit key removal WITHOUT env_vars removes only KEY_B and retires old secret for redaction
    p2 = client.patch(
        f"{API}/environments/{env_id}",
        headers=headers,
        json={"version_no": p1.json()["version_no"], "remove_env_keys": ["KEY_B"]},
    )
    assert p2.status_code == 200, p2.text
    assert p2.json()["env_keys"] == ["ENV_FILE", "KEY_A"]
    redactor = redactor_for(app.state, ctx)
    assert redactor.redact(f"a={sec_a} b={sec_b}") == "a=******** b=********"

    # 3. Overlapping key in env_vars and remove_env_keys is rejected with 422
    p_bad = client.patch(
        f"{API}/environments/{env_id}",
        headers=headers,
        json={
            "version_no": p2.json()["version_no"],
            "env_vars": {"KEY_A": "new-val"},
            "remove_env_keys": ["KEY_A"],
        },
    )
    assert p_bad.status_code == 422

    # 4. Atomic add + remove in MERGE mode
    p3 = client.patch(
        f"{API}/environments/{env_id}",
        headers=headers,
        json={
            "version_no": p2.json()["version_no"],
            "env_vars": {"KEY_C": sec_c},
            "remove_env_keys": ["ENV_FILE"],
        },
    )
    assert p3.status_code == 200, p3.text
    assert p3.json()["env_keys"] == ["KEY_A", "KEY_C"]

    # 5. Explicit REPLACE mode replaces the entire bundle
    p4 = client.patch(
        f"{API}/environments/{env_id}",
        headers=headers,
        json={
            "version_no": p3.json()["version_no"],
            "env_vars": {"ONLY_KEY": "only-val"},
            "env_vars_mode": "REPLACE",
        },
    )
    assert p4.status_code == 200, p4.text
    assert p4.json()["env_keys"] == ["ONLY_KEY"]


def test_p0_09_cancel_pending_approval_release_unlocks_decommission_and_enforces_rbac(
    api, delivery
):
    """P0-09: Audited POST /releases/{id}/cancel transitions PENDING_APPROVAL -> FAILED and unlocks decommission."""
    app, request, _, _, _, _ = api
    root, body, post, sweep, _ = delivery

    # Create a manual-approval environment and deploy a healthy release first
    prod = post(
        root + "/environments",
        {"name": "Production", "require_manual_approval": True},
        201,
    )
    prod_body = body | {"environment_id": prod["id"]}
    rel1 = post(root + "/releases", prod_body)
    assert rel1["status"] == "PENDING_APPROVAL"
    post(f"/releases/{rel1['id']}/approve", {"version_no": rel1["version_no"]})
    sweep(3)
    assert request("GET", f"/releases/{rel1['id']}").json()["status"] == "HEALTHY"

    # Create a second PENDING_APPROVAL release, then mutate env so it drifts
    pending = post(root + "/releases", prod_body)
    assert pending["status"] == "PENDING_APPROVAL"
    prod_now = next(
        e
        for e in request("GET", root + "/environments").json()["items"]
        if e["id"] == prod["id"]
    )
    patched = request(
        "PATCH",
        f"/environments/{prod['id']}",
        200,
        json={"version_no": prod_now["version_no"], "env_vars": {"ROTATED": "v2"}},
    ).json()

    # Approve fails with AUTHORIZATION_DRIFT, and decommission is blocked by ACTIVE_RELEASE
    drift = post(
        f"/releases/{pending['id']}/approve",
        {"version_no": pending["version_no"]},
        409,
    )
    assert drift["error"]["code"] == "AUTHORIZATION_DRIFT"
    blocked_decom = request(
        "POST",
        f"/environments/{prod['id']}/decommission",
        409,
        json={
            "version_no": patched["version_no"],
            "reason": "Retiring environment",
            "confirm_external_stopped": True,
        },
    ).json()
    assert blocked_decom["error"]["code"] == "ACTIVE_RELEASE"

    # Machine agent token cannot cancel
    op_tok = request(
        "POST",
        "/agent-tokens",
        201,
        json={"name": "cd-agent", "role": "operator"},
    ).json()["token"]
    from fastapi.testclient import TestClient

    with TestClient(app) as raw_client:
        agent_resp = raw_client.post(
            f"{API}/releases/{pending['id']}/cancel",
            headers={
                "Authorization": f"Bearer {op_tok}",
                "X-Workspace-Id": app.state.bootstrap_workspace_id,
            },
            json={"version_no": pending["version_no"], "reason": "agent attempt"},
        )
        assert agent_resp.status_code in (401, 403), agent_resp.text

    # Stale version_no returns 409 STALE_VERSION
    stale = post(
        f"/releases/{pending['id']}/cancel",
        {"version_no": pending["version_no"] + 99, "reason": "stale"},
        409,
    )
    assert stale["error"]["code"] == "STALE_VERSION"

    # Admin cancels PENDING_APPROVAL release with idempotency key and redacted reason
    idem_key = str(uuid4())
    cancelled = post(
        f"/releases/{pending['id']}/cancel",
        {"version_no": pending["version_no"], "reason": "Drifted after env update"},
        200,
        key=idem_key,
    )
    assert cancelled["status"] == "FAILED"
    assert cancelled["finished_at"] is not None
    assert cancelled["health_check_json"]["recovery"] == "CANCELLED: Drifted after env update"

    # Idempotent replay returns identical response
    replayed = post(
        f"/releases/{pending['id']}/cancel",
        {"version_no": pending["version_no"], "reason": "Drifted after env update"},
        200,
        key=idem_key,
    )
    assert replayed["id"] == cancelled["id"]
    assert replayed["status"] == "FAILED"

    # Cancelling again with a new key fails with 409 INVALID_STATE
    again = post(
        f"/releases/{pending['id']}/cancel",
        {"version_no": cancelled["version_no"], "reason": "again"},
        409,
    )
    assert again["error"]["code"] == "INVALID_STATE"

    # Audit entry recorded
    with app.state.sessions() as db:
        audit_row = db.scalar(
            select(AuditEntry).where(
                AuditEntry.operation == "release.cancel",
                AuditEntry.resource_id == pending["id"],
            )
        )
        assert audit_row is not None
        assert (audit_row.details_json or {}).get("reason") == "Drifted after env update"

    # Decommission NOW succeeds!
    decom = request(
        "POST",
        f"/environments/{prod['id']}/decommission",
        200,
        json={
            "version_no": patched["version_no"],
            "reason": "External containers stopped after cancelling drifted release",
            "confirm_external_stopped": True,
        },
    ).json()
    assert decom["current_healthy_release_id"] is None
