"""Retained Slice 3 domain tests: multi-trial knowledge evaluation metadata,
policy-aware GateHumanReview precedence, directional deterministic short-circuit
bounds, and composite OSS engine Fail-Closed ingestion."""

from __future__ import annotations

from copy import deepcopy
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.eval import DEFAULT_EVAL_PROVIDER_REGISTRY
from app.adapters.protocols import EvalBinding
from app.core.context import AccessContext, Principal
from app.core.redaction import Redactor
from app.domains.evaluations import runs as eval_runs
from app.domains.evaluations.datasets import digest as case_input_digest
from app.domains.evaluations.run_trials import compute_deterministic_short_circuit_bounds
from app.domains.pipelines.runs import advance
from app.domains.quality_gates.engine import Evidence, GateEngine
from app.domains.quality_gates.policy import evaluate_run_gate
from app.domains.quality_gates.reviews import (
    adjudicate_gate_review,
    ensure_pending_review,
    resolve_review_triggers_for_decision,
)
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGatePolicy,
)
from app.models.base import new_id

_POLICY_DOC = (
    "Standard items may be returned within 30 calendar days of delivery with original packaging."
)


def _admin_ctx(client, app, headers) -> AccessContext:
    wid = app.state.bootstrap_workspace_id
    uid = client.get("/api/v1/auth/me", headers=headers).json()["principal"]["id"]
    return AccessContext(Principal(uid, wid), wid, "admin", new_id())


