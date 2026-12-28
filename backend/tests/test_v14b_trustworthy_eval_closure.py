"""Trustworthy evaluation, 5-state GateEngine, durable GateHumanReview,
UTF-8 span citation verification, cache invalidation, engine_versions comparability,
artifact binding, compose guard, and dual-mode remediation tests."""

from __future__ import annotations

from datetime import timedelta
import hashlib
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.generator import _validate_stages as validate_blueprint_stages
from app.adapters.git import RoutingGitProvider
from app.adapters.git.remediation import RemediationGitAdapter
from app.adapters.protocols import RepoRef
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import StreamingRedactor
from app.domains.deployments.releases import recheck_delivery_gate
from app.domains.evaluations.baseline import validate_baseline_eligibility
from app.domains.evaluations.citations import citation_report_outcome, verify_exact_utf8_span
from app.domains.evaluations.datasets import digest
from app.domains.evaluations.dispatch import cache_key
from app.domains.evaluations.metric_registry import (
    METRIC_REGISTRY_VERSION,
    derive_case_status,
    recompute_run_resources,
)
from app.domains.evaluations.runs import (
    aggregate as aggregate_eval,
    evidence_digest,
    store_observation_artifacts_outside_tx,
)
from app.domains.pipelines.journal import Journal
from app.domains.pipelines.runs import adjudicate_run_gate_review
from app.domains.quality_gates import reviews as gate_reviews
from app.domains.quality_gates.engine import (
    Evidence,
    GateEngine,
    comparability as gate_comparability,
)
from app.domains.quality_gates.policy import (
    evaluate_run_gate as evaluate_gate,
    policy_uses_llm_metrics,
)
from app.domains.remediations.patch_guard import validate_source_path
from app.domains.remediations.reconciler import _outcome as remediation_outcome
from app.models import (
    Artifact,
    AuditEntry,
    DeploymentEnvironment,
    DiagnosticReport,
    EvalCallRecord,
    EvalCase,
    EvalCaseResult,
    EvalRun,
    GateHumanReview,
    IdempotencyRecord,
    PipelineRun,
    Project,
    QualityGateDecision,
    QualityGatePolicy,
    RemediationProposal,
)
from app.models.base import new_id, utcnow
from app.reconciliation import reconcile_once


def _admin_id(client, headers) -> str:
    return client.get("/api/v1/auth/me", headers=headers).json()["principal"]["id"]


def _init_local_repo(app, repo_path: Path) -> str:
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_path), "config", "user.name", "Test"], check=True, capture_output=True)
    (repo_path / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_path), "commit", "-m", "init"], check=True, capture_output=True)
    app.state.git.roots = (*app.state.git.roots, repo_path.parent.resolve())
    return str(repo_path.resolve())


# ---------------------------------------------------------------------------
# 1. Exact UTF-8 Span Verification & 3-State Citation Report Outcome
# ---------------------------------------------------------------------------


def test_utf8_span_verifier_and_three_state_citation_outcome():
    # ASCII exact span
    ascii_doc = "Policy section 4: Refunds are strictly prohibited after 7 days of purchase."
    quote = "Refunds are strictly prohibited after 7 days"
    raw_ascii = ascii_doc.encode("utf-8")
    start = raw_ascii.index(quote.encode("utf-8"))
    end = start + len(quote.encode("utf-8"))
    assert verify_exact_utf8_span(ascii_doc, start, end, quote) == (True, "EXACT_BYTE_MATCH")
    assert verify_exact_utf8_span(ascii_doc, start + 1, end, quote) == (False, "EXACT_BYTE_MISMATCH")
    assert verify_exact_utf8_span(ascii_doc, -1, end, quote) == (False, "SPAN_OUT_OF_BOUNDS")
    assert verify_exact_utf8_span(ascii_doc, end, start, quote) == (False, "SPAN_OUT_OF_BOUNDS")
    assert verify_exact_utf8_span(ascii_doc, start, len(raw_ascii) + 1, quote) == (False, "SPAN_OUT_OF_BOUNDS")

    # Multi-byte UTF-8 exact byte boundaries vs mid-character boundary corruption
    zh_doc = "退货政策：商品签收后30天内支持无理由退货。"
    zh_quote = "30天内支持无理由退货"
    raw_zh = zh_doc.encode("utf-8")
    zh_start = raw_zh.index(zh_quote.encode("utf-8"))
    zh_end = zh_start + len(zh_quote.encode("utf-8"))
    assert verify_exact_utf8_span(zh_doc, zh_start, zh_end, zh_quote) == (True, "EXACT_BYTE_MATCH")
    assert verify_exact_utf8_span(zh_doc, zh_start, zh_end - 1, zh_quote) == (False, "INVALID_UTF8_BOUNDARY")

    # 3-state citation_report_outcome + derive_case_status Fail-Closed integration
    assert citation_report_outcome(None) == "NONE"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": True, "support_passed": True, "total_citations": 1}) == "PASSED"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": False, "support_passed": False, "total_citations": 1}) == "FAILED"
    assert citation_report_outcome({"existence_passed": True, "integrity_passed": True, "support_passed": None, "total_citations": 1}) == "UNVERIFIED"

    st_ok, _ = derive_case_status(
        reported_status="PASS",
        metric_scores={"Faithfulness": "1.000000"},
        citation_verification={"existence_passed": True, "integrity_passed": True, "support_passed": True, "total_citations": 1},
        require_citation_support=True,
    )
    assert st_ok == "PASS"

    st_unv, reasons_unv = derive_case_status(
        reported_status="PASS",
        metric_scores={"Faithfulness": "1.000000"},
        citation_verification={"existence_passed": True, "integrity_passed": True, "support_passed": None, "total_citations": 1},
        require_citation_support=True,
    )
    assert st_unv == "UNKNOWN"
    assert "CITATION_SUPPORT_UNVERIFIED" in reasons_unv

    st_fail, reasons_fail = derive_case_status(
        reported_status="PASS",
        metric_scores={"Faithfulness": "1.000000"},
        citation_verification={"existence_passed": True, "integrity_passed": False, "support_passed": False, "total_citations": 1},
        require_citation_support=True,
    )
    assert st_fail == "FAIL"
    assert "CITATION_TRIPLET_FAILED" in reasons_fail


