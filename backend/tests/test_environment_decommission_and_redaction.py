"""Regression & integration tests for RT-03 redaction precision, compose_guard typing, and CD environment decommissioning."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.identity import password_hash
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import Redactor, StreamingRedactor
from app.domains.deployments.environments import decommission_environment
from app.domains.pipelines.journal import redactor_for
from app.models import (
    AuditEntry,
    DeploymentEnvironment,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGatePolicy,
    Release,
    User,
    Workspace,
    WorkspaceMembership,
)
from app.models.base import new_id
from app.schemas.deployments import EnvironmentDecommission

API = "/api/v1"


# ---------------------------------------------------------------------------
# 1. RT-03: Redactor & StreamingRedactor precision without weakening scrubbing
# ---------------------------------------------------------------------------


def test_rt03_ignores_ultra_short_and_non_secret_literals():
    redactor = Redactor(
        ["", "   ", "a", "1", "ok", "dev", "true", "false", "null", "none", "yes", "no", "on", "off"]
    )
    sample = "status=ok env=dev enabled=true debug=false empty=null val=none flag=yes/no on/off count=1 a"
    assert redactor.redact(sample) == sample

    mapping_redactor = Redactor(
        {
            "ENABLE_AUTH": "true",
            "DEBUG": "false",
            "SHORT_ID": "ab",
            "REAL_SECRET": "SuperSecretValue_987654",
        }
    )
    line = "auth=true debug=false label=ab token=SuperSecretValue_987654"
    assert (
        mapping_redactor.redact(line)
        == "auth=true debug=false label=ab token=********"
    )


def test_rt03_short_alphanumeric_secrets_use_token_boundaries():
    redactor = Redactor(["pass", "test", "1234", "rotated"])
    # Common words/identifiers containing short secrets as substrings stay readable.
    benign = (
        "pytest passed 10/10 tests: bypass pass_rate pass-through password "
        "test_suite test-runner latest unrotated id=12345678"
    )
    assert redactor.redact(benign) == benign

    # Standalone / delimited occurrences ARE strictly redacted.
    leaked = (
        'password=pass token="pass" auth: pass; secret=test pin=1234 '
        "status=rotated /api/pass/check"
    )
    assert (
        redactor.redact(leaked)
        == 'password=******** token="********" auth: ********; secret=******** pin=******** '
        "status=******** /api/********/check"
    )
    assert redactor.redact("pass") == "********"
    assert redactor.redact("test") == "********"


def test_rt03_token_regex_avoids_word_substrings_while_redacting_real_tokens():
    redactor = Redactor()
    benign = "Running task-runner with flask-cors check disk-usage risk-tier mask-id desk-job"
    assert redactor.redact(benign) == benign

    leaked = (
        "key=sk-live123456 pat=github_pat_abcdef123 gh=ghp_0123456789 "
        "mcp=aof_tok_abc123456789 auth='Bearer jwt.secret.tok' "
        "git=https://alice:s3cr3t@github.com/org/repo.git"
    )
    redacted = redactor.redact(leaked)
    assert "sk-live123456" not in redacted
    assert "github_pat_abcdef123" not in redacted
    assert "ghp_0123456789" not in redacted
    assert "aof_tok_abc123456789" not in redacted
    assert "jwt.secret.tok" not in redacted
    assert "s3cr3t" not in redacted
    assert "github.com/org/repo.git" in redacted


def test_rt03_long_and_symbol_secrets_redact_even_without_boundaries():
    long_secret = "SECRET_SHOULD_REDACT"
    symbol_short = "Xy9$kL"
    redactor = Redactor([long_secret, symbol_short])
    assert redactor.redact(f"xxx{long_secret}yyy") == "xxx********yyy"
    assert redactor.redact(f"pre{symbol_short}post") == "pre********post"


def test_rt03_streaming_redactor_preserves_chunk_boundary_accuracy_and_fail_closed():
    secrets = ["pass", "0123456789abcdef"]
    samples = [
        ("password=pass\n", "password=********\n"),
        ("pytest passed bypass pass_rate pass-through\n", "pytest passed bypass pass_rate pass-through\n"),
        ("task-runner key=sk-chunked999\n", "task-runner key=********\n"),
        ("header=aof_tok_chunked12345\n", "header=********\n"),
        ("Authorization: Bearer chunk_tok_99\n", "Authorization: ********\n"),
        ("url=https://u:p@example.com/app\n", "url=********example.com/app\n"),
        ("xx0123456789abcdefyy\n", "xx********yy\n"),
    ]
    for raw, expected in samples:
        for split_at in range(len(raw) + 1):
            sr = StreamingRedactor(secrets)
            out = sr.feed(raw[:split_at]) + sr.feed(raw[split_at:]) + sr.flush()
            assert out == expected

    # Multiline secret split across arbitrary chunks is still fully masked.
    pem = "-----BEGIN KEY-----\nSECRET_LINE_1\nSECRET_LINE_2\n-----END KEY-----"
    sr_multi = StreamingRedactor([pem])
    out_multi = sr_multi.feed("prefix " + pem[:25]) + sr_multi.feed(pem[25:] + " suffix") + sr_multi.flush()
    assert out_multi == "prefix ******** suffix"

    # Oversized unfinished record still fails closed.
    sr_big = StreamingRedactor(["0123456789abcdef"])
    sr_big.limit = 64
    assert sr_big.feed("x" * 65) == "********"
    assert sr_big.feed("0123456789abcdef\n") == ""
    assert sr_big.flush() == ""


def test_rt03_redactor_for_compound_short_credentials_does_not_corrupt_logs(authenticated):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    ctx = AccessContext(Principal("admin-1", wid), wid, "admin", new_id())
    res = client.post(
        API + "/credentials",
        headers=headers,
        json={"name": "short-basic", "kind": "jenkins", "secret": "ciuser:pass"},
    )
    assert res.status_code == 201, res.text

    redactor = redactor_for(app.state, ctx)
    line = "pytest passed ciuser:pass password=pass bypass task-runner"
    assert redactor.redact(line) == "pytest passed ******** password=******** bypass task-runner"


# ---------------------------------------------------------------------------
# 2. compose_guard.py security guard sanity (paired with mypy check)
# ---------------------------------------------------------------------------


def test_compose_guard_preserves_security_boundaries():
    safe_yaml = """