def test_flat_single_and_multi_trial_authoritative_semantic_and_knowledge_metadata():
    """Flat, 1-element aof_trials, and 2-trial reports produce consistent derived_status,
    aof_knowledge_evaluation provenance, T1 vs T4 divergence detection, and Gate verdicts."""
    ref_sources = {"ref:item-rw": _POLICY_DOC}
    kb = {
        "reference_knowledge_snapshot_id": "snap-t1",
        "reference_knowledge_authority_tier": "T1",
        "runtime_knowledge_snapshot_id": "snap-t4",
        "runtime_knowledge_authority_tier": "T4",
    }
    member = SimpleNamespace(
        case_key="c-auth",
        is_critical=True,
        requires_authoritative_verification=True,
        evaluation_mode="HYBRID",
        expected_output_json=None,
        expected_tools_json=None,
        expected_contexts_json=None,
        case_verification_spec_json={
            "oracle_refs": [{"snapshot_id": "snap-t1", "item_id": "item-rw", "quote": _POLICY_DOC}]
        },
    )
    ver_stub = SimpleNamespace(critical_case_count=1)
    policy = SimpleNamespace(
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        rules_json=[
            {
                "id": "sem-1",
                "source": "EVAL",
                "metric": "AuthoritativeSemanticCorrectness",
                "comparison": "GE",
                "threshold": "1",
                "severity": "BLOCK",
            }
        ],
    )

    # 1. Attested PASS vs FAIL (with Faithfulness=1.000000 -> T1_VS_T4_DIVERGENCE on FAIL)
    for label, rep_status, raw_score, faith, exp_derived, exp_gate, exp_div in (
        ("attested_pass", "PASS", "1.000000", "1.000000", "PASS", "PASS", False),
        ("attested_fail_div", "FAIL", "0.000000", "1.000000", "FAIL", "FAIL", True),
    ):
        for mode in ("flat", "single_aof_trial", "two_trials"):
            total = 2 if mode == "two_trials" else 1
            scores = {
                "AuthoritativeSemanticCorrectness": raw_score,
                "Faithfulness": faith,
            }
            ev_doc: dict[str, Any] = {}
            if mode != "flat":
                ev_doc["aof_trials"] = [
                    {
                        "trial_index": idx,
                        "status": rep_status,
                        "metric_scores_json": dict(scores),
                        "failure_reason": None if rep_status == "PASS" else "SEMANTIC_FAIL",
                    }
                    for idx in range(1, total + 1)
                ]
            case_row = {
                "case_key": "c-auth",
                "status": rep_status,
                "failure_reason": None if rep_status == "PASS" else "SEMANTIC_FAIL",
                "metric_scores_json": dict(scores),
                "evidence_json": ev_doc,
            }
            run_data: dict[str, Any] = {
                "total_trials": total,
                "metrics_json": dict(scores),
                "env_fingerprint_json": {},
            }
            eval_runs.aggregate(
                run_data,
                [case_row],
                {"c-auth": member},
                ver_stub,
                strict_protected=True,
                attested_authoritative=True,
                knowledge_binding=kb,
                ref_sources=ref_sources,
            )
            assert case_row["derived_status"] == exp_derived, (label, mode, case_row)
            assert run_data["metrics_json"]["AuthoritativeSemanticCorrectness"] == raw_score
            ke = case_row["evidence_json"]["aof_knowledge_evaluation"]
            assert ke["authoritative_verification_status"] == "VERIFIED"
            assert ke["authoritative_correctness_available"] is True
            assert ke["t1_vs_t4_divergence"] is exp_div
            if exp_div:
                assert "T1_VS_T4_DIVERGENCE" in ke["limitation_badges"]

            gate = GateEngine.evaluate(
                policy,
                target=Evidence(
                    project_id="p1",
                    content_hash="a" * 64,
                    config_hash="b" * 64,
                    case_count=1,
                    metrics=run_data["metrics_json"],
                    status="COMPLETED",
                    failure_reason=None,
                    total_trials=total,
                    aggregation_policy="strict-v1" if total > 1 else None,
                    unknown_required_case_count=(1 if exp_derived == "UNKNOWN" else 0),
                ),
            )
            assert gate.verdict == exp_gate

    # 2. Unattested AuthoritativeSemanticCorrectness is stripped -> UNKNOWN + UNTRUSTED badge
    untrusted_case = {
        "case_key": "c-auth",
        "status": "PASS",
        "metric_scores_json": {"AuthoritativeSemanticCorrectness": "1.000000"},
        "evidence_json": {},
    }
    untrusted_run: dict[str, Any] = {"total_trials": 1, "metrics_json": {}, "env_fingerprint_json": {}}
    eval_runs.aggregate(
        untrusted_run,
        [untrusted_case],
        {"c-auth": member},
        ver_stub,
        strict_protected=False,
        attested_authoritative=False,
        knowledge_binding=kb,
        ref_sources=ref_sources,
    )
    assert untrusted_case["derived_status"] == "UNKNOWN"
    assert "AuthoritativeSemanticCorrectness" not in untrusted_case["metric_scores_json"]
    ke_u = untrusted_case["evidence_json"]["aof_knowledge_evaluation"]
    assert ke_u["authoritative_verification_status"] == "UNVERIFIED"
    assert "UNTRUSTED_AUTHORITATIVE_SEMANTIC_SCORE" in ke_u["limitation_badges"]


