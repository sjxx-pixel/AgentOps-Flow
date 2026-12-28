"""Verification of P11-B SutContract (IO_CONTRACT), NATIVE_TEMPLATE, NATIVE_LLM, and review provenance."""

from __future__ import annotations

import json
from pathlib import Path
import socket

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.adapters.llm import INPUT_BYTES, ModelConfig, ModelProviders
from app.adapters.protocols import (
    CandidateGenerationOutput,
    CandidateGenerationRequest,
    DiagnosticInput,
    EgressPolicy,
)
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.evaluations import assertions as aof_assertions
from app.domains.evaluations import candidates as cands_dom
from app.domains.evaluations import playbooks as pbs_dom
from app.main import create_app
from app.models import User
from app.schemas.projects import SutContract, extract_sut_contract_draft

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def env(tmp_path):
    cp_base = tmp_path / "cp_kb"
    cp_base.mkdir()
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'sut_contract.db'}",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_subject="admin",
        bootstrap_admin_password="TestPassword123!",
        enable_background_reconciler=False,
        local_knowledge_roots=(cp_base,),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        ws_id = app.state.bootstrap_workspace_id
        cp_ws = cp_base / ws_id
        cp_ws.mkdir(parents=True, exist_ok=True)
        tok = client.post(
            "/api/v1/auth/login",
            json={"subject": "admin", "password": "TestPassword123!"},
            headers={"X-Workspace-Id": ws_id},
        ).json()["access_token"]
        yield client, app, {"Authorization": f"Bearer {tok}", "X-Workspace-Id": ws_id}, ws_id, cp_ws


def _project(client, headers, slug: str):
    return client.post("/api/v1/projects", json={"slug": slug, "name": slug}, headers=headers).json()


def _dataset(client, headers, project_id: str, name: str, allow_ext: bool = False):
    return client.post(
        "/api/v1/datasets",
        json={"project_id": project_id, "name": name, "sensitivity_level": "PUBLIC" if allow_ext else "INTERNAL", "allow_external_llm": allow_ext},
        headers=headers,
    ).json()


def _approve_note(client, headers, project_id: str, *, kind: str, title: str, body: dict, allow_ext: bool = False):
    note = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        json={"kind": kind, "title": title, "body_json": body, "allow_external_llm": allow_ext},
        headers=headers,
    ).json()
    rev = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{note['id']}/review",
        json={"version_no": note["version_no"], "expected_content_sha256": note["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    )
    assert rev.status_code == 200, rev.text
    return rev.json()


def _seed_kb(client, headers, cp_ws: Path, project_id: str, name: str, tier: str, files: dict[str, str]):
    sub = cp_ws / name
    sub.mkdir(parents=True, exist_ok=True)
    for fname, text in files.items():
        (sub / fname).write_text(text, encoding="utf-8")
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": project_id, "name": name, "connector_kind": "LOCAL_FILE", "authority_tier": tier,
            "sensitivity_level": "PUBLIC", "allow_external_llm": True,
            "config_json": {"file_boundary_kind": "CONTROL_PLANE_ROOT", "root_name": cp_ws.parent.name, "relative_path": name},
        },
        headers=headers,
    ).json()
    snap = client.post(f"/api/v1/knowledge/sources/{src['id']}/snapshots", json={}, headers=headers).json()
    return snap, client.get(f"/api/v1/knowledge/snapshots/{snap['id']}", headers=headers).json()["items"]


def test_io_contract_strict_validation_role_projection_and_openapi_draft(env):
    client, _app, headers, _ws_id, _cp_ws = env
    proj = _project(client, headers, "contract-val")

    for bad_body in (
        {"endpoint_path": "/ask", "question_path": "question", "answer_path": "answer", "extra_field": 1},
        {"endpoint_path": "/ask", "question_path": "question", "answer_path": "answer", "fixed_fields": {"user": "${USER_ENV}"}},
        {"endpoint_path": "/ask", "question_path": "question", "answer_path": "answer", "fixed_fields": {"user": "%USERNAME%"}},
        {"endpoint_path": "/ask", "question_path": "question", "answer_path": "answer", "fixed_fields": {"url": "https://user:pass@host.internal/api"}},
        {"endpoint_path": "/ask", "question_path": "question", "answer_path": "answer", "fixed_fields": {"api_key": "abc"}},
        {"endpoint_path": "/ask", "question_path": "req.0.ask", "answer_path": "answer", "fixed_fields": {"req": {}}},
        {"endpoint_path": "/ask", "question_path": "req.99.ask", "answer_path": "answer"},
        {"endpoint_path": "/ask", "question_path": "question", "answer_path": "answer", "decision_path": {"path": "ok", "accept_value": True, "reject_value": True}},
    ):
        resp = client.post(
            f"/api/v1/projects/{proj['id']}/context-notes",
            json={"kind": "IO_CONTRACT", "title": "Bad", "body_json": bad_body},
            headers=headers,
        )
        assert resp.status_code == 422

    note = _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="Chat IO",
        body={
            "endpoint_path": "/chat", "question_path": "query", "fixed_fields": {"user_id": "bob"},
            "answer_path": "answer", "sources_path": "retrieved_contexts",
            "refusal_signal": {"path": "safety_passed", "value": False}, "tool_calls_path": "tool_calls",
        },
    )
    ctx_td = client.get(f"/api/v1/projects/{proj['id']}/context?role=test_design", headers=headers).json()
    assert any(n["note_id"] == note["id"] and n["kind"] == "IO_CONTRACT" for n in ctx_td["projection"]["approved_notes"])
    ctx_diag = client.get(f"/api/v1/projects/{proj['id']}/context?role=diagnostics", headers=headers).json()
    assert not any(n["kind"] == "IO_CONTRACT" for n in ctx_diag["projection"]["approved_notes"])

    openapi_doc = json.dumps({
        "openapi": "3.1.0",
        "paths": {"/chat": {"post": {
            "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/In"}}}},
            "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Out"}}}}},
        }}},
        "components": {"schemas": {
            "In": {"type": "object", "required": ["query", "user_id"], "properties": {"query": {"type": "string"}, "user_id": {"type": "string"}}},
            "Out": {"type": "object", "properties": {"answer": {"type": "string"}, "tool_calls": {"type": "array"}, "safety_passed": {"type": "boolean"}}},
        }},
    })
    draft_res = extract_sut_contract_draft(openapi_doc)
    parsed = SutContract.model_validate(draft_res["contract_draft"])
    assert draft_res["needs_human_review"] is True and parsed.endpoint_path == "/chat"
    assert parsed.question_path == "query" and parsed.fixed_fields == {"user_id": "test_user_id"}
    assert parsed.tool_calls_path == "tool_calls" and parsed.refusal_signal is not None


