"""v1.7 tests for Test Agent independent NATIVE_LLM parameters, C-2 egress consolidation, and C-3 runs split."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import socket
from types import SimpleNamespace
from uuid import uuid4

import httpx
from pydantic import ValidationError
import pytest
from sqlalchemy.orm import Session

from app.adapters.ci import DispatchRejected, JenkinsAdapter
from app.adapters.llm import ModelConfig, ModelProviders
from app.adapters.protocols import (
    DiagnosticInput,
    EgressPolicy,
    PatchProposalInput,
    SourceFile,
)
from app.core.context import AccessContext, Principal
from app.core.redaction import Redactor
from app.domains.evaluations import (
    dispatch as eval_dispatch,
    egress as eval_egress,
    run_cache,
    run_evidence,
    run_ingestion,
    run_trials,
    runs as eval_runs,
)
from app.models import (
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    KnowledgeSnapshot,
    PipelineBlueprint,
    PipelineRun,
    ProjectContextNote,
    QualityGatePolicy,
)
from app.project_context import evaluate_transitive_egress as pctx_evaluate_transitive_egress
from app.schemas.evaluations import (
    NATIVE_LLM_DEFAULT_MAX_CANDIDATES,
    NATIVE_LLM_DEFAULT_MAX_TOKENS,
    NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS,
    NATIVE_TEMPLATE_DEFAULT_MAX_CANDIDATES,
    GenerateCandidatesRequest,
)
from tests.test_sut_contract_and_test_agent import (
    _approve_note,
    _dataset,
    _project,
    _seed_kb,
    env as p11b_http_env,  # noqa: F401
)


def test_generate_candidates_request_defaults_and_bounds():
    llm_default = GenerateCandidatesRequest(producer="NATIVE_LLM")
    assert llm_default.max_candidates == NATIVE_LLM_DEFAULT_MAX_CANDIDATES == 4
    assert llm_default.max_tokens == NATIVE_LLM_DEFAULT_MAX_TOKENS == 8192
    assert llm_default.timeout_seconds == NATIVE_LLM_DEFAULT_TIMEOUT_SECONDS == 120

    llm_low = GenerateCandidatesRequest(
        producer="NATIVE_LLM", max_candidates=1, max_tokens=512, timeout_seconds=15
    )
    assert (llm_low.max_candidates, llm_low.max_tokens, llm_low.timeout_seconds) == (1, 512, 15)

    llm_high = GenerateCandidatesRequest(
        producer="NATIVE_LLM", max_candidates=12, max_tokens=16384, timeout_seconds=300
    )
    assert (llm_high.max_candidates, llm_high.max_tokens, llm_high.timeout_seconds) == (
        12,
        16384,
        300,
    )

    tpl_default = GenerateCandidatesRequest(producer="NATIVE_TEMPLATE")
    assert tpl_default.max_candidates == NATIVE_TEMPLATE_DEFAULT_MAX_CANDIDATES == 12
    assert tpl_default.max_tokens is None
    assert tpl_default.timeout_seconds is None

    tpl_custom = GenerateCandidatesRequest(producer="NATIVE_TEMPLATE", max_candidates=15)
    assert tpl_custom.max_candidates == 15

    for invalid_payload in (
        {"producer": "NATIVE_LLM", "max_candidates": 0},
        {"producer": "NATIVE_LLM", "max_candidates": 13},
        {"producer": "NATIVE_LLM", "max_candidates": True},
        {"producer": "NATIVE_LLM", "max_tokens": 511},
        {"producer": "NATIVE_LLM", "max_tokens": 16385},
        {"producer": "NATIVE_LLM", "max_tokens": False},
        {"producer": "NATIVE_LLM", "timeout_seconds": 14},
        {"producer": "NATIVE_LLM", "timeout_seconds": 301},
        {"producer": "NATIVE_LLM", "timeout_seconds": True},
        {"producer": "NATIVE_TEMPLATE", "max_candidates": 0},
        {"producer": "NATIVE_TEMPLATE", "max_candidates": 51},
    ):
        with pytest.raises(ValidationError):
            GenerateCandidatesRequest.model_validate(invalid_payload)


def test_native_llm_params_thread_to_all_protocols_and_preserve_other_defaults(
    p11b_http_env,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    client, app, headers, ws_id, cp_ws = p11b_http_env
    proj = _project(client, headers, "v17-gen-params")
    ds = _dataset(client, headers, proj["id"], "v17-ds", allow_ext=True)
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
            "fixed_fields": {"tenant_id": "t1"},
            "answer_path": "answer",
            "decision_path": {"path": "decision", "accept_value": "ALLOW", "reject_value": "DENY"},
        },
    )
    t1_snap, t1_items = _seed_kb(
        client,
        headers,
        cp_ws,
        proj["id"],
        "t1-policy",
        "T1",
        {"returns.md": "Standard orders qualify for return within 30 days of delivery."},
    )

    r_models = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "default_profile_id": "p-openai",
            "profiles": [
                {
                    "id": "p-openai",
                    "name": "OpenAI",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://llm.example.test/v1",
                    "model": "gpt-test",
                    "is_local": False,
                    "supports_json_mode": True,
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

    captured_calls: list[dict] = []
    captured_timeouts: list[float | None] = []
    real_httpx_client = httpx.Client

    class _SpyClient(real_httpx_client):
        def __init__(self, *args, **kwargs):
            timeout_arg = kwargs.get("timeout")
            captured_timeouts.append(getattr(timeout_arg, "read", None))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.adapters.llm.httpx.Client", _SpyClient)

    call_counter = 0

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_counter
        call_counter += 1
        body = json.loads(request.content.decode("utf-8"))
        captured_calls.append({"path": request.url.path, "body": body})
        drafts = [
            {
                "case_key": f"p-{call_counter}-{i}",
                "category": "knowledge_grounding",
                "tags_json": [f"family:f-{call_counter}-{i}"],
                "is_critical": False,
                "probe_id": "knowledge_grounding",
                "rule_statement": "Standard orders qualify for return within 30 days of delivery.",
                "design_rationale": f"Check return window case {i}.",
                "grader_preference": "HYBRID",
                "input_json": {"query": f"Return window question {call_counter}-{i}?", "tenant_id": "t1"},
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [
                            {"op": "type", "path": ["answer"], "type": "string"},
                            {"op": "eq", "path": ["decision"], "value": "ALLOW"},
                        ],
                    }
                },
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "oracle_refs": [
                    {
                        "snapshot_id": t1_snap["id"],
                        "item_id": t1_items[0]["id"],
                        "quote": "Standard orders qualify for return within 30 days of delivery.",
                    }
                ],
            }
            for i in range(3)
        ]
        draft_json = json.dumps({"drafts": drafts})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": draft_json}, "finish_reason": "stop"}]},
            )
        if request.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"content": [{"type": "text", "text": draft_json}], "stop_reason": "end_turn"},
            )
        if ":generateContent" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": draft_json}]}, "finishReason": "STOP"}
                    ]
                },
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    app.state.llm = ModelProviders(transport=httpx.MockTransport(_mock_handler))
    assert app.state.llm.diagnose_max_tokens == 4096
    assert app.state.llm.diagnose_timeout_seconds == 60.0
    assert app.state.llm.remediation_timeout_seconds == 120.0

    # 1. Default NATIVE_LLM call -> 4 candidates, 8192 max_tokens, 120s timeout
    r_def = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-openai",
            "knowledge_snapshot_ids": [t1_snap["id"]],
        },
    )
    assert r_def.status_code == 201, r_def.text
    cfg_def = r_def.json()["generation_run"]["generation_config_json"]
    assert cfg_def["max_candidates"] == 4
    assert cfg_def["max_tokens"] == 8192
    assert cfg_def["timeout_seconds"] == 120
    assert captured_calls[-1]["body"]["max_tokens"] == 8192
    assert '"max_candidates":4' in captured_calls[-1]["body"]["messages"][1]["content"]
    assert captured_timeouts[-1] == 120.0

    # 2. Explicit overrides on OpenAI -> max_candidates=2 caps 3 drafts -> 1 rejected
    r_oa = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-openai",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 2,
            "max_tokens": 2048,
            "timeout_seconds": 45,
        },
    )
    assert r_oa.status_code == 201, r_oa.text
    assert len(r_oa.json()["candidates"]) == 2, r_oa.json()
    assert any(r["reason"] == "MAX_CANDIDATES_EXCEEDED" for r in r_oa.json()["rejected"])
    assert captured_calls[-1]["body"]["max_tokens"] == 2048
    assert captured_timeouts[-1] == 45.0

    # 3. Explicit overrides on Anthropic
    r_anth = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-anthropic",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 1,
            "max_tokens": 1024,
            "timeout_seconds": 30,
        },
    )
    assert r_anth.status_code == 201, r_anth.text
    assert captured_calls[-1]["body"]["max_tokens"] == 1024
    assert captured_timeouts[-1] == 30.0

    # 4. Explicit overrides on Gemini
    r_gem = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={
            "producer": "NATIVE_LLM",
            "model_profile_id": "p-gemini",
            "knowledge_snapshot_ids": [t1_snap["id"]],
            "max_candidates": 1,
            "max_tokens": 3072,
            "timeout_seconds": 75,
        },
    )
    assert r_gem.status_code == 201, r_gem.text
    assert captured_calls[-1]["body"]["generationConfig"]["maxOutputTokens"] == 3072
    assert captured_timeouts[-1] == 75.0

    # 5. Out-of-bounds parameters rejected with 422
    for bad_body in (
        {"producer": "NATIVE_LLM", "max_candidates": 13},
        {"producer": "NATIVE_LLM", "max_tokens": 256},
        {"producer": "NATIVE_LLM", "max_tokens": 32768},
        {"producer": "NATIVE_LLM", "timeout_seconds": 10},
        {"producer": "NATIVE_LLM", "timeout_seconds": 600},
    ):
        resp = client.post(
            f"/api/v1/datasets/{ds['id']}/generate-candidates",
            headers=headers,
            json=bad_body,
        )
        assert resp.status_code == 422, bad_body

    # 6. Shared app.state.llm defaults for diagnostics & remediation remain 100% untouched!
    assert app.state.llm.diagnose_max_tokens == 4096
    assert app.state.llm.diagnose_timeout_seconds == 60.0
    assert app.state.llm.remediation_timeout_seconds == 120.0

    other_calls: list[dict] = []

    def _other_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        other_calls.append(body)
        if "unified diff" in body["messages"][0]["content"]:
            content = json.dumps({"summary": "minimal fix", "patch_unified_diff": ""})
        else:
            content = json.dumps(
                {
                    "hypotheses": ["Timeout"],
                    "root_cause_category": "runtime",
                    "confidence": None,
                    "recommended_fixes": ["Retry"],
                    "suggested_cases": [],
                }
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
        )

    other_providers = ModelProviders(transport=httpx.MockTransport(_other_handler))
    other_adapter = other_providers.configured(
        ModelConfig("https://llm.example.test/v1", "gpt-test", None, None, is_local=False),
        Redactor([]),
    )
    ctx = AccessContext(Principal("u1", ws_id), ws_id, "admin", "corr-iso")
    other_adapter.diagnose(ctx, DiagnosticInput({"status": "FAILED"}, ()), EgressPolicy("model", True))
    assert other_calls[-1]["max_tokens"] == 4096
    assert captured_timeouts[-1] == 60.0

    other_adapter.propose_patch(
        ctx,
        PatchProposalInput(
            model_profile_id="p-openai",
            base_commit_sha="a" * 40,
            diagnostic=DiagnosticInput({"status": "FAILED"}, ()),
            source_files=(SourceFile("app.py", b"print('ok')\n"),),
        ),
        EgressPolicy("model", True),
    )
    assert other_calls[-1]["max_tokens"] == 16384
    assert captured_timeouts[-1] == 120.0

    # 7. NATIVE_TEMPLATE leaves max_tokens and timeout_seconds unset in generation_config_json
    r_tpl = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        headers=headers,
        json={"producer": "NATIVE_TEMPLATE"},
    )
    assert r_tpl.status_code == 201, r_tpl.text
    cfg_tpl = r_tpl.json()["generation_run"]["generation_config_json"]
    assert cfg_tpl["max_candidates"] == 12
    assert cfg_tpl["max_tokens"] is None
    assert cfg_tpl["timeout_seconds"] is None


def test_c2_authoritative_egress_frozen_ceiling_and_live_tightening_parity(
    p11b_http_env,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    client, app, headers, ws_id, cp_ws = p11b_http_env
    # Single authoritative function shared between evaluations.egress and project_context/dispatch
    assert pctx_evaluate_transitive_egress is eval_egress.evaluate_transitive_egress
    assert eval_dispatch.effective_external_llm is eval_egress.effective_external_llm

    # Pure frozen ceiling + live tightening checks
    ds_allow = SimpleNamespace(allow_external_llm=True)
    ds_deny = SimpleNamespace(allow_external_llm=False)
    ver_frozen_deny = SimpleNamespace(approval_manifest_json={"inherited_allow_external_llm": False})
    ver_allow = SimpleNamespace(approval_manifest_json={"inherited_allow_external_llm": True})

    assert eval_egress.effective_external_llm(ds_allow, {}, ver_frozen_deny) is False
    assert eval_egress.effective_external_llm(ds_deny, {}, ver_allow) is False
    assert eval_egress.effective_external_llm(
        ds_allow, {"knowledge_allow_external_llm": False}, ver_allow
    ) is False
    assert eval_egress.effective_external_llm(
        ds_allow, {"knowledge_allow_external_llm": True}, ver_allow
    ) is True

    # Provision real workspace external LLM, project, dataset, snapshots, note, and versions
    r_put_models = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "default_profile_id": "p-ext",
            "profiles": [
                {
                    "id": "p-ext",
                    "name": "External",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://llm.example.test/v1",
                    "model": "gpt-test",
                    "is_local": False,
                }
            ],
        },
    )
    assert r_put_models.status_code == 200, r_put_models.text
    proj = _project(client, headers, "c2-egress-proj")
    ds_pub = _dataset(client, headers, proj["id"], "c2-pub-ds", allow_ext=True)
    snap_ok, _ = _seed_kb(
        client, headers, cp_ws, proj["id"], "c2-snap-ok", "T1", {"a.md": "ok"}
    )
    sub_denied = cp_ws / "c2-snap-denied"
    sub_denied.mkdir(parents=True, exist_ok=True)
    (sub_denied / "b.md").write_text("secret", encoding="utf-8")
    src_denied = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": proj["id"],
            "name": "c2-snap-denied",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "sensitivity_level": "RESTRICTED",
            "allow_external_llm": False,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_ws.parent.name,
                "relative_path": "c2-snap-denied",
            },
        },
        headers=headers,
    ).json()
    snap_restricted = client.post(
        f"/api/v1/knowledge/sources/{src_denied['id']}/snapshots",
        json={},
        headers=headers,
    ).json()
    note_ok = _approve_note(
        client,
        headers,
        proj["id"],
        kind="RULE",
        title="Allowed rule",
        body={"text": "ok"},
        allow_ext=True,
    )
    note_restricted = _approve_note(
        client,
        headers,
        proj["id"],
        kind="RULE",
        title="Restricted rule",
        body={"text": "internal"},
        allow_ext=False,
    )

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal("u1", ws_id), ws_id, "admin", "corr-c2")
        ver_allowed = EvalDatasetVersion(
            id=str(uuid4()),
            workspace_id=ws_id,
            dataset_id=ds_pub["id"],
            version_tag="v-allowed",
            content_sha256="1" * 64,
            case_count=1,
            critical_case_count=0,
            approval_manifest_json={
                "inherited_allow_external_llm": True,
                "knowledge_snapshot_ids": [snap_ok["id"]],
            },
        )
        ver_frozen_restricted = EvalDatasetVersion(
            id=str(uuid4()),
            workspace_id=ws_id,
            dataset_id=ds_pub["id"],
            version_tag="v-frozen-restricted",
            content_sha256="2" * 64,
            case_count=1,
            critical_case_count=0,
            approval_manifest_json={
                "inherited_allow_external_llm": False,
                "knowledge_snapshot_ids": [snap_ok["id"]],
            },
        )
        db.add_all([ver_allowed, ver_frozen_restricted])
        db.flush()

        ci_adapter = JenkinsAdapter(app.state.sessions, app.state.secrets)
        bp_stub = SimpleNamespace(project_id=proj["id"])

        # Allowed baseline
        v_ok = eval_egress.resolve_eval_version_egress(
            db, ctx, project_id=proj["id"], dataset_version_id=ver_allowed.id
        )
        assert v_ok.allowed is True and v_ok.reason == "AUTHORIZED"
        assert (
            ci_adapter._effective_eval_egress(
                db, ctx, bp_stub, {"dataset_version_id": ver_allowed.id}, {}
            )
            is True
        )

        # Frozen ceiling blocks even though live dataset & snapshot allow external LLM
        v_frozen = eval_egress.resolve_eval_version_egress(
            db, ctx, project_id=proj["id"], dataset_version_id=ver_frozen_restricted.id
        )
        assert v_frozen.allowed is False and v_frozen.reason == "VERSION_EGRESS_RESTRICTED"
        assert (
            ci_adapter._effective_eval_egress(
                db, ctx, bp_stub, {"dataset_version_id": ver_frozen_restricted.id}, {}
            )
            is False
        )

        # Extra restricted snapshot tightens live
        v_extra = eval_egress.resolve_eval_version_egress(
            db,
            ctx,
            project_id=proj["id"],
            dataset_version_id=ver_allowed.id,
            extra_snapshot_ids=[snap_restricted["id"]],
        )
        assert v_extra.allowed is False and v_extra.reason == "KNOWLEDGE_EGRESS_RESTRICTED"
        assert (
            ci_adapter._effective_eval_egress(
                db,
                ctx,
                bp_stub,
                {
                    "dataset_version_id": ver_allowed.id,
                    "reference_knowledge_snapshot_id": snap_restricted["id"],
                },
                {},
            )
            is False
        )

        # Missing snapshot and unknown version fail closed & raise DispatchRejected in JenkinsAdapter
        missing_snap_id = str(uuid4())
        v_miss_snap = eval_egress.resolve_eval_version_egress(
            db,
            ctx,
            project_id=proj["id"],
            dataset_version_id=ver_allowed.id,
            extra_snapshot_ids=[missing_snap_id],
        )
        assert v_miss_snap.allowed is False and v_miss_snap.reason == "UNKNOWN_KNOWLEDGE_SNAPSHOT"
        with pytest.raises(DispatchRejected, match="Unknown evaluation knowledge snapshot"):
            ci_adapter._effective_eval_egress(
                db,
                ctx,
                bp_stub,
                {
                    "dataset_version_id": ver_allowed.id,
                    "reference_knowledge_snapshot_id": missing_snap_id,
                },
                {},
            )

        with pytest.raises(DispatchRejected, match="Unknown evaluation dataset"):
            ci_adapter._effective_eval_egress(
                db, ctx, bp_stub, {"dataset_version_id": str(uuid4())}, {}
            )

        # Full transitive egress decision checks (including frozen version ceiling & notes)
        t_ok = eval_egress.evaluate_transitive_egress(
            db,
            ctx,
            project_id=proj["id"],
            project_status="ACTIVE",
            stack_commit_sha="a" * 40,
            has_bindings=False,
            missing_binding_digest=False,
            dataset_ids=[ds_pub["id"]],
            dataset_version_ids=[ver_allowed.id],
            knowledge_snapshot_ids=[snap_ok["id"]],
            note_ids=[note_ok["id"]],
        )
        assert t_ok.external_llm_allowed is True and t_ok.reason == "AUTHORIZED"

        t_frozen = eval_egress.evaluate_transitive_egress(
            db,
            ctx,
            project_id=proj["id"],
            project_status="ACTIVE",
            stack_commit_sha="a" * 40,
            has_bindings=False,
            missing_binding_digest=False,
            dataset_ids=[ds_pub["id"]],
            dataset_version_ids=[ver_frozen_restricted.id],
            knowledge_snapshot_ids=[snap_ok["id"]],
            note_ids=[note_ok["id"]],
        )
        assert t_frozen.external_llm_allowed is False
        assert t_frozen.reason == "DATASET_EGRESS_RESTRICTED"

        t_note_deny = eval_egress.evaluate_transitive_egress(
            db,
            ctx,
            project_id=proj["id"],
            project_status="ACTIVE",
            stack_commit_sha="a" * 40,
            has_bindings=False,
            missing_binding_digest=False,
            dataset_ids=[ds_pub["id"]],
            knowledge_snapshot_ids=[snap_ok["id"]],
            note_ids=[note_restricted["id"]],
        )
        assert t_note_deny.external_llm_allowed is False
        assert t_note_deny.reason == "MEMORY_EGRESS_RESTRICTED"

        t_local = eval_egress.evaluate_transitive_egress(
            db,
            ctx,
            project_id=proj["id"],
            project_status="ARCHIVED",
            stack_commit_sha=None,
            has_bindings=False,
            missing_binding_digest=True,
            dataset_ids=[ds_pub["id"]],
            knowledge_snapshot_ids=[snap_restricted["id"]],
            note_ids=[note_restricted["id"]],
            destination_is_local=True,
        )
        assert t_local.external_llm_allowed is True
        assert t_local.reason == "LOCAL_DESTINATION_AUTHORIZED"

        # Live tightening: flipping snapshot_ok.allow_external_llm -> False immediately denies
        snap_row = db.get(KnowledgeSnapshot, snap_ok["id"])
        assert snap_row is not None
        snap_row.allow_external_llm = False
        db.flush()
        v_tightened = eval_egress.resolve_eval_version_egress(
            db, ctx, project_id=proj["id"], dataset_version_id=ver_allowed.id
        )
        assert v_tightened.allowed is False and v_tightened.reason == "KNOWLEDGE_EGRESS_RESTRICTED"
        snap_row.allow_external_llm = True
        db.flush()

        # Live tightening: flipping dataset.allow_external_llm -> False immediately denies
        ds_row = db.get(EvalDataset, ds_pub["id"])
        assert ds_row is not None
        ds_row.allow_external_llm = False
        db.flush()
        v_ds_tight = eval_egress.resolve_eval_version_egress(
            db, ctx, project_id=proj["id"], dataset_version_id=ver_allowed.id
        )
        assert v_ds_tight.allowed is False and v_ds_tight.reason == "DATASET_EGRESS_RESTRICTED"
        ds_row.allow_external_llm = True
        db.flush()

        # Diagnostics run-lineage helper check (eval_runs_allow_external_llm)
        bp = PipelineBlueprint(
            id=str(uuid4()),
            workspace_id=ws_id,
            project_id=proj["id"],
            revision=1,
            stage_config_json={"stages": []},
            rendered_jenkinsfile="",
            existing_jenkinsfile_mode="GENERATED",
            template_version="v1",
        )
        pol = QualityGatePolicy(
            id=str(uuid4()),
            workspace_id=ws_id,
            project_id=proj["id"],
            revision=2,
            enabled=True,
            block_warning=False,
            rules_json=[],
        )
        pr = PipelineRun(
            id=str(uuid4()),
            workspace_id=ws_id,
            project_id=proj["id"],
            blueprint_id=bp.id,
            policy_id=pol.id,
            trigger_type="MANUAL",
            branch="main",
            commit_sha="a" * 40,
            parameters_json={},
            status="SUCCEEDED",
            client_run_token=f"tok-{uuid4().hex}",
        )
        er = EvalRun(
            id=str(uuid4()),
            workspace_id=ws_id,
            project_id=proj["id"],
            pipeline_run_id=pr.id,
            dataset_version_id=ver_allowed.id,
            commit_sha="a" * 40,
            evaluator_type="platform",
            evaluator_version="1",
            eval_config_hash="3" * 64,
            trial_index=1,
            total_trials=1,
            status="COMPLETED",
            reference_knowledge_snapshot_id=snap_ok["id"],
        )
        db.add_all([bp, pol])
        db.flush()
        db.add(pr)
        db.flush()
        db.add(er)
        db.flush()

        # With note_restricted approved on project, check_approved_notes=True denies; False allows
        assert (
            eval_egress.eval_runs_allow_external_llm(
                db,
                ctx,
                project_id=proj["id"],
                eval_run_ids=[er.id],
                stage_version_ids=[ver_allowed.id],
                check_approved_notes=True,
            )
            is False
        )
        assert (
            eval_egress.eval_runs_allow_external_llm(
                db,
                ctx,
                project_id=proj["id"],
                eval_run_ids=[er.id],
                stage_version_ids=[ver_allowed.id],
                check_approved_notes=False,
            )
            is True
        )
        # Restricted frozen stage version denies even without notes
        assert (
            eval_egress.eval_runs_allow_external_llm(
                db,
                ctx,
                project_id=proj["id"],
                eval_run_ids=[er.id],
                stage_version_ids=[ver_frozen_restricted.id],
                check_approved_notes=False,
            )
            is False
        )
        # Unapproving restricted note allows check_approved_notes=True
        note_row = db.get(ProjectContextNote, note_restricted["id"])
        assert note_row is not None
        note_row.review_status = "REJECTED"
        db.flush()
        assert (
            eval_egress.eval_runs_allow_external_llm(
                db,
                ctx,
                project_id=proj["id"],
                eval_run_ids=[er.id],
                stage_version_ids=[ver_allowed.id],
                check_approved_notes=True,
            )
            is True
        )


def test_c3_runs_modular_split_exports_and_acyclic_graph():
    eval_dir = Path(__file__).resolve().parents[1] / "app" / "domains" / "evaluations"
    split_modules = ("run_evidence", "run_trials", "run_cache", "run_ingestion", "runs")
    for mod_name in split_modules:
        assert (eval_dir / f"{mod_name}.py").is_file()

    # runs.py facade stays concise
    runs_loc = len((eval_dir / "runs.py").read_text(encoding="utf-8").splitlines())
    assert runs_loc < 300, f"runs.py facade unexpectedly large: {runs_loc} LOC"

    # Zero shallow pass-through wrappers: re-exported symbols share exact object identity
    assert eval_runs.import_report is run_ingestion.import_report
    assert eval_runs.import_attested_report is run_ingestion.import_attested_report
    assert eval_runs.resolve_run_eval_for_gate is run_ingestion.resolve_run_eval_for_gate
    assert eval_runs.pre_store_wire_v2_observations is run_ingestion.pre_store_wire_v2_observations
    assert eval_runs.store_observation_artifacts_outside_tx is run_ingestion.store_observation_artifacts_outside_tx
    assert eval_runs.clean is run_ingestion.clean
    assert eval_runs.aggregate is run_trials.aggregate
    assert eval_runs.applicable_results is run_trials.applicable_results
    assert (
        eval_runs.compute_deterministic_short_circuit_bounds
        is run_trials.compute_deterministic_short_circuit_bounds
    )
    assert eval_runs.results_query is run_trials.results_query
    assert eval_runs.materialize_cached_run is run_cache.materialize_cached_run
    assert eval_runs.evidence_digest is run_cache.evidence_digest
    assert eval_runs.project_fields is run_cache.project_fields
    assert eval_runs.load_run is run_cache.load_run
    assert eval_runs.RUN_FIELDS is run_cache.RUN_FIELDS
    assert eval_runs.CASE_FIELDS is run_cache.CASE_FIELDS
    assert eval_runs.load_authoritative_source_maps is run_evidence.load_authoritative_source_maps
    assert eval_runs._derive_case_evidence is run_evidence._derive_case_evidence

    # Strict DAG check across internal run_* modules (and none imports runs)
    graph: dict[str, set[str]] = {m: set() for m in split_modules}
    for mod_name in split_modules:
        tree = ast.parse((eval_dir / f"{mod_name}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in graph:
                graph[mod_name].add(node.module)
    for sub in ("run_evidence", "run_trials", "run_cache", "run_ingestion"):
        assert "runs" not in graph[sub], f"{sub} must not import facade runs.py"

    state: dict[str, int] = {}
    cycles: list[list[str]] = []

    def _dfs(node: str, trail: list[str]) -> None:
        state[node] = 1
        for nxt in sorted(graph[node]):
            if state.get(nxt, 0) == 1:
                cycles.append([*trail[trail.index(nxt) :], nxt])
            elif state.get(nxt, 0) == 0:
                _dfs(nxt, [*trail, nxt])
        state[node] = 2

    for mod_name in sorted(graph):
        if state.get(mod_name, 0) == 0:
            _dfs(mod_name, [mod_name])
    assert not cycles, f"Cycle detected in evaluations/run_* modules: {cycles}"