# ---------------------------------------------------------------------------
# 2. Honest Resource Recomputation & Removed Dead Routes
# ---------------------------------------------------------------------------


def test_recompute_resources_honest_null_and_overflow_rejection():
    res = recompute_run_resources(
        [
            {"call_role": "TARGET", "prompt_tokens": 100, "completion_tokens": 25, "cost_usd": "0.001000", "latency_ms": "120"},
            {"call_role": "JUDGE", "prompt_tokens": 200, "completion_tokens": 50, "cost_usd": None, "latency_ms": "240"},
        ]
    )
    assert res["prompt_tokens"] == 300
    assert res["completion_tokens"] == 75
    assert res["estimated_cost_usd"] is None
    assert res["p50_latency_ms"] == "120.000000"
    assert res["p95_latency_ms"] == "120.000000"

    with pytest.raises(ValueError, match="RESOURCE_TOTAL_OVERFLOW"):
        recompute_run_resources(
            [{"call_role": "TARGET", "prompt_tokens": 2_147_483_648, "completion_tokens": 1, "cost_usd": "0.01", "latency_ms": "10"}]
        )


def test_removed_calibration_call_records_and_promote_routes_return_404(authenticated):
    _app, client, headers = authenticated
    assert METRIC_REGISTRY_VERSION == "registry-v4"
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "dead-routes", "name": "Dead Routes Check"},
    ).json()
    assert client.get(f"/api/v1/projects/{proj['id']}/judge-calibrations", headers=headers).status_code == 404
    assert client.post(f"/api/v1/projects/{proj['id']}/judge-calibrations", headers=headers, json={}).status_code == 404
    assert client.get(f"/api/v1/eval-runs/{new_id()}/call-records", headers=headers).status_code == 404
    assert client.post(f"/api/v1/eval-runs/{new_id()}/promote-failures", headers=headers, json={}).status_code == 404


# ---------------------------------------------------------------------------
# 3. Deterministic vs LLM Policy Detection & Zero Calibration Blocking
# ---------------------------------------------------------------------------