services:
  api:
    image: ghcr.io/acme/api@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
    ports:
      - "8000:8000"
"""
    parsed = validate_repo_compose(safe_yaml, "api", require_digest_locked=True)
    assert "api" in parsed["services"]

    unsafe_yaml = """
services:
  api:
    image: nginx:latest
    privileged: true
"""
    with pytest.raises(ValueError, match="privileged"):
        validate_repo_compose(unsafe_yaml, "api")


# ---------------------------------------------------------------------------
# 3. Safe CD Environment Decommissioning (LIVE_DEPLOYMENT_PRESENT closure)
# ---------------------------------------------------------------------------


def _seed_live_project(app, wid: str, slug: str, name: str, *, archived: bool = False):
    with Session(app.state.engine) as db:
        project = Project(
            id=new_id(),
            workspace_id=wid,
            slug=slug,
            name=name,
            provider="local",
            repository_url=f"/tmp/{slug}",
            default_branch="main",
            status="ARCHIVED" if archived else "ACTIVE",
        )
        db.add(project)
        db.flush()

        pol = QualityGatePolicy(
            id=new_id(),
            workspace_id=wid,
            project_id=project.id,
            revision=1,
            rules_json=[],
            enabled=False,
        )
        bp = PipelineBlueprint(
            id=new_id(),
            workspace_id=wid,
            project_id=project.id,
            revision=1,
            stage_config_json={"stages": [{"key": "unit_tests", "enabled": True}]},
            template_version="1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        db.add_all([pol, bp])
        db.flush()

        run = PipelineRun(
            id=new_id(),
            workspace_id=wid,
            project_id=project.id,
            blueprint_id=bp.id,
            policy_id=pol.id,
            client_run_token=new_id(),
            trigger_type="MANUAL",
            branch="main",
            commit_sha="a" * 40,
            parameters_json={},
            status="SUCCEEDED",
        )
        db.add(run)
        db.flush()

        env = DeploymentEnvironment(
            id=new_id(),
            workspace_id=wid,
            project_id=project.id,
            name="production",
            require_manual_approval=True,
            protection_level="PROTECTED",
            allow_skipped_gate=False,
            compose_project_name=f"aof-{project.id[:8]}-prod",
        )
        db.add(env)
        db.flush()

        rel = Release(
            id=new_id(),
            workspace_id=wid,
            project_id=project.id,
            environment_id=env.id,
            pipeline_run_id=run.id,
            commit_sha="a" * 40,
            image_tag="app:v1",
            image_digest="1" * 64,
            client_run_token=new_id(),
            is_rollback=False,
            status="HEALTHY",
        )
        db.add(rel)
        db.flush()

        env.current_healthy_release_id = rel.id
        db.commit()
        return project.id, run.id, env.id, rel.id, env.version_no


def _make_user_headers(app, client, wid: str, subject: str, role: str) -> dict[str, str]:
    pw = f"SecretPass_{subject}_123!"
    with Session(app.state.engine) as db:
        user = User(
            workspace_id=wid,
            identity_provider="local",
            enabled=True,
            display_name=subject,
            subject=subject,
            password_hash=password_hash(pw.encode()),
        )
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=wid, user_id=user.id, role=role))
        db.commit()
    login = client.post(
        f"{API}/auth/login",
        headers={"X-Workspace-Id": wid},
        json={"subject": subject, "password": pw},
    )
    assert login.status_code == 200, login.text
    return {
        "X-Workspace-Id": wid,
        "Authorization": "Bearer " + login.json()["access_token"],
    }


def test_decommission_guards_rbac_cas_locks_active_releases_and_unblocks_deletion(
    authenticated,
):
    app, client, admin_headers = authenticated
    wid = admin_headers["X-Workspace-Id"]
    op_headers = _make_user_headers(app, client, wid, "cd-operator", "operator")
    viewer_headers = _make_user_headers(app, client, wid, "cd-viewer", "viewer")

    # Also create a second workspace admin to verify cross-workspace isolation.
    with Session(app.state.engine) as db:
        other_ws = Workspace(slug="other-ws-decomm", name="Other Workspace")
        db.add(other_ws)
        db.flush()
        other_wid = other_ws.id
        db.commit()
    other_admin_headers = _make_user_headers(app, client, other_wid, "other-admin", "admin")

    project_id, run_id, env_id, rel_id, env_ver = _seed_live_project(
        app, wid, "live-cd-app", "Live CD App"
    )

    # 1. Active (non-decommissioned) environment STRICTLY blocks project deletion.
    preview_blocked = client.get(
        f"{API}/projects/{project_id}/deletion-preview", headers=admin_headers
    )
    assert preview_blocked.status_code == 200, preview_blocked.text
    p_blocked = preview_blocked.json()
    assert p_blocked["can_delete"] is False
    assert {b["code"] for b in p_blocked["blockers"]} == {"LIVE_DEPLOYMENT_PRESENT"}

    del_blocked = client.request(
        "DELETE",
        f"{API}/projects/{project_id}",
        headers=admin_headers,
        json={
            "version_no": p_blocked["version_no"],
            "confirmed": True,
            "confirm_project_name": "Live CD App",
            "impact_digest": p_blocked["impact_digest"],
        },
    )
    assert del_blocked.status_code == 409
    assert del_blocked.json()["error"]["code"] == "PROJECT_DELETION_BLOCKED"

    # 2. RBAC & machine principal guards: viewer, operator, machine principal -> 403; cross-workspace -> 404.
    valid_body = {
        "version_no": env_ver,
        "reason": "Verified docker compose down on target host",
        "confirm_external_stopped": True,
    }
    assert (
        client.post(
            f"{API}/environments/{env_id}/decommission",
            headers=viewer_headers,
            json=valid_body,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{API}/environments/{env_id}/decommission",
            headers=op_headers,
            json=valid_body,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{API}/environments/{env_id}/decommission",
            headers=other_admin_headers,
            json=valid_body,
        ).status_code
        == 404
    )

    # Machine admin principal is rejected even at domain level.
    machine_ctx = AccessContext(
        Principal("machine-admin", wid, machine=True), wid, "admin", new_id()
    )
    with Session(app.state.engine) as db:
        with pytest.raises(ServiceError) as machine_exc:
            decommission_environment(
                db,
                machine_ctx,
                env_id,
                EnvironmentDecommission(**valid_body),
            )
        assert machine_exc.value.status == 403

    # Scoped Agent API token is strictly rejected on REST endpoints (401 defense-in-depth).
    tok_res = client.post(
        f"{API}/agent-tokens",
        headers=admin_headers,
        json={"name": "mcp-op", "role": "operator", "expires_in_days": 7},
    )
    assert tok_res.status_code == 201, tok_res.text
    agent_headers = {
        "X-Workspace-Id": wid,
        "Authorization": "Bearer " + tok_res.json()["token"],
    }
    assert (
        client.post(
            f"{API}/environments/{env_id}/decommission",
            headers=agent_headers,
            json=valid_body,
        ).status_code
        == 401
    )

    # 3. Validation guards: unconfirmed or whitespace-only reason -> 422.
    unconfirmed = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={
            "version_no": env_ver,
            "reason": "Stopping containers",
            "confirm_external_stopped": False,
        },
    )
    assert unconfirmed.status_code == 422
    assert unconfirmed.json()["error"]["code"] == "VALIDATION_ERROR"

    blank_reason = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={
            "version_no": env_ver,
            "reason": "     ",
            "confirm_external_stopped": True,
        },
    )
    assert blank_reason.status_code == 422
    assert blank_reason.json()["error"]["code"] == "VALIDATION_ERROR"

    # 4. Stale version_no CAS guard -> 409 STALE_VERSION.
    stale = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={**valid_body, "version_no": env_ver + 99},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "STALE_VERSION"

    # 5. Locked environment guard -> 409 ENVIRONMENT_LOCKED.
    from datetime import timedelta
    from app.models.base import utcnow

    with Session(app.state.engine) as db:
        env_row = db.get(DeploymentEnvironment, env_id)
        assert env_row is not None
        env_row.locked_by_release_id = rel_id
        env_row.locked_until = utcnow() + timedelta(seconds=60)
        db.commit()
        locked_ver = env_row.version_no

    locked_res = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={**valid_body, "version_no": locked_ver},
    )
    assert locked_res.status_code == 409
    assert locked_res.json()["error"]["code"] == "ENVIRONMENT_LOCKED"

    # Clear lock, add an in-flight PENDING_APPROVAL release -> 409 ACTIVE_RELEASE.
    pending_rel_id = new_id()
    with Session(app.state.engine) as db:
        env_row = db.get(DeploymentEnvironment, env_id)
        assert env_row is not None
        env_row.locked_by_release_id = None
        env_row.locked_until = None
        db.add(
            Release(
                id=pending_rel_id,
                workspace_id=wid,
                project_id=project_id,
                environment_id=env_id,
                pipeline_run_id=run_id,
                commit_sha="b" * 40,
                image_tag="app:v2",
                image_digest="2" * 64,
                client_run_token=new_id(),
                is_rollback=False,
                status="PENDING_APPROVAL",
            )
        )
        db.commit()
        unlocked_ver = env_row.version_no

    active_rel_res = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={**valid_body, "version_no": unlocked_ver},
    )
    assert active_rel_res.status_code == 409
    assert active_rel_res.json()["error"]["code"] == "ACTIVE_RELEASE"

    # Mark the pending release terminal (FAILED) so decommission can proceed.
    with Session(app.state.engine) as db:
        p_rel = db.get(Release, pending_rel_id)
        assert p_rel is not None
        p_rel.status = "FAILED"
        db.commit()

    # 6. Admin decommissions environment cleanly -> clears current_healthy_release_id & records AuditEntry.
    decomm_res = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={
            "version_no": unlocked_ver,
            "reason": "Stopped containers on host (token=aof_tok_leaktest123)",
            "confirm_external_stopped": True,
        },
    )
    assert decomm_res.status_code == 200, decomm_res.text
    decomm_body = decomm_res.json()
    assert decomm_body["current_healthy_release_id"] is None
    assert decomm_body["version_no"] == unlocked_ver + 1

    # Historical Release row is preserved unmodified, and AuditEntry is recorded with scrubbed reason.
    with Session(app.state.engine) as db:
        hist_rel = db.get(Release, rel_id)
        assert hist_rel is not None
        assert hist_rel.status == "HEALTHY"
        audit_row = db.scalar(
            select(AuditEntry).where(
                AuditEntry.workspace_id == wid,
                AuditEntry.operation == "POST /environments/{id}/decommission",
                AuditEntry.resource_type == "deployment_environment",
                AuditEntry.resource_id == env_id,
            )
        )
        assert audit_row is not None
        assert audit_row.details_json["previous_healthy_release_id"] == rel_id
        assert audit_row.details_json["confirm_external_stopped"] is True
        assert "aof_tok_leaktest123" not in audit_row.details_json["reason"]
        assert "********" in audit_row.details_json["reason"]

    # Repeat decommission fails closed with 409 ALREADY_DECOMMISSIONED (or STALE_VERSION on old version).
    assert (
        client.post(
            f"{API}/environments/{env_id}/decommission",
            headers=admin_headers,
            json={**valid_body, "version_no": unlocked_ver},
        ).json()["error"]["code"]
        == "STALE_VERSION"
    )
    again = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={**valid_body, "version_no": decomm_body["version_no"]},
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ALREADY_DECOMMISSIONED"

    # 7. Deletion preview & permanent project deletion now succeed cleanly!
    preview_ready = client.get(
        f"{API}/projects/{project_id}/deletion-preview", headers=admin_headers
    )
    assert preview_ready.status_code == 200, preview_ready.text
    p_ready = preview_ready.json()
    assert p_ready["can_delete"] is True
    assert p_ready["blockers"] == []
    assert p_ready["has_business_history"] is True
    assert p_ready["confirmation_mode"] == "PROJECT_NAME"

    del_ok = client.request(
        "DELETE",
        f"{API}/projects/{project_id}",
        headers=admin_headers,
        json={
            "version_no": p_ready["version_no"],
            "confirmed": True,
            "confirm_project_name": "Live CD App",
            "impact_digest": p_ready["impact_digest"],
        },
    )
    assert del_ok.status_code == 200, del_ok.text
    del_body = del_ok.json()
    assert del_body["deleted"] is True
    assert del_body["deleted_counts"]["deployment_environments"] == 1
    assert del_body["deleted_counts"]["releases"] == 2

    # AuditEntry survives project deletion for compliance traceability.
    with Session(app.state.engine) as db:
        preserved_audit = db.scalar(
            select(AuditEntry).where(
                AuditEntry.workspace_id == wid,
                AuditEntry.operation == "POST /environments/{id}/decommission",
                AuditEntry.resource_id == env_id,
            )
        )
        assert preserved_audit is not None


def test_decommission_works_on_archived_project_to_unblock_permanent_deletion(
    authenticated,
):
    app, client, admin_headers = authenticated
    wid = admin_headers["X-Workspace-Id"]
    project_id, _, env_id, _, env_ver = _seed_live_project(
        app, wid, "archived-live-app", "Archived Live App", archived=True
    )

    p1 = client.get(
        f"{API}/projects/{project_id}/deletion-preview", headers=admin_headers
    ).json()
    assert p1["can_delete"] is False
    assert "LIVE_DEPLOYMENT_PRESENT" in {b["code"] for b in p1["blockers"]}

    decomm = client.post(
        f"{API}/environments/{env_id}/decommission",
        headers=admin_headers,
        json={
            "version_no": env_ver,
            "reason": "Archived project containers torn down",
            "confirm_external_stopped": True,
        },
    )
    assert decomm.status_code == 200, decomm.text
    assert decomm.json()["current_healthy_release_id"] is None

    p2 = client.get(
        f"{API}/projects/{project_id}/deletion-preview", headers=admin_headers
    ).json()
    assert p2["can_delete"] is True

    deleted = client.request(
        "DELETE",
        f"{API}/projects/{project_id}",
        headers=admin_headers,
        json={
            "version_no": p2["version_no"],
            "confirmed": True,
            "confirm_project_name": "Archived Live App",
            "impact_digest": p2["impact_digest"],
        },
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
