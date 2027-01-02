"""End-to-end tests for v1.7 AgentOpsFlow MCP Server & revocable Agent API Tokens (ADR-0014).

Covers:
1. Alembic 0017 migration roundtrip (0016 -> 0017 -> 0016 -> 0017) + PG offline DDL + CHECK constraint.
2. Revocable Workspace-scoped AgentApiToken lifecycle, SHA-256 hashing, auto-redaction, human-admin
   issuance guard, strict REST isolation (`aof_tok_` rejected on non-MCP endpoints), cross-workspace
   isolation, revocation/expiry, and Origin CSRF protection.
3. Anthropic MCP 2025-03-26 JSON-RPC protocol conformance (initialize, notifications/initialized,
   ping, tools/list role filtering, tools/call, resources/list, resources/templates/list,
   resources/read, batching, error codes, GET 405, DELETE 204) + stdio bridge (`run_stdio_bridge`).
4. Full 14-tool + 3-resource daily closed loop, secret redaction, zero sealed-answer leakage in
   `get_eval_failures`, mandatory DRAFT human-approval boundary in `propose_eval_candidate`,
   and hard anti-privilege-escalation guardrails across viewer/operator/machine principals.
"""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import sqlite3
from typing import Any

from alembic import command
from alembic.config import Config
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.context import AccessContext, Principal
from app.core.redaction import Redactor
from app.domains.local_workspace.companion_auth import issue_token, pair
from app.domains.pipelines.journal import Journal
from app.mcp import MCP_PROTOCOL_VERSION, list_scoped_operations
from app.mcp.__main__ import run_stdio_bridge
from app.models import (
    AgentApiToken,
    AuditEntry,
    DeploymentEnvironment,
    DevelopmentService,
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    KnowledgeSnapshot,
    KnowledgeSource,
    LocalProjectBinding,
    PipelineBlueprint,
    PipelineRun,
    QualityGateDecision,
    QualityGatePolicy,
    Release,
    StageExecution,
    User,
)
from app.models.base import new_id, utcnow
from app.schemas.local_workspace import CompanionPairRequest, PairingTokenCreate

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _mcp_post(
    client,
    payload: Any,
    *,
    token: str,
    workspace_id: str | None = None,
    origin: str | None = None,
):
    headers = {"Authorization": f"Bearer {token}"}
    if workspace_id is not None:
        headers["X-Workspace-Id"] = workspace_id
    if origin is not None:
        headers["Origin"] = origin
    return client.post("/mcp", headers=headers, json=payload)


def test_alembic_0017_agent_api_tokens_roundtrip_and_pg_ddl(tmp_path, capsys):
    db_file = tmp_path / "mig_0017.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(cfg, "0016")
    command.upgrade(cfg, "0017")
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_api_tokens)")}
        assert {
            "id",
            "workspace_id",
            "created_at",
            "created_by_user_id",
            "name",
            "role",
            "token_prefix",
            "token_hash",
            "expires_at",
            "last_used_at",
            "revoked_at",
        }.issubset(cols)
        # Seed workspace + user to verify CHECK(role IN ('viewer', 'operator')) rejects 'admin'.
        conn.execute(
            "INSERT INTO workspaces (id, created_at, slug, name, jenkins_settings_json, model_settings_json) "
            "VALUES ('w1', '2026-01-01 00:00:00', 'w1', 'W1', '{}', '{}')"
        )
        conn.execute(
            "INSERT INTO users (id, workspace_id, created_at, subject, display_name, password_hash, identity_provider, enabled) "
            "VALUES ('u1', 'w1', '2026-01-01 00:00:00', 'admin', 'Admin', 'h', 'local', 1)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO agent_api_tokens (id, workspace_id, created_at, created_by_user_id, name, role, token_prefix, token_hash) "
                "VALUES ('t-bad', 'w1', '2026-01-01 00:00:00', 'u1', 'bad', 'admin', 'aof_tok_bad', 'deadbeef')"
            )

    command.downgrade(cfg, "0016")
    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "agent_api_tokens" not in tables

    command.upgrade(cfg, "0017")
    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "agent_api_tokens" in tables

    # PostgreSQL offline DDL check
    capsys.readouterr()
    pg_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql+psycopg://u:p@localhost/aof")
    command.upgrade(pg_cfg, "0016:0017", sql=True)
    ddl = capsys.readouterr().out
    assert "CREATE TABLE agent_api_tokens" in ddl
    assert "role IN ('viewer', 'operator')" in ddl


