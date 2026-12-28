"""Tests for optional external Langfuse ObservabilityProvider, settings API, redaction, SSRF, and DRAFT candidate staging."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
import yaml

from app.adapters.observability import (
    LANGFUSE_MAX_RESPONSE_BYTES,
    LANGFUSE_TIMEOUT_SECONDS,
    LangfuseObservabilityAdapter,
    ObservabilityUnavailable,
    parse_langfuse_credential,
    safe_trace_url,
)
from app.adapters.protocols import FailedTraceSample, RedactedEvent
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.evaluations import candidates as cands
from app.domains.workspaces.governance import redactor_for
from app.models import (
    AuditEntry,
    EvalDatasetVersion,
    EvaluationCandidate,
    User,
    Workspace,
    WorkspaceMembership,
)
from app.models.base import new_id, utcnow
from app.schemas.evaluations import (
    CandidateReviewRequest,
    ImportLangfuseTracesRequest,
    PublishApprovedRequest,
)


def _admin_ctx(app, ws_id: str) -> AccessContext:
    with Session(app.state.engine) as db:
        uid = db.scalar(select(User.id).where(User.workspace_id == ws_id, User.subject == "admin"))
        assert uid is not None
    return AccessContext(Principal(uid, ws_id, "Admin", machine=False), ws_id, "admin", new_id())


def _create_langfuse_credential(client, headers, pk: str, sk: str, name: str = "Langfuse Keys") -> str:
    resp = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={
            "name": name,
            "kind": "langfuse",
            "secret": json.dumps({"public_key": pk, "secret_key": sk}),
        },
    )
    assert resp.status_code == 201, resp.text
    assert pk not in resp.text
    assert sk not in resp.text
    assert resp.json()["mask"] == "********"
    return resp.json()["id"]


def test_observability_settings_api_credential_sealing_and_ssrf_validation(authenticated):
    app, client, headers = authenticated
    ws_id = headers["X-Workspace-Id"]

    # 1. Default settings are disabled ('none').
    r_init = client.get("/api/v1/settings/observability", headers=headers)
    assert r_init.status_code == 200, r_init.text
    assert r_init.json()["provider"] == "none"
    assert r_init.json()["enabled"] is False

    # 2. Invalid 'langfuse' credential payloads are rejected (422).
    for bad_secret in (
        "not-json",
        json.dumps(["pk", "sk"]),
        json.dumps({"public_key": "pk-only"}),
        json.dumps({"public_key": "   ", "secret_key": "sk-1234"}),
        json.dumps({"public_key": "pk bad space", "secret_key": "sk-1234"}),
    ):
        bad = client.post(
            "/api/v1/credentials",
            headers=headers,
            json={"name": "Bad LF", "kind": "langfuse", "secret": bad_secret},
        )
        assert bad.status_code == 422, (bad_secret, bad.text)

    # 3. Valid 'langfuse' credential is sealed and auto-expanded in workspace Redactor.
    pk = "pk-lf-test-canary-98765"
    sk = "sk-lf-test-canary-secret-54321"
    lf_cred_id = _create_langfuse_credential(client, headers, pk, sk)
    git_cred_id = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "Git PAT", "kind": "git", "secret": "ghp_wrongkindtoken12345"},
    ).json()["id"]

    ctx = _admin_ctx(app, ws_id)
    ws_redactor = redactor_for(app.state, ctx)
    scrubbed = ws_redactor.redact(f"auth pk={pk} sk={sk}")
    assert pk not in scrubbed
    assert sk not in scrubbed

    # 4. Reject incompatible credential kind, missing fields when enabled, and SSRF destinations.
    wrong_kind = client.put(
        "/api/v1/settings/observability",
        headers=headers,
        json={
            "provider": "langfuse",
            "enabled": True,
            "base_url": "http://127.0.0.1:3000",
            "credential_id": git_cred_id,
        },
    )
    assert wrong_kind.status_code == 422

    for bad_url in (
        "http://169.254.169.254",
        "http://0.0.0.0:3000",
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:3000",
        "http://127.0.0.1:3000?a=1",
        "http://198.18.0.1:3000",
    ):
        ssrf = client.put(
            "/api/v1/settings/observability",
            headers=headers,
            json={
                "provider": "langfuse",
                "enabled": True,
                "base_url": bad_url,
                "credential_id": lf_cred_id,
            },
        )
        assert ssrf.status_code == 422, (bad_url, ssrf.text)

    # 5. Save valid Langfuse settings -> persisted & audited.
    saved = client.put(
        "/api/v1/settings/observability",
        headers=headers,
        json={
            "provider": "langfuse",
            "enabled": True,
            "base_url": "http://127.0.0.1:3000",
            "credential_id": lf_cred_id,
            "project_slug": "agentops-demo",
            "emit_eval_scores": True,
            "enable_trace_import": True,
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["project_slug"] == "agentops-demo"
    assert saved.json()["enable_trace_import"] is True

    with Session(app.state.engine) as db:
        audit_ops = set(
            db.scalars(
                select(AuditEntry.operation).where(AuditEntry.workspace_id == ws_id)
            ).all()
        )
        assert "PUT /settings/observability" in audit_ops

    # 6. POST /settings/observability/test with mocked Langfuse transport (success + auth failure + secret scrubbing).
    seen_auth: list[str] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        assert request.url.path == "/api/public/projects"
        return httpx.Response(200, json={"data": [{"id": "p1", "name": "agentops-demo"}]})

    app.state.observability.transport = httpx.MockTransport(_ok_handler)
    r_test = client.post("/api/v1/settings/observability/test", headers=headers)
    assert r_test.status_code == 200, r_test.text
    body = r_test.json()
    assert body["connected"] is True
    assert body["provider"] == "langfuse"
    assert seen_auth and seen_auth[0].startswith("Basic ")

    def _err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom pk={pk} sk={sk}")

    app.state.observability.transport = httpx.MockTransport(_err_handler)
    r_fail = client.post("/api/v1/settings/observability/test", headers=headers)
    assert r_fail.status_code == 200
    fail_body = r_fail.json()
    assert fail_body["connected"] is False
    assert pk not in (fail_body["detail"] or "")
    assert sk not in (fail_body["detail"] or "")

    # 7. Non-admin (viewer/operator) cannot access observability settings (403).
    from app.adapters.identity import password_hash

    with Session(app.state.engine) as db:
        u = User(
            id=new_id(),
            workspace_id=ws_id,
            subject="op_obs",
            display_name="Op Obs",
            password_hash=password_hash(b"StrongPass123!"),
            identity_provider="local",
            enabled=True,
        )
        db.add(u)
        db.flush()
        db.add(WorkspaceMembership(id=new_id(), workspace_id=ws_id, user_id=u.id, role="operator"))
        db.commit()
    login_r = client.post(
        "/api/v1/auth/login",
        headers={"X-Workspace-Id": ws_id},
        json={"subject": "op_obs", "password": "StrongPass123!"},
    )
    op_headers = {"X-Workspace-Id": ws_id, "Authorization": "Bearer " + login_r.json()["access_token"]}
    assert client.get("/api/v1/settings/observability", headers=op_headers).status_code == 403
    assert client.post("/api/v1/settings/observability/test", headers=op_headers).status_code == 403


def test_langfuse_adapter_ssrf_redirect_timeout_size_cap_and_non_blocking_outage(authenticated):
    app, client, headers = authenticated
    ws_id = headers["X-Workspace-Id"]
    ctx = _admin_ctx(app, ws_id)
    pk = "pk-lf-guard-1111"
    sk = "sk-lf-guard-secret-2222"
    cred_id = _create_langfuse_credential(client, headers, pk, sk)

    assert LANGFUSE_TIMEOUT_SECONDS == 10.0
    assert LANGFUSE_MAX_RESPONSE_BYTES == 4 * 1024 * 1024

    client.put(
        "/api/v1/settings/observability",
        headers=headers,
        json={
            "provider": "langfuse",
            "enabled": True,
            "base_url": "http://127.0.0.1:3000",
            "credential_id": cred_id,
            "project_slug": "proj-sec",
            "emit_eval_scores": True,
            "enable_trace_import": True,
        },
    )

    # 1. Redirect to metadata IP is strictly blocked (follow_redirects=False).
    redirect_adapter = LangfuseObservabilityAdapter(
        app.state.sessions,
        app.state.secrets,
        redactor_factory=lambda c: redactor_for(app.state, c),
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
        ),
    )
    st_redir = redirect_adapter.test_connection(ctx)
    assert st_redir.connected is False
    assert "redirect" in (st_redir.detail or "").lower()
    with pytest.raises(ObservabilityUnavailable):
        redirect_adapter.fetch_failed_traces(ctx)

    # 2. Oversize response (> 4 MiB) is rejected without unbounded buffering.
    big_chunk = b"x" * (LANGFUSE_MAX_RESPONSE_BYTES + 64)
    oversize_adapter = LangfuseObservabilityAdapter(
        app.state.sessions,
        app.state.secrets,
        redactor_factory=lambda c: redactor_for(app.state, c),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=big_chunk)),
    )
    st_big = oversize_adapter.test_connection(ctx)
    assert st_big.connected is False
    assert "4 mib" in (st_big.detail or "").lower()
    with pytest.raises(ObservabilityUnavailable):
        oversize_adapter.fetch_failed_traces(ctx)

    # 3. Timeout / complete outage is strictly NON-BLOCKING for emit(), trace_url_for(), and HTTP/CI.
    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated 10s Langfuse timeout")

    outage_adapter = LangfuseObservabilityAdapter(
        app.state.sessions,
        app.state.secrets,
        redactor_factory=lambda c: redactor_for(app.state, c),
        transport=httpx.MockTransport(_timeout_handler),
    )
    # emit() must NEVER raise on http.response or eval.score during Langfuse outage!
    outage_adapter.emit(
        ctx, RedactedEvent(new_id(), "http.response", utcnow(), {"status": 200})
    )
    outage_adapter.emit(
        ctx,
        RedactedEvent(
            new_id(),
            "eval.score",
            utcnow(),
            {
                "trace_id": "tr_outage_1",
                "metric": "Faithfulness",
                "value": "0.95",
                "allow_external_llm": True,
            },
        ),
    )
    st_timeout = outage_adapter.test_connection(ctx)
    assert st_timeout.connected is False
    assert "timed out" in (st_timeout.detail or "").lower()
    assert (
        outage_adapter.trace_url_for(ctx, "tr_outage_1")
        == "http://127.0.0.1:3000/project/proj-sec/traces/tr_outage_1"
    )

    # 4. Egress guard on eval.score: non-local Langfuse + allow_external_llm=False sends ZERO requests.
    called_external: list[str] = []
    with Session(app.state.engine) as db:
        ws = db.get(Workspace, ws_id)
        assert ws is not None
        ws.observability_settings_json = {
            **dict(ws.observability_settings_json or {}),
            "base_url": "https://cloud.langfuse.com",
        }
        db.commit()
    egress_adapter = LangfuseObservabilityAdapter(
        app.state.sessions,
        app.state.secrets,
        transport=httpx.MockTransport(
            lambda req: (called_external.append(str(req.url)), httpx.Response(200, json={}))[1]
        ),
    )
    egress_adapter.emit(
        ctx,
        RedactedEvent(
            new_id(),
            "eval.score",
            utcnow(),
            {
                "trace_id": "tr_egress_1",
                "metric": "ExactMatch",
                "value": "1.0",
                "allow_external_llm": False,
            },
        ),
    )
    assert called_external == []

    # 5. Tampered DB row with SSRF metadata IP is still rejected on fetch_failed_traces AND trace_url_for.
    with Session(app.state.engine) as db:
        ws = db.get(Workspace, ws_id)
        assert ws is not None
        ws.observability_settings_json = {
            **dict(ws.observability_settings_json or {}),
            "base_url": "http://169.254.169.254",
        }
        db.commit()
    assert outage_adapter.trace_url_for(ctx, "tr_1") is None
    with pytest.raises(ServiceError) as ssrf_exc:
        outage_adapter.fetch_failed_traces(ctx)
    assert ssrf_exc.value.code == "DISALLOWED_OBSERVABILITY_ENDPOINT"


def test_safe_trace_url_validation_and_parse_helper():
    assert (
        safe_trace_url("https://langfuse.example.com/", "my-proj", "tr_abc-123.4")
        == "https://langfuse.example.com/project/my-proj/traces/tr_abc-123.4"
    )
    assert (
        safe_trace_url("http://127.0.0.1:3000", None, "tr_1")
        == "http://127.0.0.1:3000/traces/tr_1"
    )
    assert safe_trace_url("javascript:alert(1)", None, "tr_1") is None
    assert safe_trace_url("http://169.254.169.254", None, "tr_1") is None
    assert safe_trace_url("https://langfuse.example.com", None, "../admin") is None
    assert safe_trace_url("https://langfuse.example.com", "../bad", "tr_1") is None
    assert safe_trace_url("https://user:pass@langfuse.example.com", None, "tr_1") is None
    assert parse_langfuse_credential('{"public_key":"pk-1","secret_key":"sk-2"}') == (
        "pk-1",
        "sk-2",
    )


def test_langfuse_failed_trace_redaction_draft_staging_and_mandatory_human_approval(authenticated):
    app, client, headers = authenticated
    ws_id = headers["X-Workspace-Id"]
    ctx = _admin_ctx(app, ws_id)

    # Create project + dataset + workspace Vault secret canary + Langfuse credentials.
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "lf-stage-proj", "name": "LF Stage Proj"},
    )
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["id"]

    ds_resp = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project_id,
            "name": "lf-regression",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    )
    assert ds_resp.status_code == 201, ds_resp.text
    dataset_id = ds_resp.json()["id"]

    vault_canary = "SUPER_SECRET_VAULT_CANARY_XYZZY"
    client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "Vault Canary", "kind": "model", "secret": vault_canary},
    )
    pk = "pk-lf-import-canary-8888"
    sk = "sk-lf-import-secret-9999"
    lf_cred_id = _create_langfuse_credential(client, headers, pk, sk)

    # 1. With enable_trace_import=False -> REST endpoint & domain both reject cleanly (422).
    client.put(
        "/api/v1/settings/observability",
        headers=headers,
        json={
            "provider": "langfuse",
            "enabled": True,
            "base_url": "http://127.0.0.1:3000",
            "credential_id": lf_cred_id,
            "project_slug": "demo-lf",
            "emit_eval_scores": True,
            "enable_trace_import": False,
        },
    )
    r_disabled = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/import-langfuse-traces",
        headers=headers,
        json={"limit": 10},
    )
    assert r_disabled.status_code == 422
    assert r_disabled.json()["error"]["code"] == "LANGFUSE_TRACE_IMPORT_DISABLED"

    # 2. Enable trace import and return mixed passing/failing/secret-bearing/empty traces from Langfuse.
    client.put(
        "/api/v1/settings/observability",
        headers=headers,
        json={
            "provider": "langfuse",
            "enabled": True,
            "base_url": "http://127.0.0.1:3000",
            "credential_id": lf_cred_id,
            "project_slug": "demo-lf",
            "emit_eval_scores": True,
            "enable_trace_import": True,
        },
    )

    mock_payload = {
        "data": [
            {
                "id": "tr_pass_ignored",
                "name": "passing-run",
                "input": {"query": "hello"},
                "output": {"answer": "ok"},
                "scores": [{"name": "Faithfulness", "value": 0.98}],
                "tags": ["prod"],
                "timestamp": "2026-12-26T10:00:00Z",
            },
            {
                "id": "tr_fail_001",
                "name": f"refund-failure {sk}",
                "input": {
                    "query": f"Refund policy? token=Bearer secret-bearer-999 {vault_canary}"
                },
                "output": {
                    "answer": f"Wrong 90 days leaked {pk} sk-openai-canary123456"
                },
                "scores": [{"name": "Faithfulness", "value": 0.25}],
                "tags": ["prod", "refund"],
                "timestamp": "2026-12-26T11:00:00Z",
                "metadata": {"env": "staging", "debug_key": sk},
            },
            {
                "id": "tr_fail_empty_input",
                "name": "empty-input-error",
                "level": "ERROR",
                "input": None,
                "output": {"error": "crash"},
                "tags": ["prod"],
                "timestamp": "2026-12-26T12:00:00Z",
            },
        ]
    }
    app.state.observability.transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=mock_payload)
    )

    r_stage = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/import-langfuse-traces",
        headers=headers,
        json={"limit": 10, "tag": "prod", "max_score": "0.5"},
    )
    assert r_stage.status_code == 201, r_stage.text
    stage_body = r_stage.json()
    assert len(stage_body["candidates"]) == 1
    assert any(r["reason"] == "EMPTY_TRACE_INPUT" for r in stage_body["rejected"])

    cand_json = stage_body["candidates"][0]
    assert cand_json["approval_status"] == "DRAFT"
    assert cand_json["case_json"]["expected_output_json"] is None
    assert cand_json["provenance_json"]["source"] == "langfuse_trace"
    hist = cand_json["provenance_json"]["historical_evidence"]
    assert hist["langfuse_trace_id"] == "tr_fail_001"
    assert hist["external_trace_url"] == "http://127.0.0.1:3000/project/demo-lf/traces/tr_fail_001"
    assert hist["score"] == "0.25"

    # Zero secrets survive anywhere in the staged HTTP response!
    for secret in (vault_canary, pk, sk, "secret-bearer-999", "sk-openai-canary123456"):
        assert secret not in r_stage.text

    # 3. Re-importing the exact same trace deduplicates cleanly as DUPLICATE_CANDIDATE.
    with Session(app.state.engine) as db:
        dup = cands.import_langfuse_traces(
            db,
            ctx,
            dataset_id,
            ImportLangfuseTracesRequest(limit=10, tag="prod", max_score=Decimal("0.5")),
            observability=app.state.observability,
        )
    assert len(dup.candidates) == 0
    assert any(r.reason == "DUPLICATE_CANDIDATE" for r in dup.rejected)

    # 4. Mandatory human approval boundary:
    #    - Machine principal cannot approve.
    #    - Unapproved DRAFT cannot be published.
    cand_id = cand_json["id"]
    cand_ver = cand_json["version_no"]
    cand_sha = cand_json["content_sha256"]
    machine_ctx = AccessContext(
        Principal(ctx.principal.id, ws_id, "Agent", machine=True), ws_id, "operator", new_id()
    )
    with Session(app.state.engine) as db:
        with pytest.raises(ServiceError) as mach_exc:
            cands.review_candidate(
                db,
                machine_ctx,
                cand_id,
                CandidateReviewRequest(
                    decision="APPROVED",
                    version_no=cand_ver,
                    expected_content_sha256=cand_sha,
                ),
            )
        assert mach_exc.value.code == "HUMAN_APPROVAL_REQUIRED"

        with pytest.raises(ServiceError) as pub_exc:
            cands.publish_approved_candidates(
                db,
                ctx,
                dataset_id,
                PublishApprovedRequest(version_tag="v1-unapproved", candidate_ids=[cand_id]),
            )
        assert pub_exc.value.code == "HUMAN_APPROVAL_REQUIRED"

    # 5. Human operator approves and publishes into an immutable DatasetVersion.
    with Session(app.state.engine) as db:
        approved = cands.review_candidate(
            db,
            ctx,
            cand_id,
            CandidateReviewRequest(
                decision="APPROVED",
                reason="Verified regression scenario from Langfuse trace",
                version_no=cand_ver,
                expected_content_sha256=cand_sha,
            ),
        )
        assert approved.approval_status == "APPROVED"

        published, created = cands.publish_approved_candidates(
            db,
            ctx,
            dataset_id,
            PublishApprovedRequest(version_tag="v1-from-langfuse", candidate_ids=[cand_id]),
        )
        assert created is True
        ver_row = db.get(EvalDatasetVersion, published["id"])
        assert ver_row is not None and ver_row.case_count == 1

    # Verify DB candidate row never stored raw secrets either.
    with Session(app.state.engine) as db:
        db_cand = db.get(EvaluationCandidate, cand_id)
        assert db_cand is not None
        raw_db = json.dumps({"case": db_cand.case_json, "prov": db_cand.provenance_json})
        for secret in (vault_canary, pk, sk):
            assert secret not in raw_db


def test_default_compose_has_no_langfuse_clickhouse_or_redis():
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = {name.lower() for name in (doc.get("services") or {})}
    for forbidden in ("langfuse", "clickhouse", "redis"):
        assert not any(forbidden in svc for svc in services), (
            f"Default docker-compose.yml must not add {forbidden}: {services}"
        )


def test_stage_from_langfuse_traces_direct_sample_contract(authenticated):
    app, client, headers = authenticated
    ws_id = headers["X-Workspace-Id"]
    ctx = _admin_ctx(app, ws_id)
    proj_id = client.post(
        "/api/v1/projects", headers=headers, json={"slug": "lf-direct", "name": "LF Direct"}
    ).json()["id"]
    ds_resp = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": proj_id,
            "name": "lf-direct-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    )
    assert ds_resp.status_code == 201, ds_resp.text
    ds_id = ds_resp.json()["id"]

    sample = FailedTraceSample(
        trace_id="trace-direct-01",
        name="tool-failure",
        input_payload="plain prompt text",
        output_payload="broken response",
        trace_url="https://langfuse.example.com/traces/trace-direct-01",
        score=Decimal("0.10"),
        tags=("canary",),
        timestamp=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        metadata={"env": "dev"},
    )
    with Session(app.state.engine) as db:
        res = cands.stage_from_langfuse_traces(db, ctx, ds_id, traces=(sample,))
    assert len(res.candidates) == 1
    assert res.candidates[0].case_json["input_json"] == {"input": "plain prompt text"}
    assert res.candidates[0].approval_status == "DRAFT"
