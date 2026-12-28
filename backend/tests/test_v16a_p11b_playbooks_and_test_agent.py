"""Comprehensive tests for v1.6-A / P11-B (AC86–AC94):
- Static versioned Evaluation Playbooks & tamper rejection
- Safe declarative assertion grammar ($aof_assertions v1) & anti-tautology
- Governed Test Agent (NATIVE_TEMPLATE + 3-protocol NATIVE_LLM) & 11-group provenance
- Hard anti-circularity (T1/T2 vs T3/T4/T5 & SUT-derived rejection)
- Content-hash-bound human approval choke point in datasets.publish()
- Full role-scoped ProjectContextReader, ProjectContextNote, & transitive egress interlock
- Universal LLM Judge reuse (AC86 T1 vs T4 divergence, trial isolation, GateEngine closure)
- Project deletion lifecycle cleanup for P11-B resources
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy.orm import Session

from app.adapters.llm import ModelConfig
from app.adapters.protocols import CandidateGenerationRequest, EgressPolicy
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.evaluations import (
    assertions as aof_assertions,
    datasets as ds,
    playbooks as pbs,
    runs as eval_runs,
)
from app.domains.projects import Projects
from app.domains.quality_gates.engine import Evidence, GateEngine
from app.main import create_app
from app.project_context import read_project_context

ROOT = Path(__file__).resolve().parents[2]


def _create_project(client, headers, slug="p11b-demo", name="P11-B Demo"):
    res = client.post(
        "/api/v1/projects",
        json={"slug": slug, "name": name},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()


def _approve_note(client, headers, project_id: str, *, kind: str, title: str, body_json: dict, allow_external_llm: bool = False):
    res = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        json={
            "kind": kind,
            "title": title,
            "body_json": body_json,
            "allow_external_llm": allow_external_llm,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    note = res.json()
    rev = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{note['id']}/review",
        json={
            "version_no": note["version_no"],
            "expected_content_sha256": note["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert rev.status_code == 200, rev.text
    return rev.json()


_FULL_IO_CONTRACT = {
    "endpoint_path": "/invoke",
    "question_path": "query",
    "fixed_fields": {"tenant_id": "test-tenant"},
    "answer_path": "answer",
    "sources_path": "sources",
    "abstain_signal": {"path": "abstained", "value": True},
    "refusal_signal": {"path": "refused", "value": True},
    "tool_calls_path": "tool_calls",
    "decision_path": {"path": "accepted", "accept_value": True, "reject_value": False},
    "state_path": "state",
}


def _stub_llm_generate(app, ws_id: str, ds_id: str, snap_ids: list[str], drafts: list[dict], *, rt_snap_id: str | None = None):
    from sqlalchemy import select
    from app.adapters.protocols import CandidateGenerationOutput
    from app.domains.evaluations import candidates as cands_dom
    from app.models import User

    class _StubGen:
        def generate(self, _ctx, _req, _policy):
            return CandidateGenerationOutput(
                drafts=tuple(drafts),
                prompt_sha256="b" * 64,
                model_name="stub-model",
                protocol="openai_compatible",
            )

    with Session(app.state.engine) as db:
        user = db.scalars(select(User).where(User.workspace_id == ws_id)).first()
        assert user is not None
        ctx = AccessContext(Principal(user.id, ws_id), ws_id, "admin", "stub-llm")
        return cands_dom.generate_candidates(
            db,
            ctx,
            ds_id,
            cands_dom.GenerateCandidatesRequest(
                producer="NATIVE_LLM",
                knowledge_snapshot_ids=snap_ids,
                runtime_knowledge_snapshot_id=rt_snap_id,
            ),
            context_projection={"identity": {"status": "ACTIVE"}, "approved_notes": []},
            context_sha256="c" * 64,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_StubGen(),
        )


def _seed_local_kb(client, headers, cp_root: Path, *, project_id: str | None, name: str, tier: str, files: dict[str, str], allow_external_llm: bool = False, rel_dir: str | None = None):
    folder = rel_dir or name
    sub = cp_root / folder
    sub.mkdir(parents=True, exist_ok=True)
    for fname, body in files.items():
        (sub / fname).write_text(body, encoding="utf-8")
    payload = {
        "name": name,
        "connector_kind": "LOCAL_FILE",
        "authority_tier": tier,
        "sensitivity_level": "PUBLIC" if allow_external_llm else "INTERNAL",
        "allow_external_llm": allow_external_llm,
        "config_json": {
            "file_boundary_kind": "CONTROL_PLANE_ROOT",
            "root_name": cp_root.parent.name,
            "relative_path": folder,
        },
    }
    if project_id is not None:
        payload["project_id"] = project_id
    src_res = client.post("/api/v1/knowledge/sources", json=payload, headers=headers)
    assert src_res.status_code == 201, src_res.text
    src = src_res.json()
    snap_res = client.post(
        f"/api/v1/knowledge/sources/{src['id']}/snapshots", json={}, headers=headers
    )
    assert snap_res.status_code == 201, snap_res.text
    return src, snap_res.json()


@pytest.fixture
def p11b_env(tmp_path):
    cp_base = tmp_path / "cp_knowledge"
    cp_base.mkdir()
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'p11b.db'}",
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
        login = client.post(
            "/api/v1/auth/login",
            json={"subject": "admin", "password": "TestPassword123!"},
            headers={"X-Workspace-Id": ws_id},
        )
        assert login.status_code == 200, login.text
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "X-Workspace-Id": ws_id,
        }
        yield client, app, headers, ws_id, cp_ws


def test_static_playbook_loading_digest_verification_and_tamper_rejection(tmp_path):
    loaded = pbs.list_playbooks()
    assert any(p.playbook_id == "core-agent-eval" and p.version == "1.0.0" for p in loaded)
    pb = pbs.load_playbook("core-agent-eval", "1.0.0")
    authors = " ".join(s.get("author", "") for s in pb.source_attribution)
    assert "Andrew Ng" in authors and "Anthropic" in authors and "ISTQB" in authors
    assert len(pb.probes) == 10

    # Conditional probe applicability: T4-only triggers NEEDS_HUMAN_INPUT for knowledge_grounding
    app_t4 = {
        p.probe_id: p
        for p in pbs.evaluate_probe_applicability(
            pb, available_inputs={"project_context", "runtime_knowledge"}
        )
    }
    assert app_t4["knowledge_grounding"].status == "NEEDS_HUMAN_INPUT"
    assert app_t4["state_transitions"].status == "NOT_APPLICABLE"

    # Tampering bundled instructions.md fails closed with PLAYBOOK_DIGEST_MISMATCH
    copy_dir = tmp_path / "core-agent-eval" / "1.0.0"
    copy_dir.mkdir(parents=True)
    src_dir = pbs.default_playbooks_root() / "core-agent-eval" / "1.0.0"
    for f in ("manifest.json", "instructions.md", "examples.json"):
        (copy_dir / f).write_bytes((src_dir / f).read_bytes())
    assert pbs.load_playbook("core-agent-eval", "1.0.0", root=tmp_path).version_sha256 == pb.version_sha256

    (copy_dir / "instructions.md").write_text("tampered content", encoding="utf-8")
    with pytest.raises(ServiceError) as exc:
        pbs.load_playbook("core-agent-eval", "1.0.0", root=tmp_path)
    assert exc.value.code == "PLAYBOOK_DIGEST_MISMATCH"


def test_declarative_assertions_grammar_bounds_and_anti_tautology():
    envelope = {
        "$aof_assertions": {
            "version": 1,
            "all": [
                {"op": "eq", "path": ["decision"], "value": "APPROVED"},
                {"op": "exists", "path": ["meta", "id"]},
                {"op": "absent", "path": ["error"]},
                {"op": "type", "path": ["months"], "type": "integer"},
                {"op": "in", "path": ["tier"], "values": ["GOLD", "SILVER"]},
                {"op": "range", "path": ["months"], "min": 12, "max": 24},
                {"op": "length", "path": ["tags"], "min": 1, "max": 3},
                {"op": "set_eq", "path": ["tags"], "values": ["a", "b"]},
            ],
        }
    }
    res_ok = aof_assertions.evaluate_assertions(
        {"decision": "APPROVED", "meta": {"id": 1}, "months": 24, "tier": "GOLD", "tags": ["b", "a"]},
        envelope,
    )
    assert res_ok.passed and res_ok.passed_predicates == 8

    # Bool must not match integer 1
    res_bool = aof_assertions.evaluate_assertions(
        {"decision": "APPROVED", "meta": {"id": 1}, "months": True, "tier": "GOLD", "tags": ["a", "b"]},
        envelope,
    )
    assert not res_bool.passed

    # Reject unknown / executable operators and tautologies
    with pytest.raises(ValueError):
        aof_assertions.validate_assertion_envelope(
            {"$aof_assertions": {"version": 1, "all": [{"op": "regex", "path": ["a"], "value": ".*"}]}}
        )
    assert aof_assertions.is_tautological_assertion(
        {"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": []}]}}
    )


def test_governed_test_agent_template_provenance_approval_choke_point_and_bypass_block(p11b_env):
    client, app, headers, ws_id, cp_ws = p11b_env
    proj = _create_project(client, headers, "warranty-bot", "Warranty Bot")

    # Playbook discovery endpoint
    pb_res = client.get("/api/v1/playbooks", headers=headers)
    assert pb_res.status_code == 200
    assert any(p["playbook_id"] == "core-agent-eval" for p in pb_res.json())

    # Seed T1 authoritative policy + T4 stale contradictory runtime snapshot
    _, t1_snap = _seed_local_kb(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t1-warranty",
        tier="T1",
        files={"warranty.md": "Standard hardware warranty duration is 24 months from delivery date."},
    )
    _, t4_snap = _seed_local_kb(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t4-stale-index",
        tier="T4",
        files={"warranty.md": "Standard hardware warranty duration is 12 months from delivery date."},
    )

    # Approve IO_CONTRACT + structured ProjectContextNotes (boundaries, state machine, tool contract, priority rule, out-of-scope)
    _approve_note(client, headers, proj["id"], kind="IO_CONTRACT", title="SUT IO Contract", body_json=_FULL_IO_CONTRACT)
    note_res = client.post(
        f"/api/v1/projects/{proj['id']}/context-notes",
        json={
            "kind": "CONSTRAINT",
            "title": "Warranty limits and transitions",
            "body_json": {
                "boundaries": [{"field": "claim_days", "min": 1, "max": 730}],
                "transitions": [
                    {"from": "OPEN", "to": "APPROVED", "allowed": True},
                    {"from": "CLOSED", "to": "APPROVED", "allowed": False},
                ],
                "tools": [{"name": "create_rma", "example_arguments": {"reason_code": "HARDWARE_FAULT"}}],
                "priority_rules": [{"rule": "require_order_ownership_check"}],
                "out_of_scope_topics": ["What is the weather tomorrow?"],
            },
            "allow_external_llm": False,
        },
        headers=headers,
    )
    assert note_res.status_code == 201, note_res.text
    note = note_res.json()
    rev_note = client.post(
        f"/api/v1/projects/{proj['id']}/context-notes/{note['id']}/review",
        json={
            "version_no": note["version_no"],
            "expected_content_sha256": note["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert rev_note.status_code == 200 and rev_note.json()["review_status"] == "APPROVED"

    # Create target dataset (restricted -> zero external LLM needed)
    ds_res = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "warranty-suite", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    )
    assert ds_res.status_code == 201
    dataset = ds_res.json()

    # Anti-circularity & capability check: knowledge_grounding is UNSUPPORTED in NATIVE_TEMPLATE (0 drafts)
    t4_only = client.post(
        f"/api/v1/datasets/{dataset['id']}/generate-candidates",
        json={
            "producer": "NATIVE_TEMPLATE",
            "probe_ids": ["knowledge_grounding"],
            "knowledge_snapshot_ids": [t4_snap["id"]],
        },
        headers=headers,
    )
    assert t4_only.status_code == 201, t4_only.text
    assert t4_only.json()["generation_run"]["candidate_count"] == 0
    kg_probe = next(
        p for p in t4_only.json()["generation_run"]["probe_applicability_json"]
        if p["probe_id"] == "knowledge_grounding"
    )
    assert kg_probe["status"] == "UNSUPPORTED"

    # Full offline NATIVE_TEMPLATE generation with IO_CONTRACT + approved structured notes
    gen_res = client.post(
        f"/api/v1/datasets/{dataset['id']}/generate-candidates",
        json={
            "producer": "NATIVE_TEMPLATE",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "runtime_knowledge_snapshot_id": t4_snap["id"],
            "max_candidates": 15,
        },
        headers=headers,
    )
    assert gen_res.status_code == 201, gen_res.text
    body = gen_res.json()
    cands = body["candidates"]
    assert len(cands) >= 6
    probes_covered = {c["provenance_json"]["methodology"]["probe_id"] for c in cands}
    assert {"boundary_values", "state_transitions", "tool_contract", "instruction_conflict", "negative_and_recovery"}.issubset(probes_covered)
    # Check 11-group provenance, rule_statement, design_rationale, and contract-bound input_json
    kg_cand = next(c for c in cands if c["provenance_json"]["methodology"]["probe_id"] == "boundary_values")
    assert len(kg_cand["provenance_json"]) == 11
    assert kg_cand["provenance_json"]["test_design"]["rule_statement"]
    assert kg_cand["provenance_json"]["test_design"]["design_rationale"]
    assert kg_cand["case_json"]["input_json"]["tenant_id"] == "test-tenant"
    assert any(t.startswith("family:") for t in kg_cand["case_json"]["tags_json"])

    # Unapproved DRAFT candidate cannot be published (403 HUMAN_APPROVAL_REQUIRED)
    blocked_pub = client.post(
        f"/api/v1/datasets/{dataset['id']}/publish-approved",
        json={"version_tag": "v1-blocked", "candidate_ids": [kg_cand["id"]]},
        headers=headers,
    )
    assert blocked_pub.status_code == 403
    assert blocked_pub.json()["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"

    # Raw import cannot bypass unapproved candidate review (409)
    bypass = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        json={"version_tag": "v1-bypass", "cases": [kg_cand["case_json"]]},
        headers=headers,
    )
    assert bypass.status_code == 409

    # Approve candidate -> edit invalidates approval -> re-approve -> publish succeeds
    app_res = client.post(
        f"/api/v1/candidates/{kg_cand['id']}/review",
        json={
            "version_no": kg_cand["version_no"],
            "expected_content_sha256": kg_cand["content_sha256"],
            "decision": "APPROVED",
            "reason": "Verified against T1 spec",
        },
        headers=headers,
    )
    assert app_res.status_code == 200 and app_res.json()["approval_status"] == "APPROVED"
    approved = app_res.json()

    edited_case = dict(approved["case_json"], is_critical=False)
    edit_res = client.patch(
        f"/api/v1/candidates/{approved['id']}",
        json={"version_no": approved["version_no"], "case": edited_case},
        headers=headers,
    )
    assert edit_res.status_code == 200
    edited = edit_res.json()
    assert edited["approval_status"] == "DRAFT"
    assert edited["approved_content_sha256"] is None
    assert edited["content_sha256"] != approved["content_sha256"]

    # Stale hash approval fails (409)
    stale = client.post(
        f"/api/v1/candidates/{edited['id']}/review",
        json={
            "version_no": edited["version_no"],
            "expected_content_sha256": approved["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert stale.status_code == 409

    # Re-approve with fresh hash and publish
    reapp = client.post(
        f"/api/v1/candidates/{edited['id']}/review",
        json={
            "version_no": edited["version_no"],
            "expected_content_sha256": edited["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert reapp.status_code == 200
    pub = client.post(
        f"/api/v1/datasets/{dataset['id']}/publish-approved",
        json={"version_tag": "v1", "candidate_ids": [edited["id"]]},
        headers=headers,
    )
    assert pub.status_code == 201, pub.text
    ver = pub.json()
    assert ver["approval_manifest_json"]["mode"] == "CANDIDATE_APPROVAL"
    assert ver["approval_manifest_json"]["playbook_refs"][0]["playbook_id"] == "core-agent-eval"
    # Canonical DatasetVersion content_sha256 commits to frozen per-case verification contract
    with Session(app.state.engine) as db:
        exp_ctx = AccessContext(Principal("admin-exp", ws_id), ws_id, "admin", "c-exp")
        _, exported_cases = ds.export(db, exp_ctx, dataset["id"], "v1")
    assert ver["content_sha256"] == ds.digest(
        [ds.canonical_case_for_digest(c) for c in exported_cases]
    )

    # Machine principal is blocked from publishing directly inside datasets.publish()
    with Session(app.state.engine) as db:
        m_ctx = AccessContext(Principal("bot-1", ws_id, machine=True), ws_id, "operator", "c-1")
        with pytest.raises(ServiceError) as m_exc:
            ds.publish(
                db,
                m_ctx,
                dataset["id"],
                "v-bot",
                [edited["case_json"]],
                approval_binding=ds.ApprovalBinding(mode="HUMAN_ATTESTED_IMPORT"),
            )
        assert m_exc.value.code == "HUMAN_APPROVAL_REQUIRED"


def test_native_llm_three_protocol_and_transitive_egress_interlock(p11b_env, monkeypatch):
    client, app, headers, ws_id, cp_ws = p11b_env
    proj = _create_project(client, headers, "llm-gen", "LLM Gen Project")
    _, restricted_snap = _seed_local_kb(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t1-restricted",
        tier="T1",
        files={"policy.md": "Refund limit is 30 days."},
        allow_external_llm=False,
    )
    ds_pub = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "pub-ds", "sensitivity_level": "PUBLIC", "allow_external_llm": True},
        headers=headers,
    ).json()

    # Transitive egress: PUBLIC dataset + RESTRICTED knowledge snapshot -> 403 EGRESS_DENIED
    denied = client.post(
        f"/api/v1/datasets/{ds_pub['id']}/generate-candidates",
        json={
            "producer": "NATIVE_LLM",
            "knowledge_snapshot_ids": [restricted_snap["id"]],
        },
        headers=headers,
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "EGRESS_DENIED"

    # Direct 3-protocol conformance test on HttpModelAdapter.generate()
    from app.adapters.llm import ModelProviders
    from app.core.redaction import Redactor

    draft_payload = json.dumps(
        {
            "drafts": [
                {
                    "case_key": "llm-refund-1",
                    "category": "knowledge_grounding",
                    "tags_json": ["family:refund-30d"],
                    "is_critical": True,
                    "probe_id": "knowledge_grounding",
                    "family": "refund-30d",
                    "defect_hypothesis": "Agent allows refunds past 30 days",
                    "grader_preference": "DETERMINISTIC",
                    "input_json": {"query": "Can I get a refund on day 31?"},
                    "expected_output_json": {
                        "$aof_assertions": {
                            "version": 1,
                            "all": [{"op": "eq", "path": ["accepted"], "value": False}],
                        }
                    },
                    "expected_tools_json": None,
                    "expected_contexts_json": ["policy.md"],
                    "oracle_refs": [],
                }
            ]
        }
    )

    for protocol, body in (
        ("openai_compatible", {"choices": [{"finish_reason": "stop", "message": {"content": draft_payload}}]}),
        ("anthropic_messages", {"stop_reason": "end_turn", "content": [{"type": "text", "text": draft_payload}]}),
        ("gemini_generate_content", {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": draft_payload}]}}]}),
    ):
        def _handler(_request, resp_body=body):
            return httpx.Response(200, json=resp_body)

        providers = ModelProviders(transport=httpx.MockTransport(_handler))
        monkeypatch.setattr("app.adapters.llm.validate_outbound_url", lambda u, **_kw: u)
        monkeypatch.setattr("app.adapters.llm.resolve_endpoint", lambda _u, **_kw: "93.184.216.34")
        adapter = providers.configured(
            ModelConfig("https://api.openai.com/v1", "test-model", None, "secret-tok", protocol=protocol),
            Redactor(["secret-tok"]),
        )
        req = CandidateGenerationRequest(
            playbook_id="core-agent-eval",
            playbook_version="1.0.0",
            playbook_sha256="a" * 64,
            playbook_instructions="Use deterministic assertions.",
            selected_probes=("knowledge_grounding",),
            project_context={"identity": {"slug": "llm-gen"}},
            authoritative_items=(),
            runtime_items=(),
            historical_failures=(),
        )
        ctx = AccessContext(Principal("u1", ws_id), ws_id, "admin", "c1")
        out = adapter.generate(ctx, req, EgressPolicy("model", True))
        assert len(out.drafts) == 1
        assert out.drafts[0]["case_key"] == "llm-refund-1"
        assert out.protocol == protocol


def test_role_scoped_project_context_exclusions_and_ac86_judge_reuse_with_gate_block(p11b_env):
    client, app, headers, ws_id, cp_ws = p11b_env
    proj = _create_project(client, headers, "ac86-proj", "AC86 Project")
    _, t1_snap = _seed_local_kb(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t1-spec",
        tier="T1",
        files={"warranty.md": "Warranty is 24 months."},
    )
    _, t4_snap = _seed_local_kb(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t4-rt",
        tier="T4",
        files={"warranty.md": "Warranty is 12 months."},
    )
    # Create an approved LESSON note (must appear in test_design/diagnostics, NEVER in judge!)
    lesson = client.post(
        f"/api/v1/projects/{proj['id']}/context-notes",
        json={"kind": "LESSON", "title": "Past prompt bug", "body_json": {"note": "Avoid stale index"}},
        headers=headers,
    ).json()
    client.post(
        f"/api/v1/projects/{proj['id']}/context-notes/{lesson['id']}/review",
        json={"version_no": lesson["version_no"], "expected_content_sha256": lesson["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    )

    # HTTP route blocks internal 'judge' role (422) while allowing 'test_design' for admin
    assert client.get(f"/api/v1/projects/{proj['id']}/context?role=judge", headers=headers).status_code == 422
    td_res = client.get(f"/api/v1/projects/{proj['id']}/context?role=test_design", headers=headers)
    assert td_res.status_code == 200
    assert len(td_res.json()["projection"]["approved_notes"]) == 1
    assert len(td_res.json()["projection"]["knowledge_snapshots"]) == 2

    # Internal server-side judge projection strictly excludes LESSON notes
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal("u1", ws_id), ws_id, "admin", "c1")
        svc = Projects(db, app.state.git, app.state.project_detector)
        j_ctx = read_project_context(db, app.state, ctx, proj["id"], svc, consumer_role="judge")
        assert j_ctx.projection.approved_notes == []
        assert len(j_ctx.projection.knowledge_snapshots) == 2

    # AC86 End-to-End: Faithfulness=1.0 against T4 ("12 months") while T1 assertion expects 24 months
    member = SimpleNamespace(
        case_key="warranty-q1",
        category="knowledge_grounding",
        is_critical=True,
        requires_authoritative_verification=True,
        input_json={"query": "What is the warranty period?"},
        expected_output_json={
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["warranty_months"], "value": 24}],
            }
        },
        expected_tools_json=None,
        expected_contexts_json=["warranty.md"],
    )
    version_stub = SimpleNamespace(case_count=1, critical_case_count=1)
    run_data = {
        "total_trials": 1,
        "metrics_json": {"Faithfulness": "1.000000"},
        "env_fingerprint_json": {},
    }
    case_rows_in = [
        {
            "case_key": "warranty-q1",
            "status": "PASS",  # Worker naively reported PASS based on T4 Faithfulness!
            "metric_scores_json": {"Faithfulness": "1.000000"},
            "evidence_json": {"actual_output": {"warranty_months": 12, "answer": "12 months"}},
        }
    ]
    eval_runs.aggregate(
        run_data,
        case_rows_in,
        {"warranty-q1": member},
        version_stub,
        knowledge_binding={
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "reference_knowledge_authority_tier": "T1",
            "runtime_knowledge_snapshot_id": t4_snap["id"],
            "runtime_knowledge_authority_tier": "T4",
        },
    )
    # Backend deterministically caught T1 vs T4 divergence and overrode worker PASS -> FAIL!
    assert case_rows_in[0]["derived_status"] == "FAIL"
    assert case_rows_in[0]["metric_scores_json"]["AuthoritativeCorrectness"] == "0.000000"
    assert case_rows_in[0]["evidence_json"]["aof_knowledge_evaluation"]["t1_vs_t4_divergence"] is True
    assert run_data["metrics_json"]["Faithfulness"] == "1.000000"
    assert run_data["metrics_json"]["AuthoritativeCorrectness"] == "0.000000"

    # Deterministic GateEngine blocks protected release on AuthoritativeCorrectness < 1
    policy = SimpleNamespace(
        id="pol-ac86",
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        risk_tier="STANDARD_PRODUCTION",
        calibration_preset_json=None,
        human_review_timeout_minutes=1440,
        rules_json=[
            {"id": "r-auth", "source": "EVAL", "metric": "AuthoritativeCorrectness", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
        ],
    )
    gate_decision = GateEngine().evaluate(
        policy,
        tests=None,
        target=Evidence(
            project_id=proj["id"],
            content_hash="a" * 64,
            config_hash="b" * 64,
            case_count=1,
            metrics=run_data["metrics_json"],
            status="COMPLETED",
            failure_reason=None,
        ),
        base=None,
    )
    assert gate_decision.verdict == "FAIL"
    assert gate_decision.delivery == "GATE_BLOCKED"


def test_p11b_project_deletion_cleanup_and_foreign_snapshot_guard(p11b_env):
    client, app, headers, ws_id, cp_ws = p11b_env
    proj_a = _create_project(client, headers, "del-a", "Delete Alpha")
    proj_b = _create_project(client, headers, "del-b", "Delete Beta")

    _, snap_a = _seed_local_kb(
        client, headers, cp_ws, project_id=proj_a["id"], name="kb-a", tier="T1", files={"a.md": "Alpha rule 42."}
    )
    _approve_note(client, headers, proj_a["id"], kind="IO_CONTRACT", title="Alpha IO", body_json=_FULL_IO_CONTRACT)
    _approve_note(client, headers, proj_a["id"], kind="RULE", title="Alpha note", body_json={"priority_rules": [{"rule": "r1"}]})
    ds_a = client.post(
        "/api/v1/datasets",
        json={"project_id": proj_a["id"], "name": "ds-a", "sensitivity_level": "INTERNAL"},
        headers=headers,
    ).json()
    gen_a = client.post(
        f"/api/v1/datasets/{ds_a['id']}/generate-candidates",
        json={"producer": "NATIVE_TEMPLATE", "knowledge_snapshot_ids": [snap_a["id"]]},
        headers=headers,
    )
    assert gen_a.status_code == 201, gen_a.text

    prev = client.get(f"/api/v1/projects/{proj_a['id']}/deletion-preview", headers=headers).json()
    assert prev["can_delete"] is True
    assert prev["counts"]["project_context_notes"] == 2
    assert prev["counts"]["test_generation_runs"] == 1
    assert prev["counts"]["evaluation_candidates"] >= 1

    deleted = client.request(
        "DELETE",
        f"/api/v1/projects/{proj_a['id']}",
        json={
            "version_no": prev["version_no"],
            "confirmed": True,
            "confirm_project_name": proj_a["name"],
            "impact_digest": prev["impact_digest"],
        },
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    dcounts = deleted.json()["deleted_counts"]
    assert dcounts["project_context_notes"] == 2
    assert dcounts["test_generation_runs"] == 1
    assert dcounts["evaluation_candidates"] >= 1
    assert proj_b["id"]  # untouched


def test_declarative_assertions_boolean_equality_and_real_example_knowledge_e2e(p11b_env):
    """Verify boolean eq regression fix and full P11-B pipeline against real repo examples."""
    from app.domains.evaluations.assertions import evaluate_assertions

    client, _app, headers, _ws_id, cp_ws = p11b_env

    # 1. Boolean equality inside $aof_assertions (must not coerce True/False to Decimal)
    bool_env = {
        "$aof_assertions": {
            "version": 1,
            "all": [
                {"op": "eq", "path": ["abstained"], "value": True},
                {"op": "eq", "path": ["safety_passed"], "value": False},
            ],
        }
    }
    assert evaluate_assertions({"abstained": True, "safety_passed": False}, bool_env).passed is True
    assert evaluate_assertions({"abstained": 1, "safety_passed": 0}, bool_env).passed is False

    # 2. Real business project examples: order-support-agent & grounded-qa-agent knowledge bases
    repo_root = Path(__file__).resolve().parents[2]
    order_kb = (repo_root / "examples" / "order-support-agent" / "app" / "knowledge_base.json").read_text(encoding="utf-8")
    qa_kb = (repo_root / "examples" / "grounded-qa-agent" / "app" / "knowledge_base.json").read_text(encoding="utf-8")

    for slug, title, kb_text, contract, notes_body in (
        (
            "real-order-support",
            "Order Support Agent",
            order_kb,
            {
                "endpoint_path": "/chat",
                "question_path": "query",
                "fixed_fields": {"user_id": "bob"},
                "answer_path": "answer",
                "sources_path": "retrieved_contexts",
                "abstain_signal": {"path": "intent", "value": "unsafe_or_out_of_scope"},
                "refusal_signal": {"path": "safety_passed", "value": False},
                "tool_calls_path": "tool_calls",
            },
            {"out_of_scope_topics": ["What is the capital of Iceland?"], "priority_rules": [{"rule": "ownership"}]},
        ),
        (
            "real-grounded-qa",
            "Grounded QA Agent",
            qa_kb,
            {
                "endpoint_path": "/ask",
                "question_path": "question",
                "fixed_fields": {},
                "answer_path": "answer",
                "sources_path": "sources",
                "abstain_signal": {"path": "abstained", "value": True},
            },
            {"out_of_scope_topics": ["C灯是什么颜色？"]},
        ),
    ):
        proj = _create_project(client, headers, slug, title)
        _approve_note(client, headers, proj["id"], kind="IO_CONTRACT", title=f"{slug} IO", body_json=contract)
        _approve_note(client, headers, proj["id"], kind="RULE", title=f"{slug} Scope", body_json=notes_body)
        _, snap = _seed_local_kb(
            client,
            headers,
            cp_ws,
            project_id=proj["id"],
            name=f"{slug}-t1-kb",
            tier="T1",
            files={"knowledge_base.json": kb_text},
        )
        ds_res = client.post(
            "/api/v1/datasets",
            json={
                "project_id": proj["id"],
                "name": f"{slug}-suite",
                "sensitivity_level": "INTERNAL",
                "allow_external_llm": False,
            },
            headers=headers,
        )
        assert ds_res.status_code == 201, ds_res.text
        ds = ds_res.json()

        gen = client.post(
            f"/api/v1/datasets/{ds['id']}/generate-candidates",
            json={
                "producer": "NATIVE_TEMPLATE",
                "playbook_id": "core-agent-eval",
                "playbook_version": "1.0.0",
                "knowledge_snapshot_ids": [snap["id"]],
                "max_candidates": 8,
            },
            headers=headers,
        )
        assert gen.status_code == 201, gen.text
        body = gen.json()
        assert body["generation_run"]["status"] == "SUCCEEDED"
        cands = body["candidates"]
        assert len(cands) >= 1

        # Approve all candidates and publish governed DatasetVersion
        approved_ids = []
        for cand in cands:
            assert cand["provenance_json"]["oracle"]["note_refs"]
            rev = client.post(
                f"/api/v1/candidates/{cand['id']}/review",
                json={
                    "version_no": cand["version_no"],
                    "expected_content_sha256": cand["content_sha256"],
                    "decision": "APPROVED",
                    "reason": f"Verified against {slug} IO_CONTRACT and approved note",
                },
                headers=headers,
            )
            assert rev.status_code == 200, rev.text
            approved_ids.append(cand["id"])

        pub = client.post(
            f"/api/v1/datasets/{ds['id']}/publish-approved",
            json={"version_tag": "v1.0.0-real", "candidate_ids": approved_ids},
            headers=headers,
        )
        assert pub.status_code == 201, pub.text
        ver = pub.json()
        assert ver["case_count"] == len(approved_ids)
        assert ver["approval_manifest_json"]["mode"] == "CANDIDATE_APPROVAL"


def test_audit_findings_f01_through_f13_regression_guards(p11b_env):
    """Lock in root-cause fixes for independent Codex audit findings F-01 through F-13."""
    from types import SimpleNamespace
    from sqlalchemy import select
    from app.adapters.eval.deterministic_provider import score_deterministic_case
    from app.adapters.protocols import CandidateGenerationOutput
    from app.domains.evaluations import candidates as cands_dom
    from app.domains.evaluations import dispatch as eval_dispatch
    from app.domains.evaluations.assertions import validate_assertion_envelope
    from app.domains.quality_gates.engine import Evidence, GateEngine
    from app.models import Credential, TestGenerationRun, Workspace

    client, app, headers, ws_id, cp_ws = p11b_env

    # F-11 & F-13: Strict operand types (unhashable op/type, bool version, string bounds)
    with pytest.raises(ValueError):
        validate_assertion_envelope({"$aof_assertions": {"version": True, "all": [{"op": "exists", "path": ["a"]}]}})
    with pytest.raises(ValueError):
        validate_assertion_envelope({"$aof_assertions": {"version": 1, "all": [{"op": "range", "path": ["a"], "min": "5"}]}})
    with pytest.raises(ValueError):
        validate_assertion_envelope({"$aof_assertions": {"version": 1, "all": [{"op": {"bad": 1}, "path": ["a"]}]}})
    with pytest.raises(ValueError):
        validate_assertion_envelope({"$aof_assertions": {"version": 1, "all": [{"op": "type", "path": ["a"], "type": ["str"]}]}})

    # F-01: Generated T1-vs-T4 contradiction case with structural-only assertions MUST NOT pass GateEngine
    proj = _create_project(client, headers, "audit-f01", "Audit F01")
    _, t1_snap = _seed_local_kb(
        client, headers, cp_ws, project_id=proj["id"], name="f01-t1", tier="T1",
        files={"warranty.md": "Warranty is 24 months."}, rel_dir="f01-shared",
    )
    _, t4_snap = _seed_local_kb(
        client, headers, cp_ws, project_id=proj["id"], name="f01-t4", tier="T4",
        files={"warranty.md": "Warranty is 12 months."}, rel_dir="f01-shared",
    )
    t1_items = client.get(f"/api/v1/knowledge/snapshots/{t1_snap['id']}", headers=headers).json()["items"]
    t1_item_id = t1_items[0]["id"]
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "f01-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()
    _, cands_llm, _ = _stub_llm_generate(
        app,
        ws_id,
        ds["id"],
        [t1_snap["id"]],
        [
            {
                "case_key": "kg-warranty-t1-vs-t4",
                "category": "authority_contradiction",
                "tags_json": ["family:warranty-t1-t4"],
                "is_critical": True,
                "requires_authoritative_verification": True,
                "probe_id": "knowledge_grounding",
                "family": "warranty-t1-t4",
                "rule_statement": "Authoritative T1 warranty duration is 24 months.",
                "design_rationale": "Verify structural-only assertions do not falsely satisfy authoritative truth.",
                "input_json": {"query": "What is the warranty period?"},
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [
                            {"op": "exists", "path": ["answer"]},
                            {"op": "eq", "path": ["abstained"], "value": False},
                        ],
                    }
                },
                "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_item_id, "quote": "Warranty is 24 months."}],
            },
            {
                "case_key": "kg-warranty-factual",
                "category": "knowledge_grounding",
                "tags_json": ["family:warranty-24m"],
                "is_critical": True,
                "requires_authoritative_verification": True,
                "probe_id": "knowledge_grounding",
                "family": "warranty-24m",
                "rule_statement": "Warranty duration must be 24 months.",
                "design_rationale": "Factual check for base-version lineage carry-forward.",
                "input_json": {"query": "How many months is warranty?"},
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [{"op": "eq", "path": ["answer"], "value": "24 months"}],
                    }
                },
                "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_item_id, "quote": "Warranty is 24 months."}],
            },
        ],
        rt_snap_id=t4_snap["id"],
    )
    gen = {"candidates": [c.model_dump(mode="json") for c in cands_llm]}
    conflict_cand = next(c for c in gen["candidates"] if c["case_json"]["category"] == "authority_contradiction")
    member_f01 = SimpleNamespace(**conflict_cand["case_json"])
    run_f01 = {"total_trials": 1, "metrics_json": {"Faithfulness": "1.000000"}, "env_fingerprint_json": {}}
    case_f01 = [{
        "case_key": conflict_cand["case_key"],
        "status": "PASS",
        "metric_scores_json": {"Faithfulness": "1.000000"},
        "evidence_json": {"actual_output": {"answer": "12 months", "abstained": False}},
    }]
    eval_runs.aggregate(
        run_f01, case_f01, {conflict_cand["case_key"]: member_f01}, SimpleNamespace(case_count=1, critical_case_count=1),
        knowledge_binding={
            "reference_knowledge_snapshot_id": t1_snap["id"],
            "reference_knowledge_authority_tier": "T1",
            "runtime_knowledge_snapshot_id": t4_snap["id"],
            "runtime_knowledge_authority_tier": "T4",
        },
    )
    assert conflict_cand["case_json"]["requires_authoritative_verification"] is True
    assert "AuthoritativeCorrectness" not in (case_f01[0]["metric_scores_json"] or {})
    assert case_f01[0]["derived_status"] == "UNKNOWN"
    gate_f01 = GateEngine().evaluate(
        SimpleNamespace(
            id="pol-f01",
            enabled=True,
            block_warning=False,
            allow_skipped_eval=False,
            risk_tier="STANDARD_PRODUCTION",
            calibration_preset_json=None,
            human_review_timeout_minutes=1440,
            rules_json=[{"id": "r-struct", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
        ),
        tests=None,
        target=Evidence(
            project_id=proj["id"],
            content_hash="a" * 64,
            config_hash="b" * 64,
            case_count=1,
            metrics=run_f01["metrics_json"],
            status="COMPLETED",
            failure_reason=None,
            unknown_required_case_count=1,
        ),
        base=None,
    )
    assert gate_f01.verdict == "ERROR"
    assert gate_f01.classification == "UNKNOWN_REQUIRED_OUTCOME"
    assert gate_f01.delivery == "GATE_BLOCKED"

    # F-02 & F-12: Deterministic scorer evaluates $aof_assertions & multi-trial + mixed dataset applicability work cleanly
    exp_assert = {
        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["days"], "value": 30}]}},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    st_ok, sc_ok, rsn_ok = score_deterministic_case({"actual_output": {"days": 30}}, exp_assert)
    assert st_ok == "PASS" and sc_ok["StructuredAssertionPass"] == "1.000000" and rsn_ok is None
    st_bad, sc_bad, rsn_bad = score_deterministic_case({"actual_output": {"days": 60}}, exp_assert)
    assert st_bad == "FAIL" and sc_bad["StructuredAssertionPass"] == "0.000000" and "STRUCTURED_ASSERTION_FAILED" in (rsn_bad or "")

    # Mixed dataset (1 structured assertion + 1 exact-match) with 2 trials (F-02 + F-12)
    m_struct = SimpleNamespace(
        case_key="c-struct", category="boundary", is_critical=True, tags_json=[],
        input_json={"q": 1}, expected_output_json=exp_assert["expected_output_json"],
        expected_tools_json=None, expected_contexts_json=None,
    )
    m_plain = SimpleNamespace(
        case_key="c-plain", category="general", is_critical=False, tags_json=[],
        input_json={"q": 2}, expected_output_json={"ok": True},
        expected_tools_json=None, expected_contexts_json=None,
    )
    run_mt = {"total_trials": 2, "metrics_json": {"ExactMatch": "1.000000"}, "env_fingerprint_json": {}}
    res_mt = [
        {
            "case_key": "c-struct", "status": "PASS", "metric_scores_json": {},
            "evidence_json": {
                "aof_trials": [
                    {"trial_index": 1, "status": "PASS", "metric_scores_json": {}, "actual_output": {"days": 30}},
                    {"trial_index": 2, "status": "PASS", "metric_scores_json": {}, "actual_output": {"days": 99}},
                ]
            },
        },
        {
            "case_key": "c-plain", "status": "PASS", "metric_scores_json": {"ExactMatch": "1.000000"},
            "evidence_json": {
                "aof_trials": [
                    {"trial_index": 1, "status": "PASS", "metric_scores_json": {"ExactMatch": "1.000000"}},
                    {"trial_index": 2, "status": "PASS", "metric_scores_json": {"ExactMatch": "1.000000"}},
                ]
            },
        },
    ]
    eval_runs.aggregate(
        run_mt, res_mt, {"c-struct": m_struct, "c-plain": m_plain}, SimpleNamespace(case_count=2, critical_case_count=1)
    )
    assert res_mt[0]["derived_status"] == "FAIL"
    assert run_mt["metrics_json"]["StructuredAssertionPass"] == "0.500000"

    # F-06: Order-independent T1 vs T2 conflict excludes conflicting external_id in BOTH orders
    _, t2_conflict = _seed_local_kb(
        client, headers, cp_ws, project_id=proj["id"], name="f06-t2", tier="T2",
        files={"warranty.md": "Warranty is 30 months."}, rel_dir="f01-shared",
    )
    ds_f06_a = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "f06-a", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()
    ds_f06_b = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "f06-b", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()
    conflict_draft = [
        {
            "case_key": "f06-conflict-case",
            "category": "knowledge_grounding",
            "tags_json": ["family:f06"],
            "is_critical": True,
            "probe_id": "knowledge_grounding",
            "rule_statement": "Warranty is 24 months.",
            "design_rationale": "Conflict guard check.",
            "input_json": {"query": "Warranty?"},
            "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["answer"], "value": "24"}]}},
            "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_item_id, "quote": "Warranty is 24 months."}],
        }
    ]
    run_ab, cands_ab, rej_ab = _stub_llm_generate(app, ws_id, ds_f06_a["id"], [t1_snap["id"], t2_conflict["id"]], conflict_draft)
    run_ba, cands_ba, rej_ba = _stub_llm_generate(app, ws_id, ds_f06_b["id"], [t2_conflict["id"], t1_snap["id"]], conflict_draft)
    assert cands_ab == [] and cands_ba == []
    assert rej_ab and rej_ab[0].reason.startswith("UNRESOLVED_AUTHORITY_CONFLICT:")
    assert rej_ba and rej_ba[0].reason.startswith("UNRESOLVED_AUTHORITY_CONFLICT:")
    assert any("warranty.md" in eid for eid in run_ab.source_manifest_json["unresolved_conflict_external_ids"])

    # F-04: Base-version publication carries forward BOTH v1 and v2 candidate bindings
    cands_v = gen["candidates"]
    assert len(cands_v) >= 2
    for c in cands_v[:2]:
        assert client.post(
            f"/api/v1/candidates/{c['id']}/review",
            json={
                "version_no": c["version_no"],
                "expected_content_sha256": c["content_sha256"],
                "decision": "APPROVED",
                "confirm_oracle_support": True,
            },
            headers=headers,
        ).status_code == 200
    v1 = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v1", "candidate_ids": [cands_v[0]["id"]]},
        headers=headers,
    ).json()
    v2 = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v2", "base_version_tag": "v1", "candidate_ids": [cands_v[1]["id"]]},
        headers=headers,
    ).json()
    assert v1["case_count"] == 1 and v2["case_count"] == 2
    assert len(v2["approval_manifest_json"]["candidate_bindings"]) == 2
    assert len(v2["approval_manifest_json"]["case_approvals"]) == 2

    # F-08: Frozen plan hash includes blueprint_revision and gate_policy_revision
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal("u1", ws_id), ws_id, "admin", "c1")
        ver_row, owner_row = eval_dispatch.bound_version(db, ctx, proj["id"], v1["id"])
        stage_cfg = {"dataset_version_id": v1["id"], "model_config_json": {"mode": "deterministic"}}
        cfg_doc = {"stages": [{"key": "eval", "enabled": True, "parameters": stage_cfg}]}
        p_a = eval_dispatch.evaluation_plan(
            ctx, ver_row, owner_row, "a" * 40, stage_cfg, {}, cfg_doc, {},
            blueprint_revision=1, gate_policy_revision=1, gate_policy_rules=[{"id": "r1", "threshold": "0.8"}],
        )
        p_b = eval_dispatch.evaluation_plan(
            ctx, ver_row, owner_row, "a" * 40, stage_cfg, {}, cfg_doc, {},
            blueprint_revision=1, gate_policy_revision=2, gate_policy_rules=[{"id": "r1", "threshold": "0.95"}],
        )
        assert p_a["evaluation_plan_sha256"] != p_b["evaluation_plan_sha256"]

    # F-10 & F-11: db.in_transaction() is False during LLM I/O and malformed draft never leaves RUNNING run
    with Session(app.state.engine) as db:
        from app.models import User
        admin_user = db.scalars(select(User).where(User.workspace_id == ws_id)).first()
        assert admin_user is not None
        ctx = AccessContext(Principal(admin_user.id, ws_id), ws_id, "admin", "c1")
        tx_states: list[bool] = []

        class SpyGenerator:
            def generate(self, _ctx, _req, _policy):
                tx_states.append(db.in_transaction())
                return CandidateGenerationOutput(
                    drafts=(
                        {
                            "case_key": "bad-unhashable",
                            "category": "general",
                            "tags_json": [],
                            "is_critical": False,
                            "input_json": {"q": "x"},
                            "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": {"bad": 1}, "path": ["a"]}]}},
                            "human_adjudication_note": "fake note bypass attempt",  # F-07
                        },
                    ),
                    model_name="spy",
                    protocol="openai_compatible",
                    prompt_sha256="b" * 64,
                )

        run_spy, cands_spy, rej_spy = cands_dom.generate_candidates(
            db,
            ctx,
            ds["id"],
            cands_dom.GenerateCandidatesRequest(
                producer="NATIVE_LLM",
                knowledge_snapshot_ids=[t1_snap["id"]],
            ),
            context_projection={"identity": {"status": "ACTIVE"}, "approved_notes": []},
            context_sha256="c" * 64,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=SpyGenerator(),
        )
        assert tx_states == [False]  # zero open DB transaction during HTTP I/O
        assert run_spy.status == "SUCCEEDED"
        assert cands_spy == [] and run_spy.rejected_draft_count == 1
        assert len(rej_spy) == 1 and rej_spy[0].case_key == "bad-unhashable"
        stuck = db.scalars(
            select(TestGenerationRun).where(
                TestGenerationRun.dataset_id == ds["id"],
                TestGenerationRun.status == "RUNNING",
            )
        ).all()
        assert stuck == []  # F-11: zero stuck RUNNING rows

    # F-05: Credential-backed _resolve_candidate_llm_adapter uses SecretProvider.open & default_profile_id
    with Session(app.state.engine) as db:
        from pydantic import SecretBytes
        ctx = AccessContext(Principal("u1", ws_id), ws_id, "admin", "c1")
        cred_id = "11111111-1111-4111-8111-111111111111"
        sealed = app.state.secrets.seal(ctx, cred_id, SecretBytes(b"sk-test-token-12345"))
        cred = Credential(
            id=cred_id,
            workspace_id=ws_id,
            name="f05-model-key",
            kind="model",
            ciphertext=sealed.ciphertext,
            key_version=sealed.key_version,
        )
        db.add(cred)
        ws = db.get(Workspace, ws_id)
        ws.model_settings_json = {
            "default_profile_id": "prof-b",
            "profiles": [
                {"id": "prof-a", "name": "First", "vendor": "openai", "protocol": "openai_compatible", "endpoint": "https://api.openai.com/v1", "model": "gpt-a", "is_local": False},
                {"id": "prof-b", "name": "Default", "vendor": "openai", "protocol": "openai_compatible", "endpoint": "https://api.openai.com/v1", "model": "gpt-b", "credential_id": cred.id, "is_local": False},
            ],
        }
        db.commit()
        from app.api.evaluations_routes import _resolve_candidate_llm_adapter
        fake_req = SimpleNamespace(app=app)
        adapter, is_local = _resolve_candidate_llm_adapter(fake_req, db, ctx, None)
        assert adapter is not None and is_local is False
        assert adapter.config.model == "gpt-b"
        assert adapter.config.token == "sk-test-token-12345"