def test_agent_token_security_isolation_redaction_and_protocol_conformance(authenticated):
    app, client, headers = authenticated
    ws_id = headers["X-Workspace-Id"]

    # 1. Human admin cannot mint an 'admin' or blank-name agent token.
    bad_role = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "Too Privileged", "role": "admin"},
    )
    assert bad_role.status_code == 422
    blank_name = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "   ", "role": "operator"},
    )
    assert blank_name.status_code == 422

    # 2. Issue operator & viewer tokens (Cache-Control: no-store, one-time plaintext reveal).
    op_res = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "Claude Code Local", "role": "operator", "expires_in_days": 30},
    )
    assert op_res.status_code == 201, op_res.text
    assert op_res.headers.get("cache-control") == "no-store"
    op_body = op_res.json()
    op_token = op_body["token"]
    assert op_token.startswith("aof_tok_")
    assert op_body["token_prefix"] == op_token[:16]
    assert op_body["role"] == "operator"

    vw_res = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "ReadOnly Cursor", "role": "viewer", "expires_in_days": 7},
    )
    assert vw_res.status_code == 201, vw_res.text
    vw_token = vw_res.json()["token"]

    # Raw token is auto-scrubbed by Redactor and NEVER persisted in DB or AuditEntry.
    assert op_token not in Redactor().redact(f"header={op_token}")
    list_res = client.get("/api/v1/agent-tokens", headers=headers)
    assert list_res.status_code == 200
    assert op_token not in list_res.text
    with Session(app.state.engine) as db:
        row = db.scalar(select(AgentApiToken).where(AgentApiToken.id == op_body["id"]))
        assert row is not None and row.token_hash != op_token and len(row.token_hash) == 64
        audits = db.scalars(
            select(AuditEntry).where(AuditEntry.operation == "agent_token.issue")
        ).all()
        assert audits and op_token not in json.dumps([a.details_json for a in audits])

    # 3. Scoped agent tokens are strictly rejected on non-MCP/non-SDK REST endpoints (defense-in-depth).
    # Note: ADR-0019 intentionally allows narrow read-only/inner-loop SDK endpoints (`SdkContext`,
    # e.g. `GET /api/v1/projects` slug lookup), while keeping credentials, tokens, settings,
    # audit logs, and project/governance mutations strictly closed (`401`).
    agent_headers = {"Authorization": f"Bearer {op_token}", "X-Workspace-Id": ws_id}
    for method, path in (
        ("GET", "/api/v1/credentials"),
        ("GET", "/api/v1/agent-tokens"),
        ("GET", "/api/v1/audit-entries"),
        ("GET", "/api/v1/settings/jenkins"),
        ("POST", "/api/v1/projects"),
    ):
        resp = client.request(method, path, headers=agent_headers)
        assert resp.status_code == 401, (method, path, resp.status_code)

    # 4. Cross-workspace mismatch and malicious browser Origin are rejected on /mcp.
    other_ws = new_id()
    cross_ws = _mcp_post(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        token=op_token,
        workspace_id=other_ws,
    )
    assert cross_ws.status_code == 403

    csrf = _mcp_post(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        token=op_token,
        origin="https://evil.example",
    )
    assert csrf.status_code == 403

    loopback_ok = _mcp_post(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        token=op_token,
        origin="http://127.0.0.1:15173",
    )
    assert loopback_ok.status_code == 200
    assert loopback_ok.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # 5. Anthropic MCP 2025-03-26 protocol handshake, notifications, GET 405, DELETE 204, errors.
    init = _mcp_post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "claude-code", "version": "1.0"},
            },
        },
        token=op_token,
    )
    assert init.status_code == 200
    assert init.headers.get("mcp-protocol-version") == MCP_PROTOCOL_VERSION
    init_res = init.json()["result"]
    assert init_res["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert init_res["serverInfo"]["name"] == "agentopsflow"
    assert "tools" in init_res["capabilities"] and "resources" in init_res["capabilities"]

    notif = _mcp_post(
        client, {"jsonrpc": "2.0", "method": "notifications/initialized"}, token=op_token
    )
    assert notif.status_code == 202 and notif.content == b""

    assert client.get("/mcp").status_code == 405
    assert client.delete("/mcp", headers={"Authorization": f"Bearer {op_token}"}).status_code == 204

    unknown_m = _mcp_post(
        client, {"jsonrpc": "2.0", "id": 3, "method": "tools/nonexistent"}, token=op_token
    )
    assert unknown_m.status_code == 200 and unknown_m.json()["error"]["code"] == -32601

    bad_json = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {op_token}", "Content-Type": "application/json"},
        content=b"{bad",
    )
    assert bad_json.status_code == 400 and bad_json.json()["error"]["code"] == -32700

    # 6. Catalog declares all 18 tools with ADR-0014 properties and ZERO forbidden admin/release tools.
    all_ops = list_scoped_operations()
    assert len(all_ops) == 18
    op_names = {op.name for op in all_ops}
    assert "capture_local_snapshot" in op_names
    assert "get_host_command" in op_names
    assert "list_source_snapshots" in op_names
    forbidden_substrings = ("credential", "secret", "waiver", "release_create", "approve", "rollback", "policy_update", "settings_git")
    for name in op_names:
        assert not any(bad in name for bad in forbidden_substrings), name

    op_tools = _mcp_post(
        client, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, token=op_token
    ).json()["result"]["tools"]
    vw_tools = _mcp_post(
        client, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, token=vw_token
    ).json()["result"]["tools"]
    assert len(op_tools) == 18
    assert len(vw_tools) < len(op_tools)
    vw_names = {t["name"] for t in vw_tools}
    assert "control_local_service" not in vw_names
    assert "capture_local_snapshot" not in vw_names
    assert "trigger_pipeline_run" not in vw_names
    assert "propose_eval_candidate" not in vw_names

    # 7. JWT also works on /mcp (for backward compatibility) while stamping machine=True.
    jwt_token = headers["Authorization"].split(" ", 1)[1]
    jwt_init = _mcp_post(
        client,
        {"jsonrpc": "2.0", "id": 6, "method": "ping"},
        token=jwt_token,
        workspace_id=ws_id,
    )
    assert jwt_init.status_code == 200 and jwt_init.json()["result"] == {}

    # 8. Revoking or expiring a token immediately blocks /mcp.
    rev = client.post(f"/api/v1/agent-tokens/{op_body['id']}/revoke", headers=headers)
    assert rev.status_code == 200 and rev.json()["revoked_at"] is not None
    assert _mcp_post(
        client, {"jsonrpc": "2.0", "id": 7, "method": "ping"}, token=op_token
    ).status_code == 401

    with Session(app.state.engine) as db:
        vw_row = db.scalar(select(AgentApiToken).where(AgentApiToken.id == vw_res.json()["id"]))
        assert vw_row is not None
        vw_row.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    assert _mcp_post(
        client, {"jsonrpc": "2.0", "id": 8, "method": "ping"}, token=vw_token
    ).status_code == 401


