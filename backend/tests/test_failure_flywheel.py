"""Vertical TDD tests for vendor-neutral failure log / OTLP / OpenInference data flywheel."""

from __future__ import annotations

from decimal import Decimal
import json

from app.adapters.observability.trace_import import parse_failure_logs
from app.core.redaction import Redactor


def test_parse_otlp_and_openinference_hierarchy_redacts_secrets_and_groups_spans():
    vault_secret = "VAULT_DB_PASS_CANARY_7788"
    redactor = Redactor([vault_secret])

    otlp_payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "refund-agent-svc"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "openinference.instrumentation.langchain"},
                        "spans": [
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "00f067aa0ba902b7",
                                "parentSpanId": "",
                                "name": "RefundWorkflow",
                                "startTimeUnixNano": "1767000000000000000",
                                "endTimeUnixNano": "1767000001250000000",
                                "status": {"code": 2, "message": f"PolicyViolation using {vault_secret}"},
                                "attributes": [
                                    {"key": "openinference.span.kind", "value": {"stringValue": "AGENT"}},
                                    {
                                        "key": "input.value",
                                        "value": {
                                            "stringValue": json.dumps(
                                                {
                                                    "query": "Refund order ORD-99 after 45 days",
                                                    "auth": "Bearer live-secret-jwt-123",
                                                }
                                            )
                                        },
                                    },
                                    {"key": "input.mime_type", "value": {"stringValue": "application/json"}},
                                    {
                                        "key": "output.value",
                                        "value": {
                                            "stringValue": json.dumps(
                                                {
                                                    "decision": "APPROVED",
                                                    "debug_key": "sk-leakedOpenAiKey999999",
                                                }
                                            )
                                        },
                                    },
                                    {"key": "output.mime_type", "value": {"stringValue": "application/json"}},
                                ],
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "1111222233334444",
                                "parentSpanId": "00f067aa0ba902b7",
                                "name": "PolicyRetriever",
                                "startTimeUnixNano": "1767000000100000000",
                                "endTimeUnixNano": "1767000000300000000",
                                "status": {"code": 1},
                                "attributes": [
                                    {"key": "openinference.span.kind", "value": {"stringValue": "RETRIEVER"}},
                                    {
                                        "key": "retrieval.documents.0.document.content",
                                        "value": {"stringValue": "Standard refund window is 30 days."},
                                    },
                                    {
                                        "key": "retrieval.documents.0.document.id",
                                        "value": {"stringValue": "doc-refund-30d"},
                                    },
                                ],
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "5555666677778888",
                                "parentSpanId": "00f067aa0ba902b7",
                                "name": "issue_refund",
                                "startTimeUnixNano": "1767000000400000000",
                                "endTimeUnixNano": "1767000000900000000",
                                "status": {"code": 2},
                                "attributes": [
                                    {"key": "openinference.span.kind", "value": {"stringValue": "TOOL"}},
                                    {"key": "tool.name", "value": {"stringValue": "issue_refund"}},
                                    {
                                        "key": "tool.parameters",
                                        "value": {
                                            "stringValue": json.dumps(
                                                {"order_id": "ORD-99", "secret": vault_secret}
                                            )
                                        },
                                    },
                                ],
                                "events": [
                                    {
                                        "name": "exception",
                                        "attributes": [
                                            {"key": "exception.type", "value": {"stringValue": "RefundWindowError"}},
                                            {
                                                "key": "exception.message",
                                                "value": {"stringValue": f"Order > 30d ({vault_secret})"},
                                            },
                                        ],
                                    }
                                ],
                            },
                            {
                                "traceId": "aaaa2222bbbb3333cccc4444dddd5555",
                                "spanId": "9999000011112222",
                                "parentSpanId": "",
                                "name": "HealthyQuery",
                                "startTimeUnixNano": "1767000010000000000",
                                "endTimeUnixNano": "1767000010100000000",
                                "status": {"code": 1},
                                "attributes": [
                                    {"key": "openinference.span.kind", "value": {"stringValue": "CHAIN"}},
                                    {"key": "input.value", "value": {"stringValue": "ping"}},
                                    {"key": "output.value", "value": {"stringValue": "pong"}},
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    }

    batch = parse_failure_logs(
        json.dumps(otlp_payload),
        redactor=redactor,
        failed_only=True,
    )
    assert batch.detected_format == "openinference_json"
    assert batch.total_parsed == 2
    assert batch.failed_count == 1
    assert len(batch.records) == 1

    rec = batch.records[0]
    assert rec.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert rec.status == "ERROR"
    assert rec.is_failure is True
    assert rec.latency_ms == Decimal("1250")
    assert isinstance(rec.input_payload, dict)
    assert rec.input_payload["query"] == "Refund order ORD-99 after 45 days"
    assert isinstance(rec.observed_output, dict)
    assert rec.observed_output["decision"] == "APPROVED"
    assert len(rec.retrieved_contexts) == 1
    assert "30 days" in rec.retrieved_contexts[0]
    assert len(rec.observed_tools) == 1
    assert rec.observed_tools[0]["name"] == "issue_refund"
    assert rec.observed_tools[0]["arguments"]["order_id"] == "ORD-99"

    serialized = json.dumps(
        {
            "input": rec.input_payload,
            "output": rec.observed_output,
            "tools": list(rec.observed_tools),
            "summary": rec.failure_summary,
            "meta": rec.metadata,
        }
    )
    for leaked in (vault_secret, "live-secret-jwt-123", "leakedOpenAiKey999999"):
        assert leaked not in serialized


def test_parse_jsonl_ignores_smuggled_expected_output_and_blocks_ssrf_trace_urls():
    redactor = Redactor(["INTERNAL_API_SECRET_9001"])
    lines = [
        json.dumps(
            {
                "trace_id": "req-fail-101",
                "endpoint": "/v1/chat",
                "status": "ERROR",
                "error": "Timeout contacting vector DB (INTERNAL_API_SECRET_9001)",
                "input": {"question": "What is our SLA?"},
                "output": {"answer": "500 Internal Error"},
                "expected_output": {"answer": "99.9% uptime (SMUGGLED)"},
                "retrieved_contexts": [{"content": "SLA tier gold: 99.9%"}],
                "tool_calls": [{"name": "lookup_sla", "arguments": "{\"tier\":\"gold\"}"}],
                "latency_ms": 3210.5,
                "tags": ["prod", "sla"],
                "trace_url": "http://169.254.169.254/latest/meta-data",
            }
        ),
        json.dumps(
            {
                "trace_id": "req-low-score-102",
                "status": "OK",
                "score": 0.35,
                "input": "Summarize Q4 report",
                "response": "Hallucinated numbers",
                "trace_url": "https://traces.example.com/t/req-low-score-102",
            }
        ),
        json.dumps(
            {
                "trace_id": "req-ok-103",
                "status": "OK",
                "score": 0.98,
                "input": "Hello",
                "response": "Hi there!",
            }
        ),
    ]
    batch = parse_failure_logs(
        "\n".join(lines),
        redactor=redactor,
        failed_only=True,
        max_score=Decimal("0.5"),
    )
    assert batch.detected_format == "jsonl"
    assert batch.total_parsed == 3
    assert batch.failed_count == 2
    assert [r.record_id for r in batch.records] == ["req-fail-101", "req-low-score-102"]

    r1, r2 = batch.records
    assert r1.external_trace_url is None  # SSRF metadata IP scrubbed
    assert "INTERNAL_API_SECRET_9001" not in (r1.failure_summary or "")
    assert "SMUGGLED" not in json.dumps(r1.metadata)
    assert r1.observed_tools[0]["name"] == "lookup_sla"
    assert r1.observed_tools[0]["arguments"] == {"tier": "gold"}
    assert r1.retrieved_contexts == ("SLA tier gold: 99.9%",)

    assert r2.status == "LOW_SCORE"
    assert r2.external_trace_url == "https://traces.example.com/t/req-low-score-102"


def test_http_flywheel_preview_stage_redaction_dedup_and_oracle_anchoring(authenticated):
    app, client, headers = authenticated

    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "flywheel-demo", "name": "Flywheel Demo"},
    )
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["id"]

    ds_resp = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project_id,
            "name": "online-regressions",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    )
    assert ds_resp.status_code == 201, ds_resp.text
    dataset_id = ds_resp.json()["id"]

    # Seal a workspace Vault secret canary to prove server-side Redactor scrubs before persistence.
    vault_canary = "FLY_VAULT_SECRET_CANARY_4242"
    cred_resp = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "Flywheel Canary", "kind": "model", "secret": vault_canary},
    )
    assert cred_resp.status_code == 201

    # Create & approve an authoritative RULE ProjectContextNote for Oracle anchoring.
    note_resp = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        headers=headers,
        json={
            "kind": "RULE",
            "title": "Refund 30-Day Rule",
            "body_json": {"rule": "Orders older than 30 days must be rejected with REFUND_EXPIRED."},
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    )
    assert note_resp.status_code == 201, note_resp.text
    note_doc = note_resp.json()
    rev_note = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{note_doc['id']}/review",
        headers=headers,
        json={
            "version_no": note_doc["version_no"],
            "expected_content_sha256": note_doc["content_sha256"],
            "decision": "APPROVED",
        },
    )
    assert rev_note.status_code == 200, rev_note.text

    jsonl_payload = "\n".join(
        [
            json.dumps(
                {
                    "trace_id": "tr-otlp-fail-1",
                    "name": "refund_check",
                    "status": "ERROR",
                    "error": f"Wrongly approved refund ({vault_canary})",
                    "input": {"order_age_days": 45, "debug": f"token={vault_canary}"},
                    "output": {"decision": "APPROVED", "leak": "sk-testSecretToken123456"},
                    "retrieved_contexts": ["Refund window is 30 days."],
                    "tool_calls": [{"name": "approve_refund", "arguments": {"days": 45}}],
                    "tags": ["prod", "refund"],
                }
            ),
            json.dumps(
                {
                    "trace_id": "tr-empty-input-2",
                    "status": "ERROR",
                    "error": "Null body",
                    "input": None,
                    "output": {"error": "bad request"},
                }
            ),
            json.dumps(
                {
                    "trace_id": "tr-healthy-3",
                    "status": "OK",
                    "score": 1.0,
                    "input": {"order_age_days": 10},
                    "output": {"decision": "APPROVED"},
                }
            ),
        ]
    )

    # 1. Interactive Parse & Preview (read-only, returns eligibility flags, zero DB writes).
    prev_resp = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/parse-failure-logs",
        headers=headers,
        json={"payload": jsonl_payload, "format_hint": "auto", "failed_only": False},
    )
    assert prev_resp.status_code == 200, prev_resp.text
    prev_body = prev_resp.json()
    assert prev_body["detected_format"] == "jsonl"
    assert prev_body["total_parsed"] == 3
    assert prev_body["failed_count"] == 2
    assert vault_canary not in prev_resp.text
    assert "sk-testSecretToken123456" not in prev_resp.text
    by_rec = {r["record_id"]: r for r in prev_body["records"]}
    assert by_rec["tr-otlp-fail-1"]["selectable"] is True
    assert by_rec["tr-otlp-fail-1"]["is_failure"] is True
    assert by_rec["tr-empty-input-2"]["selectable"] is False
    assert by_rec["tr-empty-input-2"]["skip_reason"] == "EMPTY_TRACE_INPUT"
    assert by_rec["tr-healthy-3"]["is_failure"] is False

    # Confirm preview persisted zero candidates.
    cands_before = client.get(f"/api/v1/datasets/{dataset_id}/candidates", headers=headers)
    assert cands_before.status_code == 200 and cands_before.json() == []

    # 2. 1-Click Stage Selected / Failed Records into DRAFT EvaluationCandidates.
    stage_resp = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/import-failure-logs",
        headers=headers,
        json={
            "payload": jsonl_payload,
            "failed_only": True,
            "selected_record_ids": ["tr-otlp-fail-1", "tr-empty-input-2"],
        },
    )
    assert stage_resp.status_code == 201, stage_resp.text
    stage_body = stage_resp.json()
    assert len(stage_body["candidates"]) == 1
    assert stage_body["rejected"] == [
        {"case_key": "fl-tr-empty-input-2", "reason": "EMPTY_TRACE_INPUT"}
    ]
    assert vault_canary not in stage_resp.text
    assert "sk-testSecretToken123456" not in stage_resp.text

    cand = stage_body["candidates"][0]
    assert cand["approval_status"] == "DRAFT"
    # Hard anti-circularity redline: T5 observed_output is NEVER auto-filled as expected_output_json!
    assert cand["case_json"]["expected_output_json"] is None
    assert cand["case_json"]["expected_tools_json"] is None
    assert cand["case_json"]["expected_contexts_json"] is None
    assert cand["provenance_json"]["source"] == "failure_log_import"
    hist = cand["provenance_json"]["historical_evidence"]
    assert hist["evidence_tier"] == "T4_T5_OBSERVATION"
    assert hist["trace_id"] == "tr-otlp-fail-1"
    assert hist["observed_output"]["decision"] == "APPROVED"
    assert hist["retrieved_contexts"] == ["Refund window is 30 days."]
    assert hist["observed_tools"][0]["name"] == "approve_refund"

    # 3. Re-importing the same trace deduplicates cleanly as DUPLICATE_CANDIDATE.
    dup_resp = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/import-failure-logs",
        headers=headers,
        json={"payload": jsonl_payload, "failed_only": True},
    )
    assert dup_resp.status_code == 201
    assert dup_resp.json()["candidates"] == []
    reasons = {r["reason"] for r in dup_resp.json()["rejected"]}
    assert "DUPLICATE_CANDIDATE" in reasons

    # 4. Blind approval WITHOUT anchoring an Oracle or expected outcome MUST be rejected (422 ORACLE_ANCHOR_REQUIRED).
    blind_approve = client.post(
        f"/api/v1/candidates/{cand['id']}/review",
        headers=headers,
        json={
            "version_no": cand["version_no"],
            "expected_content_sha256": cand["content_sha256"],
            "decision": "APPROVED",
            "reason": "Blind click without oracle",
        },
    )
    assert blind_approve.status_code == 422, blind_approve.text
    assert blind_approve.json()["error"]["code"] == "ORACLE_ANCHOR_REQUIRED"

    # 5. Machine principal (AgentApiToken) can push DRAFT failure logs, but CANNOT approve or publish.
    tok_resp = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "otlp-ingestor", "role": "operator"},
    )
    assert tok_resp.status_code == 201, tok_resp.text
    agent_headers = {
        "Authorization": f"Bearer {tok_resp.json()['token']}",
        "X-Workspace-Id": headers["X-Workspace-Id"],
    }
    agent_push = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/import-failure-logs",
        headers=agent_headers,
        json={
            "records": [
                {
                    "trace_id": "tr-agent-pushed-4",
                    "status": "ERROR",
                    "error": "Tool timeout",
                    "input": {"query": "Check order ORD-404"},
                    "output": {"error": "timeout"},
                }
            ]
        },
    )
    assert agent_push.status_code == 201, agent_push.text
    assert len(agent_push.json()["candidates"]) == 1

    # 6. Human edits candidate to anchor Authoritative Project Note (T2 RULE) + deterministic $aof_assertions.
    edited_resp = client.patch(
        f"/api/v1/candidates/{cand['id']}",
        headers=headers,
        json={
            "version_no": cand["version_no"],
            "case": {
                "case_key": cand["case_key"],
                "category": "observability_regression",
                "tags_json": cand["case_json"]["tags_json"],
                "is_critical": True,
                "requires_authoritative_verification": False,
                "input_json": cand["case_json"]["input_json"],
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [{"path": ["decision"], "op": "eq", "value": "REFUND_EXPIRED"}],
                    }
                },
                "expected_tools_json": [],
                "expected_contexts_json": None,
            },
            "oracle_note_ids": [note_doc["id"]],
            "human_adjudication_note": "Anchored to Refund 30-Day Rule.",
        },
    )
    assert edited_resp.status_code == 200, edited_resp.text
    edited = edited_resp.json()
    assert edited["approval_status"] == "DRAFT"
    assert edited["provenance_json"]["oracle"]["authority_kind"] == "APPROVED_PROJECT_NOTE"
    assert edited["provenance_json"]["test_design"]["recommended_evaluation_mode"] == "DETERMINISTIC_COMPONENT"

    # Machine token still blocked from approving even after Oracle is anchored.
    agent_approve = client.post(
        f"/api/v1/candidates/{edited['id']}/review",
        headers=agent_headers,
        json={
            "version_no": edited["version_no"],
            "expected_content_sha256": edited["content_sha256"],
            "decision": "APPROVED",
        },
    )
    assert agent_approve.status_code in (401, 403)

    # Human approves and publishes into an immutable DatasetVersion.
    human_approve = client.post(
        f"/api/v1/candidates/{edited['id']}/review",
        headers=headers,
        json={
            "version_no": edited["version_no"],
            "expected_content_sha256": edited["content_sha256"],
            "decision": "APPROVED",
            "reason": "Verified against Refund 30-Day Rule",
        },
    )
    assert human_approve.status_code == 200, human_approve.text
    assert human_approve.json()["approval_status"] == "APPROVED"

    pub_resp = client.post(
        f"/api/v1/datasets/{dataset_id}/publish-approved",
        headers=headers,
        json={"version_tag": "v1-flywheel", "candidate_ids": [edited["id"]]},
    )
    assert pub_resp.status_code == 201, pub_resp.text
    assert pub_resp.json()["case_count"] == 1
    assert pub_resp.json()["critical_case_count"] == 1

    # 7. SA-03: A later failure log with a NEW trace_id but identical normalized input_json
    #    still deduplicates against the already-anchored/published candidate.
    same_input_new_trace = client.post(
        f"/api/v1/datasets/{dataset_id}/candidates/import-failure-logs",
        headers=headers,
        json={
            "records": [
                {
                    "trace_id": "tr-brand-new-id-999",
                    "status": "ERROR",
                    "error": "Repeat regression",
                    "input": {"order_age_days": 45, "debug": f"token={vault_canary}"},
                    "output": {"decision": "APPROVED"},
                }
            ]
        },
    )
    assert same_input_new_trace.status_code == 201
    assert same_input_new_trace.json()["candidates"] == []
    assert same_input_new_trace.json()["rejected"][0]["reason"] == "DUPLICATE_CANDIDATE"

    # 8. SA-01 & SA-02: Editing a candidate from deterministic back to human-adjudicated semantic mode
    #    and clearing restricted note refs updates recommended_evaluation_mode and contributor_manifest cleanly.
    agent_cand = agent_push.json()["candidates"][0]
    first_edit = client.patch(
        f"/api/v1/candidates/{agent_cand['id']}",
        headers=headers,
        json={
            "version_no": agent_cand["version_no"],
            "case": {
                "case_key": agent_cand["case_key"],
                "category": "observability_regression",
                "tags_json": agent_cand["case_json"]["tags_json"],
                "is_critical": False,
                "requires_authoritative_verification": False,
                "input_json": agent_cand["case_json"]["input_json"],
                "expected_output_json": {"status": "NOT_FOUND"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            "oracle_note_ids": [note_doc["id"]],
        },
    ).json()
    assert first_edit["provenance_json"]["test_design"]["recommended_evaluation_mode"] == "DETERMINISTIC_COMPONENT"
    assert first_edit["provenance_json"]["governance"]["contributor_manifest"]["referenced_note_ids"] == [note_doc["id"]]

    second_edit_resp = client.patch(
        f"/api/v1/candidates/{agent_cand['id']}",
        headers=headers,
        json={
            "version_no": first_edit["version_no"],
            "case": {
                "case_key": agent_cand["case_key"],
                "category": "observability_regression",
                "tags_json": agent_cand["case_json"]["tags_json"],
                "is_critical": False,
                "requires_authoritative_verification": False,
                "input_json": agent_cand["case_json"]["input_json"],
                "expected_output_json": None,
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            "oracle_note_ids": [],
            "human_adjudication_note": "Must apologize clearly when order ORD-404 does not exist.",
        },
    )
    assert second_edit_resp.status_code == 200, second_edit_resp.text
    second_edit = second_edit_resp.json()
    assert second_edit["provenance_json"]["test_design"]["recommended_evaluation_mode"] == "SEMANTIC_OR_HUMAN"
    assert second_edit["provenance_json"]["governance"]["contributor_manifest"]["referenced_note_ids"] == []
    approve_sem = client.post(
        f"/api/v1/candidates/{second_edit['id']}/review",
        headers=headers,
        json={
            "version_no": second_edit["version_no"],
            "expected_content_sha256": second_edit["content_sha256"],
            "decision": "APPROVED",
        },
    )
    assert approve_sem.status_code == 200, approve_sem.text


def test_flywheel_limits_archived_guard_genai_conventions_and_cli_import(authenticated, tmp_path):
    import io
    import os
    from pathlib import Path
    import sys
    import uuid

    sdk_root = str(Path(__file__).resolve().parents[2] / "sdk" / "python")
    if sdk_root not in sys.path:
        sys.path.insert(0, sdk_root)
    from aof_eval_sdk.cli import main as aof_cli_main
    from app.desktop_ipc import DesktopIPCServer

    app, client, headers = authenticated

    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "cli-flywheel", "name": "CLI Flywheel"},
    ).json()
    ds_doc = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": proj["id"],
            "name": "otlp-failures",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()

    # 1. > 4 MiB payload rejected with 413 TOO_LARGE.
    oversized = "x" * (4 * 1024 * 1024 + 32)
    r_big = client.post(
        f"/api/v1/datasets/{ds_doc['id']}/candidates/parse-failure-logs",
        headers=headers,
        content=json.dumps({"payload": oversized}).encode("utf-8"),
    )
    assert r_big.status_code in (413, 422)

    # 2. > 2,000 JSONL lines rejected with 422.
    many_lines = "\n".join(json.dumps({"id": f"r-{i}", "status": "ERROR", "input": "x"}) for i in range(2005))
    r_many = client.post(
        f"/api/v1/datasets/{ds_doc['id']}/candidates/parse-failure-logs",
        headers=headers,
        json={"payload": many_lines},
    )
    assert r_many.status_code == 422

    # 3. Viewer token forbidden (403) from staging candidates.
    viewer_tok = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "viewer-tok", "role": "viewer"},
    ).json()["token"]
    r_viewer = client.post(
        f"/api/v1/datasets/{ds_doc['id']}/candidates/import-failure-logs",
        headers={"Authorization": f"Bearer {viewer_tok}", "X-Workspace-Id": headers["X-Workspace-Id"]},
        json={"records": [{"id": "v1", "status": "ERROR", "input": "hi"}]},
    )
    assert r_viewer.status_code == 403

    # 4. CLI `aof import-failures` (--dry-run and live push) over zero-port IPC with OTel GenAI + indexed OpenInference.
    op_tok = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "cli-flywheel-op", "role": "operator"},
    ).json()["token"]

    otlp_file = tmp_path / "genai_failures.json"
    otlp_file.write_text(
        json.dumps(
            {
                "resourceSpans": [
                    {
                        "scopeSpans": [
                            {
                                "spans": [
                                    {
                                        "traceId": "genai-trace-9901",
                                        "spanId": "sp-root-1",
                                        "name": "ChatCompletion",
                                        "status": {"code": "STATUS_CODE_ERROR", "message": "RateLimit"},
                                        "attributes": {
                                            "llm.input_messages.0.message.role": "user",
                                            "llm.input_messages.0.message.content": "Book flight to Tokyo",
                                            "llm.output_messages.0.message.tool_calls.0.tool_call.function.name": "search_flights",
                                            "llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments": "{\"to\":\"TYO\"}",
                                            "gen_ai.completion": "Partial failure",
                                        },
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    for dry_flag in (True, False):
        pipe_path = (
            f"\\\\.\\pipe\\aof-fly-{uuid.uuid4().hex[:10]}"
            if os.name == "nt"
            else str(tmp_path / f"aof-fly-{dry_flag}.sock")
        )
        ipc = DesktopIPCServer(app, pipe_path)
        ipc.start()
        try:
            out_s, err_s = io.StringIO(), io.StringIO()
            cli_argv = [
                "import-failures",
                str(otlp_file),
                "--project",
                "cli-flywheel",
                "--dataset",
                "otlp-failures",
                "--pipe",
                pipe_path,
                "--token",
                op_tok,
                "--workspace-id",
                headers["X-Workspace-Id"],
            ]
            if dry_flag:
                cli_argv.append("--dry-run")
            rc = aof_cli_main(cli_argv, stdout=out_s, stderr=err_s)
            assert rc == 0, err_s.getvalue()
            assert "genai-trace-9901" in out_s.getvalue() or "fl-genai-trace-9901" in out_s.getvalue()
        finally:
            ipc.stop()

    cands_list = client.get(
        f"/api/v1/datasets/{ds_doc['id']}/candidates", headers=headers
    ).json()
    assert len(cands_list) == 1
    assert cands_list[0]["case_key"] == "fl-genai-trace-9901"
    assert cands_list[0]["case_json"]["expected_output_json"] is None
    assert cands_list[0]["provenance_json"]["historical_evidence"]["observed_tools"][0]["name"] == "search_flights"

    # 5. Archiving the project blocks any further failure log candidate staging (409).
    arch = client.patch(
        f"/api/v1/projects/{proj['id']}",
        headers=headers,
        json={"version_no": proj["version_no"], "status": "ARCHIVED"},
    )
    assert arch.status_code == 200
    r_arch = client.post(
        f"/api/v1/datasets/{ds_doc['id']}/candidates/import-failure-logs",
        headers=headers,
        json={"records": [{"id": "after-arch", "status": "ERROR", "input": "blocked"}]},
    )
    assert r_arch.status_code == 409