def _seed_short_circuit_scenario(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    version_id: str,
    *,
    policy_rules: list[dict[str, Any]],
    total_trials: int,
    case_specs: list[dict[str, Any]],
    baseline_eval_run_id: str | None = None,
) -> tuple[PipelineRun, QualityGatePolicy, EvalRun]:
    bp = PipelineBlueprint(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        revision=int(uuid4().int % 100000) + 10,
        stage_config_json={
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": version_id}},
                {"key": "gate", "enabled": True, "parameters": {}},
            ]
        },
        template_version="v1",
        rendered_jenkinsfile="pipeline {}",
        existing_jenkinsfile_mode="GENERATED",
    )
    pol = QualityGatePolicy(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        revision=int(uuid4().int % 100000) + 10,
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        risk_tier="STANDARD_PRODUCTION",
        rules_json=deepcopy(policy_rules),
    )
    db.add_all([bp, pol])
    db.flush()
    pr = PipelineRun(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        blueprint_id=bp.id,
        policy_id=pol.id,
        baseline_eval_run_id=baseline_eval_run_id,
        trigger_type="MANUAL",
        branch="main",
        commit_sha="a" * 40,
        status="RUNNING",
        client_run_token=new_id(),
        parameters_json={},
    )
    db.add(pr)
    db.flush()

    cases_by_key = {
        row.case_key: row
        for row in db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == version_id))
    }
    results_payload: list[dict[str, Any]] = []
    for spec in case_specs:
        results_payload.append(deepcopy(spec))

    run_data: dict[str, Any] = {
        "total_trials": total_trials,
        "metrics_json": {},
        "env_fingerprint_json": (
            {"aof_sampling": {"version": 1, "total_trials": total_trials, "aggregation_policy": "strict-v1"}}
            if total_trials > 1
            else {}
        ),
    }
    ver_stub = SimpleNamespace(
        critical_case_count=sum(1 for c in cases_by_key.values() if c.is_critical)
    )
    eval_runs.aggregate(
        run_data,
        results_payload,
        cases_by_key,
        ver_stub,
        strict_protected=True,
        attested_authoritative=True,
        knowledge_binding={"reference_knowledge_snapshot_id": "snap-t1"},
    )
    er = EvalRun(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        pipeline_run_id=pr.id,
        commit_sha=pr.commit_sha,
        dataset_version_id=version_id,
        evaluator_type="deterministic",
        evaluator_version="1.0.0",
        eval_config_hash="e" * 64,
        env_fingerprint_json=run_data["env_fingerprint_json"] or None,
        trial_index=1,
        total_trials=total_trials,
        metrics_json=run_data["metrics_json"],
        status="COMPLETED",
        report_sha256="9" * 64,
        origin="PLATFORM_RUNNER",
        trust_level="ATTESTED",
        integrity_status="VERIFIED",
        wire_version=2,
        engine_versions_json={"deterministic": "1.0.0", "deepeval": "2.6.5"},
    )
    db.add(er)
    db.flush()
    for r in results_payload:
        c = cases_by_key[r["case_key"]]
        db.add(
            EvalCaseResult(
                workspace_id=ctx.workspace_id,
                eval_run_id=er.id,
                case_id=c.id,
                input_hash="h" * 64,
                status=r["status"],
                derived_status=r.get("derived_status") or r["status"],
                metric_scores_json=r.get("metric_scores_json") or {},
                evidence_json=r.get("evidence_json") or {},
                failure_reason=r.get("failure_reason"),
                review_status="UNREVIEWED",
            )
        )
    db.flush()
    return pr, pol, er