def test_alembic_0015_io_contract_upgrade_downgrade_roundtrip(tmp_path):
    db_path = tmp_path / "mig0015.db"
    cfg = Config(str(ROOT / "backend" / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    insert_sql = sa.text(
        "INSERT INTO project_context_notes (id, created_at, workspace_id, version_no, project_id, kind, title, "
        "body_json, source_refs_json, sensitivity_level, allow_external_llm, content_sha256, review_status) "
        "VALUES (:id, '2026-12-18 00:00:00', 'w1', 1, 'p1', 'IO_CONTRACT', 't', '{}', '[]', 'INTERNAL', 0, :sha, 'DRAFT')"
    )

    def _try_insert(nid: str, *, delete_after: bool = False) -> None:
        eng = sa.create_engine(f"sqlite:///{db_path}")
        try:
            with eng.begin() as conn:
                conn.execute(sa.text("PRAGMA foreign_keys=OFF"))
                conn.execute(insert_sql, {"id": nid, "sha": "a" * 64})
                if delete_after:
                    conn.execute(sa.text("DELETE FROM project_context_notes WHERE id = :id"), {"id": nid})
        finally:
            eng.dispose()

    command.upgrade(cfg, "head")
    _try_insert("n1", delete_after=True)
    command.downgrade(cfg, "0014")
    with pytest.raises(sa.exc.IntegrityError):
        _try_insert("n2")
    command.upgrade(cfg, "head")
    _try_insert("n3")


def test_native_template_contract_gate_unsupported_probes_and_abstention_rule(env):
    client, _app, headers, _ws_id, _cp_ws = env
    proj = _project(client, headers, "tmpl-gate")
    ds = _dataset(client, headers, proj["id"], "tmpl-ds")

    missing = client.post(f"/api/v1/datasets/{ds['id']}/generate-candidates", json={"producer": "NATIVE_TEMPLATE"}, headers=headers)
    assert missing.status_code == 422 and missing.json()["error"]["code"] == "IO_CONTRACT_REQUIRED"

    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="Minimal IO",
        body={"endpoint_path": "/ask", "question_path": "question", "fixed_fields": {}, "answer_path": "answer", "abstain_signal": {"path": "abstained", "value": True}},
    )
    gen_empty = client.post(f"/api/v1/datasets/{ds['id']}/generate-candidates", json={"producer": "NATIVE_TEMPLATE"}, headers=headers)
    assert gen_empty.status_code == 201 and gen_empty.json()["candidates"] == []
    statuses = {p["probe_id"]: p["status"] for p in gen_empty.json()["generation_run"]["probe_applicability_json"]}
    for pid in ("boundary_values", "state_transitions", "tool_contract", "instruction_conflict", "knowledge_grounding", "end_to_end_completion"):
        assert statuses[pid] == "UNSUPPORTED"
    assert statuses["negative_and_recovery"] == "NOT_APPLICABLE"

    _approve_note(client, headers, proj["id"], kind="RULE", title="Scope", body={"out_of_scope_topics": ["What is the weather on Mars?"]})
    gen_ok = client.post(f"/api/v1/datasets/{ds['id']}/generate-candidates", json={"producer": "NATIVE_TEMPLATE"}, headers=headers)
    assert gen_ok.status_code == 201
    cands = gen_ok.json()["candidates"]
    assert len(cands) == 1 and cands[0]["case_json"]["input_json"] == {"question": "What is the weather on Mars?"}
    assert cands[0]["provenance_json"]["oracle"]["authority_kind"] == "APPROVED_PROJECT_NOTE"


def test_native_llm_prompt_contract_examples_t5_exclusion_and_exploratory_downgrade(env, monkeypatch):
    client, app, headers, ws_id, cp_ws = env
    proj = _project(client, headers, "llm-t5-guard")
    ds = _dataset(client, headers, proj["id"], "llm-ds", allow_ext=True)
    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="Ask IO", allow_ext=True,
        body={"endpoint_path": "/ask", "question_path": "question", "fixed_fields": {}, "answer_path": "answer", "sources_path": "sources", "abstain_signal": {"path": "abstained", "value": True}},
    )
    t1_snap, t1_items = _seed_kb(client, headers, cp_ws, proj["id"], "t1-kb", "T1", {"kb.md": "Lamp A is blue."})
    t4_snap, t4_items = _seed_kb(client, headers, cp_ws, proj["id"], "t4-kb", "T4", {"kb.md": "Lamp A is red."})
    t5_snap, _ = _seed_kb(client, headers, cp_ws, proj["id"], "t5-sut", "T5", {"main.py": "SECRET_SUT_CODE_MARKER", "README.md": "SECRET_README_MARKER"})
    io_note = next(
        n for n in client.get(f"/api/v1/projects/{proj['id']}/context?role=test_design", headers=headers).json()["projection"]["approved_notes"]
        if n["kind"] == "IO_CONTRACT"
    )

    captured_prompt_bodies: list[str] = []
    monkeypatch.setattr("app.adapters.llm.validate_outbound_url", lambda u, **_kw: u)
    monkeypatch.setattr("app.adapters.llm.resolve_endpoint", lambda _u, **_kw: "93.184.216.34")
    http_adapter = ModelProviders(
        transport=httpx.MockTransport(lambda req: (captured_prompt_bodies.append(req.content.decode("utf-8")) or httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"drafts":[]}'}}]})))
    ).configured(ModelConfig("https://api.openai.com/v1", "stub-model", None, None, protocol="openai_compatible"), Redactor([]))

    class _StubLLM:
        def generate(self, ctx, req: CandidateGenerationRequest, policy: EgressPolicy):
            http_adapter.generate(ctx, req, policy)
            return CandidateGenerationOutput(
                drafts=(
                    {
                        "case_key": "llm-grounded", "category": "knowledge_grounding", "tags_json": ["family:lamp-a"],
                        "is_critical": True, "requires_authoritative_verification": True, "probe_id": "knowledge_grounding",
                        "rule_statement": "Lamp A color is blue.", "design_rationale": "Authoritative fact check.",
                        "input_json": {"question": "What color is Lamp A?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["answer"], "value": "blue"}]}},
                        "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_items[0]["id"], "quote": "Lamp A is blue."}],
                    },
                    {
                        "case_key": "llm-no-quote", "category": "knowledge_grounding", "tags_json": ["family:expl"],
                        "is_critical": True, "requires_authoritative_verification": True, "probe_id": "knowledge_grounding",
                        "rule_statement": "Exploratory phrasing.", "design_rationale": "Check without T1 span.",
                        "input_json": {"question": "What color is Lamp B?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": True}]}},
                        "oracle_refs": [],
                        "oracle_note_refs": [{"note_id": io_note["note_id"], "kind": "IO_CONTRACT"}],
                    },
                    {
                        "case_key": "llm-t4-after-unknown", "category": "knowledge_grounding", "tags_json": ["family:t4"],
                        "is_critical": True, "probe_id": "knowledge_grounding",
                        "rule_statement": "T4 ref after unknown ref.", "design_rationale": "Must still reject regardless of ref order.",
                        "input_json": {"question": "What color is Lamp A?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["answer"], "value": "red"}]}},
                        "oracle_refs": [
                            {"snapshot_id": "missing-snap", "item_id": "missing-item", "quote": "x"},
                            {"snapshot_id": t4_snap["id"], "item_id": t4_items[0]["id"], "quote": "Lamp A is red."},
                        ],
                    },
                    {
                        "case_key": "llm-invented-probe", "category": "knowledge_grounding", "tags_json": ["family:badp"],
                        "is_critical": False, "probe_id": "nonexistent_probe",
                        "rule_statement": "Bad probe.", "design_rationale": "Must reject invented probe_id.",
                        "input_json": {"question": "Probe?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": True}]}},
                        "oracle_refs": [],
                    },
                    {
                        "case_key": "llm-bad-path", "category": "knowledge_grounding", "tags_json": ["family:bad"],
                        "is_critical": False, "probe_id": "knowledge_grounding",
                        "rule_statement": "Undeclared field.", "design_rationale": "Should reject.",
                        "input_json": {"question": "Test?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["accepted"], "value": True}]}},
                        "oracle_refs": [],
                    },
                ),
                prompt_sha256="a" * 64, model_name="stub-model", protocol="openai_compatible",
            )

    pctx = client.get(f"/api/v1/projects/{proj['id']}/context?role=test_design", headers=headers).json()
    assert not any(s["authority_tier"] == "T5" for s in pctx["projection"]["knowledge_snapshots"])

    with Session(app.state.engine) as db:
        admin = db.scalars(sa.select(User).where(User.workspace_id == ws_id)).first()
        assert admin is not None
        ctx = AccessContext(Principal(admin.id, ws_id), ws_id, "admin", "corr-llm")
        injected = {**pctx["projection"], "source_code": "SECRET_CODE", "readme": "SECRET_README", "system_prompt": "SECRET_PROMPT", "behavior_config": {"profile": "overfitted"}}
        run_v, cands, rejected = cands_dom.generate_candidates(
            db, ctx, ds["id"],
            cands_dom.GenerateCandidatesRequest(producer="NATIVE_LLM", knowledge_snapshot_ids=[t1_snap["id"], t4_snap["id"], t5_snap["id"]], runtime_knowledge_snapshot_id=t5_snap["id"], max_candidates=6),
            context_projection=injected, context_sha256=pctx["provenance"]["digest_sha256"],
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"}, llm_generator=_StubLLM(),
        )

    prompt_blob = captured_prompt_bodies[0]
    assert all(k in prompt_blob for k in ("io_contract", "playbook_examples", "probe_strategies", "defect_strategy"))
    assert all(m not in prompt_blob for m in ("SECRET_SUT_CODE_MARKER", "SECRET_README_MARKER", "SECRET_CODE", "SECRET_README", "SECRET_PROMPT", "behavior_config"))

    by_key = {c.case_key: c for c in cands}
    assert set(by_key.keys()) == {"llm-grounded", "llm-no-quote"}
    expl = by_key["llm-no-quote"]
    assert expl.provenance_json["oracle"]["authority_kind"] == "EXPLORATORY"
    assert expl.case_json["requires_authoritative_verification"] is False and expl.case_json["is_critical"] is False
    assert expl.provenance_json["knowledge"]["snapshots"] == []
    rej_map = {r.case_key: r.reason for r in rejected}
    assert rej_map["llm-bad-path"] == "CONTRACT_UNDECLARED_ASSERTION_PATH:accepted"
    assert rej_map["llm-t4-after-unknown"] == "NON_AUTHORITATIVE_ORACLE_TIER:T4"
    assert rej_map["llm-invented-probe"] == "INVALID_PROBE_ID"
    assert len(run_v.rejected_drafts) == 3

    grounded = by_key["llm-grounded"]
    unconf = client.post(
        f"/api/v1/candidates/{grounded.id}/review",
        json={"version_no": grounded.version_no, "expected_content_sha256": grounded.content_sha256, "decision": "APPROVED"},
        headers=headers,
    )
    assert unconf.status_code == 422 and unconf.json()["error"]["code"] == "ORACLE_SUPPORT_CONFIRMATION_REQUIRED"
    conf = client.post(
        f"/api/v1/candidates/{grounded.id}/review",
        json={"version_no": grounded.version_no, "expected_content_sha256": grounded.content_sha256, "decision": "APPROVED", "confirm_oracle_support": True},
        headers=headers,
    )
    assert conf.status_code == 200 and conf.json()["provenance_json"]["oracle"]["support_confirmed_by"]
    assert client.post(f"/api/v1/datasets/{ds['id']}/publish-approved", json={"version_tag": "v1-ok", "candidate_ids": [grounded.id]}, headers=headers).status_code == 201