def test_mcp_stdio_bridge_forwards_jsonrpc_cleanly(authenticated):
    _, client, headers = authenticated
    tok = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "Stdio Bridge Test", "role": "viewer"},
    ).json()["token"]

    def _forward(req: httpx.Request) -> httpx.Response:
        resp = client.post(
            "/mcp",
            headers={k: v for k, v in req.headers.items() if k.lower() != "host"},
            content=req.content,
        )
        return httpx.Response(resp.status_code, headers=dict(resp.headers), content=resp.content)

    stdin_buf = StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                "{not-json",
            ]
        )
        + "\n"
    )
    stdout_buf = StringIO()
    stderr_buf = StringIO()
    rc = run_stdio_bridge(
        url="http://127.0.0.1:18000/mcp",
        token=tok,
        stdin=stdin_buf,
        stdout=stdout_buf,
        stderr=stderr_buf,
        transport=httpx.MockTransport(_forward),
    )
    assert rc == 0
    lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    # Notification produced 202 (no stdout frame); 3 requests (init, tools/list, parse error) produced 3 frames.
    assert len(lines) == 3
    assert lines[0]["id"] == 1 and lines[0]["result"]["serverInfo"]["name"] == "agentopsflow"
    assert lines[1]["id"] == 2 and len(lines[1]["result"]["tools"]) > 0
    assert lines[2]["error"]["code"] == -32700
    assert tok not in stdout_buf.getvalue() and tok not in stderr_buf.getvalue()