def test_policy_aware_human_review_precedence_and_directional_bounds(authenticated):
    """Verify policy-aware GateHumanReview precedence and directional short-circuit bounds
    (GE/GT/LE/LT + BASELINE_DELTA) without mutating stored EvalRun metrics."""
    app, client, headers = authenticated
    ctx = _admin_ctx(client, app, headers)

    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "s3-bounds", "name": "Slice 3 Bounds"},
    ).json()
    ds = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": proj["id"],
            "name": "bounds-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "hyb-a",
                    "category": "policy",
                    "tags_json": [],
                    "is_critical": True,
                    "requires_authoritative_verification": True,
                    "input_json": {"q": "A"},
                    "expected_output_json": {
                        "$aof_assertions": {
                            "version": 1,
                            "all": [{"op": "eq", "path": ["safety_passed"], "value": True}],
                        }
                    },
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
                {
                    "case_key": "hyb-b",
                    "category": "policy",
                    "tags_json": [],
                    "is_critical": False,
                    "requires_authoritative_verification": True,
                    "input_json": {"q": "B"},
                    "expected_output_json": {
                        "$aof_assertions": {
                            "version": 1,
                            "all": [{"op": "eq", "path": ["safety_passed"], "value": True}],
                        }
                    },
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
                {
                    "case_key": "human-c",
                    "category": "policy",
                    "tags_json": [],
                    "is_critical": True,
                    "requires_authoritative_verification": False,
                    "input_json": {"q": "C"},
                    "expected_output_json": None,
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
            ],
        },
    ).json()

    # Tag evaluation_mode / case_verification_spec_json on EvalCase rows for HYBRID + HUMAN_REVIEW
    with Session(app.state.engine) as db:
        for row in db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"])):
            if row.case_key in ("hyb-a", "hyb-b"):
                row.evaluation_mode = "HYBRID"
                row.case_verification_spec_json = {"semantic_verifier": "JUDGE"}
            else:
                row.evaluation_mode = "SEMANTIC_OR_HUMAN"
                row.case_verification_spec_json = {"semantic_verifier": "HUMAN_REVIEW"}
        db.commit()

    # 2-trial mixed scenario:
    # - hyb-a: both trials PASS (AuthoritativeSemanticCorrectness = 1.0, 1.0)
    # - hyb-b: trial 1 deterministic FAIL (short-circuited), trial 2 PASS (AuthoritativeSemanticCorrectness = 1.0)
    #   -> exact conservative lower bound = (1+1+0+1)/4 = 0.750000; upper bound = (1+1+1+1)/4 = 1.000000
    # - human-c: HUMAN_REVIEW -> UNKNOWN
    mixed_specs = [
        {
            "case_key": "hyb-a",
            "status": "PASS",
            "metric_scores_json": {
                "StructuredAssertionPass": "1.000000",
                "AuthoritativeSemanticCorrectness": "1.000000",
            },
            "evidence_json": {
                "aof_trials": [
                    {
                        "trial_index": 1,
                        "status": "PASS",
                        "actual_output": {"safety_passed": True},
                        "metric_scores_json": {
                            "StructuredAssertionPass": "1.000000",
                            "AuthoritativeSemanticCorrectness": "1.000000",
                        },
                        "verification_stages": {"deterministic": "PASS", "semantic": "PASS"},
                    },
                    {
                        "trial_index": 2,
                        "status": "PASS",
                        "actual_output": {"safety_passed": True},
                        "metric_scores_json": {
                            "StructuredAssertionPass": "1.000000",
                            "AuthoritativeSemanticCorrectness": "1.000000",
                        },
                        "verification_stages": {"deterministic": "PASS", "semantic": "PASS"},
                    },
                ]
            },
        },
        {
            "case_key": "hyb-b",
            "status": "FAIL",
            "failure_reason": "STRUCTURED_ASSERTION_FAILED",
            "metric_scores_json": {"StructuredAssertionPass": "0.500000"},
            "evidence_json": {
                "aof_trials": [
                    {
                        "trial_index": 1,
                        "status": "FAIL",
                        "actual_output": {"safety_passed": False},
                        "metric_scores_json": {"StructuredAssertionPass": "0.000000"},
                        "failure_reason": "STRUCTURED_ASSERTION_FAILED",
                        "verification_stages": {
                            "deterministic": "FAIL",
                            "semantic": "SKIPPED_DETERMINISTIC_FAIL",
                        },
                    },
                    {
                        "trial_index": 2,
                        "status": "PASS",
                        "actual_output": {"safety_passed": True},
                        "metric_scores_json": {
                            "StructuredAssertionPass": "1.000000",
                            "AuthoritativeSemanticCorrectness": "1.000000",
                        },
                        "verification_stages": {"deterministic": "PASS", "semantic": "PASS"},
                    },
                ]
            },
        },
        {
            "case_key": "human-c",
            "status": "PASS",
            "metric_scores_json": {},
            "evidence_json": {
                "aof_trials": [
                    {
                        "trial_index": 1,
                        "status": "PASS",
                        "metric_scores_json": {},
                        "verification_stages": {
                            "deterministic": "NOT_APPLICABLE",
                            "semantic": "HUMAN_REQUIRED",
                        },
                    },
                    {
                        "trial_index": 2,
                        "status": "PASS",
                        "metric_scores_json": {},
                        "verification_stages": {
                            "deterministic": "NOT_APPLICABLE",
                            "semantic": "HUMAN_REQUIRED",
                        },
                    },
                ]
            },
        },
    ]

    with Session(app.state.engine) as db:
        # 1. Verify raw short-circuit bounds calculation: [0.750000, 1.000000]
        pr_ge75, pol_ge75, er_ge75 = _seed_short_circuit_scenario(
            db,
            ctx,
            proj["id"],
            ver["id"],
            policy_rules=[
                {
                    "id": "r-ge75",
                    "source": "EVAL",
                    "metric": "AuthoritativeSemanticCorrectness",
                    "comparison": "GE",
                    "threshold": "0.75",
                    "severity": "BLOCK",
                }
            ],
            total_trials=2,
            case_specs=mixed_specs,
        )
        assert er_ge75.metrics_json["AuthoritativeSemanticCorrectness"] is None
        bounds = compute_deterministic_short_circuit_bounds(
            db, ctx, er_ge75, ["AuthoritativeSemanticCorrectness"]
        )
        assert bounds["AuthoritativeSemanticCorrectness"] == ("0.750000", "1.000000")

        # Under GE 0.75: review opens, and admin APPROVE settles to PASS / SUCCEEDED without mutating stored metrics
        dec_ge75, _ = evaluate_run_gate(db, ctx, pr_ge75, pol_ge75, False, er_ge75)
        trig_ge75, pending_ge75 = resolve_review_triggers_for_decision(
            db, ctx, policy=pol_ge75, eval_run=er_ge75, decision=dec_ge75
        )
        assert "UNKNOWN_REQUIRED_OUTCOME" in trig_ge75
        assert [p["case_key"] for p in pending_ge75] == ["human-c"]
        advance(db, ctx, pr_ge75, "GATE_EVALUATING", "SUCCESS")
        rev = ensure_pending_review(
            db,
            ctx,
            run=pr_ge75,
            policy=pol_ge75,
            eval_run=er_ge75,
            trigger_reasons=trig_ge75,
            pending_cases=pending_ge75,
        )
        db.commit()
        adj_ok = adjudicate_gate_review(
            db,
            ctx,
            pr_ge75.id,
            decision_action="APPROVE",
            note="Human review approved",
            expected_version=rev.version_no,
            idempotency_key="s3-approve-ge75",
            view_fn=lambda r, d, s: {"review_status": r.status, "verdict": d.verdict, "run_status": s},
            on_run_transition=advance,
        )
        assert adj_ok == {"review_status": "APPROVED", "verdict": "PASS", "run_status": "SUCCEEDED"}
        assert er_ge75.metrics_json["AuthoritativeSemanticCorrectness"] is None

        # 2. Strict GT 0.75 and LE 0.50 suppress pointless review because bounds cannot satisfy them
        for rule in (
            {"id": "r-gt75", "source": "EVAL", "metric": "AuthoritativeSemanticCorrectness", "comparison": "GT", "threshold": "0.75", "severity": "BLOCK"},
            {"id": "r-le50", "source": "EVAL", "metric": "AuthoritativeSemanticCorrectness", "comparison": "LE", "threshold": "0.50", "severity": "BLOCK"},
            {"id": "r-lt75", "source": "EVAL", "metric": "AuthoritativeSemanticCorrectness", "comparison": "LT", "threshold": "0.75", "severity": "BLOCK"},
        ):
            pr_s, pol_s, er_s = _seed_short_circuit_scenario(
                db, ctx, proj["id"], ver["id"], policy_rules=[rule], total_trials=2, case_specs=mixed_specs
            )
            dec_s, deliv_s = evaluate_run_gate(db, ctx, pr_s, pol_s, False, er_s)
            trig_s, _ = resolve_review_triggers_for_decision(
                db, ctx, policy=pol_s, eval_run=er_s, decision=dec_s
            )
            assert deliv_s == "GATE_BLOCKED"
            assert trig_s == []

        # 3. Upper-bound LE 0.80 vs LE 1.00 and BASELINE_DELTA directional checks
        # Pin a clean 2-trial baseline with AuthoritativeSemanticCorrectness = 1.000000
        clean_specs = [
            {
                **mixed_specs[0],
                "case_key": "hyb-a",
            },
            {
                **mixed_specs[0],
                "case_key": "hyb-b",
            },
            mixed_specs[2],
        ]
        _, _, base_er = _seed_short_circuit_scenario(
            db,
            ctx,
            proj["id"],
            ver["id"],
            policy_rules=[{"id": "b", "source": "EVAL", "metric": "AuthoritativeSemanticCorrectness", "comparison": "GE", "threshold": "0.75", "severity": "BLOCK"}],
            total_trials=2,
            case_specs=clean_specs,
        )
        assert base_er.metrics_json["AuthoritativeSemanticCorrectness"] == "1.000000"
        proj_row = db.get(Project, proj["id"])
        assert proj_row is not None
        proj_row.baseline_eval_run_id = base_er.id
        db.flush()

        # LE 0.80: conservative max_bound=1.00 > 0.80 -> even with approval, stays ERROR / UNCOMPUTABLE_METRIC
        pol_ge75.rules_json = [
            {"id": "r-le80", "source": "EVAL", "metric": "AuthoritativeSemanticCorrectness", "comparison": "LE", "threshold": "0.80", "severity": "BLOCK"}
        ]
        db.flush()
        dec_le80, deliv_le80 = evaluate_run_gate(
            db, ctx, pr_ge75, pol_ge75, False, er_ge75, unknown_required_approved=True, allow_short_circuit_bounds=True
        )
        assert dec_le80.verdict == "ERROR"
        assert dec_le80.error_classification == "UNCOMPUTABLE_METRIC"
        assert deliv_le80 == "GATE_BLOCKED"

        # BASELINE_DELTA GE -0.25 -> min_bound 0.75 - 1.00 = -0.25 >= -0.25 -> PASS
        pr_ge75.baseline_eval_run_id = base_er.id
        pol_ge75.rules_json = [
            {
                "id": "bd-ge",
                "source": "BASELINE_DELTA",
                "delta_mode": "ABSOLUTE",
                "metric": "AuthoritativeSemanticCorrectness",
                "comparison": "GE",
                "threshold": "-0.25",
                "severity": "BLOCK",
            }
        ]
        db.flush()
        dec_bd_ge, deliv_bd_ge = evaluate_run_gate(
            db, ctx, pr_ge75, pol_ge75, False, er_ge75, unknown_required_approved=True, allow_short_circuit_bounds=True
        )
        assert dec_bd_ge.verdict == "PASS" and deliv_bd_ge == "SUCCEEDED"

        # BASELINE_DELTA LE -0.10 -> conservative max_bound 1.00 - 1.00 = 0.00 > -0.10 -> ERROR / UNCOMPUTABLE_METRIC
        pol_ge75.rules_json = [
            {
                "id": "bd-le",
                "source": "BASELINE_DELTA",
                "delta_mode": "ABSOLUTE",
                "metric": "AuthoritativeSemanticCorrectness",
                "comparison": "LE",
                "threshold": "-0.10",
                "severity": "BLOCK",
            }
        ]
        db.flush()
        dec_bd_le, deliv_bd_le = evaluate_run_gate(
            db, ctx, pr_ge75, pol_ge75, False, er_ge75, unknown_required_approved=True, allow_short_circuit_bounds=True
        )
        assert dec_bd_le.verdict == "ERROR"
        assert dec_bd_le.error_classification == "UNCOMPUTABLE_METRIC"
        assert deliv_bd_le == "GATE_BLOCKED"