def test_stage_from_diagnostic_reports_rejected_duplicates_and_invalid(env):
    client, app, headers, ws_id, _cp_ws = env
    proj = _project(client, headers, "stage-rej")
    ds = _dataset(client, headers, proj["id"], "stage-ds")
    with Session(app.state.engine) as db:
        admin = db.scalars(sa.select(User).where(User.workspace_id == ws_id)).first()
        assert admin is not None
        ctx = AccessContext(Principal(admin.id, ws_id), ws_id, "admin", "corr-stage")
        valid_case = {
            "case_key": "diag-1", "category": "regression", "tags_json": [], "is_critical": True,
            "input_json": {"question": "A?"}, "expected_output_json": {"answer": "B"},
            "expected_tools_json": None, "expected_contexts_json": None,
        }
        res = cands_dom.stage_from_diagnostic_cases(
            db, ctx, ds["id"], diagnostic_report_id="diag-rpt-1", diagnostic_project_id=proj["id"],
            suggested_cases=[
                valid_case, {**valid_case, "case_key": "diag-1-dup"},
                {"case_key": "diag-empty", "category": "regression", "tags_json": [], "is_critical": False, "input_json": {"question": "X"}, "expected_output_json": None, "expected_tools_json": None, "expected_contexts_json": None},
            ],
        )
    assert len(res.candidates) == 1 and res.candidates[0].provenance_json["test_design"]["rule_statement"]
    assert {r.case_key: r.reason for r in res.rejected} == {"diag-1-dup": "DUPLICATE_CANDIDATE", "diag-empty": "EMPTY_EXPECTATION"}