def test_policy_uses_llm_metrics_and_standard_production_needs_no_calibration(authenticated, tmp_path):
    assert (
        policy_uses_llm_metrics(
            [
                {"id": "t", "source": "TEST", "metric": "failed", "comparison": "LE", "threshold": "0", "severity": "BLOCK"},
                {"id": "e1", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "e2", "source": "EVAL", "metric": "SafetyPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "e3", "source": "EVAL", "metric": "PromptInjectionPassRate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
            ]
        )
        is False
    )
    assert (
        policy_uses_llm_metrics(
            [{"id": "f", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"}]
        )
        is True
    )

    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id
    repo_url = _init_local_repo(app, tmp_path / "std-llm-repo")
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "std-llm", "name": "Standard LLM", "provider": "local", "repository_url": repo_url, "default_branch": "main"},
    ).json()
    ds = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={"project_id": proj["id"], "name": "ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "q1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": False,
                    "input_json": {"q": "policy"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": ["doc-1"],
                }
            ],
        },
    ).json()
    bp = client.post(
        f"/api/v1/projects/{proj['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ver["id"]}},
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()
    p0 = client.get(f"/api/v1/projects/{proj['id']}/quality-gate-policy", headers=headers).json()
    std_pol = client.put(
        f"/api/v1/projects/{proj['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p0["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "STANDARD_PRODUCTION",
            "rules": [{"id": "f", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"}],
        },
    ).json()
    run = client.post(
        f"/api/v1/projects/{proj['id']}/runs",
        headers={**headers, "Idempotency-Key": "std-llm-run"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run["id"])
        pol_row = db.get(QualityGatePolicy, std_pol["id"])
        assert pr is not None and pol_row is not None
        er = EvalRun(
            workspace_id=wid,
            project_id=proj["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="deepeval",
            evaluator_version="2.6.5",
            eval_config_hash="b" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.950000"},
            engine_versions_json={"deepeval": "2.6.5"},
            status="COMPLETED",
            report_sha256="9" * 64,
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
        )
        db.add(er)
        db.flush()
        dec, next_status = evaluate_gate(db, ctx, pr, pol_row, False, er)
        assert dec.verdict == "PASS"
        assert next_status == "SUCCEEDED"


# ---------------------------------------------------------------------------
# 4. Durable GateHumanReview, Redaction, Atomic Timeout, & Artifact Drift
# ---------------------------------------------------------------------------


def test_durable_gate_human_review_adjudicate_timeout_redaction_and_artifact_drift(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "review-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "review-demo", "name": "Review Demo", "provider": "local", "repository_url": repo_url, "default_branch": "main"},
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={"project_id": project["id"], "name": "rev-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
    ).json()
    secret_val = "sk-super-secret-review-token-999"
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": f"q1-{secret_val}",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"q": "policy?"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": ["doc-1"],
                }
            ],
        },
    ).json()

    pol = client.get(f"/api/v1/projects/{project['id']}/quality-gate-policy", headers=headers).json()
    pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": pol["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "STANDARD_PRODUCTION",
            "human_review_timeout_minutes": 60,
            "rules": [{"id": "faith", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"}],
        },
    ).json()

    sut_sha = hashlib.sha256(b"evaluated-image-bytes").hexdigest()
    other_sha = hashlib.sha256(b"drifted-image-bytes").hexdigest()
    bp = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ver["id"]}},
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()

    run1 = client.post(f"/api/v1/projects/{project['id']}/runs", headers={**headers, "Idempotency-Key": "rev-run-1"}, json={"blueprint_id": bp["id"]}).json()
    run2 = client.post(f"/api/v1/projects/{project['id']}/runs", headers={**headers, "Idempotency-Key": "rev-run-2"}, json={"blueprint_id": bp["id"]}).json()
    run3 = client.post(f"/api/v1/projects/{project['id']}/runs", headers={**headers, "Idempotency-Key": "rev-run-3"}, json={"blueprint_id": bp["id"]}).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        pol_row = db.get(QualityGatePolicy, pol["id"])
        assert case_row is not None and pol_row is not None
        red = StreamingRedactor([secret_val])
        for idx, rid in enumerate((run1["id"], run2["id"], run3["id"])):
            pr = db.get(PipelineRun, rid)
            assert pr is not None
            pr.status = "GATE_EVALUATING"
            er = EvalRun(
                workspace_id=wid,
                project_id=project["id"],
                pipeline_run_id=rid,
                commit_sha=pr.commit_sha,
                dataset_version_id=ver["id"],
                evaluator_type="deepeval",
                evaluator_version="2.6.5",
                eval_config_hash="b" * 64,
                env_fingerprint_json={"sut_artifact_sha256": sut_sha},
                engine_versions_json={"deepeval": "2.6.5"},
                trial_index=1,
                total_trials=1,
                metrics_json={"Faithfulness": "0.950000"},
                status="COMPLETED",
                origin="PLATFORM_RUNNER",
                trust_level="ATTESTED",
                integrity_status="VERIFIED",
                wire_version=2,
                sut_artifact_sha256=sut_sha,
            )
            db.add(er)
            db.flush()
            db.add(
                EvalCaseResult(
                    workspace_id=wid,
                    eval_run_id=er.id,
                    case_id=case_row.id,
                    input_hash=digest(case_row.input_json),
                    status="PASS",
                    derived_status="UNKNOWN",
                    metric_scores_json={"Faithfulness": "0.950000"},
                    evidence_json={},
                    review_status="UNREVIEWED",
                )
            )
            db.flush()
            trig, pending = gate_reviews.evaluate_review_triggers(db, ctx, policy=pol_row, eval_run=er, redactor=red)
            assert "UNKNOWN_REQUIRED_OUTCOME" in trig
            assert secret_val not in pending[0]["case_key"]
            rev = gate_reviews.ensure_pending_review(
                db, ctx, run=pr, policy=pol_row, eval_run=er, trigger_reasons=trig, pending_cases=pending, redactor=red
            )
            if idx == 1:
                rev.due_at = utcnow() - timedelta(minutes=5)
            elif idx == 2:
                rev.pending_cases_json = [{"case_key": f"legacy-{secret_val}", "reasons": ["UNKNOWN_REQUIRED_OUTCOME"]}]
                rev.due_at = utcnow() + timedelta(seconds=30)
        db.commit()

    # Defense-in-depth read redaction on API endpoints
    get_one = client.get(f"/api/v1/runs/{run3['id']}/gate-review", headers=headers)
    assert get_one.status_code == 200 and secret_val not in get_one.text
    get_list = client.get(f"/api/v1/projects/{project['id']}/gate-reviews", headers=headers)
    assert get_list.status_code == 200 and secret_val not in get_list.text

    # Reconciler settles overdue run2 -> TIMED_OUT + non-waivable ERROR, while run1 stays in GATE_EVALUATING
    reconcile_once(app)
    assert client.get(f"/api/v1/runs/{run1['id']}", headers=headers).json()["run"]["status"] == "GATE_EVALUATING"
    assert client.get(f"/api/v1/runs/{run2['id']}", headers=headers).json()["run"]["status"] == "GATE_BLOCKED"
    dec2 = client.get(f"/api/v1/runs/{run2['id']}/gate-decision", headers=headers).json()["decision"]
    assert dec2["verdict"] == "ERROR"
    assert dec2["error_classification"] == "HUMAN_REVIEW_TIMEOUT"
    waive_res = client.post(
        f"/api/v1/runs/{run2['id']}/gate-waiver",
        headers={**headers, "Idempotency-Key": "waive-timeout"},
        json={"reason": "attempt override"},
    )
    assert waive_res.status_code == 409

    # Atomic deadline race on run3 settles cleanly without leaving response_status=0 idempotency row
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        rev_row = db.scalar(select(GateHumanReview).where(GateHumanReview.pipeline_run_id == run3["id"]))
        assert rev_row is not None
        t0 = rev_row.due_at - timedelta(seconds=5)
        t1 = rev_row.due_at + timedelta(seconds=5)
        clock = iter([t0, t1, t1, t1, t1])
        orig_utcnow = gate_reviews.utcnow
        gate_reviews.utcnow = lambda: next(clock, t1)
        try:
            with pytest.raises(ServiceError) as to_exc:
                adjudicate_run_gate_review(
                    db,
                    ctx,
                    run3["id"],
                    decision_action="APPROVE",
                    note="too late",
                    expected_version=rev_row.version_no,
                    idempotency_key="atomic-timeout-key",
                    view_fn=lambda r, d, s: {"status": r.status},
                )
            assert to_exc.value.code == "HUMAN_REVIEW_TIMEOUT"
        finally:
            gate_reviews.utcnow = orig_utcnow
        assert db.scalar(select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == "atomic-timeout-key")) is None
        db.expire_all()
        settled = db.scalar(select(GateHumanReview).where(GateHumanReview.pipeline_run_id == run3["id"]))
        settled_run = db.scalar(select(PipelineRun).where(PipelineRun.id == run3["id"]))
        assert settled is not None and settled.status == "TIMED_OUT"
        assert settled_run is not None and settled_run.status == "GATE_BLOCKED"
        transition_audit = db.scalar(
            select(AuditEntry).where(AuditEntry.operation == "pipeline_run.transition", AuditEntry.resource_id == run3["id"])
        )
        assert transition_audit is not None
        assert transition_audit.details_json.get("cause") == "HUMAN_REVIEW_TIMEOUT"
        journal = Journal(app.state.artifacts.root, ctx, run2["id"])
        journal.refresh()
        assert journal.done is True

    # Human Admin adjudicates run1 -> APPROVE -> SUCCEEDED
    rev1 = client.get(f"/api/v1/runs/{run1['id']}/gate-review", headers=headers).json()
    assert rev1["status"] == "PENDING"
    adj = client.post(
        f"/api/v1/runs/{run1['id']}/gate-review/adjudicate",
        headers={**headers, "Idempotency-Key": "adj-1"},
        json={"decision": "APPROVE", "note": "Verified trace manually", "version_no": rev1["version_no"]},
    )
    assert adj.status_code == 200
    assert adj.json()["run_status"] == "SUCCEEDED"
    assert adj.json()["decision"]["verdict"] == "PASS"

    # Executable artifact digest binding (sut_artifact_sha256): drifted image -> 409 ARTIFACT_DRIFT; verified -> 202
    env = client.post(
        f"/api/v1/projects/{project['id']}/environments",
        headers=headers,
        json={"name": "staging", "require_manual_approval": False, "deploy_mode": "MANAGED_IMAGE"},
    ).json()
    with Session(app.state.engine) as db:
        for img_tag, img_sha in (("demo:drifted", other_sha), ("demo:verified", sut_sha)):
            db.add(
                Artifact(
                    workspace_id=wid,
                    project_id=project["id"],
                    pipeline_run_id=run1["id"],
                    name=img_tag,
                    media_type="application/vnd.oci.image.manifest.v1+json",
                    storage_key=img_sha,
                    content_sha256=img_sha,
                    size_bytes=128,
                )
            )
        db.commit()

    app.state.build_manifests = SimpleNamespace(verify_stored=lambda *args, **kwargs: True)
    drift_res = client.post(
        f"/api/v1/projects/{project['id']}/releases",
        headers={**headers, "Idempotency-Key": "rel-drift"},
        json={"environment_id": env["id"], "pipeline_run_id": run1["id"], "image_tag": "demo:drifted", "image_digest": other_sha},
    )
    assert drift_res.status_code == 409
    assert drift_res.json()["error"]["code"] == "ARTIFACT_DRIFT"

    ok_res = client.post(
        f"/api/v1/projects/{project['id']}/releases",
        headers={**headers, "Idempotency-Key": "rel-ok"},
        json={"environment_id": env["id"], "pipeline_run_id": run1["id"], "image_tag": "demo:verified", "image_digest": sut_sha},
    )
    assert ok_res.status_code == 202