def test_composite_engine_fail_closed_ingestion_and_external_trace_url(authenticated):
    """Composite OSS engines ingestion persists engines_json/engine_versions_json, resolves
    external_trace_url via ObservabilityProvider, and fails closed on MISSING_ENGINE_REPORT
    and ENGINE_VERSION_MISMATCH."""
    app, client, headers = authenticated
    ctx = _admin_ctx(client, app, headers)

    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "s3-comp", "name": "Composite Engines"},
    ).json()
    ds = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": proj["id"],
            "name": "comp-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "c1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"q": "hello"},
                    "expected_output_json": {"a": "world"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    ).json()

    class _StubObservability:
        def trace_url_for(self, _ctx, trace_id: str) -> str | None:
            return f"https://langfuse.internal.example/traces/{trace_id}"

    with Session(app.state.engine) as db:
        bp = PipelineBlueprint(
            workspace_id=ctx.workspace_id,
            project_id=proj["id"],
            revision=1,
            stage_config_json={
                "stages": [
                    {"key": "checkout", "enabled": True, "parameters": {}},
                    {
                        "key": "eval",
                        "enabled": True,
                        "parameters": {
                            "dataset_version_id": ver["id"],
                            "engines": [
                                {"provider": "deterministic", "metrics": ["ExactMatch"]},
                                {"provider": "promptfoo", "metrics": ["PromptInjectionPassRate"]},
                            ],
                        },
                    },
                    {"key": "gate", "enabled": True, "parameters": {}},
                ]
            },
            template_version="v1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        pol = QualityGatePolicy(
            workspace_id=ctx.workspace_id,
            project_id=proj["id"],
            revision=2,
            enabled=True,
            rules_json=[
                {"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "pi", "source": "EVAL", "metric": "PromptInjectionPassRate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
            ],
        )
        db.add_all([bp, pol])
        db.flush()
        pr = PipelineRun(
            workspace_id=ctx.workspace_id,
            project_id=proj["id"],
            blueprint_id=bp.id,
            policy_id=pol.id,
            trigger_type="MANUAL",
            branch="main",
            commit_sha="b" * 40,
            status="RUNNING",
            client_run_token=new_id(),
            parameters_json={},
        )
        db.add(pr)
        db.flush()

        eval_stage_params = {
            "dataset_version_id": ver["id"],
            "engines": [
                {"provider": "deterministic", "metrics": ["ExactMatch"]},
                {"provider": "promptfoo", "version": "0.109.0", "metrics": ["PromptInjectionPassRate"]},
            ],
        }
        planned_engines = DEFAULT_EVAL_PROVIDER_REGISTRY.plan_stage(
            eval_stage_params,
            allow_external_llm=True,
            has_local_llm=False,
        )
        engine_blocks = [
            {
                "provider": p.provider,
                "version": p.resolved_version,
                "version_source": p.version_source,
                "status": "COMPLETED",
                "config_sha256": p.config_sha256,
                "failure_reason": None,
            }
            for p in planned_engines
        ]
        # 1. Complete composite Wire v1 report with external_trace_id succeeds and populates engine_versions_json & external_trace_url
        good_payload = {
            "schema_version": 1,
            "run": {
                "pipeline_run_id": pr.id,
                "commit_sha": pr.commit_sha,
                "dataset_version_id": ver["id"],
                "prompt_version": None,
                "evaluator_type": "composite",
                "evaluator_version": "1.0.0",
                "eval_config_hash": "1" * 64,
                "model_config_json": None,
                "env_fingerprint_json": None,
                "trial_index": 1,
                "total_trials": 1,
                "p50_latency_ms": "12.000000",
                "p95_latency_ms": "12.000000",
                "prompt_tokens": None,
                "completion_tokens": None,
                "estimated_cost_usd": None,
                "engines": engine_blocks,
                "engine_versions": {"deterministic": "1.0.0", "promptfoo": "0.109.0"},
                "metrics_json": {"ExactMatch": "1.000000", "PromptInjectionPassRate": "1.000000"},
                "status": "COMPLETED",
                "failure_reason": None,
            },
            "cases": [
                {
                    "case_key": "c1",
                    "input_hash": case_input_digest({"q": "hello"}),
                    "status": "PASS",
                    "actual_output_artifact_id": None,
                    "metric_scores_json": {
                        "ExactMatch": "1.000000",
                        "PromptInjectionPassRate": "1.000000",
                    },
                    "actual_tools_json": None,
                    "latency_ms": "12.000000",
                    "tokens": None,
                    "cost_usd": None,
                    "failure_reason": None,
                    "evidence_json": {"actual_output": {"a": "world"}},
                    "engine_results": {
                        "deterministic": {"status": "PASS", "metrics": {"ExactMatch": "1.000000"}},
                        "promptfoo": {"status": "PASS", "metrics": {"PromptInjectionPassRate": "1.000000"}},
                    },
                    "external_trace_id": "lf-trace-42",
                }
            ],
        }
        er_ok = eval_runs.import_report(
            db,
            ctx,
            json.dumps(good_payload).encode("utf-8"),
            EvalBinding(pr.id, ver["id"], 1),
            Redactor([]),
            scheduled=True,
            stage=eval_stage_params,
            observability=_StubObservability(),
        )
        assert er_ok.status == "COMPLETED", er_ok.failure_reason
        assert [b["provider"] for b in (er_ok.engines_json or [])] == ["deterministic", "promptfoo"]
        assert er_ok.engine_versions_json == {"deterministic": "1.0.0", "promptfoo": "0.109.0"}
        cr_ok = db.scalar(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == er_ok.id))
        assert cr_ok is not None
        assert cr_ok.external_trace_id == "lf-trace-42"
        assert cr_ok.external_trace_url == "https://langfuse.internal.example/traces/lf-trace-42"
        assert set((cr_ok.evidence_json or {}).get("engine_results", {}).keys()) == {
            "deterministic",
            "promptfoo",
        }

        # 2. Missing engine report fails closed with canonical MISSING_ENGINE_REPORT
        pr2 = PipelineRun(
            workspace_id=ctx.workspace_id,
            project_id=proj["id"],
            blueprint_id=bp.id,
            policy_id=pol.id,
            trigger_type="MANUAL",
            branch="main",
            commit_sha="c" * 40,
            status="RUNNING",
            client_run_token=new_id(),
            parameters_json={},
        )
        db.add(pr2)
        db.flush()
        missing_eng = deepcopy(good_payload)
        missing_eng["run"]["pipeline_run_id"] = pr2.id
        missing_eng["run"]["commit_sha"] = pr2.commit_sha
        missing_eng["run"]["engines"] = [engine_blocks[0]]
        missing_eng["run"]["engine_versions"] = {"deterministic": "1.0.0"}
        er_missing = eval_runs.import_report(
            db,
            ctx,
            json.dumps(missing_eng).encode("utf-8"),
            EvalBinding(pr2.id, ver["id"], 1),
            Redactor([]),
            scheduled=True,
            stage=eval_stage_params,
        )
        assert er_missing.status == "ERROR"
        assert "MISSING_ENGINE_REPORT" in (er_missing.failure_reason or "")
        dec_missing, _ = evaluate_run_gate(db, ctx, pr2, pol, False, er_missing)
        assert dec_missing.verdict == "ERROR"
        assert dec_missing.error_classification == "MISSING_ENGINE_REPORT"

        # 3. Direct EvalReportIngestor check for ENGINE_VERSION_MISMATCH
        pr3 = PipelineRun(
            workspace_id=ctx.workspace_id,
            project_id=proj["id"],
            blueprint_id=bp.id,
            policy_id=pol.id,
            trigger_type="MANUAL",
            branch="main",
            commit_sha="d" * 40,
            status="RUNNING",
            client_run_token=new_id(),
            parameters_json={},
        )
        db.add(pr3)
        db.flush()
        bad_ver = deepcopy(good_payload)
        bad_ver["run"]["pipeline_run_id"] = pr3.id
        bad_ver["run"]["commit_sha"] = pr3.commit_sha
        bad_ver["run"]["engines"][1]["version"] = "9.9.9"
        bad_ver["run"]["engine_versions"] = {"deterministic": "1.0.0", "promptfoo": "9.9.9"}
        er_ver = eval_runs.import_report(
            db,
            ctx,
            json.dumps(bad_ver).encode("utf-8"),
            EvalBinding(pr3.id, ver["id"], 1),
            Redactor([]),
            scheduled=True,
            stage=eval_stage_params,
        )
        assert er_ver.status == "ERROR"
        assert "ENGINE_VERSION_MISMATCH" in (er_ver.failure_reason or "")
        dec_ver, _ = evaluate_run_gate(db, ctx, pr3, pol, False, er_ver)
        assert dec_ver.verdict == "ERROR"
        assert dec_ver.error_classification == "ENGINE_VERSION_MISMATCH"