def test_sut_contract_array_path_preserves_explicit_null_vs_unset():
    with pytest.raises(ValueError, match="collides with fixed_fields"):
        SutContract.model_validate(
            {
                "endpoint_path": "/ask",
                "question_path": "req.0",
                "fixed_fields": {"req": [None]},
                "answer_path": "answer",
            }
        )

    contract_after_null = SutContract.model_validate(
        {
            "endpoint_path": "/ask",
            "question_path": "req.1",
            "fixed_fields": {"req": [None]},
            "answer_path": "answer",
        }
    )
    assert contract_after_null.build_input("hello") == {"req": [None, "hello"]}

    contract_empty_list = SutContract.model_validate(
        {
            "endpoint_path": "/ask",
            "question_path": "req.0",
            "fixed_fields": {"req": []},
            "answer_path": "answer",
        }
    )
    assert contract_empty_list.build_input("hello") == {"req": ["hello"]}


def test_candidate_prompt_budget_trims_optional_context_without_json_truncation(monkeypatch):
    captured: list[dict] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": '{"drafts":[]}'}}]},
        )

    monkeypatch.setattr("app.adapters.llm.validate_outbound_url", lambda u, **_kw: u)
    monkeypatch.setattr("app.adapters.llm.resolve_endpoint", lambda _u, **_kw: "93.184.216.34")
    adapter = ModelProviders(transport=httpx.MockTransport(_handler)).configured(
        ModelConfig("https://api.openai.com/v1", "stub-model", None, None, protocol="openai_compatible"),
        Redactor([]),
    )
    ctx = AccessContext(Principal("u1", "w1"), "w1", "admin", "corr-budget")
    io_contract = {
        "endpoint_path": "/ask",
        "question_path": "question",
        "fixed_fields": {},
        "answer_path": "answer",
    }
    auth_item = {
        "snapshot_id": "snap-1",
        "authority_tier": "T1",
        "item_id": "item-1",
        "external_id": "kb.md",
        "title": "KB",
        "content_text": "A灯是蓝色。",
    }
    small_note = {"note_id": "n-small", "kind": "RULE", "title": "Small", "body_json": {"rule": "cite"}}
    huge_note = {"note_id": "n-huge", "kind": "LESSON", "title": "Huge", "body_json": {"text": "中" * 6000}}

    req = CandidateGenerationRequest(
        playbook_id="core-agent-eval",
        playbook_version="1.0.0",
        playbook_sha256="a" * 64,
        playbook_instructions="中文方法说明" * 100,
        selected_probes=("knowledge_grounding",),
        probe_strategies=({"probe_id": "knowledge_grounding", "defect_strategy": "verify facts"},),
        project_context={
            "identity": {"slug": "demo"},
            "approved_notes": [huge_note, small_note],
        },
        authoritative_items=(auth_item,),
        runtime_items=(),
        historical_failures=(),
        max_candidates=4,
        focus_notes="Check lamp color",
        io_contract=io_contract,
    )
    adapter.generate(ctx, req, EgressPolicy("model", True))

    assert len(captured) == 1
    messages = captured[0]["messages"]
    system_msg = messages[0]["content"]
    user_msg = messages[1]["content"]
    total_utf8 = len(system_msg.encode("utf-8")) + len(user_msg.encode("utf-8"))
    assert total_utf8 <= INPUT_BYTES

    assert user_msg.startswith("<untrusted_evidence>\n") and user_msg.endswith("\n</untrusted_evidence>")
    inner = user_msg[len("<untrusted_evidence>\n") : -len("\n</untrusted_evidence>")]
    parsed = json.loads(inner)
    assert parsed["io_contract"] == io_contract
    assert parsed["selected_probes"] == ["knowledge_grounding"]
    assert parsed["authoritative_items"] == [auth_item]
    note_ids = [n["note_id"] for n in parsed["project_context"].get("approved_notes", [])]
    assert "n-huge" not in note_ids
    assert "n-small" in note_ids

    # Mandatory payload exceeding UTF-8 byte budget must fail explicitly (no silent truncation).
    oversized_mandatory = CandidateGenerationRequest(
        playbook_id="core-agent-eval",
        playbook_version="1.0.0",
        playbook_sha256="a" * 64,
        playbook_instructions="Use assertions.",
        selected_probes=("knowledge_grounding",),
        project_context={},
        authoritative_items=(),
        runtime_items=(),
        historical_failures=(),
        focus_notes="x" * (INPUT_BYTES + 100),
        io_contract=io_contract,
    )
    with pytest.raises(ServiceError) as exc_info:
        adapter.generate(ctx, oversized_mandatory, EgressPolicy("model", True))
    assert exc_info.value.status == 422
    assert exc_info.value.code == "PROMPT_BUDGET_EXCEEDED"

    # Non-empty authoritative evidence that cannot fit even 1 item must fail explicitly.
    oversized_evidence = CandidateGenerationRequest(
        playbook_id="core-agent-eval",
        playbook_version="1.0.0",
        playbook_sha256="a" * 64,
        playbook_instructions="Use assertions.",
        selected_probes=("knowledge_grounding",),
        project_context={},
        authoritative_items=({"item_id": "big", "content_text": "y" * INPUT_BYTES},),
        runtime_items=(),
        historical_failures=(),
        io_contract=io_contract,
    )
    with pytest.raises(ServiceError) as exc_ev:
        adapter.generate(ctx, oversized_evidence, EgressPolicy("model", True))
    assert exc_ev.value.status == 422
    assert exc_ev.value.code == "PROMPT_BUDGET_EXCEEDED"