# ---------------------------------------------------------------------------
# 5. HIGH_RISK_PRODUCTION Hard Gate + Mandatory Human Review & DEV_EXPLORATORY Block
# ---------------------------------------------------------------------------


def test_high_risk_hard_gate_mandatory_review_and_dev_exploratory_protected_block(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "risk-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "risk-demo", "name": "Risk Demo", "provider": "local", "repository_url": repo_url, "default_branch": "main"},
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={"project_id": project["id"], "name": "risk-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "k1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"q": "policy"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": ["doc-1"],
                }
            ],
        },
    ).json()
    bp = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ver["id"]}},
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()

    # 1. HIGH_RISK_PRODUCTION policy WITHOUT deterministic hard gate -> non-waivable ERROR!
    pol = client.get(f"/api/v1/projects/{project['id']}/quality-gate-policy", headers=headers).json()
    hr_no_det = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": pol["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "HIGH_RISK_PRODUCTION",
            "rules": [{"id": "faith-only", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"}],
        },
    ).json()
    run_hr = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "hr-run-1"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run_hr["id"])
        pol_row = db.get(QualityGatePolicy, hr_no_det["id"])
        assert pr is not None and pol_row is not None
        er = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="deepeval",
            evaluator_version="2.6.5",
            eval_config_hash="c" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.990000", "ExactMatch": "1.000000"},
            engine_versions_json={"deterministic": "1.0.0", "deepeval": "2.6.5"},
            status="COMPLETED",
            report_sha256="9" * 64,
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
        )
        db.add(er)
        db.flush()
        dec, next_status = evaluate_gate(db, ctx, pr, pol_row, False, er)
        assert dec.verdict == "ERROR"
        assert dec.error_classification == "HIGH_RISK_DETERMINISTIC_GATE_REQUIRED"
        assert next_status == "GATE_BLOCKED"
        db.commit()

    # 2. HIGH_RISK_PRODUCTION WITH deterministic hard gate + LLM metric -> mandatory GateHumanReview (non-waivable without approval)
    hr_with_det = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": hr_no_det["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "HIGH_RISK_PRODUCTION",
            "rules": [
                {"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "faith", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"},
            ],
        },
    ).json()
    run_hr_waive = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "run-hr-waive"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr_w = db.get(PipelineRun, run_hr_waive["id"])
        pol_w = db.get(QualityGatePolicy, hr_with_det["id"])
        er_prev = db.scalar(select(EvalRun).where(EvalRun.pipeline_run_id == run_hr["id"]))
        assert pr_w is not None and pol_w is not None and er_prev is not None
        trig_hr, _ = gate_reviews.evaluate_review_triggers(db, ctx, policy=pol_w, eval_run=er_prev)
        assert "HIGH_RISK_MANDATORY_REVIEW" in trig_hr
        pr_w.status = "GATE_BLOCKED"
        db.add(
            QualityGateDecision(
                workspace_id=wid,
                pipeline_run_id=pr_w.id,
                policy_id=pol_w.id,
                eval_run_id=None,
                verdict="FAIL",
                comparability="NO_BASELINE",
                rule_results_json=[],
            )
        )
        db.commit()
    waive_hr = client.post(
        f"/api/v1/runs/{run_hr_waive['id']}/gate-waiver",
        headers={**headers, "Idempotency-Key": "waive-hr-blocked"},
        json={"reason": "attempt bypass"},
    )
    assert waive_hr.status_code == 409
    assert waive_hr.json()["error"]["code"] == "MANDATORY_HUMAN_REVIEW_REQUIRED"

    # 3. DEV_EXPLORATORY allows exploratory run PASS, but blocks PROTECTED release!
    dev_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": hr_with_det["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "DEV_EXPLORATORY",
            "rules": [{"id": "faith", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"}],
        },
    ).json()
    run_dev = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "dev-run-1"},
        json={"blueprint_id": bp["id"]},
    ).json()
    prod_env = client.post(
        f"/api/v1/projects/{project['id']}/environments",
        headers=headers,
        json={"name": "production", "require_manual_approval": True, "protection_level": "PROTECTED", "deploy_mode": "MANAGED_IMAGE"},
    ).json()
    img_sha = hashlib.sha256(b"prod-image").hexdigest()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run_dev["id"])
        pol_row = db.get(QualityGatePolicy, dev_pol["id"])
        env_row = db.get(DeploymentEnvironment, prod_env["id"])
        assert pr is not None and pol_row is not None and env_row is not None
        er_dev = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="deepeval",
            evaluator_version="2.6.5",
            eval_config_hash="d" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.950000"},
            engine_versions_json={"deepeval": "2.6.5"},
            status="COMPLETED",
            report_sha256="9" * 64,
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            sut_artifact_sha256=img_sha,
        )
        db.add(er_dev)
        db.flush()
        dec_dev, next_status = evaluate_gate(db, ctx, pr, pol_row, False, er_dev)
        assert dec_dev.verdict == "PASS" and next_status == "SUCCEEDED"
        db.add(dec_dev)
        pr.status = "SUCCEEDED"
        db.add(
            Artifact(
                workspace_id=wid,
                project_id=project["id"],
                pipeline_run_id=pr.id,
                name="demo:v1",
                media_type="application/vnd.oci.image.manifest.v1+json",
                storage_key=img_sha,
                content_sha256=img_sha,
                size_bytes=64,
            )
        )
        db.flush()
        with pytest.raises(ServiceError) as rec_exc:
            recheck_delivery_gate(db, ctx, pr, env_row, expected_artifact_digest=img_sha)
        assert rec_exc.value.code == "GATE_BLOCKED"
        db.commit()

    app.state.build_manifests = SimpleNamespace(verify_stored=lambda *args, **kwargs: True)
    blocked_prod = client.post(
        f"/api/v1/projects/{project['id']}/releases",
        headers={**headers, "Idempotency-Key": "prod-dev-exp-block"},
        json={"environment_id": prod_env["id"], "pipeline_run_id": run_dev["id"], "image_tag": "demo:v1", "image_digest": img_sha},
    )
    assert blocked_prod.status_code == 409
    assert blocked_prod.json()["error"]["code"] == "GATE_BLOCKED"


