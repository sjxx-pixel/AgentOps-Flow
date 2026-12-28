"""Behavioral contract tests for unified evaluation status, authoritative verification, and gate semantics."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.eval.deterministic_provider import (
    SUTRawResponse,
    compute_full_dataset_sha256,
)
from test_v14b_attested_execution import build_signed_wire_v2_report
from app.adapters.protocols import EvalBinding
from app.core.attestation import LocalEd25519Signer, VerifierKeyRing
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import Redactor
from app.domains.deployments.releases import recheck_delivery_gate
from app.domains.evaluations import datasets as eval_datasets
from app.domains.evaluations import dispatch as eval_dispatch
from app.domains.evaluations import executions as eval_execs
from app.domains.evaluations import runs as eval_runs
from app.domains.pipelines.runs import advance
from app.domains.quality_gates.policy import evaluate_run_gate
from app.domains.quality_gates.reviews import (
    adjudicate_gate_review,
    ensure_pending_review,
    resolve_review_triggers_for_decision,
    settle_pending_review_timeout_for_run,
)
from app.main import create_app
from app.models import (
    DeploymentEnvironment,
    EvalCase,
    EvalCaseResult,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
    User,
)
from app.models.base import utcnow


@pytest.fixture
def gate_env(tmp_path: Path):
    cp_base = tmp_path / "knowledge_roots"
    cp_base.mkdir()
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'gate_semantics.db'}",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_subject="admin",
        bootstrap_admin_password="GateSemanticsPassword1!",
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
            json={"subject": "admin", "password": "GateSemanticsPassword1!"},
            headers={"X-Workspace-Id": ws_id},
        )
        assert login.status_code == 200, login.text
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "X-Workspace-Id": ws_id,
        }
        with Session(app.state.engine) as db:
            admin = db.scalars(select(User).where(User.workspace_id == ws_id)).first()
            assert admin is not None
            admin_id = admin.id
        yield client, app, headers, ws_id, admin_id, cp_ws


def _create_project(client: TestClient, headers: dict[str, str], slug: str) -> dict[str, Any]:
    res = client.post(
        "/api/v1/projects",
        json={"slug": slug, "name": slug},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()


def _create_snapshot(
    client: TestClient,
    headers: dict[str, str],
    cp_ws: Path,
    *,
    project_id: str,
    name: str,
    tier: str,
    files: dict[str, str],
    rel_dir: str | None = None,
) -> dict[str, Any]:
    folder = rel_dir or name
    sub = cp_ws / folder
    sub.mkdir(parents=True, exist_ok=True)
    for fname, body in files.items():
        (sub / fname).write_text(body, encoding="utf-8")
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": project_id,
            "name": name,
            "connector_kind": "LOCAL_FILE",
            "authority_tier": tier,
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_ws.parent.name,
                "relative_path": folder,
            },
        },
        headers=headers,
    )
    assert src.status_code == 201, src.text
    snap = client.post(
        f"/api/v1/knowledge/sources/{src.json()['id']}/snapshots",
        json={},
        headers=headers,
    )
    assert snap.status_code == 201, snap.text
    return snap.json()


def _seed_run_and_policy(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    dataset_version_id: str,
    *,
    rules_json: list[dict[str, Any]],
    enabled: bool = True,
    execution_mode: str = "LEGACY_INLINE",
    reference_snapshot_id: str | None = None,
    runtime_snapshot_id: str | None = None,
    status: str = "GATE_EVALUATING",
) -> tuple[PipelineBlueprint, PipelineRun, QualityGatePolicy]:
    eval_params: dict[str, Any] = {
        "dataset_version_id": dataset_version_id,
        "execution_mode": execution_mode,
        "total_trials": 1,
        "eval_config_hash": "e" * 64,
        "model_config_json": {"mode": "deterministic"},
    }
    if execution_mode == "PLATFORM_ATTESTED":
        eval_params["sut_artifact_sha256"] = "d" * 64
    if reference_snapshot_id:
        eval_params["reference_knowledge_snapshot_id"] = reference_snapshot_id
    if runtime_snapshot_id:
        eval_params["runtime_knowledge_snapshot_id"] = runtime_snapshot_id
    stage_cfg = {
        "stages": [
            {"key": "checkout", "enabled": True, "parameters": {}},
            {"key": "eval", "enabled": True, "parameters": eval_params},
            {"key": "gate", "enabled": True, "parameters": {}},
        ]
    }
    bp_rev = len(
        list(
            db.scalars(
                select(PipelineBlueprint.id).where(
                    PipelineBlueprint.workspace_id == ctx.workspace_id,
                    PipelineBlueprint.project_id == project_id,
                )
            )
        )
    ) + 1
    bp = PipelineBlueprint(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        revision=bp_rev,
        stage_config_json=stage_cfg,
        existing_jenkinsfile_mode="GENERATED",
        rendered_jenkinsfile="pipeline {}",
        template_version="v1",
    )
    db.add(bp)
    db.flush()
    pol_rev = len(
        list(
            db.scalars(
                select(QualityGatePolicy.id).where(
                    QualityGatePolicy.workspace_id == ctx.workspace_id,
                    QualityGatePolicy.project_id == project_id,
                )
            )
        )
    ) + 1
    policy = QualityGatePolicy(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        revision=pol_rev,
        enabled=enabled,
        block_warning=False,
        allow_skipped_eval=False,
        risk_tier="STANDARD_PRODUCTION",
        rules_json=list(rules_json),
    )
    db.add(policy)
    db.flush()
    plan = eval_dispatch.plan_evaluation(
        db,
        ctx,
        project_id,
        "a" * 40,
        stage_cfg,
        policy.rules_json,
        parameters_json={},
        blueprint_revision=bp.revision,
        gate_policy_revision=policy.revision,
    )
    prun = PipelineRun(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        blueprint_id=bp.id,
        policy_id=policy.id,
        trigger_type="MANUAL",
        branch="main",
        commit_sha="a" * 40,
        status=status,
        client_run_token=f"tok-{uuid4().hex[:10]}",
        parameters_json={},
        eval_plan_json=plan,
    )
    db.add(prun)
    db.flush()
    return bp, prun, policy


def _build_report_bytes(
    prun: PipelineRun,
    dataset_version_id: str,
    cases_payload: list[dict[str, Any]],
    run_metrics: dict[str, Any],
) -> bytes:
    normalized_cases = [
        {
            "actual_output_artifact_id": None,
            "actual_tools_json": None,
            "latency_ms": None,
            "tokens": None,
            "cost_usd": None,
            "failure_reason": None,
            **case,
        }
        for case in cases_payload
    ]
    payload = {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": prun.id,
            "dataset_version_id": dataset_version_id,
            "commit_sha": prun.commit_sha,
            "prompt_version": None,
            "evaluator_type": "unified-json",
            "evaluator_version": "1.0.0",
            "eval_config_hash": "e" * 64,
            "model_config_json": {"mode": "deterministic"},
            "env_fingerprint_json": {},
            "trial_index": 1,
            "total_trials": 1,
            "metrics_json": run_metrics,
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
            "status": "COMPLETED",
            "failure_reason": None,
        },
        "cases": normalized_cases,
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_authoritative_verification_flag_is_typed_and_hash_bound(gate_env):
    """requires_authoritative_verification is an explicit typed contract covered by approval and version hashes."""
    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, "typed-auth-flag")
    t1_snap = _create_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="typed-t1",
        tier="T1",
        files={"policy.md": "Refund window is 30 days."},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "typed-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()

    # 1. Candidate approval hash covers requires_authoritative_verification; changing it invalidates approval.
    from app.adapters.protocols import CandidateGenerationOutput
    from app.domains.evaluations import candidates as cands_dom

    t1_items = client.get(f"/api/v1/knowledge/snapshots/{t1_snap['id']}", headers=headers).json()["items"]

    class _StubGen:
        def generate(self, _ctx, _req, _policy):
            return CandidateGenerationOutput(
                drafts=(
                    {
                        "case_key": "kg-policy-1",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:policy"],
                        "is_critical": True,
                        "requires_authoritative_verification": True,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "Refund window is 30 days.",
                        "design_rationale": "Verify typed requires_authoritative_verification flag hash binding.",
                        "input_json": {"query": "What is the refund window?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}]}},
                        "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_items[0]["id"], "quote": "Refund window is 30 days."}],
                    },
                ),
                prompt_sha256="a" * 64,
                model_name="stub",
                protocol="openai_compatible",
            )

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-typed-flag")
        _, cand_rows, _ = cands_dom.generate_candidates(
            db, ctx, ds["id"],
            cands_dom.GenerateCandidatesRequest(producer="NATIVE_LLM", knowledge_snapshot_ids=[t1_snap["id"]]),
            context_projection={"identity": {"status": "ACTIVE"}, "approved_notes": []},
            context_sha256="c" * 64,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_StubGen(),
        )
    kg_cand = cand_rows[0].model_dump(mode="json")
    assert kg_cand["case_json"]["requires_authoritative_verification"] is True
    approved = client.post(
        f"/api/v1/candidates/{kg_cand['id']}/review",
        json={
            "version_no": kg_cand["version_no"],
            "expected_content_sha256": kg_cand["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
        },
        headers=headers,
    ).json()
    assert approved["approval_status"] == "APPROVED"

    edited = client.patch(
        f"/api/v1/candidates/{approved['id']}",
        json={
            "version_no": approved["version_no"],
            "case": {
                **approved["case_json"],
                "requires_authoritative_verification": False,
            },
        },
        headers=headers,
    ).json()
    assert edited["approval_status"] == "DRAFT"
    assert edited["approved_content_sha256"] is None
    assert edited["content_sha256"] != approved["content_sha256"]

    # 2. Dataset version content_sha256 & approval_manifest_json bind requires_authoritative_verification immutably.
    case_req_true = {
        "case_key": "generic-name-but-required",
        "category": "general",
        "tags_json": [],
        "is_critical": False,
        "requires_authoritative_verification": True,
        "input_json": {"q": "What is the refund window?"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "exists", "path": ["answer"]}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    case_string_only = {
        "case_key": "string-labels-but-not-required",
        "category": "authority_contradiction",
        "tags_json": ["ac86:t1-vs-t4"],
        "is_critical": False,
        "requires_authoritative_verification": False,
        "input_json": {"q": "Ping"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "exists", "path": ["answer"]}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": ["policy.md"],
    }
    v1 = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [case_req_true, case_string_only]},
        headers=headers,
    )
    assert v1.status_code == 201, v1.text
    v1_body = v1.json()

    # Re-publishing the same tag with flipped requires_authoritative_verification MUST fail with 409 Conflict.
    tampered = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v1",
            "cases": [
                {**case_req_true, "requires_authoritative_verification": False},
                case_string_only,
            ],
        },
        headers=headers,
    )
    assert tampered.status_code == 409

    # Export preserves the explicit flag and round-trips identically.
    exported = client.get(f"/api/v1/datasets/{ds['id']}/versions/v1/export", headers=headers).json()
    by_key = {c["case_key"]: c for c in exported["cases"]}
    assert by_key["generic-name-but-required"]["requires_authoritative_verification"] is True
    assert by_key["string-labels-but-not-required"]["requires_authoritative_verification"] is False

    # 3. Runtime derivation follows ONLY the explicit flag, ignoring category/tag strings.
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-typed")
        _, prun, _ = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            v1_body["id"],
            rules_json=[
                {
                    "id": "r-struct",
                    "source": "EVAL",
                    "metric": "StructuredAssertionPass",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        raw = _build_report_bytes(
            prun,
            v1_body["id"],
            cases_payload=[
                {
                    "case_key": "generic-name-but-required",
                    "input_hash": eval_datasets.digest(case_req_true["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": {},
                    "evidence_json": {"actual_output": {"answer": "90 days"}},
                },
                {
                    "case_key": "string-labels-but-not-required",
                    "input_hash": eval_datasets.digest(case_string_only["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": {},
                    "evidence_json": {"actual_output": {"answer": "pong"}},
                },
            ],
            run_metrics={"StructuredAssertionPass": "1.000000"},
        )
        er = eval_runs.import_report(
            db,
            ctx,
            raw,
            EvalBinding(prun.id, v1_body["id"], 1),
            Redactor(),
        )
        db.flush()
        rows = db.execute(
            select(EvalCase.case_key, EvalCaseResult.derived_status)
            .join(EvalCase, EvalCase.id == EvalCaseResult.case_id)
            .where(EvalCaseResult.eval_run_id == er.id)
        ).all()
        status_by_key = dict(rows)
        assert status_by_key["generic-name-but-required"] == "UNKNOWN"
        assert status_by_key["string-labels-but-not-required"] == "PASS"


@pytest.mark.parametrize(
    (
        "requires_auth",
        "is_critical",
        "case_outcome",
        "policy_kind",
        "expected_verdict",
        "expected_classification",
        "expected_delivery",
        "expects_review",
    ),
    [
        # Required authoritative verification case is UNKNOWN -> NEVER PASS under custom deterministic policy.
        (True, False, "UNKNOWN", "structured_only", "ERROR", "UNKNOWN_REQUIRED_OUTCOME", "GATE_BLOCKED", True),
        # Critical case is UNKNOWN -> NEVER PASS under custom deterministic policy.
        (False, True, "UNKNOWN", "structured_only", "ERROR", "UNKNOWN_REQUIRED_OUTCOME", "GATE_BLOCKED", True),
        # Non-required, non-critical case is UNKNOWN -> deterministic-only policy still follows its own rule.
        (False, False, "UNKNOWN", "structured_only", "PASS", None, "SUCCEEDED", False),
        # Required authoritative case PASS -> PASS with zero review triggers.
        (True, True, "PASS", "structured_only", "PASS", None, "SUCCEEDED", False),
        # Required authoritative case FAIL (wrong answer) -> FAIL (distinct from UNKNOWN_REQUIRED_OUTCOME).
        (True, True, "FAIL", "structured_only", "FAIL", None, "GATE_BLOCKED", False),
        # Execution ERROR -> ERROR / EVALUATOR_FAILURE (or metric error), distinct from FAIL/UNKNOWN.
        (True, True, "ERROR", "structured_only", "ERROR", "UNCOMPUTABLE_METRIC", "GATE_BLOCKED", False),
        # Default policy with CriticalCasePassRate + critical UNKNOWN -> non-waivable ERROR (UNKNOWN_REQUIRED_OUTCOME) + review.
        (True, True, "UNKNOWN", "default_critical", "ERROR", "UNKNOWN_REQUIRED_OUTCOME", "GATE_BLOCKED", True),
        # AuthoritativeCorrectness rule with UNKNOWN (uncomputable) -> ERROR / UNCOMPUTABLE_METRIC, no review bypass.
        (True, True, "UNKNOWN", "authoritative_metric", "ERROR", "UNCOMPUTABLE_METRIC", "GATE_BLOCKED", False),
        # Disabled policy -> SKIPPED / SUCCEEDED even when cases are UNKNOWN.
        (True, True, "UNKNOWN", "disabled", "SKIPPED", None, "SUCCEEDED", False),
    ],
)
def test_gate_matrix_by_case_requirement_outcome_and_policy(
    gate_env,
    requires_auth: bool,
    is_critical: bool,
    case_outcome: str,
    policy_kind: str,
    expected_verdict: str,
    expected_classification: str | None,
    expected_delivery: str,
    expects_review: bool,
):
    client, app, headers, ws_id, admin_id, _cp_ws = gate_env
    proj = _create_project(client, headers, f"matrix-{uuid4().hex[:6]}")
    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "matrix-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()
    case_def = {
        "case_key": "case-1",
        "category": "general",
        "tags_json": [],
        "is_critical": is_critical,
        "requires_authoritative_verification": requires_auth,
        "input_json": {"q": "check"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "exists", "path": ["answer"]}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [case_def]},
        headers=headers,
    ).json()

    policy_rules_map: dict[str, tuple[bool, list[dict[str, Any]]]] = {
        "structured_only": (
            True,
            [
                {
                    "id": "r-struct",
                    "source": "EVAL",
                    "metric": "StructuredAssertionPass",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        ),
        "default_critical": (
            True,
            [
                {
                    "id": "r-crit",
                    "source": "EVAL",
                    "metric": "CriticalCasePassRate",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        ),
        "authoritative_metric": (
            True,
            [
                {
                    "id": "r-auth",
                    "source": "EVAL",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        ),
        "disabled": (False, []),
    }
    enabled, rules = policy_rules_map[policy_kind]

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-matrix")
        _, prun, policy = _seed_run_and_policy(
            db, ctx, proj["id"], ver["id"], rules_json=rules, enabled=enabled
        )
        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        assert case_row is not None
        metrics_json: dict[str, Any] = {
            "StructuredAssertionPass": (
                None
                if case_outcome == "ERROR"
                else ("0.000000" if case_outcome == "FAIL" else "1.000000")
            ),
            "CriticalCasePassRate": (
                ("1.000000" if case_outcome == "PASS" else "0.000000") if is_critical else None
            ),
            "AuthoritativeCorrectness": ("1.000000" if case_outcome == "PASS" else None),
        }
        er = EvalRun(
            workspace_id=ws_id,
            project_id=proj["id"],
            pipeline_run_id=prun.id,
            commit_sha=prun.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="unified-json",
            evaluator_version="1.0.0",
            eval_config_hash="e" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json=metrics_json,
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
        )
        db.add(er)
        db.flush()
        db.add(
            EvalCaseResult(
                workspace_id=ws_id,
                eval_run_id=er.id,
                case_id=case_row.id,
                input_hash=eval_datasets.digest(case_def["input_json"]),
                status="PASS" if case_outcome == "UNKNOWN" else case_outcome,
                derived_status=case_outcome,
                metric_scores_json={},
                review_status="UNREVIEWED",
            )
        )
        db.flush()

        decision, delivery = evaluate_run_gate(db, ctx, prun, policy, False, er)
        assert decision.verdict == expected_verdict
        assert decision.error_classification == expected_classification
        assert delivery == expected_delivery
        triggers, pending = resolve_review_triggers_for_decision(
            db, ctx, policy=policy, decision=decision, eval_run=er
        )
        if expects_review:
            assert "UNKNOWN_REQUIRED_OUTCOME" in triggers
            assert len(pending) == 1
        else:
            assert triggers == []


@pytest.mark.parametrize(
    ("scenario", "expected_case_status", "expected_auth_score", "expected_gate_verdict", "expected_gate_class"),
    [
        ("sufficient_authoritative_evidence", "PASS", "1.000000", "PASS", None),
        ("missing_reference_snapshot", "UNKNOWN", None, "ERROR", "UNKNOWN_REQUIRED_OUTCOME"),
        ("structural_only_with_t1", "UNKNOWN", None, "ERROR", "UNKNOWN_REQUIRED_OUTCOME"),
        ("contradicted_t1_vs_t4", "FAIL", "0.000000", "FAIL", None),
    ],
)
def test_authoritative_evidence_sufficiency_missing_and_contradiction(
    gate_env,
    scenario: str,
    expected_case_status: str,
    expected_auth_score: str | None,
    expected_gate_verdict: str,
    expected_gate_class: str | None,
):
    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, f"ev-{uuid4().hex[:6]}")
    t1_snap = _create_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="ev-t1",
        tier="T1",
        files={"warranty.md": "Warranty is strictly 24 months."},
        rel_dir=f"t1-{proj['slug']}",
    )
    t4_snap = _create_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="ev-t4",
        tier="T4",
        files={"warranty.md": "Warranty is 12 months."},
        rel_dir=f"t4-{proj['slug']}",
    )
    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "ev-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()

    is_structural = scenario == "structural_only_with_t1"
    expected_output = (
        {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "exists", "path": ["answer"]}],
            }
        }
        if is_structural
        else {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["warranty_months"], "value": 24}],
            }
        }
    )
    case_def = {
        "case_key": "warranty-check",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "requires_authoritative_verification": True,
        "input_json": {"q": "warranty months"},
        "expected_output_json": expected_output,
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [case_def]},
        headers=headers,
    ).json()

    ref_id = None if scenario == "missing_reference_snapshot" else t1_snap["id"]
    rt_id = t4_snap["id"] if scenario == "contradicted_t1_vs_t4" else None
    actual_output = (
        {"warranty_months": 12, "answer": "12 months"}
        if scenario == "contradicted_t1_vs_t4"
        else {"warranty_months": 24, "answer": "24 months"}
    )

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-ev")
        _, prun, policy = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            reference_snapshot_id=ref_id,
            runtime_snapshot_id=rt_id,
            rules_json=[
                {
                    "id": "r-struct",
                    "source": "EVAL",
                    "metric": "StructuredAssertionPass",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        raw = _build_report_bytes(
            prun,
            ver["id"],
            cases_payload=[
                {
                    "case_key": "warranty-check",
                    "input_hash": eval_datasets.digest(case_def["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": (
                        {"Faithfulness": "1.000000"}
                        if scenario == "contradicted_t1_vs_t4"
                        else {}
                    ),
                    "evidence_json": {"actual_output": actual_output},
                }
            ],
            run_metrics=(
                {"Faithfulness": "1.000000"}
                if scenario == "contradicted_t1_vs_t4"
                else {}
            ),
        )
        er = eval_runs.import_report(
            db, ctx, raw, EvalBinding(prun.id, ver["id"], 1), Redactor()
        )
        db.flush()
        cr = db.scalar(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == er.id))
        assert cr is not None
        assert cr.derived_status == expected_case_status
        assert (er.metrics_json or {}).get("AuthoritativeCorrectness") == expected_auth_score
        if scenario == "contradicted_t1_vs_t4":
            assert cr.evidence_json["aof_knowledge_evaluation"]["t1_vs_t4_divergence"] is True

        decision, _delivery = evaluate_run_gate(db, ctx, prun, policy, False, er)
        assert decision.verdict == expected_gate_verdict
        assert decision.error_classification == expected_gate_class


@pytest.mark.parametrize("adjudication", ["APPROVE", "REJECT", "TIMEOUT"])
def test_unknown_required_case_human_review_lifecycle_and_delivery_guard(
    gate_env, adjudication: str
):
    """Required UNKNOWN case reuses GateHumanReview under deterministic-only policies and enforces live delivery recheck."""
    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, f"rev-{adjudication.lower()}")
    t1_snap = _create_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="rev-t1",
        tier="T1",
        files={"spec.md": "Standard turnaround is 5 business days."},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "rev-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()
    case_def = {
        "case_key": "sla-check",
        "category": "general",
        "tags_json": [],
        "is_critical": False,
        "requires_authoritative_verification": True,
        "input_json": {"q": "SLA?"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "exists", "path": ["answer"]}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [case_def]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-rev")
        _, prun, policy = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            reference_snapshot_id=t1_snap["id"],
            rules_json=[
                {
                    "id": "r-struct",
                    "source": "EVAL",
                    "metric": "StructuredAssertionPass",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        raw = _build_report_bytes(
            prun,
            ver["id"],
            cases_payload=[
                {
                    "case_key": "sla-check",
                    "input_hash": eval_datasets.digest(case_def["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": {},
                    "evidence_json": {"actual_output": {"answer": "5 business days"}},
                }
            ],
            run_metrics={"StructuredAssertionPass": "1.000000"},
        )
        er = eval_runs.import_report(
            db, ctx, raw, EvalBinding(prun.id, ver["id"], 1), Redactor()
        )
        db.flush()

        # Before human adjudication: gate blocks with UNKNOWN_REQUIRED_OUTCOME and opens human review.
        decision, delivery = evaluate_run_gate(db, ctx, prun, policy, False, er)
        assert decision.verdict == "ERROR"
        assert decision.error_classification == "UNKNOWN_REQUIRED_OUTCOME"
        assert delivery == "GATE_BLOCKED"
        reasons, pending = resolve_review_triggers_for_decision(
            db, ctx, policy=policy, decision=decision, eval_run=er
        )
        assert reasons == ["UNKNOWN_REQUIRED_OUTCOME"]
        review = ensure_pending_review(
            db,
            ctx,
            run=prun,
            policy=policy,
            eval_run=er,
            trigger_reasons=reasons,
            pending_cases=pending,
        )
        db.commit()

        if adjudication == "TIMEOUT":
            review.due_at = utcnow() - timedelta(minutes=1)
            db.flush()
            settled = settle_pending_review_timeout_for_run(
                db, ctx, prun, on_run_transition=advance
            )
            assert settled is not None
            assert settled.verdict == "ERROR"
            assert settled.error_classification == "HUMAN_REVIEW_TIMEOUT"
            assert prun.status == "GATE_BLOCKED"
            return

        body = adjudicate_gate_review(
            db,
            ctx,
            prun.id,
            decision_action=adjudication,
            note="Manual verification against authoritative policy",
            expected_version=review.version_no,
            idempotency_key=f"adj-{adjudication}",
            view_fn=lambda r, d, s: {"status": r.status, "verdict": d.verdict, "run_status": s},
            on_run_transition=advance,
        )
        if adjudication == "REJECT":
            assert body == {"status": "REJECTED", "verdict": "FAIL", "run_status": "GATE_BLOCKED"}
            return

        assert body == {"status": "APPROVED", "verdict": "PASS", "run_status": "SUCCEEDED"}
        # Live delivery check passes on STANDARD env with approved review, and fails if review is removed.
        std_env = DeploymentEnvironment(
            workspace_id=ws_id,
            project_id=proj["id"],
            name="staging",
            compose_project_name=f"aof-staging-{uuid4().hex[:6]}",
            require_manual_approval=False,
            protection_level="STANDARD",
            minimum_evidence_trust="UNVERIFIED",
            require_evaluation=False,
            allow_skipped_gate=False,
        )
        db.add(std_env)
        db.flush()
        recheck_delivery_gate(db, ctx, prun, std_env)

        db.delete(review)
        db.flush()
        with pytest.raises(ServiceError) as exc:
            recheck_delivery_gate(db, ctx, prun, std_env)
        assert exc.value.status == 409 and exc.value.code == "GATE_BLOCKED"


def test_self_reported_authoritative_scores_cannot_bypass_unknown_or_protected_delivery(
    gate_env,
):
    """Unprotected runners cannot self-report AuthoritativeSemanticCorrectness or bypass protected delivery trust."""
    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, "e2-untrusted-auth")
    t1_snap = _create_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="e2-t1",
        tier="T1",
        files={"policy.md": "Maximum discount is 15 percent."},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "e2-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()

    # Case A: Unprotected worker self-reports AuthoritativeSemanticCorrectness=1.0 on structural-only case.
    structural_case = {
        "case_key": "discount-semantic",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "requires_authoritative_verification": True,
        "input_json": {"q": "Max discount?"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "exists", "path": ["answer"]}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver_a = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v-sem", "cases": [structural_case]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-e2-a")
        _, prun_a, policy_a = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver_a["id"],
            reference_snapshot_id=t1_snap["id"],
            status="RUNNING",
            rules_json=[
                {
                    "id": "r-struct",
                    "source": "EVAL",
                    "metric": "StructuredAssertionPass",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        forged_raw = _build_report_bytes(
            prun_a,
            ver_a["id"],
            cases_payload=[
                {
                    "case_key": "discount-semantic",
                    "input_hash": eval_datasets.digest(structural_case["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": {
                        "AuthoritativeSemanticCorrectness": "1.000000",
                    },
                    "evidence_json": {
                        "actual_output": {"answer": "99 percent"},
                    },
                }
            ],
            run_metrics={"AuthoritativeSemanticCorrectness": "1.000000"},
        )
        er_a = eval_runs.import_report(
            db,
            ctx,
            forged_raw,
            EvalBinding(prun_a.id, ver_a["id"], 1),
            Redactor(),
            scheduled=True,
            stage={
                "dataset_version_id": ver_a["id"],
                "total_trials": 1,
                "reference_knowledge_snapshot_id": t1_snap["id"],
                "model_config_json": {"mode": "deterministic"},
            },
        )
        db.flush()
        cr_a = db.scalar(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == er_a.id))
        assert cr_a is not None
        assert er_a.trust_level == "SELF_REPORTED"
        assert "AuthoritativeSemanticCorrectness" not in (cr_a.metric_scores_json or {})
        assert (er_a.metrics_json or {}).get("AuthoritativeSemanticCorrectness") is None
        assert cr_a.derived_status == "UNKNOWN"
        assert (
            "UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE"
            in cr_a.evidence_json["aof_knowledge_evaluation"]["limitation_badges"]
        )
        dec_a, delivery_a = evaluate_run_gate(db, ctx, prun_a, policy_a, False, er_a)
        assert dec_a.verdict == "ERROR"
        assert dec_a.error_classification == "UNKNOWN_REQUIRED_OUTCOME"
        assert delivery_a == "GATE_BLOCKED"

    # Case B: Unprotected runner vs PLATFORM_ATTESTED runner on protected delivery boundary.
    factual_case = {
        "case_key": "discount-factual",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "requires_authoritative_verification": True,
        "input_json": {"q": "Max discount?"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["max_discount_pct"], "value": 15}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver_b = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v-fact", "cases": [factual_case]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-e2-b")
        protected_env = DeploymentEnvironment(
            workspace_id=ws_id,
            project_id=proj["id"],
            name="prod",
            compose_project_name=f"aof-prod-{uuid4().hex[:6]}",
            require_manual_approval=True,
            protection_level="PROTECTED",
            minimum_evidence_trust="UNVERIFIED",  # Even with default trust floor, authoritative protected delivery fails closed.
            require_evaluation=False,
            allow_skipped_gate=False,
        )
        db.add(protected_env)
        db.flush()

        # Unprotected SELF_REPORTED run -> blocked at protected delivery boundary.
        _, prun_self, pol_self = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver_b["id"],
            reference_snapshot_id=t1_snap["id"],
            status="RUNNING",
            rules_json=[
                {
                    "id": "r-auth",
                    "source": "EVAL",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        er_self = eval_runs.import_report(
            db,
            ctx,
            _build_report_bytes(
                prun_self,
                ver_b["id"],
                cases_payload=[
                    {
                        "case_key": "discount-factual",
                        "input_hash": eval_datasets.digest(factual_case["input_json"]),
                        "status": "PASS",
                        "metric_scores_json": {},
                        "evidence_json": {"actual_output": {"max_discount_pct": 15}},
                    }
                ],
                run_metrics={},
            ),
            EvalBinding(prun_self.id, ver_b["id"], 1),
            Redactor(),
            scheduled=True,
            stage={
                "dataset_version_id": ver_b["id"],
                "total_trials": 1,
                "reference_knowledge_snapshot_id": t1_snap["id"],
                "model_config_json": {"mode": "deterministic"},
            },
        )
        db.flush()
        dec_self, _ = evaluate_run_gate(db, ctx, prun_self, pol_self, False, er_self)
        assert dec_self.verdict == "PASS"
        db.add(dec_self)
        prun_self.status = "SUCCEEDED"
        db.flush()
        with pytest.raises(ServiceError) as blocked_exc:
            recheck_delivery_gate(db, ctx, prun_self, protected_env)
        assert blocked_exc.value.status == 409 and blocked_exc.value.code == "GATE_BLOCKED"

        # Protected PLATFORM_ATTESTED run -> satisfies authoritative trust and passes protected delivery check.
        signer = LocalEd25519Signer.generate()
        ring = VerifierKeyRing()
        ring.register(signer.public_key)
        bp_att, prun_att, pol_att = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver_b["id"],
            execution_mode="PLATFORM_ATTESTED",
            reference_snapshot_id=t1_snap["id"],
            status="RUNNING",
            rules_json=[
                {
                    "id": "r-auth",
                    "source": "EVAL",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        prepared = eval_execs.prepare_execution_inputs(
            db, ctx, prun_att.id, ver_b["id"], execution_mode="PLATFORM_ATTESTED"
        )
        issued = eval_execs.persist_issued_execution(
            db,
            ctx,
            prepared,
            execution_mode="PLATFORM_ATTESTED",
            verifier_key_id=signer.key_id,
            secret_provider=app.state.secrets,
            allow_pre_dispatch=True,
        )
        prun_att.eval_plan_json = {
            **(prun_att.eval_plan_json or {}),
            "authoritative_execution_id": issued.execution.id,
        }
        db.commit()

        class _HonestSUT:
            def invoke(self, _case: dict[str, Any]) -> SUTRawResponse:
                body = {"actual_output": {"max_discount_pct": 15}}
                return SUTRawResponse(200, json.dumps(body).encode("utf-8"), body)

        projected = [
            json.loads(line)
            for line in prepared.projected_bytes.decode("utf-8").splitlines()
            if line.strip()
        ]
        expected_cases = {
            r.case_key: eval_datasets.case_doc(r)
            for r in eval_datasets.case_rows(db, ctx, ver_b["id"])
        }
        signed = build_signed_wire_v2_report(
            sut=_HonestSUT(),
            projected_cases=projected,
            expected_cases=expected_cases,
            signer=signer,
            pipeline_run_id=prun_att.id,
            dataset_version_id=ver_b["id"],
            execution_id=issued.execution.id,
            challenge=issued.challenge,
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            dataset_input_sha256=issued.execution.dataset_input_sha256,
            dataset_full_sha256=issued.execution.dataset_full_sha256,
            commit_sha=prun_att.commit_sha,
            eval_config_hash="e" * 64,
            sut_artifact_sha256="d" * 64,
        )
        er_att = eval_runs.import_attested_report(
            db, ctx, issued.execution.id, signed, Redactor(), verifier_keys=ring
        )
        db.flush()
        assert er_att.trust_level == "ATTESTED"
        dec_att, delivery_att = evaluate_run_gate(db, ctx, prun_att, pol_att, False, er_att)
        assert dec_att.verdict == "PASS" and delivery_att == "SUCCEEDED"
        db.add(dec_att)
        prun_att.status = "SUCCEEDED"
        db.flush()
        checked_dec, _ = recheck_delivery_gate(
            db, ctx, prun_att, protected_env, expected_artifact_digest="d" * 64
        )
        assert checked_dec.id == dec_att.id


def test_deterministic_path_without_external_llm_remains_unaffected(gate_env):
    """Deterministic-only projects without any LLM configured pass cleanly with zero review or calibration overhead."""
    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, "det-no-llm")
    t1_snap = _create_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="det-t1",
        tier="T1",
        files={"fee.md": "Processing fee is 5 USD."},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "det-ds",
            "sensitivity_level": "RESTRICTED",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()
    plain_case = {
        "case_key": "plain-det",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "requires_authoritative_verification": False,
        "input_json": {"q": "ping"},
        "expected_output_json": {"ok": True},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    auth_det_case = {
        "case_key": "fee-det-auth",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "requires_authoritative_verification": True,
        "input_json": {"q": "fee"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["fee_usd"], "value": 5}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [plain_case, auth_det_case]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-det")
        _, prun, policy = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            reference_snapshot_id=t1_snap["id"],
            rules_json=[
                {
                    "id": "r-exact",
                    "source": "EVAL",
                    "metric": "ExactMatch",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
                {
                    "id": "r-auth",
                    "source": "EVAL",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
                {
                    "id": "r-crit",
                    "source": "EVAL",
                    "metric": "CriticalCasePassRate",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
            ],
        )
        raw = _build_report_bytes(
            prun,
            ver["id"],
            cases_payload=[
                {
                    "case_key": "plain-det",
                    "input_hash": eval_datasets.digest(plain_case["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": {"ExactMatch": "1.000000"},
                    "evidence_json": {"actual_output": {"ok": True}},
                },
                {
                    "case_key": "fee-det-auth",
                    "input_hash": eval_datasets.digest(auth_det_case["input_json"]),
                    "status": "PASS",
                    "metric_scores_json": {},
                    "evidence_json": {"actual_output": {"fee_usd": 5}},
                },
            ],
            run_metrics={"ExactMatch": "1.000000"},
        )
        er = eval_runs.import_report(
            db, ctx, raw, EvalBinding(prun.id, ver["id"], 1), Redactor()
        )
        db.flush()
        assert str(er.metrics_json["ExactMatch"]) == "1.000000"
        assert str(er.metrics_json["AuthoritativeCorrectness"]) == "1.000000"
        assert str(er.metrics_json["CriticalCasePassRate"]) == "1.000000"
        decision, delivery = evaluate_run_gate(db, ctx, prun, policy, False, er)
        assert decision.verdict == "PASS"
        assert delivery == "SUCCEEDED"
        assert (
            resolve_review_triggers_for_decision(
                db, ctx, policy=policy, decision=decision, eval_run=er
            )
            == ([], [])
        )


def _create_dataset(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    name: str,
    *,
    allow_external_llm: bool = False,
) -> dict[str, Any]:
    res = client.post(
        "/api/v1/datasets",
        json={
            "project_id": project_id,
            "name": name,
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": allow_external_llm,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()


def test_raw_import_cannot_bypass_candidate_governance_by_clearing_verification_flag(gate_env):
    """Flipping requires_authoritative_verification to false cannot evade unapproved candidate detection."""
    from app.adapters.protocols import CandidateGenerationOutput
    from app.domains.evaluations import candidates as cands_dom

    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, "raw-bypass-guard")
    t1_snap = _create_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="t1-raw-bypass", tier="T1", files={"p.md": "Limit is 5."}
    )
    t1_items = client.get(f"/api/v1/knowledge/snapshots/{t1_snap['id']}", headers=headers).json()["items"]
    ds = _create_dataset(client, headers, proj["id"], "raw-bypass-ds", allow_external_llm=False)

    class _StubGen:
        def generate(self, _ctx, _req, _policy):
            return CandidateGenerationOutput(
                drafts=(
                    {
                        "case_key": "kg-limit-5",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:limit"],
                        "is_critical": True,
                        "requires_authoritative_verification": True,
                        "probe_id": "knowledge_grounding",
                        "rule_statement": "Limit is 5.",
                        "design_rationale": "Raw import bypass guard check.",
                        "input_json": {"query": "What is the limit?"},
                        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}]}},
                        "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_items[0]["id"], "quote": "Limit is 5."}],
                    },
                ),
                prompt_sha256="a" * 64,
                model_name="stub",
                protocol="openai_compatible",
            )

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-raw-bypass")
        _, cand_rows, _ = cands_dom.generate_candidates(
            db, ctx, ds["id"],
            cands_dom.GenerateCandidatesRequest(producer="NATIVE_LLM", knowledge_snapshot_ids=[t1_snap["id"]]),
            context_projection={"identity": {"status": "ACTIVE"}, "approved_notes": []},
            context_sha256="c" * 64,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_StubGen(),
        )
    cand = cand_rows[0].model_dump(mode="json")
    tampered = dict(cand["case_json"], requires_authoritative_verification=False)

    open_ds = _create_dataset(client, headers, proj["id"], "raw-bypass-open", allow_external_llm=True)
    raw_resp = client.post(
        f"/api/v1/datasets/{open_ds['id']}/versions/import",
        json={"version_tag": "v-bypass", "cases": [tampered]},
        headers=headers,
    )
    assert raw_resp.status_code == 409
    assert raw_resp.json()["error"]["code"] == "CONFLICT"


def test_legacy_dataset_digest_preserved_while_true_flag_changes_digest():
    """Omitting false flag keeps pre-migration content_sha256 & Wire v2 digest identical; true changes hash."""
    legacy_case = {
        "case_key": "k1",
        "category": "general",
        "tags_json": [],
        "is_critical": False,
        "input_json": {"q": "hello"},
        "expected_output_json": {"a": "world"},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    legacy_sha = eval_datasets.digest([legacy_case])
    with_false = {**legacy_case, "requires_authoritative_verification": False}
    with_true = {**legacy_case, "requires_authoritative_verification": True}

    assert eval_datasets.digest([eval_datasets.canonical_case_for_digest(with_false)]) == legacy_sha
    assert compute_full_dataset_sha256({"k1": with_false}) == legacy_sha
    assert compute_full_dataset_sha256({"k1": legacy_case}) == legacy_sha
    assert eval_datasets.digest([eval_datasets.canonical_case_for_digest(with_true)]) != legacy_sha
    assert compute_full_dataset_sha256({"k1": with_true}) == eval_datasets.digest(
        [eval_datasets.canonical_case_for_digest(with_true)]
    )


def test_required_unknown_with_failing_test_cannot_be_waived_past_delivery(gate_env):
    """Required UNKNOWN takes ERROR precedence over TEST FAIL and blocks waived delivery without human review."""
    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, "unknown-plus-test-fail")
    t1_snap = _create_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="t1-unk-test", tier="T1", files={"p.md": "Limit is 5."}
    )
    ds = _create_dataset(client, headers, proj["id"], "unknown-test-ds")
    case = {
        "case_key": "req-auth",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "requires_authoritative_verification": True,
        "input_json": {"q": "What is the limit?"},
        "expected_output_json": {
            "$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}]}
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [case]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-unk-test")
        _, prun, policy = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            reference_snapshot_id=t1_snap["id"],
            rules_json=[
                {
                    "id": "r-test",
                    "source": "TEST",
                    "metric": "UnitTestPassRate",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
                {
                    "id": "r-struct",
                    "source": "EVAL",
                    "metric": "StructuredAssertionPass",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
            ],
        )
        prun.test_summary_json = {"UnitTestPassRate": "0.500000"}
        er = eval_runs.import_report(
            db,
            ctx,
            _build_report_bytes(
                prun,
                ver["id"],
                cases_payload=[
                    {
                        "case_key": "req-auth",
                        "input_hash": eval_datasets.digest(case["input_json"]),
                        "status": "PASS",
                        "metric_scores_json": {},
                        "evidence_json": {"actual_output": {"answer": "5"}},
                    }
                ],
                run_metrics={},
            ),
            EvalBinding(prun.id, ver["id"], 1),
            Redactor(),
        )
        db.flush()
        dec, delivery = evaluate_run_gate(db, ctx, prun, policy, False, er)
        assert dec.verdict == "ERROR"
        assert dec.error_classification == "UNKNOWN_REQUIRED_OUTCOME"
        assert delivery == "GATE_BLOCKED"

        reasons, pending = resolve_review_triggers_for_decision(
            db, ctx, policy=policy, decision=dec, eval_run=er
        )
        assert "UNKNOWN_REQUIRED_OUTCOME" in reasons and len(pending) == 1

        # Even if a stored FAIL decision were manually waived without an approved human review,
        # live delivery re-check MUST still block with 409 GATE_BLOCKED.
        from app.models import GateWaiver, QualityGateDecision

        waived_dec = QualityGateDecision(
            workspace_id=ws_id,
            pipeline_run_id=prun.id,
            policy_id=policy.id,
            eval_run_id=er.id,
            verdict="FAIL",
            comparability="DIRECT",
            rule_results_json=dec.rule_results_json,
        )
        db.add(waived_dec)
        db.flush()
        db.add(
            GateWaiver(
                workspace_id=ws_id,
                decision_id=waived_dec.id,
                actor_id=admin_id,
                reason="attempted waiver without review",
            )
        )
        prun.status = "SUCCEEDED"
        db.flush()
        with pytest.raises(ServiceError) as exc:
            recheck_delivery_gate(db, ctx, prun, None)
        assert exc.value.status == 409 and exc.value.code == "GATE_BLOCKED"


def test_protected_delivery_blocks_self_reported_authoritative_baseline_and_ignores_disabled_policy(
    gate_env,
):
    """Protected delivery rejects self-reported authoritative baselines and does not block on disabled policy rules."""
    from app.core.attestation import LocalEd25519Signer, VerifierKeyRing
    from app.domains.evaluations import executions as eval_execs
    from app.models import DeploymentEnvironment, QualityGateDecision

    client, app, headers, ws_id, admin_id, cp_ws = gate_env
    proj = _create_project(client, headers, "auth-base-trust")
    t1_snap = _create_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="t1-base-trust", tier="T1", files={"p.md": "Fee is 5."}
    )
    ds = _create_dataset(client, headers, proj["id"], "auth-base-ds")
    case = {
        "case_key": "plain-det",
        "category": "general",
        "tags_json": [],
        "is_critical": False,
        "requires_authoritative_verification": False,
        "input_json": {"q": "hi"},
        "expected_output_json": {"ok": True},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={"version_tag": "v1", "cases": [case]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-base-trust")
        prot_env = DeploymentEnvironment(
            workspace_id=ws_id,
            project_id=proj["id"],
            name="prod-base",
            compose_project_name=f"aof-pb-{uuid4().hex[:6]}",
            require_manual_approval=True,
            protection_level="PROTECTED",
            minimum_evidence_trust="UNVERIFIED",
            require_evaluation=False,
            allow_skipped_gate=True,
        )
        db.add(prot_env)
        db.flush()

        # 1. Disabled policy containing stale authoritative rule MUST NOT block unrelated run.
        _, prun_dis, pol_dis = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            status="RUNNING",
            rules_json=[
                {
                    "id": "r-auth-stale",
                    "source": "EVAL",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        pol_dis.enabled = False
        er_dis = eval_runs.import_report(
            db,
            ctx,
            _build_report_bytes(
                prun_dis,
                ver["id"],
                cases_payload=[
                    {
                        "case_key": "plain-det",
                        "input_hash": eval_datasets.digest(case["input_json"]),
                        "status": "PASS",
                        "metric_scores_json": {"ExactMatch": "1.000000"},
                        "evidence_json": {"actual_output": {"ok": True}},
                    }
                ],
                run_metrics={"ExactMatch": "1.000000"},
            ),
            EvalBinding(prun_dis.id, ver["id"], 1),
            Redactor(),
            scheduled=True,
            stage={"dataset_version_id": ver["id"], "total_trials": 1, "model_config_json": {"mode": "deterministic"}},
        )
        dec_dis = QualityGateDecision(
            workspace_id=ws_id,
            pipeline_run_id=prun_dis.id,
            policy_id=pol_dis.id,
            eval_run_id=er_dis.id,
            verdict="SKIPPED",
            comparability="DIRECT",
            rule_results_json=[],
        )
        db.add(dec_dis)
        prun_dis.status = "SUCCEEDED"
        db.flush()
        recheck_delivery_gate(db, ctx, prun_dis, prot_env)

        # 2. Enabled authoritative BASELINE_DELTA with ATTESTED target + SELF_REPORTED baseline MUST fail closed.
        _, prun_base, _ = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            status="RUNNING",
            rules_json=[],
        )
        er_base = eval_runs.import_report(
            db,
            ctx,
            _build_report_bytes(
                prun_base,
                ver["id"],
                cases_payload=[
                    {
                        "case_key": "plain-det",
                        "input_hash": eval_datasets.digest(case["input_json"]),
                        "status": "PASS",
                        "metric_scores_json": {"ExactMatch": "1.000000"},
                        "evidence_json": {"actual_output": {"ok": True}},
                    }
                ],
                run_metrics={"ExactMatch": "1.000000"},
            ),
            EvalBinding(prun_base.id, ver["id"], 1),
            Redactor(),
            scheduled=True,
            stage={"dataset_version_id": ver["id"], "total_trials": 1, "model_config_json": {"mode": "deterministic"}},
        )
        assert er_base.trust_level == "SELF_REPORTED"

        signer = LocalEd25519Signer.generate()
        ring = VerifierKeyRing()
        ring.register(signer.public_key)
        _, prun_tgt, pol_delta = _seed_run_and_policy(
            db,
            ctx,
            proj["id"],
            ver["id"],
            execution_mode="PLATFORM_ATTESTED",
            reference_snapshot_id=t1_snap["id"],
            status="RUNNING",
            rules_json=[
                {
                    "id": "r-auth-delta",
                    "source": "BASELINE_DELTA",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "0",
                    "severity": "BLOCK",
                }
            ],
        )
        prepared = eval_execs.prepare_execution_inputs(
            db, ctx, prun_tgt.id, ver["id"], execution_mode="PLATFORM_ATTESTED"
        )
        issued = eval_execs.persist_issued_execution(
            db,
            ctx,
            prepared,
            execution_mode="PLATFORM_ATTESTED",
            verifier_key_id=signer.key_id,
            secret_provider=app.state.secrets,
            allow_pre_dispatch=True,
        )
        prun_tgt.eval_plan_json = {
            **(prun_tgt.eval_plan_json or {}),
            "authoritative_execution_id": issued.execution.id,
        }
        er_tgt = EvalRun(
            workspace_id=ws_id,
            project_id=proj["id"],
            pipeline_run_id=prun_tgt.id,
            dataset_version_id=ver["id"],
            commit_sha=prun_tgt.commit_sha,
            evaluator_type="aof-protected-runner",
            evaluator_version="1.0.0",
            trial_index=1,
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            execution_id=issued.execution.id,
            metrics_json={"AuthoritativeCorrectness": "1.000000"},
            total_trials=1,
            eval_config_hash="0" * 64,
            report_sha256="1" * 64,
        )
        db.add(er_tgt)
        db.flush()
        dec_delta = QualityGateDecision(
            workspace_id=ws_id,
            pipeline_run_id=prun_tgt.id,
            policy_id=pol_delta.id,
            eval_run_id=er_tgt.id,
            baseline_eval_run_id=er_base.id,
            verdict="PASS",
            comparability="DIRECT",
            rule_results_json=[
                {"id": "r-auth-delta", "source": "BASELINE_DELTA", "outcome": "PASS"}
            ],
        )
        db.add(dec_delta)
        prun_tgt.status = "SUCCEEDED"
        db.flush()
        with pytest.raises(ServiceError) as base_exc:
            recheck_delivery_gate(db, ctx, prun_tgt, prot_env)
        assert base_exc.value.status == 409 and base_exc.value.code == "GATE_BLOCKED"


def test_multitrial_attested_semantic_judge_and_unattested_wire_v2_and_failure_template():
    """Per-trial attested Judge scores survive aggregation; unattested Wire v2 strips them; regression drafts keep flag."""
    from app.domains.evaluations.candidates import _template_failure_drafts
    from app.domains.evaluations.metric_registry import METRIC_REGISTRY_VERSION
    from types import SimpleNamespace

    assert METRIC_REGISTRY_VERSION == "registry-v4"

    # Multi-trial attested run with per-trial AuthoritativeSemanticCorrectness -> PASS & consistent score.
    member = SimpleNamespace(
        case_key="c1",
        category="general",
        tags_json=[],
        is_critical=True,
        requires_authoritative_verification=True,
        expected_output_json={"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}]}},
        expected_tools_json=None,
        expected_contexts_json=None,
    )
    data = {
        "total_trials": 2,
        "metrics_json": {"AuthoritativeSemanticCorrectness": "1.000000"},
        "model_config_json": {"mode": "live"},
    }
    trials = [
        {
            "trial_index": idx,
            "status": "PASS",
            "metric_scores_json": {"AuthoritativeSemanticCorrectness": "1.000000"},
            "actual_output": {"answer": "15%"},
        }
        for idx in (1, 2)
    ]
    res_attested = {
        "case_key": "c1",
        "status": "PASS",
        "metric_scores_json": {"AuthoritativeSemanticCorrectness": "1.000000"},
        "evidence_json": {"aof_trials": json.loads(json.dumps(trials))},
    }
    eval_runs.aggregate(
        dict(data),
        [res_attested],
        {"c1": member},
        SimpleNamespace(id="v1", critical_case_count=1),
        strict_protected=True,
        attested_authoritative=True,
        knowledge_binding={"reference_knowledge_snapshot_id": "snap-1"},
    )
    assert res_attested["derived_status"] == "PASS"
    assert str(res_attested["metric_scores_json"]["AuthoritativeSemanticCorrectness"]) == "1.000000"

    # Unattested Wire v2 (strict_protected=True, attested_authoritative=False) -> strips semantic score & downgrades to UNKNOWN.
    res_unattested = {
        "case_key": "c1",
        "status": "PASS",
        "metric_scores_json": {"AuthoritativeSemanticCorrectness": "1.000000"},
        "evidence_json": {"aof_trials": json.loads(json.dumps(trials))},
    }
    data_unattested = dict(data)
    eval_runs.aggregate(
        data_unattested,
        [res_unattested],
        {"c1": member},
        SimpleNamespace(id="v1", critical_case_count=1),
        strict_protected=True,
        attested_authoritative=False,
        knowledge_binding={"reference_knowledge_snapshot_id": "snap-1"},
    )
    assert res_unattested["derived_status"] == "UNKNOWN"
    assert "AuthoritativeSemanticCorrectness" not in res_unattested["metric_scores_json"]
    assert data_unattested["metrics_json"].get("AuthoritativeSemanticCorrectness") is None

    # Historical failure regression template preserves requires_authoritative_verification=True.
    drafts = _template_failure_drafts(
        [
            {
                "eval_run_id": "er-1",
                "case_result_id": "cr-1",
                "failure_reason": "wrong value",
                "case_doc": {
                    "case_key": "orig-auth",
                    "category": "general",
                    "tags_json": [],
                    "is_critical": True,
                    "requires_authoritative_verification": True,
                    "input_json": {"q": "cap?"},
                    "expected_output_json": {"cap": 15},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
            }
        ],
        {"failure_regression"},
        5,
    )
    assert len(drafts) == 1
    assert drafts[0]["requires_authoritative_verification"] is True