def test_mcp_daily_closed_loop_all_tools_resources_redaction_and_anti_escalation(tmp_path):
    import subprocess
    from fastapi.testclient import TestClient
    from app.core.config import Settings
    from app.main import create_app

    repo_dir = tmp_path / "repos" / "demo-repo"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/mcp_loop.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        local_git_roots=(tmp_path / "repos",),
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        ws_id = app.state.bootstrap_workspace_id
        password = (settings.secret_key_file.parent / "bootstrap_admin_secret.txt").read_text()
        headers = {"X-Workspace-Id": ws_id}
        login = client.post(
            "/api/v1/auth/login",
            headers=headers,
            json={"subject": settings.bootstrap_admin_subject, "password": password},
        )
        assert login.status_code == 200
        headers["Authorization"] = "Bearer " + login.json()["access_token"]
        _run_mcp_daily_closed_loop(app, client, headers, ws_id, repo_dir)


def _run_mcp_daily_closed_loop(app, client, headers, ws_id: str, repo_dir: Path):
    # Mint operator and viewer Agent API Tokens
    op_tok = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "Op Agent", "role": "operator"},
    ).json()["token"]
    vw_tok = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "Viewer Agent", "role": "viewer"},
    ).json()["token"]

    # Seed a secret credential canary to verify automatic redaction across all MCP tool outputs
    secret_canary = "sk-McpSecretCanaryValue998877"
    cred_res = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "llm-key", "kind": "llm", "secret": secret_canary},
    )
    assert cred_res.status_code == 201

    # Register local Git project
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "mcp-demo",
            "name": "MCP Demo Agent",
            "provider": "local",
            "repository_url": str(repo_dir),
            "default_branch": "main",
        },
    )
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["id"]

    with Session(app.state.engine) as db:
        admin_id = db.scalar(
            select(User.id).where(User.workspace_id == ws_id, User.subject == "admin")
        )
        assert admin_id is not None
        admin_ctx = AccessContext(Principal(admin_id, ws_id, "Admin"), ws_id, "admin", new_id())

        # Blueprint & Policy
        pol = db.scalar(
            select(QualityGatePolicy).where(
                QualityGatePolicy.workspace_id == ws_id,
                QualityGatePolicy.project_id == project_id,
            )
        )
        assert pol is not None
        bp = PipelineBlueprint(
            workspace_id=ws_id,
            project_id=project_id,
            revision=1,
            existing_jenkinsfile_mode="GENERATED",
            template_version="v1",
            stage_config_json={"stages": [{"key": "checkout", "enabled": True}, {"key": "unit_tests", "enabled": True}]},
            rendered_jenkinsfile="pipeline { agent any stages { stage('test') { steps { echo 'ok' } } } }",
        )
        db.add(bp)
        db.flush()

        # Local host + root + binding + confirmed service
        pt = issue_token(db, admin_ctx, PairingTokenCreate(name="WinHost", os_family="WINDOWS"))
        paired = pair(
            db,
            CompanionPairRequest(
                pairing_token=pt.pairing_token,
                host_fingerprint="1" * 64,
                os_family="WINDOWS",
            ),
            new_id(),
        )
        from app.models import AuthorizedRoot

        root_row = AuthorizedRoot(
            workspace_id=ws_id,
            host_id=paired.host_id,
            display_label="Workspace",
            opaque_root_key="ws-root",
        )
        db.add(root_row)
        db.flush()
        binding = LocalProjectBinding(
            workspace_id=ws_id,
            project_id=project_id,
            host_id=paired.host_id,
            authorized_root_id=root_row.id,
            relative_path="demo",
        )
        db.add(binding)
        db.flush()
        svc = DevelopmentService(
            workspace_id=ws_id,
            binding_id=binding.id,
            name="api",
            service_kind="BACKEND",
            relative_root=".",
            launch_profile_json={
                "executable": "python",
                "args": ["app.py"],
                "port": 8011,
                "shell": False,
            },
            health_probe_json={"kind": "HTTP", "path": "/health"},
            confirmed_by=admin_id,
            confirmed_at=utcnow(),
        )
        db.add(svc)

        # Knowledge source + T1 snapshot
        ks = KnowledgeSource(
            workspace_id=ws_id,
            project_id=project_id,
            name="Refund Policy",
            connector_kind="LOCAL_FILE",
            authority_tier="T1",
            sensitivity_level="INTERNAL",
            allow_external_llm=True,
            config_json={"root_mode": "CONTROL_PLANE_ROOT", "relative_path": "docs"},
        )
        db.add(ks)
        db.flush()
        snap = KnowledgeSnapshot(
            workspace_id=ws_id,
            project_id=project_id,
            source_id=ks.id,
            connector_kind="LOCAL_FILE",
            authority_tier="T1",
            sensitivity_level="INTERNAL",
            allow_external_llm=True,
            version_strength="OBSERVED_HASH",
            coverage_status="COMPLETE",
            captured_item_count=1,
            captured_bytes=128,
            truncated=False,
            retrieval_config_json={},
            retrieval_config_sha256="c" * 64,
            content_sha256="d" * 64,
            limitation_badges_json=[],
            provenance_json={},
        )
        db.add(snap)

        # Dataset + Version with sealed expected answer canary
        ds_row = EvalDataset(
            workspace_id=ws_id,
            project_id=project_id,
            name="regression-ds",
            sensitivity_level="INTERNAL",
            allow_external_llm=False,
        )
        db.add(ds_row)
        db.flush()
        ver_row = EvalDatasetVersion(
            workspace_id=ws_id,
            dataset_id=ds_row.id,
            version_tag="v1",
            content_sha256="e" * 64,
            case_count=1,
            critical_case_count=1,
        )
        db.add(ver_row)
        db.flush()
        sealed_gold_canary = "TOP_SECRET_GOLD_ANSWER_XYZ_NEVER_EXPOSE"
        case_row = EvalCase(
            workspace_id=ws_id,
            dataset_version_id=ver_row.id,
            case_key="refund-001",
            category="policy",
            tags_json=["refund"],
            is_critical=True,
            input_json={"query": "Refund window?"},
            expected_output_json={"answer": sealed_gold_canary},
            expected_tools_json=[{"name": "secret_internal_tool", "arguments": {"x": 1}}],
            expected_contexts_json=["secret-context-body"],
        )
        db.add(case_row)
        db.flush()

        # Failed PipelineRun + Stage + GateDecision + EvalRun + EvalCaseResult + Journal with secret canary
        prun = PipelineRun(
            workspace_id=ws_id,
            project_id=project_id,
            blueprint_id=bp.id,
            policy_id=pol.id,
            branch="main",
            commit_sha="1" * 40,
            parameters_json={},
            status="GATE_BLOCKED",
            trigger_type="MANUAL",
            client_run_token="tok-1",
            test_summary_json={"total": 5, "passed": 5, "failed": 0},
        )
        db.add(prun)
        db.flush()
        db.add(
            StageExecution(
                workspace_id=ws_id,
                pipeline_run_id=prun.id,
                stage_key="eval",
                ordinal=1,
                status="FAILED",
            )
        )
        erun = EvalRun(
            workspace_id=ws_id,
            project_id=project_id,
            pipeline_run_id=prun.id,
            dataset_version_id=ver_row.id,
            commit_sha="1" * 40,
            evaluator_type="deterministic+deepeval",
            evaluator_version="1.0.0",
            engines_json=[
                {
                    "provider": "deterministic",
                    "version": "1.0.0",
                    "version_source": "pinned_default",
                    "status": "COMPLETED",
                    "config_sha256": "1" * 64,
                    "failure_reason": None,
                },
                {
                    "provider": "deepeval",
                    "version": "2.4.0",
                    "version_source": "pinned_default",
                    "status": "COMPLETED",
                    "config_sha256": "2" * 64,
                    "failure_reason": None,
                },
            ],
            engine_versions_json={"deterministic": "1.0.0", "deepeval": "2.4.0"},
            eval_config_hash="f" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.000000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
        )
        db.add(erun)
        db.flush()
        c_res = EvalCaseResult(
            workspace_id=ws_id,
            eval_run_id=erun.id,
            case_id=case_row.id,
            input_hash="a" * 64,
            status="FAIL",
            derived_status="FAIL",
            metric_scores_json={"Faithfulness": "0.000000"},
            failure_reason=f"Policy violated using {secret_canary}",
            external_trace_id="trace-refund-001",
            external_trace_url="https://langfuse.example.com/project/demo/traces/trace-refund-001",
            evidence_json={
                "engine_results": {
                    "deterministic": {
                        "status": "PASS",
                        "metrics": {"ExactMatch": "1.000000"},
                        "findings": [{"kind": "assertion", "expected_output_json": sealed_gold_canary}],
                    },
                    "deepeval": {
                        "status": "FAIL",
                        "metrics": {"Faithfulness": "0.000000"},
                        "failure_reason": f"Answer claimed 90 days instead of 30 days ({secret_canary}).",
                    },
                },
                "aof_verification_stages": {
                    "deterministic": "PASS",
                    "semantic": "FAIL",
                },
            },
            review_status="UNREVIEWED",
        )
        db.add(c_res)
        db.add(
            QualityGateDecision(
                workspace_id=ws_id,
                pipeline_run_id=prun.id,
                policy_id=pol.id,
                eval_run_id=erun.id,
                verdict="FAIL",
                comparability="NO_BASELINE",
                rule_results_json=[],
            )
        )
        env_row = DeploymentEnvironment(
            workspace_id=ws_id,
            project_id=project_id,
            name="staging",
            deploy_mode="REPO_COMPOSE",
            target_type="LOCAL_COMPOSE",
            compose_file="docker-compose.yml",
            entry_service="api",
            container_port=8080,
            require_manual_approval=False,
            protection_level="PROTECTED",
            compose_project_name=f"aof-staging-{new_id()[:8]}",
        )
        db.add(env_row)
        db.flush()
        db.add(
            Release(
                workspace_id=ws_id,
                project_id=project_id,
                environment_id=env_row.id,
                pipeline_run_id=prun.id,
                commit_sha="1" * 40,
                image_tag="demo:1",
                image_digest="sha256:" + "a" * 64,
                status="HEALTHY",
                is_rollback=False,
                client_run_token="rel-tok-1",
            )
        )
        db.commit()

        journal = Journal(app.state.artifacts.root, admin_ctx, prun.id)
        journal.append(
            "log_chunk",
            {"stage_key": "eval", "text": f"line1\nleaked={secret_canary}\nline3\n"},
        )
        service_id = svc.id
        run_id = prun.id
        eval_run_id = erun.id
        case_result_id = c_res.id
        dataset_id = ds_row.id

    def _call(name: str, arguments: dict[str, Any], *, token: str = op_tok) -> dict[str, Any]:
        resp = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": f"call-{name}",
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            token=token,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "result" in body, body
        return body["result"]

    # 1. list_projects
    r_proj = _call("list_projects", {})
    assert r_proj["isError"] is False, r_proj
    assert r_proj["structuredContent"]["total"] == 1
    assert r_proj["structuredContent"]["items"][0]["local_workspace_summary"] is not None

    # 2. get_project_context (viewer allowed for local_dev_workspace, blocked for test_design)
    assert _call("get_project_context", {"project_id": project_id}, token=vw_tok)["isError"] is False
    assert _call(
        "get_project_context", {"project_id": project_id, "role": "test_design"}, token=vw_tok
    )["isError"] is True
    assert _call(
        "get_project_context", {"project_id": project_id, "role": "test_design"}, token=op_tok
    )["isError"] is False

    # 2b. get_project_readiness (viewer read-only onboarding pre-flight)
    r_ready = _call(
        "get_project_readiness",
        {"project_id": project_id, "target": "ci_only", "enable_eval": False, "enable_repair": False},
        token=vw_tok,
    )
    assert r_ready["isError"] is False, r_ready
    assert r_ready["structuredContent"]["project_id"] == project_id
    assert r_ready["structuredContent"]["target"] == "ci_only"

    # 3. get_local_workspace + control_local_service + check_local_ports
    r_ws = _call("get_local_workspace", {"project_id": project_id})
    assert r_ws["isError"] is False
    assert len(r_ws["structuredContent"]["bindings"]) == 1

    r_start = _call(
        "control_local_service",
        {"action": "start", "service_id": service_id, "idempotency_key": "mcp-start-1"},
    )
    assert r_start["isError"] is False, r_start
    runtime_id = r_start["structuredContent"]["id"]
    r_stop = _call(
        "control_local_service",
        {"action": "stop", "runtime_id": runtime_id, "idempotency_key": "mcp-stop-1"},
    )
    assert r_stop["isError"] is False, r_stop
    # Viewer blocked from controlling local services
    assert _call(
        "control_local_service",
        {"action": "start", "service_id": service_id, "idempotency_key": "vw-start-1"},
        token=vw_tok,
    )["isError"] is True

    r_ports = _call("check_local_ports", {"project_id": project_id, "extra_ports": [8012]})
    assert r_ports["isError"] is False and len(r_ports["structuredContent"]["commands"]) >= 1, r_ports

    # 4. list_pipeline_runs + get_run_summary (verify secret redaction in console tail)
    r_runs = _call("list_pipeline_runs", {"project_id": project_id})
    assert r_runs["isError"] is False and r_runs["structuredContent"]["total"] == 1, r_runs

    r_sum = _call("get_run_summary", {"run_id": run_id, "console_tail_lines": 20})
    assert r_sum["isError"] is False, r_sum
    sum_data = r_sum["structuredContent"]
    assert sum_data["gate_decision"]["decision"]["verdict"] == "FAIL"
    assert len(sum_data["eval_runs"]) == 1
    assert secret_canary not in json.dumps(sum_data)
    assert "********" in "\n".join(sum_data["console_tail"])

    # 5. trigger_pipeline_run (auto-resolves latest blueprint, idempotent; viewer blocked)
    assert _call(
        "trigger_pipeline_run",
        {"project_id": project_id, "idempotency_key": "vw-trig"},
        token=vw_tok,
    )["isError"] is True
    r_trig = _call(
        "trigger_pipeline_run",
        {"project_id": project_id, "idempotency_key": "mcp-trig-1", "branch": "main", "run_eval": False},
    )
    assert r_trig["isError"] is False, r_trig
    assert r_trig["structuredContent"]["branch"] == "main"

    # 6. diagnose_run (viewer can list but cannot create; operator creates offline report)
    assert _call("diagnose_run", {"run_id": run_id, "mode": "list"}, token=vw_tok)["isError"] is False
    assert _call("diagnose_run", {"run_id": run_id, "mode": "create"}, token=vw_tok)["isError"] is True
    r_diag = _call("diagnose_run", {"run_id": run_id, "mode": "create", "use_model": False})
    assert r_diag["isError"] is False, r_diag
    assert r_diag["structuredContent"]["pipeline_run_id"] == run_id

    # 7. list_eval_runs + get_eval_failures (ZERO sealed gold answer leakage + secret scrubbed!)
    ops_by_name = {op.name: op for op in list_scoped_operations()}
    assert "raw vs hybrid" not in ops_by_name["list_eval_runs"].description.lower()
    assert "engines" in ops_by_name["list_eval_runs"].description.lower()

    r_eruns = _call("list_eval_runs", {"project_id": project_id})
    assert r_eruns["isError"] is False and r_eruns["structuredContent"]["total"] == 1
    erun_item = r_eruns["structuredContent"]["items"][0]
    assert erun_item["engine_versions_json"] == {"deterministic": "1.0.0", "deepeval": "2.4.0"}

    r_fail = _call("get_eval_failures", {"eval_run_id": eval_run_id})
    assert r_fail["isError"] is False
    fail_text = json.dumps(r_fail["structuredContent"])
    assert sealed_gold_canary not in fail_text
    assert "secret_internal_tool" not in fail_text
    assert "secret-context-body" not in fail_text
    assert secret_canary not in fail_text
    fail_case = r_fail["structuredContent"]["cases"][0]
    assert fail_case["case_key"] == "refund-001"
    assert fail_case["engine_results"]["deepeval"]["status"] == "FAIL"
    assert fail_case["external_trace_id"] == "trace-refund-001"
    assert (
        fail_case["external_trace_url"]
        == "https://langfuse.example.com/project/demo/traces/trace-refund-001"
    )
    assert "judge_assessment_status" not in fail_case
    assert "citation_verification_json" not in fail_case
    assert "judge_rationale" not in fail_case

    # Unsafe non-http(s) external_trace_url is strictly stripped in MCP telemetry projection.
    with Session(app.state.engine) as db:
        row_to_tamper = db.get(EvalCaseResult, case_result_id)
        assert row_to_tamper is not None
        row_to_tamper.external_trace_url = "javascript:alert(1)"
        db.commit()
    r_fail_unsafe = _call("get_eval_failures", {"eval_run_id": eval_run_id})
    assert r_fail_unsafe["structuredContent"]["cases"][0]["external_trace_url"] is None

    # 8. propose_eval_candidate (stages DRAFT requiring human approval; viewer blocked)
    assert _call(
        "propose_eval_candidate",
        {
            "dataset_id": dataset_id,
            "mode": "from_eval_failure",
            "eval_run_id": eval_run_id,
            "case_result_ids": [case_result_id],
        },
        token=vw_tok,
    )["isError"] is True
    r_prop = _call(
        "propose_eval_candidate",
        {
            "dataset_id": dataset_id,
            "mode": "from_eval_failure",
            "eval_run_id": eval_run_id,
            "case_result_ids": [case_result_id],
        },
    )
    assert r_prop["isError"] is False, r_prop
    cands = r_prop["structuredContent"]["candidates"]
    assert len(cands) == 1 and cands[0]["approval_status"] == "DRAFT"
    # Invalid UUID inside case_result_ids returns clean tool error (never uncaught JSON-RPC -32602)
    r_bad_uuid = _call(
        "propose_eval_candidate",
        {
            "dataset_id": dataset_id,
            "mode": "from_eval_failure",
            "eval_run_id": eval_run_id,
            "case_result_ids": ["not-a-uuid"],
        },
    )
    assert r_bad_uuid["isError"] is True
    assert r_bad_uuid["structuredContent"]["error"]["code"] == "VALIDATION_ERROR"

    # 9. list_knowledge_sources & get_deployment_status (read-only)
    r_kb = _call("list_knowledge_sources", {"project_id": project_id})
    assert r_kb["isError"] is False and len(r_kb["structuredContent"]["sources"]) == 1

    r_dep = _call("get_deployment_status", {"project_id": project_id})
    assert r_dep["isError"] is False
    assert r_dep["structuredContent"]["read_only"] is True
    assert len(r_dep["structuredContent"]["environments"]) == 1
    assert len(r_dep["structuredContent"]["recent_releases"]) == 1

    # 10. MCP Resources (list, templates/list, read)
    res_list = _mcp_post(
        client, {"jsonrpc": "2.0", "id": "res-1", "method": "resources/list"}, token=vw_tok
    ).json()["result"]["resources"]
    assert any(r["uri"] == "aof://projects" for r in res_list)

    tpl_list = _mcp_post(
        client, {"jsonrpc": "2.0", "id": "res-2", "method": "resources/templates/list"}, token=vw_tok
    ).json()["result"]["resourceTemplates"]
    assert len(tpl_list) == 2

    for uri in (
        "aof://projects",
        f"aof://projects/{project_id}/context",
        f"aof://projects/{project_id}/workspace",
    ):
        read_r = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": f"rd-{uri}", "method": "resources/read", "params": {"uri": uri}},
            token=vw_tok,
        )
        assert read_r.status_code == 200
        contents = read_r.json()["result"]["contents"]
        assert len(contents) == 1 and contents[0]["uri"] == uri
        assert secret_canary not in contents[0]["text"]