# ---------------------------------------------------------------------------
# 6. Cache Key Invalidation, Engine Version Comparability, & Security Guards
# ---------------------------------------------------------------------------


def test_cache_key_and_engine_versions_comparability_and_guards():
    ctx = SimpleNamespace(workspace_id="ws-1")
    ver = SimpleNamespace(id="v-1", content_sha256="a" * 64)
    owner = SimpleNamespace(project_id="p-1", allow_external_llm=False, sensitivity_level="INTERNAL")
    base_plan = {
        "stage_sha256": "1" * 64,
        "execution_sha256": "2" * 64,
        "commit_sha": "c" * 40,
        "eval_config_hash": "3" * 64,
        "total_trials": 1,
        "profile_ids": {},
        "sut_artifact_sha256": "4" * 64,
        "engines_plan_sha256": "5" * 64,
    }
    k1 = cache_key(ctx, ver, owner, base_plan, {})
    k2 = cache_key(ctx, ver, owner, {**base_plan, "sut_artifact_sha256": "6" * 64}, {})
    k3 = cache_key(ctx, ver, owner, {**base_plan, "engines_plan_sha256": "7" * 64}, {})
    assert len({k1, k2, k3}) == 3

    # engine_versions mismatch -> comparability == LIMITED -> BASELINE_DELTA fails closed (ERROR: INCOMPATIBLE_BASELINE)
    ev_a = Evidence(
        project_id="p-1",
        content_hash="a" * 64,
        config_hash="b" * 64,
        case_count=10,
        metrics={"Faithfulness": "0.920000"},
        status="COMPLETED",
        failure_reason=None,
        engine_versions={"deterministic": "1.0.0", "deepeval": "2.6.5"},
    )
    ev_b = Evidence(
        project_id="p-1",
        content_hash="a" * 64,
        config_hash="b" * 64,
        case_count=10,
        metrics={"Faithfulness": "0.940000"},
        status="COMPLETED",
        failure_reason=None,
        engine_versions={"deterministic": "1.0.0", "deepeval": "2.7.0"},
    )
    assert gate_comparability(ev_b, ev_a) == "LIMITED"
    pol_delta = SimpleNamespace(
        enabled=True,
        block_warning=False,
        allow_skipped_eval=False,
        rules_json=[
            {
                "id": "d1",
                "source": "BASELINE_DELTA",
                "delta_mode": "ABSOLUTE",
                "metric": "Faithfulness",
                "comparison": "GE",
                "threshold": "-0.05",
                "severity": "BLOCK",
            }
        ],
    )
    out_delta = GateEngine.evaluate(pol_delta, None, ev_b, ev_a)
    assert out_delta.verdict == "ERROR"
    assert out_delta.classification == "INCOMPATIBLE_BASELINE"
    assert out_delta.comparability == "LIMITED"

    # Strict protected custom metric checks
    m_ctx = SimpleNamespace(
        case_key="a",
        is_critical=True,
        expected_output_json={"a": 1},
        expected_tools_json=None,
        expected_contexts_json=None,
    )
    d_unrel = {"total_trials": 1, "metrics_json": {}, "env_fingerprint_json": {}}
    r_unrel_hi = [{"case_key": "a", "status": "PASS", "metric_scores_json": {"custom.unrelated": "1"}, "evidence_json": {}}]
    aggregate_eval(d_unrel, r_unrel_hi, {"a": m_ctx}, SimpleNamespace(critical_case_count=1), strict_protected=True)
    assert r_unrel_hi[0]["derived_status"] == "ERROR"
    r_unrel_zero = [{"case_key": "a", "status": "PASS", "metric_scores_json": {"custom.unrelated": "0"}, "evidence_json": {}}]
    aggregate_eval(d_unrel, r_unrel_zero, {"a": m_ctx}, SimpleNamespace(critical_case_count=1), strict_protected=True)
    assert r_unrel_zero[0]["derived_status"] == "FAIL"

    # Malformed non-dict observation raises ValueError
    with pytest.raises(ValueError, match="Invalid observation"):
        store_observation_artifacts_outside_tx(None, [None], SimpleNamespace(), SimpleNamespace(redact=lambda x: x))

    # Compose digest-locked guard
    with pytest.raises(ValueError, match="mutable build"):
        validate_repo_compose("services:\n  app:\n    build: .\n", "app", require_digest_locked=True)
    with pytest.raises(ValueError, match="digest-locked image"):
        validate_repo_compose("services:\n  app:\n    image: myapp:latest\n", "app", require_digest_locked=True)
    parsed_locked = validate_repo_compose(f"services:\n  app:\n    image: myapp@sha256:{'a' * 64}\n", "app", require_digest_locked=True)
    assert "app" in parsed_locked["services"]

    # Blueprint stage validation
    valid_stages = [
        {"key": "checkout", "enabled": True, "parameters": {}},
        {"key": "eval", "enabled": True, "parameters": {}},
        {"key": "gate", "enabled": True, "parameters": {}},
    ]
    assert "eval" in validate_blueprint_stages(valid_stages, existing=False)
    with pytest.raises(ServiceError):
        validate_blueprint_stages([{"key": "unknown_stage", "enabled": True, "parameters": {}}], existing=False)