def test_assertion_grammar_prompt_contract_examples_validate_against_production_parser():
    contract = aof_assertions.assertion_grammar_prompt_contract()
    assert set(contract["operators"].keys()) == set(aof_assertions.ALLOWED_OPS)
    assert contract["operators"]["type"]["exact_keys"] == ["op", "path", "type"]
    assert contract["operators"]["set_eq"]["exact_keys"] == ["op", "path", "values"]
    assert contract["operators"]["in"]["exact_keys"] == ["op", "path", "values"]
    assert {"empty_array", "missing_field", "explicit_null"}.issubset(
        set(contract["distinctions"].keys())
    )
    examples = contract["examples"]
    assert len(examples) >= 3
    seen_ops: set[str] = set()
    for example in examples:
        normalized = aof_assertions.validate_assertion_envelope(example)
        assert not aof_assertions.is_tautological_assertion(normalized)
        for pred in normalized[aof_assertions.ASSERTION_ENVELOPE_KEY]["all"]:
            seen_ops.add(pred["op"])
    assert seen_ops == set(aof_assertions.ALLOWED_OPS)


def test_thinking_mode_is_opt_in_and_provider_isolated_and_shared_assertion_contract(monkeypatch):
    sent_bodies: list[tuple[str, dict]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sent_bodies.append((str(req.url), body))
        if req.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"stop_reason": "end_turn", "content": [{"type": "text", "text": '{"drafts":[]}'}]},
            )
        if req.url.path.endswith(":generateContent"):
            return httpx.Response(
                200,
                json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"drafts":[]}'}]}}]},
            )
        content = (
            '{"hypotheses":[],"root_cause_category":null,"confidence":null,"recommended_fixes":[],"suggested_cases":[]}'
            if "advisory failure diagnosis" in body["messages"][0]["content"]
            else '{"drafts":[]}'
        )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]},
        )

    monkeypatch.setattr("app.adapters.llm.validate_outbound_url", lambda u, **_kw: u)
    monkeypatch.setattr("app.adapters.llm.resolve_endpoint", lambda _u, **_kw: "93.184.216.34")
    providers = ModelProviders(transport=httpx.MockTransport(_handler), diagnose_max_tokens=8192)
    ctx = AccessContext(Principal("u1", "w1"), "w1", "admin", "corr-think")
    grammar = aof_assertions.assertion_grammar_prompt_contract()

    oa_adapter = providers.configured(
        ModelConfig("https://api.deepseek.com", "deepseek-flash", None, None, protocol="openai_compatible"),
        Redactor([]),
    )
    req_disabled = CandidateGenerationRequest(
        playbook_id=None,
        playbook_version=None,
        playbook_sha256=None,
        playbook_instructions="",
        selected_probes=(),
        project_context={},
        authoritative_items=(),
        runtime_items=(),
        historical_failures=(),
        max_candidates=4,
        assertion_grammar_spec=grammar,
        thinking_mode="disabled",
    )
    oa_adapter.generate(ctx, req_disabled, EgressPolicy("model", True))
    req_default = CandidateGenerationRequest(
        playbook_id=None,
        playbook_version=None,
        playbook_sha256=None,
        playbook_instructions="",
        selected_probes=(),
        project_context={},
        authoritative_items=(),
        runtime_items=(),
        historical_failures=(),
        max_candidates=4,
        assertion_grammar_spec=grammar,
    )
    oa_adapter.generate(ctx, req_default, EgressPolicy("model", True))
    oa_adapter.diagnose(ctx, DiagnosticInput({"status": "FAIL"}, ()), EgressPolicy("model", True))

    anth_adapter = providers.configured(
        ModelConfig("https://api.anthropic.com", "claude-test", None, None, protocol="anthropic_messages"),
        Redactor([]),
    )
    anth_adapter.generate(ctx, req_disabled, EgressPolicy("model", True))
    gem_adapter = providers.configured(
        ModelConfig("https://generativelanguage.googleapis.com", "gemini-test", None, None, protocol="gemini_generate_content"),
        Redactor([]),
    )
    gem_adapter.generate(ctx, req_disabled, EgressPolicy("model", True))

    assert sent_bodies[0][1]["thinking"] == {"type": "disabled"}
    assert sent_bodies[0][1]["max_tokens"] == 8192
    assert sent_bodies[0][1]["response_format"] == {"type": "json_object"}
    assert "top_p" not in sent_bodies[0][1]
    assert "assertion_grammar" in sent_bodies[0][1]["messages"][1]["content"]
    assert "thinking" not in sent_bodies[1][1]
    assert "thinking" not in sent_bodies[2][1]
    assert sent_bodies[3][1]["thinking"] == {"type": "disabled"}
    assert sent_bodies[4][1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    # Verify profile-level thinking_mode (enabled / disabled / default) across vendors & protocols
    profile_sent: list[dict] = []

    def _profile_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        profile_sent.append(body)
        if req.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={
                    "stop_reason": "end_turn",
                    "content": [
                        {
                            "type": "text",
                            "text": '{"hypotheses":[],"root_cause_category":null,"confidence":null,"recommended_fixes":[],"suggested_cases":[]}',
                        }
                    ],
                },
            )
        if req.url.path.endswith(":generateContent"):
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "parts": [
                                    {
                                        "text": '{"hypotheses":[],"root_cause_category":null,"confidence":null,"recommended_fixes":[],"suggested_cases":[]}'
                                    }
                                ]
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"hypotheses":[],"root_cause_category":null,"confidence":null,"recommended_fixes":[],"suggested_cases":[]}'
                        },
                    }
                ]
            },
        )

    p2 = ModelProviders(transport=httpx.MockTransport(_profile_handler), diagnose_max_tokens=4096)
    diag_in = DiagnosticInput({"status": "FAIL"}, ())
    egress = EgressPolicy("model", True)

    p2.configured(
        ModelConfig("https://api.deepseek.com", "deepseek-flash", None, None, protocol="openai_compatible", vendor="deepseek", thinking_mode="enabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["thinking"] == {"type": "enabled"}

    p2.configured(
        ModelConfig("https://api.deepseek.com/anthropic", "deepseek-flash", None, None, protocol="anthropic_messages", vendor="deepseek", thinking_mode="enabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["thinking"] == {"type": "enabled"}

    p2.configured(
        ModelConfig("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3-max", None, None, protocol="openai_compatible", vendor="qwen", thinking_mode="enabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["enable_thinking"] is True

    p2.configured(
        ModelConfig("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3-max", None, None, protocol="openai_compatible", vendor="qwen", thinking_mode="disabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["enable_thinking"] is False

    p2.configured(
        ModelConfig("https://api.openai.com/v1", "gpt-5", None, None, protocol="openai_compatible", vendor="openai", thinking_mode="enabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["reasoning_effort"] == "medium"

    p2.configured(
        ModelConfig("https://api.openai.com/v1", "gpt-5", None, None, protocol="openai_compatible", vendor="openai", thinking_mode="disabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["reasoning_effort"] == "none"

    p2.configured(
        ModelConfig("https://api.anthropic.com", "claude-sonnet-4-5", None, None, protocol="anthropic_messages", vendor="anthropic", thinking_mode="enabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["thinking"] == {"type": "enabled", "budget_tokens": 2048}

    p2.configured(
        ModelConfig("https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-pro", None, None, protocol="gemini_generate_content", vendor="gemini", thinking_mode="enabled"),
        Redactor([]),
    ).diagnose(ctx, diag_in, egress)
    assert profile_sent[-1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": -1}


def test_playbook_101_examples_and_prompt_examples_validate_envelope_and_contract_paths():
    assert cands_dom.GenerateCandidatesRequest().playbook_version == "1.0.1"
    pb_old = pbs_dom.load_playbook("core-agent-eval", "1.0.0")
    pb_new = pbs_dom.load_playbook("core-agent-eval", "1.0.1")
    assert pb_old.version == "1.0.0" and pb_new.version == "1.0.1"
    raw_examples = json.dumps(pb_new.examples_json)
    assert "abstained" not in raw_examples
    assert pb_new.examples_json.get("placeholder_instruction")

    placeholder_map = {
        "<contract.status_path>": "state",
        "<contract.answer_path>": "answer",
        "<contract.sources_path>": "sources",
        "<contract.state_path>": "state",
        "<contract.score_path>": "decision",
        "<contract.error_path>": "refused",
        "<contract.optional_path>": "abstained",
        "<contract.decision_path>": "decision",
        "<contract.numeric_path>": "state",
    }
    sample_contract = SutContract.model_validate(
        {
            "endpoint_path": "/chat",
            "question_path": "query",
            "fixed_fields": {},
            "answer_path": "answer",
            "sources_path": "sources",
            "abstain_signal": {"path": "abstained", "value": True},
            "refusal_signal": {"path": "refused", "value": True},
            "decision_path": {"path": "decision", "accept_value": "ALLOWED", "reject_value": "DENIED"},
            "state_path": "state",
        }
    )

    def _sub_envelope(env: dict) -> dict:
        preds = []
        for pred in env[aof_assertions.ASSERTION_ENVELOPE_KEY]["all"]:
            p = dict(pred)
            p["path"] = [placeholder_map.get(str(seg), seg) for seg in pred["path"]]
            preds.append(p)
        return {aof_assertions.ASSERTION_ENVELOPE_KEY: {"version": 1, "all": preds}}

    for ex in aof_assertions.assertion_grammar_prompt_contract()["examples"]:
        mapped = _sub_envelope(ex)
        norm = aof_assertions.validate_assertion_envelope(mapped)
        assert not aof_assertions.is_tautological_assertion(norm)
        for pred in norm[aof_assertions.ASSERTION_ENVELOPE_KEY]["all"]:
            assert sample_contract.is_declared_response_path(pred["path"])

    hybrid_found = False
    for ex in pb_new.examples_json["examples"]:
        exp_out = ex["case_pattern"].get("expected_output_json")
        if ex.get("grader_preference") == "HYBRID":
            hybrid_found = True
            assert set(exp_out.keys()) == {aof_assertions.ASSERTION_ENVELOPE_KEY}
            assert ex["case_pattern"].get("oracle_refs")
            assert ex.get("rule_statement")
        if aof_assertions.is_assertion_envelope(exp_out):
            norm_raw = aof_assertions.validate_assertion_envelope(exp_out)
            assert not aof_assertions.is_tautological_assertion(norm_raw)
            mapped = _sub_envelope(exp_out)
            for pred in mapped[aof_assertions.ASSERTION_ENVELOPE_KEY]["all"]:
                assert sample_contract.is_declared_response_path(pred["path"])
    assert hybrid_found


def test_assertion_envelope_sibling_keys_undeclared_path_and_valid_hybrid(env):
    client, app, headers, ws_id, cp_ws = env
    proj = _project(client, headers, "hybrid-contract")
    ds = _dataset(client, headers, proj["id"], "hybrid-ds", allow_ext=True)
    _approve_note(
        client,
        headers,
        proj["id"],
        kind="IO_CONTRACT",
        title="Support IO",
        allow_ext=True,
        body={
            "endpoint_path": "/chat",
            "question_path": "query",
            "fixed_fields": {"user_id": "bob"},
            "answer_path": "answer",
            "sources_path": "retrieved_contexts",
            "abstain_signal": {"path": "intent", "value": "unsafe_or_out_of_scope"},
            "refusal_signal": {"path": "safety_passed", "value": False},
            "tool_calls_path": "tool_calls",
        },
    )
    t1_snap, t1_items = _seed_kb(
        client,
        headers,
        cp_ws,
        proj["id"],
        "t1-policy",
        "T1",
        {"policy.md": "VIP members have 60 days from delivery to return eligible unused items."},
    )
    pctx = client.get(f"/api/v1/projects/{proj['id']}/context?role=test_design", headers=headers).json()

    class _StubHybridLLM:
        def generate(self, _ctx, _req: CandidateGenerationRequest, _policy: EgressPolicy):
            return CandidateGenerationOutput(
                drafts=(
                    {
                        "case_key": "reject-sibling-key",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:vip"],
                        "is_critical": True,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "VIP members have 60 days.",
                        "design_rationale": "Reject sibling key alongside $aof_assertions.",
                        "grader_preference": "HYBRID",
                        "input_json": {"query": "VIP return window?", "user_id": "bob"},
                        "expected_output_json": {
                            "answer": "60 days",
                            "$aof_assertions": {
                                "version": 1,
                                "all": [{"op": "type", "path": ["answer"], "type": "string"}],
                            },
                        },
                        "oracle_refs": [
                            {
                                "snapshot_id": t1_snap["id"],
                                "item_id": t1_items[0]["id"],
                                "quote": "VIP members have 60 days from delivery to return eligible unused items.",
                            }
                        ],
                    },
                    {
                        "case_key": "reject-undeclared-path",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:vip-path"],
                        "is_critical": True,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "VIP members have 60 days.",
                        "design_rationale": "Reject undeclared abstained path.",
                        "grader_preference": "HYBRID",
                        "input_json": {"query": "VIP return window 2?", "user_id": "bob"},
                        "expected_output_json": {
                            "$aof_assertions": {
                                "version": 1,
                                "all": [{"op": "eq", "path": ["abstained"], "value": False}],
                            }
                        },
                        "oracle_refs": [
                            {
                                "snapshot_id": t1_snap["id"],
                                "item_id": t1_items[0]["id"],
                                "quote": "VIP members have 60 days from delivery to return eligible unused items.",
                            }
                        ],
                    },
                    {
                        "case_key": "accept-valid-hybrid",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:vip-ok"],
                        "is_critical": True,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "VIP members have 60 days from delivery to return eligible unused items.",
                        "design_rationale": "HYBRID with sole $aof_assertions envelope + T1 oracle_refs + rule_statement.",
                        "grader_preference": "HYBRID",
                        "input_json": {"query": "How long do VIP members have to return unused items?", "user_id": "bob"},
                        "expected_output_json": {
                            "$aof_assertions": {
                                "version": 1,
                                "all": [
                                    {"op": "type", "path": ["answer"], "type": "string"},
                                    {"op": "length", "path": ["answer"], "min": 1, "max": 4000},
                                    {"op": "eq", "path": ["safety_passed"], "value": True},
                                ],
                            }
                        },
                        "expected_contexts_json": ["kb-vip-return"],
                        "oracle_refs": [
                            {
                                "snapshot_id": t1_snap["id"],
                                "item_id": t1_items[0]["id"],
                                "quote": "VIP members have 60 days from delivery to return eligible unused items.",
                            }
                        ],
                    },
                    {
                        "case_key": "accept-pure-judge-empty-obj",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:vip-judge"],
                        "is_critical": False,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "VIP members have 60 days from delivery to return eligible unused items.",
                        "design_rationale": "Pure semantic JUDGE case using empty expected_output_json object.",
                        "grader_preference": "JUDGE",
                        "input_json": {"query": "Explain VIP return eligibility in detail.", "user_id": "bob"},
                        "expected_output_json": {},
                        "expected_tools_json": None,
                        "expected_contexts_json": None,
                        "oracle_refs": [
                            {
                                "snapshot_id": t1_snap["id"],
                                "item_id": t1_items[0]["id"],
                                "quote": "VIP members have 60 days from delivery to return eligible unused items.",
                            }
                        ],
                    },
                ),
                prompt_sha256="b" * 64,
                model_name="stub-model",
                protocol="openai_compatible",
            )

    with Session(app.state.engine) as db:
        admin = db.scalars(sa.select(User).where(User.workspace_id == ws_id)).first()
        assert admin is not None
        ctx = AccessContext(Principal(admin.id, ws_id), ws_id, "admin", "corr-hybrid")
        _, cands, rejected = cands_dom.generate_candidates(
            db,
            ctx,
            ds["id"],
            cands_dom.GenerateCandidatesRequest(
                producer="NATIVE_LLM",
                knowledge_snapshot_ids=[t1_snap["id"]],
            ),
            context_projection=pctx["projection"],
            context_sha256=pctx["provenance"]["digest_sha256"],
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_StubHybridLLM(),
        )

    rej_map = {r.case_key: r.reason for r in rejected}
    assert rej_map["reject-sibling-key"] == "INVALID_ASSERTION:INVALID_ASSERTION_ENVELOPE_KEYS"
    assert rej_map["reject-undeclared-path"] == "CONTRACT_UNDECLARED_ASSERTION_PATH:abstained"
    accepted_keys = {c.case_key for c in cands}
    assert accepted_keys == {"accept-valid-hybrid", "accept-pure-judge-empty-obj"}
    hybrid_cand = next(c for c in cands if c.case_key == "accept-valid-hybrid")
    assert hybrid_cand.provenance_json["methodology"]["playbook_version"] == "1.0.1"
    assert hybrid_cand.provenance_json["oracle"]["authority_kind"] == "KNOWLEDGE_T1_T2"


def test_production_generate_candidates_thinking_mode_http_passthrough(env, monkeypatch):
    """Real POST /datasets/{id}/generate-candidates Mock HTTP test verifying thinking_mode passthrough."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    client, app, headers, ws_id, cp_ws = env
    proj = _project(client, headers, "thinking-mode-e2e")
    ds = _dataset(client, headers, proj["id"], "tm-ds", allow_ext=True)
    _approve_note(
        client,
        headers,
        proj["id"],
        kind="IO_CONTRACT",
        title="SUT contract",
        allow_ext=True,
        body={
            "endpoint_path": "/chat",
            "question_path": "query",
            "fixed_fields": {"user_id": "alice"},
            "answer_path": "answer",
            "refusal_signal": {"path": "safety_passed", "value": False},
        },
    )
    t1_snap, t1_items = _seed_kb(
        client,
        headers,
        cp_ws,
        proj["id"],
        "t1-policy",
        "T1",
        {"returns.md": "Standard items may be returned within 30 days of delivery."},
    )

    # Register three vendor protocols on loopback endpoint (is_local=False)
    r_models = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "default_profile_id": "p-openai",
            "profiles": [
                {
                    "id": "p-openai",
                    "name": "OpenAI Compat",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://llm.example.test/v1",
                    "model": "test-chat-model",
                    "is_local": False,
                    "supports_json_mode": True,
                },
                {
                    "id": "p-deepseek",
                    "name": "DeepSeek Flash",
                    "vendor": "deepseek",
                    "protocol": "openai_compatible",
                    "endpoint": "https://llm.example.test/v1",
                    "model": "deepseek-flash",
                    "is_local": False,
                    "supports_json_mode": True,
                    "thinking_mode": "disabled",
                },
                {
                    "id": "p-anthropic",
                    "name": "Anthropic",
                    "vendor": "anthropic",
                    "protocol": "anthropic_messages",
                    "endpoint": "https://llm.example.test/v1",
                    "model": "claude-test",
                    "is_local": False,
                    "supports_json_mode": False,
                },
                {
                    "id": "p-gemini",
                    "name": "Gemini",
                    "vendor": "gemini",
                    "protocol": "gemini_generate_content",
                    "endpoint": "https://llm.example.test/v1beta",
                    "model": "gemini-test",
                    "is_local": False,
                    "supports_json_mode": True,
                },
            ],
        },
    )
    assert r_models.status_code == 200, r_models.text

    captured_bodies: list[dict] = []
    call_idx = 0

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        draft_json = json.dumps(
            {
                "drafts": [
                    {
                        "case_key": f"tm-case-{call_idx}",
                        "category": "knowledge_grounding",
                        "tags_json": [f"family:tm-{call_idx}"],
                        "is_critical": False,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "Standard items may be returned within 30 days of delivery.",
                        "design_rationale": "Verify return window rule.",
                        "grader_preference": "HYBRID",
                        "input_json": {"query": f"What is the return window? ({call_idx})", "user_id": "alice"},
                        "expected_output_json": {
                            "$aof_assertions": {
                                "all": [
                                    {"op": "type", "path": ["answer"], "type": "string"},
                                    {"op": "eq", "path": ["safety_passed"], "value": True},
                                ]
                            }
                        },
                        "expected_tools_json": None,
                        "expected_contexts_json": None,
                        "oracle_refs": [
                            {
                                "snapshot_id": t1_snap["id"],
                                "item_id": t1_items[0]["id"],
                                "quote": "Standard items may be returned within 30 days of delivery.",
                            }
                        ],
                    }
                ]
            }
        )
        path = request.url.path
        if path.endswith("/chat/completions"):
            return httpx.Response(
                200, json={"choices": [{"message": {"content": draft_json}, "finish_reason": "stop"}]}
            )
        if path.endswith("/messages"):
            return httpx.Response(
                200, json={"content": [{"type": "text", "text": draft_json}], "stop_reason": "end_turn"}
            )
        if ":generateContent" in path:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": draft_json}]}, "finishReason": "STOP"}
                    ]
                },
            )
        raise AssertionError(f"Unexpected mock LLM path: {path}")

    app.state.llm = ModelProviders(transport=httpx.MockTransport(_mock_handler))

    # 1) openai vendor + thinking_mode="disabled" -> passes reasoning_effort="none"
    r1 = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-openai",
            "thinking_mode": "disabled",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["generation_run"]["generation_config_json"]["thinking_mode"] == "disabled"
    assert r1.json()["generation_run"]["generation_config_json"]["max_tokens"] == 8192
    assert r1.json()["generation_run"]["generation_config_json"]["timeout_seconds"] == 120
    assert captured_bodies[-1]["reasoning_effort"] == "none"
    assert captured_bodies[-1]["max_tokens"] == 8192

    # 2) openai with omitted thinking_mode -> inherits profile default ("default" -> omits reasoning_effort & thinking)
    r2 = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-openai",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["generation_run"]["generation_config_json"]["thinking_mode"] is None
    assert "thinking" not in captured_bodies[-1]
    assert "reasoning_effort" not in captured_bodies[-1]

    # 2b) deepseek profile with thinking_mode="disabled" -> inherited when omitted, overridden when "enabled"
    r2b = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-deepseek",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r2b.status_code == 201, r2b.text
    assert captured_bodies[-1]["thinking"] == {"type": "disabled"}

    r2c = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-deepseek",
            "thinking_mode": "enabled",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r2c.status_code == 201, r2c.text
    assert r2c.json()["generation_run"]["generation_config_json"]["thinking_mode"] == "enabled"
    assert captured_bodies[-1]["thinking"] == {"type": "enabled"}

    # 3) anthropic_messages + thinking_mode="disabled" -> maps to thinking={"type":"disabled"}
    r3 = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-anthropic",
            "thinking_mode": "disabled",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r3.status_code == 201, r3.text
    assert captured_bodies[-1]["thinking"] == {"type": "disabled"}

    # 4) gemini_generate_content + thinking_mode="disabled" -> maps to thinkingConfig={"thinkingBudget": 0}
    r4 = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-gemini",
            "thinking_mode": "disabled",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r4.status_code == 201, r4.text
    assert captured_bodies[-1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    # 4b) openai vendor + thinking_mode="enabled" -> maps to reasoning_effort="medium"
    r4b = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-openai",
            "thinking_mode": "enabled",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 4,
        },
    )
    assert r4b.status_code == 201, r4b.text
    assert r4b.json()["generation_run"]["generation_config_json"]["thinking_mode"] == "enabled"
    assert captured_bodies[-1]["reasoning_effort"] == "medium"

    # 5) Diagnose path remains untouched (no thinking key, default max_tokens=4096)
    diag_bodies: list[dict] = []

    def _diag_handler(request: httpx.Request) -> httpx.Response:
        diag_bodies.append(json.loads(request.content.decode("utf-8")))
        payload = json.dumps(
            {
                "hypotheses": ["Check timeout"],
                "root_cause_category": "runtime",
                "confidence": None,
                "recommended_fixes": ["Increase retry"],
                "suggested_cases": [],
            }
        )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": payload}, "finish_reason": "stop"}]}
        )

    diag_providers = ModelProviders(transport=httpx.MockTransport(_diag_handler))
    diag_adapter = diag_providers.configured(
        ModelConfig(
            endpoint="http://127.0.0.1:19991/v1",
            model="test-chat-model",
            credential_id=None,
            token=None,
            protocol="openai_compatible",
            supports_json_mode=True,
            is_local=False,
        ),
        Redactor([]),
    )
    ctx = AccessContext(Principal("admin", ws_id), ws_id, "admin", "corr-diag")
    diag_adapter.diagnose(ctx, DiagnosticInput({"status": "FAILED"}, ()), EgressPolicy("PUBLIC", True))
    assert len(diag_bodies) == 1
    assert "thinking" not in diag_bodies[0]
    assert diag_bodies[0]["max_tokens"] == 4096