def test_baseline_eligibility_detects_tampered_evidence_digest(authenticated):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id
    proj = client.post("/api/v1/projects", headers=headers, json={"slug": "base-dig", "name": "Base Dig"}).json()
    ds = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={"project_id": proj["id"], "name": "ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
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
                    "input_json": {"q": "hi"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        proj_row = db.get(Project, proj["id"])
        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        pol_row = db.scalar(select(QualityGatePolicy).where(QualityGatePolicy.project_id == proj["id"]))
        assert proj_row is not None and case_row is not None and pol_row is not None
        from app.models import PipelineBlueprint

        bp = PipelineBlueprint(
            workspace_id=wid,
            project_id=proj["id"],
            revision=1,
            stage_config_json={"stages": [{"key": "checkout", "enabled": True, "parameters": {}}]},
            template_version="v1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        db.add(bp)
        db.flush()
        pr = PipelineRun(
            workspace_id=wid,
            project_id=proj["id"],
            blueprint_id=bp.id,
            policy_id=pol_row.id,
            trigger_type="MANUAL",
            branch="main",
            commit_sha="a" * 40,
            status="SUCCEEDED",
            client_run_token=new_id(),
            parameters_json={},
        )
        db.add(pr)
        db.flush()
        er = EvalRun(
            workspace_id=wid,
            project_id=proj["id"],
            pipeline_run_id=pr.id,
            commit_sha="a" * 40,
            dataset_version_id=ver["id"],
            evaluator_type="deterministic",
            evaluator_version="1.0.0",
            eval_config_hash="e" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "1.000000"},
            engine_versions_json={"deterministic": "1.0.0"},
            status="COMPLETED",
            report_sha256="9" * 64,
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            evidence_manifest_sha256="1" * 64,
        )
        db.add(er)
        db.flush()
        cr = EvalCaseResult(
            workspace_id=wid,
            eval_run_id=er.id,
            case_id=case_row.id,
            input_hash=digest(case_row.input_json),
            status="PASS",
            derived_status="PASS",
            metric_scores_json={"ExactMatch": "1.000000"},
            evidence_json={},
            review_status="UNREVIEWED",
        )
        call_rec = EvalCallRecord(
            workspace_id=wid,
            eval_run_id=er.id,
            trial_index=1,
            call_role="TARGET",
            sequence_no=0,
            model_name="sut",
            status="OK",
        )
        db.add_all([cr, call_rec])
        db.flush()
        er.cache_key_sha256 = "c" * 64
        d1 = evidence_digest(er, [cr], [call_rec])
        er.evidence_manifest_sha256 = "2" * 64
        d2 = evidence_digest(er, [cr], [call_rec])
        assert d1 != d2
        er.verified_evidence_sha256 = d2
        db.flush()
        validate_baseline_eligibility(db, ctx, proj_row, er.id)

        # Cached clone inherits eligibility ONLY while source verified_evidence_sha256 matches
        pr_clone = PipelineRun(
            workspace_id=wid,
            project_id=proj["id"],
            blueprint_id=bp.id,
            policy_id=pol_row.id,
            trigger_type="MANUAL",
            branch="main",
            commit_sha="a" * 40,
            status="SUCCEEDED",
            client_run_token=new_id(),
            parameters_json={},
            eval_plan_json={
                "cache_key": "c" * 64,
                "allow_cache": True,
                "cache_source_evidence_sha256": d2,
            },
        )
        db.add(pr_clone)
        db.flush()
        clone_er = EvalRun(
            workspace_id=wid,
            project_id=proj["id"],
            pipeline_run_id=pr_clone.id,
            commit_sha="a" * 40,
            dataset_version_id=ver["id"],
            evaluator_type="deterministic",
            evaluator_version="1.0.0",
            eval_config_hash="e" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "1.000000"},
            engine_versions_json={"deterministic": "1.0.0"},
            status="COMPLETED",
            origin="CACHE",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            cache_key_sha256="c" * 64,
            cache_source_eval_run_id=er.id,
        )
        db.add(clone_er)
        db.flush()
        db.add(
            EvalCaseResult(
                workspace_id=wid,
                eval_run_id=clone_er.id,
                case_id=case_row.id,
                input_hash=digest(case_row.input_json),
                status="PASS",
                derived_status="PASS",
                metric_scores_json={"ExactMatch": "1.000000"},
                evidence_json={},
                review_status="UNREVIEWED",
            )
        )
        db.flush()
        validate_baseline_eligibility(db, ctx, proj_row, clone_er.id)
        er.verified_evidence_sha256 = "0" * 64
        db.flush()
        with pytest.raises(ServiceError):
            validate_baseline_eligibility(db, ctx, proj_row, clone_er.id)


# ---------------------------------------------------------------------------
# 7. Remediation Patch Guard, Direct-Parent Check, & Dual-Mode Replay
# ---------------------------------------------------------------------------


def test_remediation_patch_guard_forbids_calibration_and_direct_parent_enforced(tmp_path, monkeypatch):
    for forbidden_path in (
        "app/datasets/cases.json",
        "app/calibrations/preset.py",
        "src/judges/judge.py",
    ):
        with pytest.raises(ServiceError) as exc:
            validate_source_path(forbidden_path)
        assert exc.value.status == 422

    base_sha = "1" * 40
    head_sha = "2" * 40
    wrong_parent = "3" * 40
    diff = (
        "diff --git a/app/main.py b/app/main.py\n"
        "--- a/app/main.py\n"
        "+++ b/app/main.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sha = path.split("/")[-1]
        if "/branches/" in path:
            body = {"commit": {"sha": head_sha}}
        elif "/commits/" in path:
            body = {
                "sha": sha,
                "commit": {"tree": {"sha": sha}},
                "parents": [{"sha": wrong_parent}] if sha == head_sha else [],
            }
        elif "/trees/" in path:
            body = {"sha": sha, "tree": [{"path": "app/main.py", "mode": "100644", "type": "blob", "sha": sha}]}
        else:
            import base64

            raw = b"old\n" if sha == base_sha else b"new\n"
            body = {"encoding": "base64", "content": base64.b64encode(raw).decode()}
        return httpx.Response(200, json=body)

    provider = RoutingGitProvider((), Mock(), Mock(), transport=httpx.MockTransport(handle))
    monkeypatch.setattr(provider, "_resolve_destination", lambda url: "127.0.0.1")
    adapter = RemediationGitAdapter(provider, tmp_path)
    ctx = AccessContext(Principal("u1", "ws"), "ws", "admin", "corr")
    with pytest.raises(ServiceError) as exc:
        adapter.verify_remote_candidate(
            ctx,
            RepoRef("https://github.com/org/repo", None),
            base_commit_sha=base_sha,
            branch_name="aof-remediation/12345678",
            commit_sha=head_sha,
            patch_unified_diff=diff,
        )
    assert exc.value.code == "SOURCE_CHANGED"


def test_remediation_dual_mode_replay_blocks_when_original_policy_fails(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "dual-rem-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "dual-rem", "name": "Dual Rem", "provider": "local", "repository_url": repo_url, "default_branch": "main"},
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={"project_id": project["id"], "name": "rem-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "r1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"q": "x"},
                    "expected_output_json": {"a": "y"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    ).json()
    bp = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ver["id"]}},
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()

    p0 = client.get(f"/api/v1/projects/{project['id']}/quality-gate-policy", headers=headers).json()
    strict_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p0["revision"],
            "enabled": True,
            "block_warning": False,
            "rules": [{"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "0.95", "severity": "BLOCK"}],
        },
    ).json()
    src_run = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "rem-src"},
        json={"blueprint_id": bp["id"]},
    ).json()
    relaxed_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": strict_pol["revision"],
            "enabled": True,
            "block_warning": False,
            "rules": [{"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "0.50", "severity": "BLOCK"}],
        },
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        diag = DiagnosticReport(
            workspace_id=wid,
            pipeline_run_id=src_run["id"],
            facts_json={},
            hypotheses_json=[],
            recommended_fixes_json=[],
            suggested_cases_json=[],
        )
        db.add(diag)
        db.flush()
        prop_id = new_id()
        ver_run = PipelineRun(
            workspace_id=wid,
            project_id=project["id"],
            blueprint_id=bp["id"],
            policy_id=relaxed_pol["id"],
            client_run_token=new_id(),
            commit_sha="f" * 40,
            branch=f"aof-remediation/{prop_id[:8]}",
            parameters_json={},
            eval_plan_json={"remediation_proposal_id": prop_id, "allow_cache": False},
            status="SUCCEEDED",
            trigger_type="REMEDIATION",
            test_summary_json={"passed": 5, "failed": 0, "skipped": 0, "errors": 0, "duration_ms": "10"},
        )
        db.add(ver_run)
        db.flush()
        ev = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=ver_run.id,
            commit_sha=ver_run.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="deterministic",
            evaluator_version="1.0.0",
            eval_config_hash="e" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "0.800000"},
            engine_versions_json={"deterministic": "1.0.0"},
            status="COMPLETED",
            report_sha256="9" * 64,
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
        )
        db.add(ev)
        db.flush()
        db.add(
            QualityGateDecision(
                workspace_id=wid,
                pipeline_run_id=ver_run.id,
                policy_id=relaxed_pol["id"],
                eval_run_id=ev.id,
                verdict="PASS",
                comparability="NO_BASELINE",
                rule_results_json=[],
            )
        )
        prop = RemediationProposal(
            id=prop_id,
            workspace_id=wid,
            project_id=project["id"],
            source_run_id=src_run["id"],
            diagnostic_report_id=diag.id,
            requested_by=_admin_id(client, headers),
            status="VERIFYING",
            routing_tier="FAST",
            model_profile_id="fast",
            model_config_sha256="0" * 64,
            target_branch="main",
            proposal_branch=f"aof-remediation/{prop_id[:8]}",
            base_commit_sha=src_run["commit_sha"],
            source_paths_json=["app/main.py"],
            patch_unified_diff="diff",
            patch_sha256="1" * 64,
            touched_files_json=["app/main.py"],
            candidate_commit_sha="f" * 40,
            verification_run_id=ver_run.id,
            verification_mode="DUAL_MODE",
            replay_policy_id=strict_pol["id"],
        )
        db.add(prop)
        db.flush()

        status, code = remediation_outcome(db, ctx, prop, ver_run)
        assert status == "VERIFIED_BLOCKED"
        assert code == "REGRESSION_REPLAY_FAIL"
        assert prop.replay_summary_json["regression_replay"]["verdict"] == "FAIL"
        assert prop.replay_summary_json["current_policy_verification"]["verdict"] == "PASS"
        assert prop.replay_summary_json["direct_parent_verified"] is True
