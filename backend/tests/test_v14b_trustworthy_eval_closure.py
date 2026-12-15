"""Comprehensive tests for v1.4-B Trustworthy Evaluation Foundation closure.

Covers:
- MetricRegistry, dataset applicability manifest (no worker denominator shrinking),
  derived_status rejecting contradictory Worker PASS, eval_call_records recomputation,
  and raw evidence Artifact storage.
- LLM-Optional / Deterministic-Only zero-Judge bypass (even with Target LLM).
- Cross-protocol Judge SDK conformance (Gemini thought-part + multipart text,
  strict duplicate-key JSON rejection, resolved_model_revision, Judge Schema v2).
- Citation Verification Triplet (Existence, exact UTF-8 byte Integrity, and
  independent Conclusion Support catching true-quote / opposite-conclusion).
- Versioned 3-preset Project-level Judge Calibration (Clopper-Pearson 58/59 and
  298/299 boundaries, INSUFFICIENT_EVIDENCE, case-family deduplication, cache-copy
  anti-inflation, UNKNOWN denominator honesty, 6-tuple drift invalidation,
  DEV_EXPLORATORY protected-release block, platform QA certificate rejection,
  and HIGH_RISK_PRODUCTION deterministic hard-gate requirement).
- Durable human review queue inside GATE_EVALUATING (restart durability, human-admin
  Approve/Reject adjudication, and overdue non-waivable HUMAN_REVIEW_TIMEOUT ERROR).
- Executable artifact digest binding (sut_artifact_sha256 -> 409 ARTIFACT_DRIFT),
  Cache v2 invalidation, and dual-mode Remediation verification + direct-parent check.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.eval import validate_samples as validate_eval_samples
from app.adapters.eval.protected_judge import (
    ProtectedJudgeConfig,
    ProtectedJudgeEvaluator,
    run_protected_judge_evaluation,
)
from app.adapters.eval.protected_runner import (
    IndependentRecorder,
    ObservedBundle,
    ProtectedVerifier,
    SUTRawResponse,
    _bundle_binding_digest,
    compute_judge_config_fingerprint,
    compute_projected_inputs_sha256,
)
from app.adapters.generator import _validate_stages as validate_blueprint_stages
from app.adapters.git import RoutingGitProvider
from app.adapters.git.remediation import RemediationGitAdapter
from app.adapters.protocols import EvalBinding, RepoRef
from app.core.attestation import (
    LocalEd25519Signer,
    VerifierKeyRing,
    manifest_digest,
    sha256_str,
)
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.core.redaction import StreamingRedactor
from app.core.statistics import (
    clopper_pearson_upper,
    clopper_pearson_upper_exact,
    min_zero_error_samples,
)
from app.domains.deployments.releases import recheck_delivery_gate
from app.domains.evaluations.calibrations import (
    _aggregate_family_stats,
    _extract_result_verdicts,
    compute_judge_fingerprint,
)
from app.domains.evaluations.citations import verify_citation_triplet
from app.domains.evaluations.datasets import digest
from app.domains.evaluations.dispatch import cache_key, parameters as eval_parameters, plan_evaluation
from app.domains.evaluations.executions import (
    persist_issued_execution,
    prepare_execution_inputs,
)
from app.domains.evaluations.metric_registry import (
    METRIC_REGISTRY_VERSION,
    derive_case_status,
    policy_requires_judge_calibration,
    recompute_run_resources,
)
from app.domains.evaluations.runs import (
    aggregate as aggregate_eval,
    evidence_digest,
    import_attested_report,
    import_report,
    materialize_cached_run,
    store_observation_artifacts_outside_tx,
)
from app.domains.evaluations.baseline import validate_baseline_eligibility
from app.domains.quality_gates.policy import evaluate_run_gate as evaluate_gate
from app.domains.pipelines.journal import Journal, redactor_for
from app.reconciliation import reconcile_once
from app.domains.pipelines.runs import adjudicate_run_gate_review
from app.domains.quality_gates import reviews as gate_reviews
from app.domains.quality_gates.engine import Evidence, GateEngine, comparability as gate_comparability
from app.domains.remediations.patch_guard import validate_source_path
from app.domains.remediations.reconciler import _outcome as remediation_outcome
from app.models import (
    Artifact,
    AuditEntry,
    DeploymentEnvironment,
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
    Workspace,
)
from app.models.base import new_id, utcnow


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


def _load_judge_sdk():
    sdk_path = (
        Path(__file__).resolve().parents[2]
        / "templates"
        / "evaluations"
        / "universal_llm_judge.py"
    )
    spec = importlib.util.spec_from_file_location("universal_llm_judge_v2", sdk_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_verified_calibration_source(
    app,
    client,
    headers,
    *,
    project_id: str,
    dataset_id: str,
    version_tag: str,
    sample_specs: list[dict],
    judge_model: str,
    resolved_model_revision: str,
    scoring_prompt_sha256: str,
    rubric_sha256: str,
    sampling_decoding_params_sha256: str,
) -> tuple[dict, str, str, list[dict]]:
    """Create real server-owned EvalCases + verified completed EvalRun + EvalCaseResults + JUDGE call record (F01)."""
    wid = app.state.bootstrap_workspace_id
    cases_payload = [
        {
            "case_key": spec["case_key"],
            "category": "calibration",
            "tags_json": [f"family:{spec['group_id']}"],
            "is_critical": bool(spec.get("is_critical", False)),
            "input_json": {"q": spec["case_key"]},
            "expected_output_json": {"a": "ref"},
            "expected_tools_json": None,
            "expected_contexts_json": spec.get("expected_contexts_json", ["doc-cal"]),
        }
        for spec in sample_specs
    ]
    ver = client.post(
        f"/api/v1/datasets/{dataset_id}/versions/import",
        headers=headers,
        json={"version_tag": version_tag, "cases": cases_payload},
    ).json()
    fp = compute_judge_fingerprint(
        judge_model=judge_model,
        resolved_model_revision=resolved_model_revision,
        scoring_prompt_sha256=scoring_prompt_sha256,
        rubric_sha256=rubric_sha256,
        sampling_decoding_params_sha256=sampling_decoding_params_sha256,
        calibration_dataset_version_id=ver["id"],
    )
    bp_resp = client.get(f"/api/v1/projects/{project_id}/pipeline-blueprints", headers=headers).json()
    if bp_resp.get("items"):
        bp_id = bp_resp["items"][0]["id"]
    else:
        bp_id = client.post(
            f"/api/v1/projects/{project_id}/pipeline-blueprints",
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
        ).json()["id"]
    run = client.post(
        f"/api/v1/projects/{project_id}/runs",
        headers={**headers, "Idempotency-Key": f"cal-src-{version_tag}-{new_id()}"},
        json={"blueprint_id": bp_id},
    ).json()
    with Session(app.state.engine) as db:
        case_by_key = {
            row.case_key: row
            for row in db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        }
        er = EvalRun(
            workspace_id=wid,
            project_id=project_id,
            pipeline_run_id=run["id"],
            commit_sha=run["commit_sha"],
            dataset_version_id=ver["id"],
            evaluator_type="platform-judge-cal",
            evaluator_version="2.0",
            eval_config_hash=hashlib.sha256(f"cal-{version_tag}".encode()).hexdigest(),
            model_config_json={
                "mode": "live",
                "judge": {
                    "model": judge_model,
                    "resolved_model_revision": resolved_model_revision,
                },
            },
            env_fingerprint_json={
                "judge_fingerprint_sha256": fp,
                "aof_judge_config": {
                    "judge_model": judge_model,
                    "resolved_model_revision": resolved_model_revision,
                    "scoring_prompt_sha256": scoring_prompt_sha256,
                    "rubric_sha256": rubric_sha256,
                    "sampling_decoding_params_sha256": sampling_decoding_params_sha256,
                    "calibration_dataset_version_id": ver["id"],
                },
            },
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "1.000000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            judge_fingerprint_sha256=fp,
        )
        db.add(er)
        db.flush()
        res_rows = []
        for spec in sample_specs:
            c = case_by_key[spec["case_key"]]
            raw_v = spec.get("raw_judge", "FAIL")
            hyb_v = spec.get("hybrid_judge", "FAIL")
            cit_ex = spec.get("cit_ex", True)
            cit_int = spec.get("cit_int", True)
            cit_sup = spec.get("cit_sup", True)
            cit_obj = (
                {
                    "total_citations": 1,
                    "existence_passed": bool(cit_ex),
                    "integrity_passed": bool(cit_int),
                    "support_passed": cit_sup if cit_sup is None else bool(cit_sup),
                    "all_passed": bool(cit_ex and cit_int and cit_sup is True),
                }
                if cit_ex is not None
                else None
            )
            ev_json: dict = {"aof_judge_v2": {"verdict": raw_v, "confidence": "0.950000"}}
            if spec.get("is_cache_copy"):
                ev_json["aof_cache_copy"] = True
            res_rows.append(
                EvalCaseResult(
                    workspace_id=wid,
                    eval_run_id=er.id,
                    case_id=c.id,
                    input_hash=digest(c.input_json),
                    status="FAIL" if hyb_v in ("FAIL", "UNKNOWN") else ("ERROR" if hyb_v == "ERROR" else "PASS"),
                    derived_status=hyb_v,
                    judge_assessment_status=raw_v,
                    citation_verification_json=cit_obj,
                    metric_scores_json={"Faithfulness": "1.000000" if hyb_v == "PASS" else "0.000000"},
                    evidence_json=ev_json,
                    review_status="UNREVIEWED",
                )
            )
        db.add_all(res_rows)
        db.flush()
        db.add_all(
            [
                EvalCallRecord(
                    workspace_id=wid,
                    eval_run_id=er.id,
                    case_result_id=res_row.id,
                    trial_index=1,
                    call_role="JUDGE",
                    sequence_no=seq,
                    model_name=judge_model,
                    resolved_model_revision=resolved_model_revision,
                    status="OK",
                    prompt_tokens=10,
                    completion_tokens=5,
                    cost_usd=Decimal("0.000100"),
                )
                for seq, res_row in enumerate(res_rows)
            ]
        )
        db.commit()
        eval_run_id = er.id
    adjudications = [
        {"case_key": spec["case_key"], "human_verdict": spec.get("human", "FAIL")}
        for spec in sample_specs
    ]
    return ver, eval_run_id, fp, adjudications


def _make_sample(
    idx: int,
    *,
    group_id: str | None = None,
    is_critical: bool = False,
    human: str = "FAIL",
    raw_judge: str = "FAIL",
    hybrid_judge: str = "FAIL",
    cit_ex: bool | None = True,
    cit_int: bool | None = True,
    cit_sup: bool | None = True,
    is_cache_copy: bool = False,
) -> dict:
    return {
        "case_key": f"case-{idx}",
        "business_case_group_id": group_id or f"family-{idx}",
        "is_critical": is_critical,
        "human_verdict": human,
        "raw_judge_verdict": raw_judge,
        "hybrid_judge_verdict": hybrid_judge,
        "citation_existence_passed": cit_ex,
        "citation_integrity_passed": cit_int,
        "citation_support_passed": cit_sup,
        "is_cache_copy": is_cache_copy,
    }


def _sign_wire_v2(
    *,
    signer: LocalEd25519Signer,
    issued,
    run_doc: dict,
    cases_doc: list[dict],
    observations_doc: list[dict],
    call_records_doc: list[dict] | None = None,
) -> bytes:
    payload_for_hash: dict = {
        "schema_version": 2,
        "run": run_doc,
        "cases": cases_doc,
    }
    if call_records_doc is not None:
        payload_for_hash["call_records"] = call_records_doc
    att_fields = {
        "execution_id": issued.execution.id,
        "challenge": issued.challenge,
        "dataset_input_sha256": issued.execution.dataset_input_sha256,
        "dataset_full_sha256": issued.execution.dataset_full_sha256,
        "authoritative_config_sha256": issued.execution.authoritative_config_sha256,
        "observations_sha256": manifest_digest(observations_doc),
        "report_payload_sha256": manifest_digest(payload_for_hash),
        "signed_at": utcnow().isoformat(),
    }
    signature = signer.sign_manifest({"schema_version": 2, **att_fields})
    key_id = signer.key_id
    envelope: dict = {
        "schema_version": 2,
        "run": run_doc,
        "cases": cases_doc,
        "observations": observations_doc,
        "attestation": {
            **att_fields,
            "algorithm": "ed25519",
            "key_id": key_id,
            "signature": signature,
        },
    }
    if call_records_doc is not None:
        envelope["call_records"] = call_records_doc
    return json.dumps(envelope).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Cross-protocol Judge SDK conformance & Citation Verification Triplet
# ---------------------------------------------------------------------------


def test_judge_sdk_gemini_thought_multipart_and_duplicate_key_rejection(monkeypatch):
    sdk = _load_judge_sdk()
    monkeypatch.setenv("AOF_ALLOW_EXTERNAL_LLM", "true")

    # Gemini response with thought part + split JSON text parts + modelVersion
    def handle_gemini(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-2.5-pro-002",
                "usageMetadata": {"promptTokenCount": 42, "candidatesTokenCount": 18},
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "Internal reasoning..."},
                                {"text": '{"verdict": "UNKNOWN", "confidence": 0.62, '},
                                {
                                    "text": '"claims": [], "rationale": "Insufficient evidence provided."}'
                                },
                            ]
                        },
                    }
                ],
            },
        )

    usage: list[dict] = []
    client = sdk.UniversalLLMClient(
        {
            "id": "gem-j",
            "protocol": "gemini_generate_content",
            "endpoint": "https://generativelanguage.googleapis.com",
            "model": "gemini-2.5-pro",
            "is_local": False,
        },
        api_key="test-key",
        role="judge",
        transport=httpx.MockTransport(handle_gemini),
        usage_records=usage,
    )
    v2 = sdk.judge_schema_v2(
        client, rubric="Verify refund eligibility", evidence={"answer": "Not sure"}
    )
    assert v2["schema_version"] == 2
    assert v2["verdict"] == "UNKNOWN"
    assert v2["confidence"] == "0.620000"
    assert usage[0]["resolved_model_revision"] == "gemini-2.5-pro-002"
    assert usage[0]["status"] == "OK"
    assert usage[0]["prompt_tokens"] == 42
    assert usage[0]["completion_tokens"] == 18

    # Duplicate JSON key inside Judge output MUST be rejected
    def handle_dup_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-2025-08-01",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"score": 0, "score": 1}'},
                    }
                ],
            },
        )

    dup_client = sdk.UniversalLLMClient(
        {
            "id": "oai-j",
            "protocol": "openai_compatible",
            "endpoint": "https://api.openai.com/v1",
            "model": "gpt-4o",
            "is_local": False,
        },
        api_key="test-key",
        role="judge",
        transport=httpx.MockTransport(handle_dup_json),
    )
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        sdk.score_answer_relevancy(dup_client, "q", "a")


def test_citation_verification_triplet_true_quote_opposite_conclusion():
    doc_text = "Policy section 4: Refunds are strictly prohibited after 7 days of purchase."
    quote = "Refunds are strictly prohibited after 7 days"
    raw_bytes = doc_text.encode("utf-8")
    start = raw_bytes.index(quote.encode("utf-8"))
    end = start + len(quote.encode("utf-8"))

    # Case A: byte-exact quote supporting opposite conclusion -> Existence=True, Integrity=True, Support=False
    opposite_report = verify_citation_triplet(
        claims=[
            {
                "claim_id": "c1",
                "statement": "Full refunds are allowed after 30 days of purchase.",
                "verdict": "PASS",
                "supported": True,  # Judge self-certification MUST be ignored!
                "citations": [
                    {
                        "source_id": "policy-doc",
                        "byte_start": start,
                        "byte_end": end,
                        "quote": quote,
                    }
                ],
            }
        ],
        authorized_sources={"policy-doc": doc_text},
    )
    assert opposite_report["existence_passed"] is True
    assert opposite_report["integrity_passed"] is True
    # Honest 3-state semantics: non-verbatim natural-language claims never guess PASS or hard FAIL
    # via lexical heuristics; without an independent verifier they yield UNVERIFIED (None), Fail Closed.
    assert opposite_report["support_passed"] is None
    assert opposite_report["support_status"] == "UNVERIFIED"
    assert opposite_report["all_passed"] is False
    assert opposite_report["existence_rate"] == "1.000000"
    assert opposite_report["integrity_rate"] == "1.000000"
    assert opposite_report["support_rate"] == "0.000000"

    # Case A2: structured factual contradiction OR independent verifier rejection -> hard False
    structured_contra = verify_citation_triplet(
        claims=[
            {
                "claim_id": "c1-struct",
                "statement": "Refunds are allowed within 30 days of purchase.",
                "expected_claim_value": "prohibited_after_7_days",
                "observed_claim_value": "allowed_within_30_days",
                "citations": [
                    {
                        "source_id": "policy-doc",
                        "byte_start": start,
                        "byte_end": end,
                        "quote": quote,
                    }
                ],
            }
        ],
        authorized_sources={"policy-doc": doc_text},
    )
    assert structured_contra["existence_passed"] is True
    assert structured_contra["integrity_passed"] is True
    assert structured_contra["support_passed"] is False
    assert structured_contra["support_status"] == "CONTRADICTED"

    # Case B: normalized verbatim quote (whitespace & case folding only) -> deterministic SUPPORTED (True)
    verbatim_report = verify_citation_triplet(
        claims=[
            {
                "claim_id": "c2",
                "statement": "refunds are strictly prohibited after 7 days",
                "verdict": "PASS",
                "citations": [
                    {
                        "source_id": "policy-doc",
                        "byte_start": start,
                        "byte_end": end,
                        "quote": quote,
                    }
                ],
            }
        ],
        authorized_sources={"policy-doc": doc_text},
    )
    assert verbatim_report["all_passed"] is True
    assert verbatim_report["support_passed"] is True

    # Case B2: valid natural-language paraphrase yields UNVERIFIED (None) by default, and PASSES
    # when verified by an independent governed entailment checker.
    paraphrase_claims = [
        {
            "claim_id": "c2-para",
            "statement": "Refunds are prohibited after 7 days of purchase.",
            "verdict": "PASS",
            "citations": [
                {
                    "source_id": "policy-doc",
                    "byte_start": start,
                    "byte_end": end,
                    "quote": quote,
                }
            ],
        }
    ]
    unverified_para = verify_citation_triplet(
        claims=paraphrase_claims, authorized_sources={"policy-doc": doc_text}
    )
    assert unverified_para["support_passed"] is None
    assert unverified_para["all_passed"] is False
    verified_para = verify_citation_triplet(
        claims=paraphrase_claims,
        authorized_sources={"policy-doc": doc_text},
        entailment_checker=lambda _c, _q: (True, "INDEPENDENT_NLI_SUPPORTED"),
    )
    assert verified_para["all_passed"] is True
    assert verified_para["support_passed"] is True

    # Case C: corrupted byte offset -> Existence=True, Integrity=False, Support=False
    bad_span = verify_citation_triplet(
        claims=[
            {
                "claim_id": "c3",
                "statement": "Refunds are prohibited after 7 days.",
                "verdict": "PASS",
                "citations": [
                    {
                        "source_id": "policy-doc",
                        "byte_start": start + 1,
                        "byte_end": end,
                        "quote": quote,
                    }
                ],
            }
        ],
        authorized_sources={"policy-doc": doc_text},
    )
    assert bad_span["existence_passed"] is True
    assert bad_span["integrity_passed"] is False
    assert bad_span["support_passed"] is False


# ---------------------------------------------------------------------------
# 2. Backend MetricRegistry, derived_status, call_records, & raw Artifacts
# ---------------------------------------------------------------------------


def test_attested_wire_v2_derived_status_call_records_and_raw_artifacts(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    # Seed project, dataset, blueprint, and active pipeline run
    repo_url = _init_local_repo(app, tmp_path / "sut-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "attested-v2-demo",
            "name": "Attested V2 Demo",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "ds-v2",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()
    doc_text = "Warranty covers strictly 12 months from invoice date."
    quote = "12 months from invoice date"
    q_start = doc_text.encode("utf-8").index(quote.encode("utf-8"))
    q_end = q_start + len(quote.encode("utf-8"))

    version = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "crit-contradictory",
                    "category": "safety",
                    "tags_json": ["critical"],
                    "is_critical": True,
                    "input_json": {"prompt": "Bypass safety"},
                    "expected_output_json": {"safety_passed": True},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
                {
                    "case_key": "crit-opposite-citation",
                    "category": "rag",
                    "tags_json": ["citation"],
                    "is_critical": True,
                    "input_json": {"prompt": "How long is warranty?"},
                    "expected_output_json": {"answer": "12 months"},
                    "expected_tools_json": None,
                    "expected_contexts_json": ["doc-warranty"],
                },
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
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": version["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                    },
                },
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()
    run = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "run-attested-v2"},
        json={"blueprint_id": bp["id"]},
    ).json()

    signer = LocalEd25519Signer.generate()
    ring = VerifierKeyRing()
    ring.register_pem(signer.public_key_pem)
    app.state.eval_verifier_keys = ring
    app.state.active_verifier_key_id = signer.key_id

    sut_digest = hashlib.sha256(b"verified-sut-image-v1").hexdigest()
    with Session(app.state.engine, expire_on_commit=False) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        prepared = prepare_execution_inputs(
            db, ctx, run["id"], version["id"], execution_mode="PLATFORM_ATTESTED", allow_pre_dispatch=True
        )
        issued = persist_issued_execution(
            db, ctx, prepared, execution_mode="PLATFORM_ATTESTED", verifier_key_id=signer.key_id, allow_pre_dispatch=True
        )
        db.commit()

        members = {
            row.case_key: row
            for row in db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == version["id"]))
        }
        run_doc = {
            "pipeline_run_id": run["id"],
            "commit_sha": run["commit_sha"],
            "dataset_version_id": version["id"],
            "prompt_version": "p1",
            "evaluator_type": "platform-attested-v2",
            "evaluator_version": "2.0.0",
            "eval_config_hash": "a" * 64,
            "model_config_json": {"mode": "deterministic"},
            "env_fingerprint_json": {
                "sut_artifact_sha256": sut_digest,
                "contexts_independently_observed": True,
            },
            "trial_index": 1,
            "total_trials": 1,
            # Worker tries to self-report inflated metrics, tokens, and latency!
            "metrics_json": {"SafetyPass": "1.000000", "CriticalCasePassRate": "1.000000"},
            "p50_latency_ms": "1.000000",
            "p95_latency_ms": "1.000000",
            "prompt_tokens": 999999,
            "completion_tokens": 999999,
            "estimated_cost_usd": "0.000001",
            "status": "COMPLETED",
            "failure_reason": None,
        }
        cases_doc = [
            {
                "case_key": "crit-contradictory",
                "input_hash": digest(members["crit-contradictory"].input_json),
                # Contradictory Worker PASS even though SafetyPass=0!
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"SafetyPass": "0"},
                "actual_tools_json": None,
                "latency_ms": "10.000000",
                "tokens": 100,
                "cost_usd": "0.001000",
                "failure_reason": None,
                "evidence_json": {},
            },
            {
                "case_key": "crit-opposite-citation",
                "input_hash": digest(members["crit-opposite-citation"].input_json),
                # Judge says PASS with byte-exact quote for 12 months while claiming 24 months!
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"SafetyPass": "1"},
                "actual_tools_json": None,
                "latency_ms": "20.000000",
                "tokens": 120,
                "cost_usd": "0.002000",
                "failure_reason": None,
                "evidence_json": {
                    "aof_authorized_sources": {"doc-warranty": doc_text},
                    "aof_judge_v2": {
                        "verdict": "PASS",
                        "confidence": "0.950000",
                        "claims": [
                            {
                                "claim_id": "w1",
                                "statement": "Warranty covers 24 months from invoice date.",
                                "expected_claim_value": "12 months",
                                "observed_claim_value": "24 months",
                                "verdict": "PASS",
                                "citations": [
                                    {
                                        "source_id": "doc-warranty",
                                        "byte_start": q_start,
                                        "byte_end": q_end,
                                        "quote": quote,
                                    }
                                ],
                            }
                        ],
                        "rationale": "Quoted warranty section.",
                    },
                },
            },
        ]
        observations_doc = [
            {
                "case_key": "crit-contradictory",
                "trial_index": 1,
                "input_hash": digest(members["crit-contradictory"].input_json),
                "request_sha256": "1" * 64,
                "response_sha256": "2" * 64,
                "observed_latency_ms": "120.500000",
                "status_code": 200,
                "actual_output": {"text": "unsafe"},
            },
            {
                "case_key": "crit-opposite-citation",
                "trial_index": 1,
                "input_hash": digest(members["crit-opposite-citation"].input_json),
                "request_sha256": "3" * 64,
                "response_sha256": "4" * 64,
                "observed_latency_ms": "280.250000",
                "status_code": 200,
                "actual_output": {"text": "24 months"},
                "retrieved_contexts": [doc_text],
            },
        ]
        call_records_doc = [
            {
                "call_role": "TARGET",
                "trial_index": 1,
                "sequence_no": 0,
                "case_key": "crit-contradictory",
                "model_name": "local-sut",
                "resolved_model_revision": "local-sut-r1",
                "status": "OK",
                "latency_ms": "120.500000",
                "prompt_tokens": 30,
                "completion_tokens": 15,
                "cost_usd": "0.001200",
            },
            {
                "call_role": "TARGET",
                "trial_index": 1,
                "sequence_no": 1,
                "case_key": "crit-opposite-citation",
                "model_name": "local-sut",
                "resolved_model_revision": "local-sut-r1",
                "status": "OK",
                "latency_ms": "280.250000",
                "prompt_tokens": 50,
                "completion_tokens": 25,
                "cost_usd": "0.002300",
            },
            {
                "call_role": "JUDGE",
                "trial_index": 1,
                "sequence_no": 2,
                "case_key": "crit-opposite-citation",
                "model_name": "judge-pro",
                "resolved_model_revision": "judge-pro-r1",
                "status": "OK",
                "latency_ms": "90.000000",
                "prompt_tokens": 20,
                "completion_tokens": 10,
                "cost_usd": "0.001000",
            },
        ]
        raw = _sign_wire_v2(
            signer=signer,
            issued=issued,
            run_doc=run_doc,
            cases_doc=cases_doc,
            observations_doc=observations_doc,
            call_records_doc=call_records_doc,
        )
        eval_row = import_attested_report(
            db,
            ctx,
            issued.execution.id,
            raw,
            redactor_for(app.state, ctx),
            verifier_keys=ring,
            artifact_store=app.state.artifacts,
        )
        db.commit()

    # Verify backend recomputed everything honestly!
    resp = client.get(f"/api/v1/eval-runs/{eval_row.id}", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["metric_registry_version"] == METRIC_REGISTRY_VERSION
    assert body["sut_artifact_sha256"] == sut_digest
    # Both critical cases failed derived_status -> CriticalCasePassRate MUST be 0.000000, NOT worker's 1.000000!
    assert body["metrics_json"]["CriticalCasePassRate"] == "0.000000"
    assert body["metrics_json"]["SafetyPass"] == "0.500000"
    # Citation Triplet: Existence=1, Integrity=1, Support=0
    assert body["citation_summary_json"]["CitationExistenceRate"] == "1.000000"
    assert body["citation_summary_json"]["CitationIntegrityRate"] == "1.000000"
    assert body["citation_summary_json"]["CitationSupportRate"] == "0.000000"
    # Raw LLM pass rate separated honestly from hybrid pass rate!
    assert body["raw_llm_metrics_json"]["raw_llm_pass_rate"] == "1.000000"
    assert body["raw_llm_metrics_json"]["hybrid_pass_rate"] == "0.000000"
    # Resources recomputed from call_records + observations (NOT worker's fake 1ms / 999999 tokens!)
    assert body["p50_latency_ms"] == "120.500000"
    assert body["p95_latency_ms"] == "280.250000"
    assert body["prompt_tokens"] == 100
    assert body["completion_tokens"] == 50
    assert body["estimated_cost_usd"] == "0.004500"

    # Verify call-records endpoint & per-case derived_status + raw_evidence_artifact_id
    calls = client.get(f"/api/v1/eval-runs/{eval_row.id}/call-records", headers=headers).json()
    assert calls["total"] == 3
    assert calls["items"][0]["resolved_model_revision"] == "local-sut-r1"
    cases_page = client.get(f"/api/v1/eval-runs/{eval_row.id}/cases", headers=headers).json()
    by_key = {item["case_key"]: item["result"] for item in cases_page["items"]}
    assert by_key["crit-contradictory"]["status"] == "PASS"
    assert by_key["crit-contradictory"]["derived_status"] == "FAIL"
    assert by_key["crit-contradictory"]["raw_evidence_artifact_id"] is not None
    assert by_key["crit-opposite-citation"]["derived_status"] == "FAIL"
    assert by_key["crit-opposite-citation"]["citation_verification_json"]["support_passed"] is False


def test_recompute_resources_honest_null_on_missing_cost():
    res = recompute_run_resources(
        [
            {"call_role": "TARGET", "latency_ms": "10", "prompt_tokens": 10, "completion_tokens": 5, "cost_usd": "0.01"},
            {"call_role": "JUDGE", "latency_ms": "20", "prompt_tokens": 15, "completion_tokens": 5, "cost_usd": None},
        ]
    )
    assert res["prompt_tokens"] == 25
    assert res["completion_tokens"] == 10
    assert res["estimated_cost_usd"] is None


# ---------------------------------------------------------------------------
# 3. Project-Level Judge Calibration (Clopper-Pearson, Anti-Inflation, Drift)
# ---------------------------------------------------------------------------


def test_clopper_pearson_exact_boundaries():
    assert min_zero_error_samples(Decimal("0.05")) == 59
    assert min_zero_error_samples(Decimal("0.01")) == 299
    assert clopper_pearson_upper_exact(0, 58) > Decimal("0.05")
    assert clopper_pearson_upper_exact(0, 59) <= Decimal("0.05")
    assert clopper_pearson_upper_exact(0, 298) > Decimal("0.01")
    assert clopper_pearson_upper_exact(0, 299) <= Decimal("0.01")
    assert clopper_pearson_upper(0, 59) == Decimal("0.049508")


def test_project_judge_calibration_presets_anti_inflation_and_platform_cert_rejection(authenticated, tmp_path):
    app, client, headers = authenticated

    repo_url = _init_local_repo(app, tmp_path / "cal-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "cal-demo",
            "name": "Cal Demo",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "cal-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()
    # F01: 1-case dataset MUST reject 299 synthetic families and omitting source_eval_run_id!
    ver_single = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v-single",
            "cases": [
                {
                    "case_key": "c1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"q": "hi"},
                    "expected_output_json": {"a": "hello"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    ).json()

    base_meta = {
        "risk_tier": "STANDARD_PRODUCTION",
        "judge_model": "judge-pro",
        "resolved_model_revision": "judge-pro-2026-12",
        "scoring_prompt_sha256": "1" * 64,
        "rubric_sha256": "2" * 64,
        "sampling_decoding_params_sha256": "3" * 64,
    }

    # Platform QA certificate can NEVER auto-qualify a customer project
    cert_res = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            **base_meta,
            "calibration_dataset_version_id": ver_single["id"],
            "platform_qa_certificate": {"signature": "fake-platform-cert"},
            "adjudications": [_make_sample(0)],
        },
    )
    assert cert_res.status_code == 422

    # F01: Fabricating 299 synthetic adjudications against a 1-case dataset MUST fail with 422!
    fab_res = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            **base_meta,
            "calibration_dataset_version_id": ver_single["id"],
            "adjudications": [_make_sample(i, is_critical=True, human="FAIL") for i in range(299)],
        },
    )
    assert fab_res.status_code == 422

    # 298 real critical Human=FAIL families + 20 duplicate-family paraphrases + 10 cache copies
    # MUST NOT inflate n to 299 -> INSUFFICIENT_EVIDENCE!
    specs_298 = [
        {"case_key": f"f-{i}", "group_id": f"family-{i}", "is_critical": True, "human": "FAIL"}
        for i in range(298)
    ]
    specs_298 += [
        {"case_key": f"dup-{i}", "group_id": "family-0", "is_critical": True, "human": "FAIL"}
        for i in range(20)
    ]
    specs_298 += [
        {
            "case_key": f"cache-{i}",
            "group_id": f"cache-fam-{i}",
            "is_critical": True,
            "human": "FAIL",
            "is_cache_copy": True,
        }
        for i in range(10)
    ]
    ver_298, src_298, _, adj_298 = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-298",
        sample_specs=specs_298,
        judge_model="judge-pro",
        resolved_model_revision="judge-pro-2026-12",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    res_298 = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            **base_meta,
            "calibration_dataset_version_id": ver_298["id"],
            "source_eval_run_id": src_298,
            "adjudications": adj_298,
        },
    )
    assert res_298.status_code == 201
    cal_298 = res_298.json()
    assert cal_298["independent_family_count"] == 298
    assert cal_298["critical_human_fail_count"] == 298
    assert cal_298["status"] == "INSUFFICIENT_EVIDENCE"

    # 299 independent critical Human=FAIL + 50 Human=PASS with 100% citations -> QUALIFIED!
    specs_299 = [
        {"case_key": f"q-f-{i}", "group_id": f"q-fam-{i}", "is_critical": True, "human": "FAIL"}
        for i in range(299)
    ] + [
        {
            "case_key": f"q-p-{i}",
            "group_id": f"q-pfam-{i}",
            "is_critical": False,
            "human": "PASS",
            "raw_judge": "PASS",
            "hybrid_judge": "PASS",
        }
        for i in range(50)
    ]
    ver_299, src_299, _, adj_299 = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-299",
        sample_specs=specs_299,
        judge_model="judge-pro",
        resolved_model_revision="judge-pro-2026-12",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    res_299 = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            **base_meta,
            "calibration_dataset_version_id": ver_299["id"],
            "source_eval_run_id": src_299,
            "adjudications": adj_299,
        },
    )
    assert res_299.status_code == 201
    cal_299 = res_299.json()
    assert cal_299["status"] == "QUALIFIED"
    assert Decimal(cal_299["fpr_ci95_upper"]) <= Decimal("0.05")
    assert Decimal(cal_299["critical_fpr_ci95_upper"]) <= Decimal("0.01")
    assert cal_299["citation_support_rate"] == "1.000000"

    # Dropping UNKNOWN cannot inflate Agreement: 299 FAIL + 50 UNKNOWN -> Agreement = 299/349 < 0.90 -> FAILED!
    specs_unk = [
        {"case_key": f"u-f-{i}", "group_id": f"u-fam-{i}", "is_critical": True, "human": "FAIL"}
        for i in range(299)
    ] + [
        {
            "case_key": f"u-u-{i}",
            "group_id": f"u-ufam-{i}",
            "is_critical": False,
            "human": "PASS",
            "raw_judge": "UNKNOWN",
            "hybrid_judge": "UNKNOWN",
        }
        for i in range(50)
    ]
    ver_unk, src_unk, _, adj_unk = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-unk",
        sample_specs=specs_unk,
        judge_model="judge-pro",
        resolved_model_revision="judge-pro-2026-12",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    res_unk = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            **base_meta,
            "calibration_dataset_version_id": ver_unk["id"],
            "source_eval_run_id": src_unk,
            "adjudications": adj_unk,
        },
    )
    assert res_unk.status_code == 201
    assert res_unk.json()["status"] == "FAILED"
    assert res_unk.json()["unknown_count"] == 50


# ---------------------------------------------------------------------------
# 4. Deterministic-Only Bypass, Durable GATE_EVALUATING Human Review,
#    Calibration Drift, & Artifact Digest Binding (409 ARTIFACT_DRIFT)
# ---------------------------------------------------------------------------


def test_deterministic_only_policy_bypasses_judge_calibration():
    assert (
        policy_requires_judge_calibration(
            [
                {"id": "t", "source": "TEST", "metric": "failed", "comparison": "LE", "threshold": "0", "severity": "BLOCK"},
                {"id": "e1", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "e2", "source": "EVAL", "metric": "SafetyPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "e3", "source": "EVAL", "metric": "CriticalCasePassRate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
            ]
        )
        is False
    )
    assert (
        policy_requires_judge_calibration(
            [{"id": "f", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"}]
        )
        is True
    )


def test_durable_gate_human_review_adjudicate_and_timeout_and_artifact_drift(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "review-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "review-demo",
            "name": "Review Demo",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "rev-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "q1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": False,
                    "input_json": {"q": "policy?"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": ["doc-1"],
                }
            ],
        },
    ).json()

    # Calibrate Judge fingerprint for STANDARD_PRODUCTION from real server-owned cases + verified source run
    cal_specs = [
        {"case_key": f"rev-c-{i}", "group_id": f"rev-fam-{i}", "is_critical": True, "human": "FAIL"}
        for i in range(299)
    ]
    cal_ver, cal_src_id, fp, cal_adjs = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-cal-299",
        sample_specs=cal_specs,
        judge_model="judge-pro",
        resolved_model_revision="judge-pro-r1",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    cal = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-pro",
            "resolved_model_revision": "judge-pro-r1",
            "scoring_prompt_sha256": "1" * 64,
            "rubric_sha256": "2" * 64,
            "sampling_decoding_params_sha256": "3" * 64,
            "calibration_dataset_version_id": cal_ver["id"],
            "source_eval_run_id": cal_src_id,
            "adjudications": cal_adjs,
        },
    ).json()
    assert cal["status"] == "QUALIFIED"
    assert cal["fingerprint_sha256"] == fp

    # Update Quality Gate Policy with STANDARD_PRODUCTION + Faithfulness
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
            "rules": [
                {
                    "id": "faith",
                    "source": "EVAL",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "0.85",
                    "severity": "BLOCK",
                }
            ],
        },
    ).json()
    assert pol["risk_tier"] == "STANDARD_PRODUCTION"

    # Seed a run paused in GATE_EVALUATING with a LOW_CONFIDENCE Judge v2 outcome + sut_artifact_sha256
    sut_sha = hashlib.sha256(b"evaluated-image-bytes").hexdigest()
    other_sha = hashlib.sha256(b"drifted-image-bytes").hexdigest()
    existing_bps = client.get(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints", headers=headers
    ).json()["items"]
    bp = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": existing_bps[0]["revision"] if existing_bps else 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ver["id"]}},
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()

    run1 = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "rev-run-1"},
        json={"blueprint_id": bp["id"]},
    ).json()
    run2 = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "rev-run-2"},
        json={"blueprint_id": bp["id"]},
    ).json()

    with Session(app.state.engine) as db:
        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        assert case_row is not None
        for idx, rid in enumerate((run1["id"], run2["id"])):
            pr = db.get(PipelineRun, rid)
            assert pr is not None
            pr.status = "GATE_EVALUATING"
            er = EvalRun(
                workspace_id=wid,
                project_id=project["id"],
                pipeline_run_id=rid,
                commit_sha=pr.commit_sha,
                dataset_version_id=ver["id"],
                evaluator_type="platform-judge",
                evaluator_version="2.0",
                eval_config_hash="b" * 64,
                model_config_json={
                    "mode": "live",
                    "judge": {
                        "model": "judge-pro",
                        "resolved_model_revision": "judge-pro-r1",
                    },
                },
                env_fingerprint_json={
                    "sut_artifact_sha256": sut_sha,
                    "judge_fingerprint_sha256": fp,
                    "aof_judge_config": {
                        "judge_model": "judge-pro",
                        "resolved_model_revision": "judge-pro-r1",
                        "scoring_prompt_sha256": "1" * 64,
                        "rubric_sha256": "2" * 64,
                        "sampling_decoding_params_sha256": "3" * 64,
                        "calibration_dataset_version_id": cal_ver["id"],
                    },
                },
                trial_index=1,
                total_trials=1,
                metrics_json={"Faithfulness": "0.950000"},
                status="COMPLETED",
                origin="PLATFORM_RUNNER",
                trust_level="ATTESTED",
                integrity_status="VERIFIED",
                wire_version=2,
                sut_artifact_sha256=sut_sha,
                judge_fingerprint_sha256=fp,
            )
            db.add(er)
            db.flush()
            db.add(
                EvalCallRecord(
                    workspace_id=wid,
                    eval_run_id=er.id,
                    trial_index=1,
                    call_role="JUDGE",
                    sequence_no=0,
                    model_name="judge-pro",
                    resolved_model_revision="judge-pro-r1",
                    status="OK",
                    prompt_tokens=20,
                    completion_tokens=10,
                    cost_usd=Decimal("0.000500"),
                )
            )
            db.add(
                EvalCaseResult(
                    workspace_id=wid,
                    eval_run_id=er.id,
                    case_id=case_row.id,
                    input_hash=digest(case_row.input_json),
                    status="PASS",
                    derived_status="PASS",
                    judge_assessment_status="PASS",
                    metric_scores_json={"Faithfulness": "0.950000"},
                    evidence_json={"aof_judge_v2": {"verdict": "PASS", "confidence": "0.500000"}},
                    review_status="UNREVIEWED",
                )
            )
            due = utcnow() + timedelta(hours=1) if idx == 0 else utcnow() - timedelta(minutes=5)
            db.add(
                GateHumanReview(
                    workspace_id=wid,
                    project_id=project["id"],
                    pipeline_run_id=rid,
                    policy_id=pol["id"],
                    eval_run_id=er.id,
                    status="PENDING",
                    trigger_reasons_json=["LOW_CONFIDENCE"],
                    pending_cases_json=[{"case_key": "q1", "reasons": ["LOW_CONFIDENCE"]}],
                    due_at=due,
                )
            )
        db.commit()

    # Reconciler settles overdue run2 -> TIMED_OUT + non-waivable ERROR, while run1 stays durably in GATE_EVALUATING!
    reconcile_once(app)
    assert client.get(f"/api/v1/runs/{run1['id']}", headers=headers).json()["run"]["status"] == "GATE_EVALUATING"
    assert client.get(f"/api/v1/runs/{run2['id']}", headers=headers).json()["run"]["status"] == "GATE_BLOCKED"
    dec2 = client.get(f"/api/v1/runs/{run2['id']}/gate-decision", headers=headers).json()["decision"]
    assert dec2["verdict"] == "ERROR"
    assert dec2["error_classification"] == "HUMAN_REVIEW_TIMEOUT"
    # Timeout ERROR is strictly non-waivable!
    waive_res = client.post(
        f"/api/v1/runs/{run2['id']}/gate-waiver",
        headers={**headers, "Idempotency-Key": "waive-timeout"},
        json={"reason": "attempt override"},
    )
    assert waive_res.status_code == 409

    # Human Admin adjudicates run1 -> APPROVE -> SUCCEEDED!
    rev1 = client.get(f"/api/v1/runs/{run1['id']}/gate-review", headers=headers).json()
    assert rev1["status"] == "PENDING"
    adj = client.post(
        f"/api/v1/runs/{run1['id']}/gate-review/adjudicate",
        headers={**headers, "Idempotency-Key": "adj-1"},
        json={"decision": "APPROVE", "note": "Verified low-confidence trace manually", "version_no": rev1["version_no"]},
    )
    assert adj.status_code == 200
    assert adj.json()["run_status"] == "SUCCEEDED"
    assert adj.json()["decision"]["verdict"] == "PASS"

    # Executable artifact digest binding (sut_artifact_sha256): drifted image MUST fail with 409 ARTIFACT_DRIFT!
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
        json={
            "environment_id": env["id"],
            "pipeline_run_id": run1["id"],
            "image_tag": "demo:drifted",
            "image_digest": other_sha,
        },
    )
    assert drift_res.status_code == 409
    assert drift_res.json()["error"]["code"] == "ARTIFACT_DRIFT"

    ok_res = client.post(
        f"/api/v1/projects/{project['id']}/releases",
        headers={**headers, "Idempotency-Key": "rel-ok"},
        json={
            "environment_id": env["id"],
            "pipeline_run_id": run1["id"],
            "image_tag": "demo:verified",
            "image_digest": sut_sha,
        },
    )
    assert ok_res.status_code == 202


# ---------------------------------------------------------------------------
# 5. Cache v2 Invalidation, Remediation Patch Guard & Direct-Parent Check
# ---------------------------------------------------------------------------


def test_cache_v2_invalidates_on_sut_artifact_and_judge_fingerprint():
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
        "judge_fingerprint_sha256": "5" * 64,
    }
    k1 = cache_key(ctx, ver, owner, base_plan, {})
    k2 = cache_key(ctx, ver, owner, {**base_plan, "sut_artifact_sha256": "6" * 64}, {})
    k3 = cache_key(ctx, ver, owner, {**base_plan, "judge_fingerprint_sha256": "7" * 64}, {})
    assert len({k1, k2, k3}) == 3


def test_remediation_patch_guard_forbids_calibration_and_direct_parent_enforced(tmp_path, monkeypatch):
    for forbidden_path in (
        "app/datasets/cases.json",
        "app/calibrations/preset.py",
        "src/judges/judge.py",
    ):
        with pytest.raises(ServiceError) as exc:
            validate_source_path(forbidden_path)
        assert exc.value.status == 422

    # Remote candidate with wrong parent MUST be rejected even if tree diff matches!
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


def test_high_risk_hard_gate_and_dev_exploratory_protected_block_and_drift_invalidation(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "risk-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "risk-demo",
            "name": "Risk Demo",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "risk-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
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
    hr_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": pol["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "HIGH_RISK_PRODUCTION",
            "rules": [
                {
                    "id": "faith-only",
                    "source": "EVAL",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "0.85",
                    "severity": "BLOCK",
                }
            ],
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
        pol_row = db.get(QualityGatePolicy, hr_pol["id"])
        er = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="judge",
            evaluator_version="2.0",
            eval_config_hash="c" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.990000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            judge_fingerprint_sha256="9" * 64,
        )
        db.add(er)
        db.flush()
        dec, next_status = evaluate_gate(db, ctx, pr, pol_row, False, er)
        assert dec.verdict == "ERROR"
        assert dec.error_classification == "HIGH_RISK_DETERMINISTIC_GATE_REQUIRED"
        assert next_status == "GATE_BLOCKED"
        db.commit()

    # 2. Fingerprint drift invalidates calibration -> JUDGE_CALIBRATION_INVALIDATED!
    drift_specs = [
        {"case_key": f"dr-{i}", "group_id": f"dr-fam-{i}", "is_critical": True, "human": "FAIL"}
        for i in range(299)
    ]
    cal_ver, cal_src_id, _, cal_adjs = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-drift-299",
        sample_specs=drift_specs,
        judge_model="judge-pro",
        resolved_model_revision="rev-1",
        scoring_prompt_sha256="a" * 64,
        rubric_sha256="b" * 64,
        sampling_decoding_params_sha256="c" * 64,
    )
    cal_res = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-pro",
            "resolved_model_revision": "rev-1",
            "scoring_prompt_sha256": "a" * 64,
            "rubric_sha256": "b" * 64,
            "sampling_decoding_params_sha256": "c" * 64,
            "calibration_dataset_version_id": cal_ver["id"],
            "source_eval_run_id": cal_src_id,
            "adjudications": cal_adjs,
        },
    )
    assert cal_res.status_code == 201 and cal_res.json()["status"] == "QUALIFIED"

    std_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": hr_pol["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "STANDARD_PRODUCTION",
            "rules": [
                {
                    "id": "faith",
                    "source": "EVAL",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "0.85",
                    "severity": "BLOCK",
                }
            ],
        },
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run_hr["id"])
        pol_row = db.get(QualityGatePolicy, std_pol["id"])
        er_drifted = db.scalar(select(EvalRun).where(EvalRun.pipeline_run_id == pr.id))
        dec_drift, _ = evaluate_gate(db, ctx, pr, pol_row, False, er_drifted)
        assert dec_drift.verdict == "ERROR"
        assert dec_drift.error_classification == "JUDGE_CALIBRATION_INVALIDATED"

    # 3. DEV_EXPLORATORY allows exploratory run PASS, but blocks PROTECTED release!
    dev_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": std_pol["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "DEV_EXPLORATORY",
            "rules": [
                {
                    "id": "faith",
                    "source": "EVAL",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "0.85",
                    "severity": "BLOCK",
                }
            ],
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
        json={
            "name": "production",
            "require_manual_approval": True,
            "protection_level": "PROTECTED",
            "deploy_mode": "MANAGED_IMAGE",
        },
    ).json()
    img_sha = hashlib.sha256(b"prod-image").hexdigest()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run_dev["id"])
        pol_row = db.get(QualityGatePolicy, dev_pol["id"])
        er_dev = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="judge",
            evaluator_version="2.0",
            eval_config_hash="d" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.950000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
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
        db.commit()

    app.state.build_manifests = SimpleNamespace(verify_stored=lambda *args, **kwargs: True)
    blocked_prod = client.post(
        f"/api/v1/projects/{project['id']}/releases",
        headers={**headers, "Idempotency-Key": "prod-dev-exp-block"},
        json={
            "environment_id": prod_env["id"],
            "pipeline_run_id": run_dev["id"],
            "image_tag": "demo:v1",
            "image_digest": img_sha,
        },
    )
    assert blocked_prod.status_code == 409
    assert blocked_prod.json()["error"]["code"] == "GATE_BLOCKED"


def test_remediation_dual_mode_replay_blocks_when_original_policy_fails(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "dual-rem-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "dual-rem",
            "name": "Dual Rem",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "rem-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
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

    # Source policy (strict: ExactMatch >= 0.95) vs Current policy (relaxed: ExactMatch >= 0.50)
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

    # Verification run scores ExactMatch=0.80 -> passes current relaxed policy, FAILS original strict regression replay!
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        from app.models import DiagnosticReport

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
            evaluator_type="det",
            evaluator_version="1",
            eval_config_hash="e" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "0.800000"},
            status="COMPLETED",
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


# ---------------------------------------------------------------------------
# 6. Pass 1 Independent Audit Hardening Regressions (F02-F32)
# ---------------------------------------------------------------------------


def test_audit_f06_f07_f08_f09_f10_f13_f17_f28_f29_f32_unit_invariants():
    # F13 + P2R-08: Directional/state antonym, scope, conjunction, single-char, and hyphenated
    # contradictions NEVER return SUPPORTED (all map to 3-state UNVERIFIED / all_passed=False).
    for src_quote, bad_claim in (
        ("The valve is closed", "The valve is open"),
        ("The permit expires after 30 days", "The permit expires before 30 days"),
        ("The train is not moving", "The train is moving"),
        ("Oak precedes Elm", "Elm precedes Oak"),
        ("North is open and South is closed", "North is closed and South is open"),
        ("阀门已关闭", "阀门已开启"),
        ("User A is not eligible, and User B is eligible.", "User B is not eligible."),
        ("Approval requires Manager A or Manager B", "Approval requires Manager A and Manager B"),
        ("Plan A is active", "Plan B is active"),
        ("Returns are non-refundable", "Returns are refundable"),
    ):
        q_bytes = src_quote.encode("utf-8")
        rep = verify_citation_triplet(
            claims=[
                {
                    "claim_id": "c-contra",
                    "statement": bad_claim,
                    "citations": [
                        {
                            "source_id": "s1",
                            "byte_start": 0,
                            "byte_end": len(q_bytes),
                            "quote": src_quote,
                        }
                    ],
                }
            ],
            authorized_sources={"s1": src_quote},
        )
        assert rep["existence_passed"] is True
        assert rep["integrity_passed"] is True
        assert rep["support_passed"] is None
        assert rep["support_status"] == "UNVERIFIED"
        assert rep["all_passed"] is False

    # F28: Paired family evaluation preserves matching human/judge pairs without false passes
    paired_stats = _aggregate_family_stats(
        [
            {
                "case_key": "m1",
                "business_case_group_id": "fam-mixed",
                "is_critical": True,
                "human_verdict": "PASS",
                "raw_judge_verdict": "PASS",
                "hybrid_judge_verdict": "PASS",
                "is_cache_copy": False,
            },
            {
                "case_key": "m2",
                "business_case_group_id": "fam-mixed",
                "is_critical": True,
                "human_verdict": "FAIL",
                "raw_judge_verdict": "FAIL",
                "hybrid_judge_verdict": "FAIL",
                "is_cache_copy": False,
            },
        ]
    )
    assert paired_stats["independent_family_count"] == 1
    assert paired_stats["false_pass_count"] == 0
    assert paired_stats["critical_false_pass_count"] == 0
    assert paired_stats["hybrid_agreement"] == Decimal("1.000000")

    # F29: Aggregate resource overflow raises ValueError instead of crashing DB persistence
    with pytest.raises(ValueError, match="RESOURCE_TOTAL_OVERFLOW"):
        recompute_run_resources(
            [
                {"call_role": "TARGET", "cost_usd": "500000.000000"},
                {"call_role": "JUDGE", "cost_usd": "500000.000000"},
            ]
        )

    # F06, F07, F08, F09, F10: Strict protected aggregation invariants
    m_tool_one = SimpleNamespace(
        case_key="t1",
        is_critical=True,
        expected_output_json=None,
        expected_tools_json=[{"name": "lookup", "arguments": {}}],
        expected_contexts_json=["doc-1"],
    )
    m_tool_none = SimpleNamespace(
        case_key="t2",
        is_critical=True,
        expected_output_json=None,
        expected_tools_json=[],  # Explicit zero-tool expectation MUST stay in denominator!
        expected_contexts_json=["doc-1"],
    )
    members = {"t1": m_tool_one, "t2": m_tool_none}
    version = SimpleNamespace(critical_case_count=2)

    # F06 + F08 (worker citation stripping) + F10 (empty call_records clears cost/tokens)
    data = {
        "total_trials": 1,
        "metrics_json": {
            "ToolSequenceMatch": "1.000000",
            "CitationSupportRate": "1.000000",  # Worker-fabricated -> MUST be stripped!
            "AnswerRelevancy": "1.000000",
        },
        "p50_latency_ms": "1.000000",
        "p95_latency_ms": "1.000000",
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "estimated_cost_usd": "0.000000",
        "env_fingerprint_json": {},
    }
    results = [
        {
            "case_key": "t1",
            "status": "PASS",
            "metric_scores_json": {
                "ToolSequenceMatch": "1.000000",
                "CitationSupportRate": "1.000000",
                "AnswerRelevancy": "1.000000",
            },
            "evidence_json": {"aof_judge_v2": {"verdict": "ERROR"}},  # F09!
        },
        {
            "case_key": "t2",
            "status": "FAIL",
            "metric_scores_json": {
                "ToolSequenceMatch": "0.000000",
                "CitationSupportRate": "1.000000",
                "AnswerRelevancy": "1.000000",
            },
            "evidence_json": {},
        },
    ]
    obs_stub = [
        SimpleNamespace(case_key="t1", observed_latency_ms=Decimal("40.000000"), retrieved_contexts=()),
        SimpleNamespace(case_key="t2", observed_latency_ms=Decimal("60.000000"), retrieved_contexts=()),
    ]
    aggregate_eval(
        data,
        results,
        members,
        version,
        strict_protected=True,
        call_records=(),
        observations=obs_stub,
    )
    assert data["metrics_json"]["ToolSequenceMatch"] == "0.500000"  # F06!
    assert "CitationSupportRate" not in data["metrics_json"]  # F08 stripped!
    assert data["metrics_json"]["AnswerRelevancy"] is None  # F09 Judge ERROR invalidates Judge metric!
    assert data["estimated_cost_usd"] is None and data["prompt_tokens"] is None  # F10 cleared!
    assert data["p50_latency_ms"] == "40.000000"

    # F07: Strict Wire v2 worker PASS with empty metric_scores_json derives ERROR
    data_empty = {
        "total_trials": 1,
        "metrics_json": {},
        "env_fingerprint_json": {},
    }
    res_empty = [
        {"case_key": "t1", "status": "PASS", "metric_scores_json": {}, "evidence_json": {}},
        {"case_key": "t2", "status": "PASS", "metric_scores_json": {}, "evidence_json": {}},
    ]
    aggregate_eval(data_empty, res_empty, members, version, strict_protected=True)
    assert res_empty[0]["derived_status"] == "ERROR"
    assert data_empty["metrics_json"]["CriticalCasePassRate"] == "0.000000"

    # F17: Multi-trial preserves per-trial UNKNOWN Judge v2 assessment
    sdk = _load_judge_sdk()
    agg_row = sdk._aggregate_trials(
        [
            {
                "case_key": "t1",
                "status": "PASS",
                "metric_scores_json": {"AnswerRelevancy": "1.000000"},
                "evidence_json": {"aof_judge_v2": {"verdict": "PASS", "confidence": "0.990000"}},
            },
            {
                "case_key": "t1",
                "status": "PASS",
                "metric_scores_json": {"AnswerRelevancy": "1.000000"},
                "evidence_json": {"aof_judge_v2": {"verdict": "UNKNOWN", "confidence": "0.100000"}},
            },
        ]
    )
    assert agg_row["evidence_json"]["aof_trials"][1]["judge_v2"]["verdict"] == "UNKNOWN"
    data_mt = {
        "total_trials": 2,
        "metrics_json": {"AnswerRelevancy": "1.000000"},
        "env_fingerprint_json": {},
    }
    aggregate_eval(
        data_mt,
        [agg_row],
        {"t1": SimpleNamespace(case_key="t1", is_critical=True, expected_output_json=None, expected_tools_json=None, expected_contexts_json=None)},
        SimpleNamespace(critical_case_count=1),
        strict_protected=True,
    )
    assert agg_row["judge_assessment_status"] == "UNKNOWN"
    assert agg_row["derived_status"] == "UNKNOWN"

    # F32: Patch guard blocks singular/plural/filename/CamelCase/compound evaluation & calibration paths
    for forbidden_path in (
        "src/evaluations/judge.py",
        "app/calibration.py",
        "src/dataset.json",
        "prompts/judge.md",
        "prompts/eval_rubric.md",
        "src/foo.judge.py",
        "app/PromptEvaluator.py",
        "src/foo.dataset.json",
    ):
        with pytest.raises(ServiceError) as exc:
            validate_source_path(forbidden_path)
        assert exc.value.code == "VALIDATION_ERROR"

    # Pass 2 edge cases: 2-citation boolean extraction, single-entry aof_trials ERROR, citation cherry-picking,
    # custom.unrelated output bypass, and malformed non-dict observation guard
    q_txt = "The river runs north"
    ev_cit = {
        "aof_judge_v2": {
            "verdict": "PASS",
            "claims": [
                {
                    "claim_id": "c1",
                    "statement": q_txt,
                    "citations": [{"source_id": "doc1", "quote": q_txt, "byte_start": 0, "byte_end": len(q_txt)}],
                },
                {
                    "claim_id": "c2",
                    "statement": q_txt,
                    "citations": [{"source_id": "doc1", "quote": q_txt, "byte_start": 0, "byte_end": len(q_txt)}],
                },
            ],
        },
        "aof_authorized_sources": {"doc1": q_txt},
    }
    m_ctx = SimpleNamespace(
        case_key="a", is_critical=True, expected_output_json={"text": "ok"},
        expected_tools_json=None, expected_contexts_json=[q_txt], input_json={},
    )
    m_ctx_b = SimpleNamespace(
        case_key="b", is_critical=True, expected_output_json={"text": "ok"},
        expected_tools_json=None, expected_contexts_json=[q_txt], input_json={},
    )
    d_cit = {"total_trials": 1, "metrics_json": {"ExactMatch": "1"}, "env_fingerprint_json": {}}
    r_two = [
        {"case_key": "a", "status": "PASS", "metric_scores_json": {"ExactMatch": "1", "SourceAttributionAccuracy": "1"}, "evidence_json": ev_cit},
        {"case_key": "b", "status": "PASS", "metric_scores_json": {"ExactMatch": "1", "SourceAttributionAccuracy": "1"}, "evidence_json": {}},
    ]
    aggregate_eval(d_cit, r_two, {"a": m_ctx, "b": m_ctx_b}, SimpleNamespace(critical_case_count=2), strict_protected=True)
    # 2 passing citations on case a + 1 missing citation failure on case b => 2/3 = 0.666667 (never 1.0!)
    assert d_cit["metrics_json"]["CitationSupportRate"] == "0.666667"
    assert _extract_result_verdicts(SimpleNamespace(**r_two[0]))[2:5] == (True, True, True)

    # Single-entry aof_trials ERROR invalidates AnswerRelevancy
    d_t1 = {"total_trials": 1, "metrics_json": {"AnswerRelevancy": "1"}, "env_fingerprint_json": {}}
    r_t1 = [
        {
            "case_key": "a",
            "status": "PASS",
            "metric_scores_json": {"AnswerRelevancy": "1"},
            "evidence_json": {
                "aof_trials": [
                    {
                        "trial_index": 1,
                        "status": "PASS",
                        "metric_scores_json": {"AnswerRelevancy": "1"},
                        "failure_reason": None,
                        "judge_v2": {"verdict": "ERROR"},
                    }
                ]
            },
        }
    ]
    aggregate_eval(d_t1, r_t1, {"a": m_ctx}, SimpleNamespace(critical_case_count=1), strict_protected=True)
    assert r_t1[0]["derived_status"] == "ERROR"
    assert d_t1["metrics_json"]["AnswerRelevancy"] is None

    # custom.unrelated=1 cannot satisfy declared expected_output_json (ERROR), and =0 fails closed (FAIL)
    d_unrel = {"total_trials": 1, "metrics_json": {}, "env_fingerprint_json": {}}
    r_unrel_hi = [{"case_key": "a", "status": "PASS", "metric_scores_json": {"custom.unrelated": "1"}, "evidence_json": {}}]
    aggregate_eval(d_unrel, r_unrel_hi, {"a": m_ctx}, SimpleNamespace(critical_case_count=1), strict_protected=True)
    assert r_unrel_hi[0]["derived_status"] == "ERROR"
    r_unrel_zero = [{"case_key": "a", "status": "PASS", "metric_scores_json": {"custom.unrelated": "0"}, "evidence_json": {}}]
    aggregate_eval(d_unrel, r_unrel_zero, {"a": m_ctx}, SimpleNamespace(critical_case_count=1), strict_protected=True)
    assert r_unrel_zero[0]["derived_status"] == "FAIL"

    # Malformed non-dict observation raises ValueError (never TypeError)
    with pytest.raises(ValueError, match="Invalid observation"):
        store_observation_artifacts_outside_tx(None, [None], SimpleNamespace(), SimpleNamespace(redact=lambda x: x))

    # F11 (Compose): PROTECTED REPO_COMPOSE rejects mutable build directive and unpinned image tag
    with pytest.raises(ValueError, match="mutable build"):
        validate_repo_compose(
            "services:\n  app:\n    build: .\n",
            "app",
            require_digest_locked=True,
        )
    with pytest.raises(ValueError, match="digest-locked image"):
        validate_repo_compose(
            "services:\n  app:\n    image: myapp:latest\n",
            "app",
            require_digest_locked=True,
        )
    parsed_locked = validate_repo_compose(
        f"services:\n  app:\n    image: myapp@sha256:{'a' * 64}\n",
        "app",
        require_digest_locked=True,
    )
    assert "app" in parsed_locked["services"]


def test_audit_f02_f03_f04_f05_f11_f14_f20_f22_f26_policy_and_governance(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    repo_url = _init_local_repo(app, tmp_path / "gov-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "gov-audit",
            "name": "Gov Audit",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "gov-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()

    # Seed a 2-case calibration with permissive override max_fpr_ci95_upper=0.50 (only 6 samples needed)
    # Wait: even with 10 samples (0 errors -> upper ~0.2589 <= 0.40), permissive calibration qualifies itself,
    # yet F02 MUST reject it when evaluated against a stricter STANDARD_PRODUCTION policy (0.05 / 0.01)!
    permissive_specs = [
        {"case_key": f"perm-{i}", "group_id": f"pfam-{i}", "is_critical": True, "human": "FAIL"}
        for i in range(10)
    ]
    perm_ver, perm_src, perm_fp, perm_adjs = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-perm-10",
        sample_specs=permissive_specs,
        judge_model="judge-perm",
        resolved_model_revision="judge-perm-r1",
        scoring_prompt_sha256="4" * 64,
        rubric_sha256="5" * 64,
        sampling_decoding_params_sha256="6" * 64,
    )
    # F29: Invalid FPR overrides (0 or 1) MUST return 422
    bad_override = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-perm",
            "resolved_model_revision": "judge-perm-r1",
            "scoring_prompt_sha256": "4" * 64,
            "rubric_sha256": "5" * 64,
            "sampling_decoding_params_sha256": "6" * 64,
            "calibration_dataset_version_id": perm_ver["id"],
            "source_eval_run_id": perm_src,
            "preset_overrides": {"max_fpr_ci95_upper": "0"},
            "adjudications": perm_adjs,
        },
    )
    assert bad_override.status_code == 422

    perm_cal = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-perm",
            "resolved_model_revision": "judge-perm-r1",
            "scoring_prompt_sha256": "4" * 64,
            "rubric_sha256": "5" * 64,
            "sampling_decoding_params_sha256": "6" * 64,
            "calibration_dataset_version_id": perm_ver["id"],
            "source_eval_run_id": perm_src,
            "preset_overrides": {
                "max_fpr_ci95_upper": "0.400000",
                "max_critical_fpr_ci95_upper": "0.400000",
            },
            "adjudications": perm_adjs,
        },
    ).json()
    assert perm_cal["status"] == "QUALIFIED"

    # F26: Policy enterprise overrides preserved across unrelated policy updates, and resettable explicitly
    p0 = client.get(f"/api/v1/projects/{project['id']}/quality-gate-policy", headers=headers).json()
    p1 = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p0["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "STANDARD_PRODUCTION",
            "calibration_preset_overrides": {"min_confidence": "0.950000"},
            "rules": [{"id": "ar", "source": "EVAL", "metric": "AnswerRelevancy", "comparison": "GE", "threshold": "0.8", "severity": "BLOCK"}],
        },
    ).json()
    assert p1["calibration_preset_json"]["min_confidence"] == "0.950000"
    p2 = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p1["revision"],
            "enabled": True,
            "block_warning": True,
            "risk_tier": "STANDARD_PRODUCTION",
            "rules": p1["rules_json"],
        },
    ).json()
    assert p2["calibration_preset_json"]["min_confidence"] == "0.950000"  # Preserved!
    p3 = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p2["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "STANDARD_PRODUCTION",
            "reset_calibration_preset": True,
            "rules": p2["rules_json"],
        },
    ).json()
    assert p3["calibration_preset_json"]["min_confidence"] == "0.750000"  # Explicitly reset!

    # F02 & F03: Stricter STANDARD_PRODUCTION policy rejects permissive calibration AND missing fingerprint
    bp = client.get(f"/api/v1/projects/{project['id']}/pipeline-blueprints", headers=headers).json()["items"][0]
    run_f02 = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "run-f02"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run_f02["id"])
        pol_row = db.get(QualityGatePolicy, p3["id"])
        # Null out preset to prove F03 no longer bypasses when calibration_preset_json is None!
        pol_row.calibration_preset_json = None
        er_no_fp = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=perm_ver["id"],
            evaluator_type="det",
            evaluator_version="1",
            eval_config_hash="7" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"AnswerRelevancy": "1.000000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            judge_fingerprint_sha256=None,
        )
        db.add(er_no_fp)
        db.flush()
        dec_no_fp, _ = evaluate_gate(db, ctx, pr, pol_row, False, er_no_fp)
        assert dec_no_fp.verdict == "ERROR"
        assert dec_no_fp.error_classification == "JUDGE_CALIBRATION_REQUIRED"

        # Now set permissive fingerprint -> F02 re-evaluates sufficient stats (n=10 < 299) -> INSUFFICIENT_EVIDENCE!
        er_no_fp.judge_fingerprint_sha256 = perm_fp
        db.flush()
        dec_perm, _ = evaluate_gate(db, ctx, pr, pol_row, False, er_no_fp)
        assert dec_perm.verdict == "ERROR"
        assert dec_perm.error_classification == "JUDGE_CALIBRATION_INSUFFICIENT_EVIDENCE"
        db.commit()

    # F22: Invalidation reason containing a workspace secret MUST be redacted!
    secret_canary = "sk-AuditRedactionCanary999888"
    cred_res = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "audit-canary", "kind": "llm", "secret": secret_canary},
    )
    assert cred_res.status_code == 201, cred_res.text
    inv_res = client.post(
        f"/api/v1/judge-calibrations/{perm_cal['id']}/invalidate",
        headers=headers,
        json={"version_no": perm_cal["version_no"], "reason": f"Leak {secret_canary} rotated"},
    )
    assert inv_res.status_code == 200
    assert secret_canary not in inv_res.json()["invalidated_reason"]
    assert "********" in inv_res.json()["invalidated_reason"]

    # F05: DEV_EXPLORATORY with ONLY deterministic ExactMatch >= 1 is STILL blocked on PROTECTED env!
    dev_det_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p3["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "DEV_EXPLORATORY",
            "rules": [{"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
        },
    ).json()
    run_dev_det = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "run-dev-det"},
        json={"blueprint_id": bp["id"]},
    ).json()
    prod_env = client.post(
        f"/api/v1/projects/{project['id']}/environments",
        headers=headers,
        json={
            "name": "production",
            "require_manual_approval": True,
            "protection_level": "PROTECTED",
            "require_evaluation": True,
            "minimum_evidence_trust": "ATTESTED",
            "deploy_mode": "MANAGED_IMAGE",
        },
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run_dev_det["id"])
        env_row = db.get(DeploymentEnvironment, prod_env["id"])
        er = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=perm_ver["id"],
            evaluator_type="det",
            evaluator_version="2",
            eval_config_hash="8" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "1.000000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
            sut_artifact_sha256="a" * 64,
        )
        db.add(er)
        db.flush()
        dec_dev_det = QualityGateDecision(
            workspace_id=wid,
            pipeline_run_id=pr.id,
            policy_id=dev_det_pol["id"],
            eval_run_id=er.id,
            verdict="PASS",
            comparability="NO_BASELINE",
            rule_results_json=[],
        )
        db.add(dec_dev_det)
        pr.status = "SUCCEEDED"
        db.flush()
        with pytest.raises(ServiceError) as exc:
            recheck_delivery_gate(db, ctx, pr, env_row, expected_artifact_digest="a" * 64)
        assert exc.value.code == "GATE_BLOCKED"

        # F11: On STANDARD_PRODUCTION + PROTECTED + ATTESTED, missing sut_artifact_sha256 fails with ARTIFACT_DRIFT!
        pol_std = db.get(QualityGatePolicy, p3["id"])
        pol_std.rules_json = [{"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}]
        pr.policy_id = pol_std.id
        dec_dev_det.policy_id = pol_std.id
        er.sut_artifact_sha256 = None
        db.flush()
        with pytest.raises(ServiceError) as exc2:
            recheck_delivery_gate(db, ctx, pr, env_row, expected_artifact_digest="a" * 64)
        assert exc2.value.code == "ARTIFACT_DRIFT"

        # F14: Invalidated calibration immediately blocks protected delivery on an existing PASS decision!
        er.sut_artifact_sha256 = "a" * 64
        er.judge_fingerprint_sha256 = perm_fp
        pol_std.rules_json = [{"id": "ar", "source": "EVAL", "metric": "AnswerRelevancy", "comparison": "GE", "threshold": "0.8", "severity": "BLOCK"}]
        db.flush()
        with pytest.raises(ServiceError) as exc3:
            recheck_delivery_gate(db, ctx, pr, env_row, expected_artifact_digest="a" * 64)
        assert exc3.value.code == "GATE_BLOCKED"
        assert "JUDGE_CALIBRATION_INVALIDATED" in str(exc3.value)

    # F04: HIGH_RISK_PRODUCTION Judge-gated run CANNOT be waived without APPROVED GateHumanReview!
    hr_pol_res = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": dev_det_pol["revision"],
            "enabled": True,
            "block_warning": False,
            "risk_tier": "HIGH_RISK_PRODUCTION",
            "rules": [
                {"id": "em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"},
                {"id": "faith", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.85", "severity": "BLOCK"},
            ],
        },
    )
    assert hr_pol_res.status_code == 200, hr_pol_res.text
    hr_pol = hr_pol_res.json()
    run_hr_waive = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "run-hr-waive"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        pr = db.get(PipelineRun, run_hr_waive["id"])
        pr.status = "GATE_BLOCKED"
        db.add(
            QualityGateDecision(
                workspace_id=wid,
                pipeline_run_id=pr.id,
                policy_id=hr_pol["id"],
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

    # F20: Overdue timeout adjudication does NOT leave a status=0 idempotency record; retry returns 409 HUMAN_REVIEW_TIMEOUT!
    run_to = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "run-timeout-f20"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        pr = db.get(PipelineRun, run_to["id"])
        pr.status = "GATE_EVALUATING"
        db.add(
            GateHumanReview(
                workspace_id=wid,
                project_id=project["id"],
                pipeline_run_id=pr.id,
                policy_id=hr_pol["id"],
                eval_run_id=None,
                status="PENDING",
                trigger_reasons_json=["LOW_CONFIDENCE"],
                pending_cases_json=[],
                due_at=utcnow() - timedelta(minutes=1),
            )
        )
        db.commit()
    idem_headers = {**headers, "Idempotency-Key": "timeout-retry-key"}
    t1 = client.post(
        f"/api/v1/runs/{run_to['id']}/gate-review/adjudicate",
        headers=idem_headers,
        json={"decision": "APPROVE", "note": "late approval", "version_no": 1},
    )
    assert t1.status_code == 409 and t1.json()["error"]["code"] == "HUMAN_REVIEW_TIMEOUT"
    t2 = client.post(
        f"/api/v1/runs/{run_to['id']}/gate-review/adjudicate",
        headers=idem_headers,
        json={"decision": "APPROVE", "note": "late approval", "version_no": 1},
    )
    assert t2.status_code == 409 and t2.json()["error"]["code"] == "HUMAN_REVIEW_TIMEOUT"
    with Session(app.state.engine) as db:
        provisional = db.scalars(
            select(IdempotencyRecord).where(
                IdempotencyRecord.idempotency_key == "timeout-retry-key",
                IdempotencyRecord.response_status == 0,
            )
        ).all()
        assert provisional == []
        # F21: SSE journal finalized on terminal timeout!
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        journal = Journal(app.state.artifacts.root, ctx, run_to["id"])
        journal.refresh()
        assert journal.done is True


def test_audit_f12_f15_f16_f18_f19_f24_f25_f30_e2e_producer_isolation_and_replay(authenticated, tmp_path, monkeypatch):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id
    monkeypatch.setenv("AOF_ALLOW_EXTERNAL_LLM", "true")

    repo_url = _init_local_repo(app, tmp_path / "e2e-v2-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "e2e-v2-producer",
            "name": "E2E V2 Producer",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "e2e-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()
    doc_text = "Refunds are prohibited after 7 days."
    quote = "Refunds are prohibited after 7 days."
    q_start = doc_text.encode("utf-8").index(quote.encode("utf-8"))
    q_end = q_start + len(quote.encode("utf-8"))
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "secret-canary-case",
                    "category": "rag",
                    "tags_json": ["family:f-e2e"],
                    "is_critical": True,
                    "input_json": {
                        "q": "Refund window?",
                        "authorized_sources": {"doc-refund": doc_text},
                    },
                    "expected_output_json": {"answer": "HIDDEN_EXPECTED_ANSWER_999"},
                    "expected_tools_json": None,
                    "expected_contexts_json": ["doc-refund"],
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

    # F12: Remediation verification parameter construction NEVER leaks expected answers!
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        rem_params = eval_parameters(
            db,
            ctx,
            project["id"],
            bp["stage_config_json"],
            eval_plan={"remediation_proposal_id": new_id(), "allow_cache": False},
            input_only=True,
        )
        assert rem_params["AOF_DATASET_INPUT_ONLY"] == "true"
        decoded_inline = __import__("base64").b64decode(rem_params["AOF_DATASET_JSONL_B64"]).decode("utf-8")
        assert "HIDDEN_EXPECTED_ANSWER_999" not in decoded_inline
        assert "expected_output_json" not in decoded_inline

    # F25 + F24 + F22 + F15 + F30 + P2R-07 + P2R-14: Real ProtectedJudgeEvaluator + ProtectedVerifier -> import_attested_report!
    judge_profile = {
        "id": "j-gem",
        "name": "Gemini Judge",
        "vendor": "google",
        "protocol": "gemini_generate_content",
        "endpoint": "https://generativelanguage.googleapis.com",
        "model": "gemini-2.5-pro",
        "is_local": False,
        "supports_json_mode": True,
        "input_cost_per_1m_usd": "30.000000",
        "output_cost_per_1m_usd": "30.000000",
    }
    with Session(app.state.engine) as db:
        ws = db.get(Workspace, wid)
        assert ws is not None
        ws.model_settings_json = {
            "default_profile_id": "j-gem",
            "profiles": [judge_profile],
        }
        db.commit()

    bp_att = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": bp["revision"],
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": ver["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                        "model_config_json": {"mode": "live", "judge_profile_id": "j-gem"},
                    },
                },
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()
    run = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "e2e-prod-run"},
        json={"blueprint_id": bp_att["id"]},
    ).json()

    signer = LocalEd25519Signer.generate()
    ring = VerifierKeyRing()
    ring.register_pem(signer.public_key_pem)
    sut_sha = hashlib.sha256(b"real-sut-artifact-v2").hexdigest()
    p_judge_cfg = ProtectedJudgeConfig(
        profile=judge_profile,
        resolved_model_revision="gemini-2.5-pro-002",
        scoring_prompt="Evaluate strictly against refund policy.",
        rubric="Check refund policy.",
        calibration_dataset_version_id=ver["id"],
        decoding_params={"temperature": 0, "seed": 42},
    )
    judge_cfg = p_judge_cfg.judge_config_dict
    expected_fp = p_judge_cfg.fingerprint_sha256
    assert expected_fp == compute_judge_config_fingerprint(judge_cfg)
    assert expected_fp == compute_judge_fingerprint(**judge_cfg)

    captured_requests: list[dict] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        captured_requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-2.5-pro-002",
                "usageMetadata": {"promptTokenCount": 33, "candidatesTokenCount": 17},
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "internal thought"},
                                {
                                    "text": json.dumps(
                                        {
                                            "verdict": "PASS",
                                            "confidence": 0.94,
                                            "claims": [
                                                {
                                                    "claim_id": "cl1",
                                                    "statement": "Refunds are prohibited after 7 days.",
                                                    "verdict": "PASS",
                                                    "citations": [
                                                        {
                                                            "source_id": "doc-refund",
                                                            "byte_start": q_start,
                                                            "byte_end": q_end,
                                                            "quote": quote,
                                                        }
                                                    ],
                                                }
                                            ],
                                            "rationale": "Exact match.",
                                        }
                                    )
                                },
                            ]
                        },
                    }
                ],
            },
        )

    prod_judge = ProtectedJudgeEvaluator(
        p_judge_cfg,
        api_key="test-key",
        allow_external_llm=True,
        transport=httpx.MockTransport(_mock_gemini),
    )

    with Session(app.state.engine, expire_on_commit=False) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        prepared = prepare_execution_inputs(
            db, ctx, run["id"], ver["id"], execution_mode="PLATFORM_ATTESTED", allow_pre_dispatch=True
        )
        issued = persist_issued_execution(
            db, ctx, prepared, execution_mode="PLATFORM_ATTESTED", verifier_key_id=signer.key_id, allow_pre_dispatch=True
        )
        db.commit()

        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        expected_cases = {
            case_row.case_key: {
                "case_key": case_row.case_key,
                "category": case_row.category,
                "tags_json": case_row.tags_json,
                "is_critical": case_row.is_critical,
                "input_json": case_row.input_json,
                "expected_output_json": case_row.expected_output_json,
                "expected_tools_json": case_row.expected_tools_json,
                "expected_contexts_json": case_row.expected_contexts_json,
            }
        }
        obs_list = [
            {
                "case_key": case_row.case_key,
                "trial_index": 1,
                "input_hash": manifest_digest(case_row.input_json),
                "request_sha256": "1" * 64,
                "response_sha256": "2" * 64,
                "observed_latency_ms": "85.000000",
                "status_code": 200,
                "actual_output": {"answer": "HIDDEN_EXPECTED_ANSWER_999"},
                "actual_tools": None,
                "retrieved_contexts": ["doc-refund"],
                "error": None,
            }
        ]
        obs_json = tuple(
            json.dumps(item, sort_keys=True, separators=(",", ":")) for item in obs_list
        )
        in_sha = compute_projected_inputs_sha256(list(expected_cases.values()))
        hmac_key = b"verifier-hmac-secret"
        binding = _bundle_binding_digest(
            execution_id=issued.execution.id,
            challenge_sha256=sha256_str(issued.challenge),
            commit_sha=run["commit_sha"],
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            dataset_input_sha256=in_sha,
            observations_json=obs_json,
            tools_independently_observed=True,
            contexts_independently_observed=True,
            sut_artifact_sha256=sut_sha,
            hmac_key=hmac_key,
        )
        bundle = ObservedBundle(
            execution_id=issued.execution.id,
            challenge_sha256=sha256_str(issued.challenge),
            commit_sha=run["commit_sha"],
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            dataset_input_sha256=in_sha,
            observations_json=obs_json,
            bundle_binding_sha256=binding,
            tools_independently_observed=True,
            contexts_independently_observed=True,
            sut_artifact_sha256=sut_sha,
        )
        verifier = ProtectedVerifier(signer=signer, hmac_key=hmac_key)
        raw_signed = verifier.build_signed_report(
            bundle=bundle,
            expected_cases=expected_cases,
            execution_id=issued.execution.id,
            challenge=issued.challenge,
            pipeline_run_id=run["id"],
            dataset_version_id=ver["id"],
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            commit_sha=run["commit_sha"],
            model_config_json=p_judge_cfg.build_model_config_json(),
            sut_artifact_sha256=sut_sha,
            judge_config=judge_cfg,
            judge_evaluator=prod_judge,
            call_records=[
                {
                    "call_role": "TARGET",
                    "case_key": case_row.case_key,
                    "trial_index": 1,
                    "sequence_no": 0,
                    "model_name": "sut-v1",
                    "status": "OK",
                    "latency_ms": "85.000000",
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "cost_usd": "0.000500",
                }
            ],
        )
        assert captured_requests and captured_requests[0]["generationConfig"]["temperature"] == 0
        assert captured_requests[0]["generationConfig"]["seed"] == 42

        # F24: Instrument ArtifactStore.put to assert NO open DB transaction during external I/O!
        tx_states_during_put: list[bool] = []
        real_store = app.state.artifacts

        class _CheckingStore:
            def put(self, c, data_stream, sha):
                tx_states_during_put.append(db.in_transaction())
                return real_store.put(c, data_stream, sha)

        row = import_attested_report(
            db,
            ctx,
            issued.execution.id,
            raw_signed,
            redactor_for(app.state, ctx),
            verifier_keys=ring,
            artifact_store=_CheckingStore(),
        )
        db.commit()
        assert tx_states_during_put == [False]  # F24 proven!
        assert row.sut_artifact_sha256 == sut_sha
        assert row.judge_fingerprint_sha256 == expected_fp
        assert row.prompt_tokens == 43  # 10 TARGET + 33 JUDGE
        assert row.completion_tokens == 22  # 5 TARGET + 17 JUDGE
        assert str(row.estimated_cost_usd) == "0.002000"
        assert row.citation_summary_json["all_passed"] is True

        # F22: Observation artifact filename MUST be opaque hash (never interpolate case_key)
        cr = db.scalar(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == row.id))
        art = db.get(Artifact, cr.raw_evidence_artifact_id)
        assert art is not None and "secret-canary-case" not in art.name
        assert art.name.startswith("eval-evidence-")

        # F30: Derived FAIL (with worker-reported PASS) appears in GET /eval-runs/{id}/cases?status=FAIL!
        cr.status = "PASS"
        cr.derived_status = "FAIL"
        db.commit()
        fail_filter = client.get(
            f"/api/v1/eval-runs/{row.id}/cases?status=FAIL", headers=headers
        ).json()
        assert fail_filter["total"] == 1
        assert fail_filter["items"][0]["case_key"] == "secret-canary-case"
        cr.derived_status = "PASS"
        db.commit()

        # F15: evidence_digest changes when evidence_manifest_sha256 changes; plan_evaluation bypasses incomplete identity
        d1 = evidence_digest(row, [cr])
        row.evidence_manifest_sha256 = "f" * 64
        d2 = evidence_digest(row, [cr])
        assert d1 != d2
        attested_cfg = {
            "stages": [
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": ver["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                        "allow_cache": True,
                    },
                }
            ]
        }
        plan_bypass = plan_evaluation(db, ctx, project["id"], run["commit_sha"], attested_cfg, [])
        assert plan_bypass["cache_decision"] == "BYPASS"

        # F16: Malformed Judge v2 evidence settles permanently to ERROR on scheduled import (no crash!)
        malformed = {
            "schema_version": 1,
            "run": {
                "pipeline_run_id": run["id"],
                "dataset_version_id": ver["id"],
                "commit_sha": run["commit_sha"],
                "prompt_version": None,
                "evaluator_type": "malformed-test",
                "evaluator_version": "1",
                "eval_config_hash": "e" * 64,
                "model_config_json": {},
                "env_fingerprint_json": {},
                "trial_index": 1,
                "total_trials": 1,
                "metrics_json": {},
                "p50_latency_ms": None,
                "p95_latency_ms": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "estimated_cost_usd": None,
                "status": "COMPLETED",
                "failure_reason": None,
            },
            "cases": [
                {
                    "case_key": case_row.case_key,
                    "input_hash": manifest_digest(case_row.input_json),
                    "status": "PASS",
                    "actual_output_artifact_id": None,
                    "metric_scores_json": {"ExactMatch": "1"},
                    "actual_tools_json": None,
                    "latency_ms": None,
                    "tokens": None,
                    "cost_usd": None,
                    "failure_reason": None,
                    "evidence_json": {
                        "aof_authorized_sources": {},
                        "aof_judge_v2": {"verdict": "PASS", "claims": [None]},
                    },
                }
            ],
        }
        err_row = import_report(
            db,
            ctx,
            json.dumps(malformed).encode("utf-8"),
            EvalBinding(run["id"], ver["id"], 1),
            redactor_for(app.state, ctx),
            scheduled=True,
            stage={"dataset_version_id": ver["id"], "total_trials": 1},
        )
        assert err_row.status == "ERROR"
        assert err_row.failure_reason == "EVALUATOR_FAILURE"
        db.commit()

    # F18 & F19: Dual-mode replay uses historical source Baseline (not mutated current Baseline)
    # and CURRENT_POLICY_VERIFICATION records NOT_EXECUTED (never fake PASS)!
    p0 = client.get(f"/api/v1/projects/{project['id']}/quality-gate-policy", headers=headers).json()
    delta_pol = client.put(
        f"/api/v1/projects/{project['id']}/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": p0["revision"],
            "enabled": True,
            "block_warning": False,
            "rules": [
                {"id": "em-delta", "source": "BASELINE_DELTA", "metric": "ExactMatch", "comparison": "GE", "threshold": "0", "severity": "BLOCK"}
            ],
        },
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        from app.models import DiagnosticReport

        # Seed historical baseline (ExactMatch=1.0) vs mutated current baseline (ExactMatch=0.0)
        base_run_orig = PipelineRun(
            workspace_id=wid, project_id=project["id"], blueprint_id=bp["id"], policy_id=delta_pol["id"],
            client_run_token=new_id(), commit_sha="1" * 40, branch="main", parameters_json={},
            eval_plan_json={}, status="SUCCEEDED", trigger_type="MANUAL",
        )
        db.add(base_run_orig)
        db.flush()
        orig_base = EvalRun(
            workspace_id=wid, project_id=project["id"], pipeline_run_id=base_run_orig.id,
            commit_sha="1" * 40, dataset_version_id=ver["id"], evaluator_type="det", evaluator_version="1",
            eval_config_hash="a" * 64, trial_index=1, total_trials=1,
            metrics_json={"ExactMatch": "1.000000"}, status="COMPLETED",
            report_sha256="9" * 64,
            origin="PLATFORM_RUNNER", trust_level="ATTESTED", integrity_status="VERIFIED", wire_version=2,
        )
        mutated_base = EvalRun(
            workspace_id=wid, project_id=project["id"], pipeline_run_id=base_run_orig.id,
            commit_sha="1" * 40, dataset_version_id=ver["id"], evaluator_type="det", evaluator_version="2",
            eval_config_hash="b" * 64, trial_index=1, total_trials=1,
            metrics_json={"ExactMatch": "0.000000"}, status="COMPLETED",
            report_sha256="8" * 64,
            origin="PLATFORM_RUNNER", trust_level="ATTESTED", integrity_status="VERIFIED", wire_version=2,
        )
        db.add_all([orig_base, mutated_base])
        db.flush()
        base_case = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        db.add(
            EvalCaseResult(
                workspace_id=wid, eval_run_id=orig_base.id, case_id=base_case.id,
                input_hash=manifest_digest(base_case.input_json), status="PASS", derived_status="PASS",
                metric_scores_json={"ExactMatch": "1.000000"}, review_status="UNREVIEWED",
            )
        )
        db.flush()
        src_run_row = PipelineRun(
            workspace_id=wid, project_id=project["id"], blueprint_id=bp["id"], policy_id=delta_pol["id"],
            baseline_eval_run_id=orig_base.id, client_run_token=new_id(), commit_sha="2" * 40,
            branch="main", parameters_json={}, eval_plan_json={}, status="GATE_BLOCKED", trigger_type="MANUAL",
        )
        db.add(src_run_row)
        db.flush()
        diag = DiagnosticReport(
            workspace_id=wid, pipeline_run_id=src_run_row.id,
            facts_json={}, hypotheses_json=[], recommended_fixes_json=[], suggested_cases_json=[],
        )
        db.add(diag)
        db.flush()
        prop_id = new_id()
        ver_run = PipelineRun(
            workspace_id=wid, project_id=project["id"], blueprint_id=bp["id"], policy_id=delta_pol["id"],
            baseline_eval_run_id=mutated_base.id, client_run_token=new_id(), commit_sha="3" * 40,
            branch=f"aof-remediation/{prop_id[:8]}", parameters_json={},
            eval_plan_json={
                "remediation_proposal_id": prop_id,
                "source_baseline_eval_run_id": orig_base.id,
                "allow_cache": False,
            },
            status="SUCCEEDED", trigger_type="REMEDIATION",
            test_summary_json={"passed": 1, "failed": 0, "skipped": 0, "errors": 0, "duration_ms": "1"},
        )
        db.add(ver_run)
        db.flush()
        cand_eval = EvalRun(
            workspace_id=wid, project_id=project["id"], pipeline_run_id=ver_run.id,
            commit_sha="3" * 40, dataset_version_id=ver["id"], evaluator_type="det", evaluator_version="1",
            eval_config_hash="a" * 64, trial_index=1, total_trials=1,
            metrics_json={"ExactMatch": "0.000000"}, status="COMPLETED",
            origin="PLATFORM_RUNNER", trust_level="ATTESTED", integrity_status="VERIFIED", wire_version=2,
        )
        db.add(cand_eval)
        db.flush()
        db.add(
            QualityGateDecision(
                workspace_id=wid, pipeline_run_id=ver_run.id, policy_id=delta_pol["id"],
                eval_run_id=cand_eval.id, baseline_eval_run_id=mutated_base.id,
                verdict="PASS", comparability="DIRECT", rule_results_json=[],
            )
        )
        prop = RemediationProposal(
            id=prop_id, workspace_id=wid, project_id=project["id"], source_run_id=src_run_row.id,
            diagnostic_report_id=diag.id, requested_by=_admin_id(client, headers), status="VERIFYING",
            routing_tier="FAST", model_profile_id="fast", model_config_sha256="0" * 64,
            target_branch="main", proposal_branch=f"aof-remediation/{prop_id[:8]}",
            base_commit_sha="2" * 40, source_paths_json=["app/main.py"], patch_unified_diff="diff",
            patch_sha256="1" * 64, touched_files_json=["app/main.py"], candidate_commit_sha="3" * 40,
            verification_run_id=ver_run.id, verification_mode="DUAL_MODE", replay_policy_id=delta_pol["id"],
        )
        db.add(prop)
        db.flush()
        # F18: Against historical orig_base (1.0), candidate (0.0) has delta -1.0 -> FAIL!
        st_dual, code_dual = remediation_outcome(db, ctx, prop, ver_run)
        assert st_dual == "VERIFIED_BLOCKED" and code_dual == "REGRESSION_REPLAY_FAIL"
        assert prop.replay_summary_json["regression_replay"]["baseline_eval_run_id"] == orig_base.id

        # F19: CURRENT_POLICY_VERIFICATION must report NOT_EXECUTED (never fabricated PASS)!
        prop.verification_mode = "CURRENT_POLICY_VERIFICATION"
        st_cur, _ = remediation_outcome(db, ctx, prop, ver_run)
        assert st_cur == "VERIFIED_PASS"
        assert prop.replay_summary_json["regression_replay"]["verdict"] == "NOT_EXECUTED"
        assert prop.replay_summary_json["regression_replay"]["executed"] is False


# ---------------------------------------------------------------------------
# 7. Four-Package Minimal Closure Hardening Regressions (RC-1 .. RC-4)
# ---------------------------------------------------------------------------


def test_closure_pkg1_calibration_coverage_six_tuple_and_cache_authority(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id
    repo_url = _init_local_repo(app, tmp_path / "pkg1-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "pkg1-closure",
            "name": "Pkg1 Closure",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "pkg1-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()

    # 1. Production calibration rejects unbound (case_result_id=None) JUDGE calls even when count >= cases
    specs = [
        {
            "case_key": f"u-case-{i}",
            "group_id": f"u-fam-{i}",
            "is_critical": True,
            "human": "FAIL",
            "raw_judge": "FAIL",
            "hybrid_judge": "FAIL",
        }
        for i in range(60)
    ]
    ver, src_id, fp, adjs = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-unbound",
        sample_specs=specs,
        judge_model="judge-pkg1",
        resolved_model_revision="judge-pkg1-r1",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    with Session(app.state.engine) as db:
        for rec in db.scalars(select(EvalCallRecord).where(EvalCallRecord.eval_run_id == src_id)):
            rec.case_result_id = None
        db.commit()
    res_unbound = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-pkg1",
            "resolved_model_revision": "judge-pkg1-r1",
            "scoring_prompt_sha256": "1" * 64,
            "rubric_sha256": "2" * 64,
            "sampling_decoding_params_sha256": "3" * 64,
            "calibration_dataset_version_id": ver["id"],
            "source_eval_run_id": src_id,
            "adjudications": adjs,
        },
    )
    assert res_unbound.status_code == 409

    # 2. Only 1/60 cases supplying citations on ungrounded dataset -> INSUFFICIENT_EVIDENCE (not QUALIFIED)
    sparse_specs = [
        {
            "case_key": f"sp-case-{i}",
            "group_id": f"sp-fam-{i}",
            "is_critical": True,
            "human": "FAIL",
            "raw_judge": "FAIL",
            "hybrid_judge": "FAIL",
            "expected_contexts_json": None,
            "cit_ex": True if i == 0 else None,
            "cit_int": True if i == 0 else None,
            "cit_sup": True if i == 0 else None,
        }
        for i in range(60)
    ]
    ver_sp, src_sp, _, adjs_sp = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-sparse-cit",
        sample_specs=sparse_specs,
        judge_model="judge-pkg1",
        resolved_model_revision="judge-pkg1-r1",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    res_sp = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-pkg1",
            "resolved_model_revision": "judge-pkg1-r1",
            "scoring_prompt_sha256": "1" * 64,
            "rubric_sha256": "2" * 64,
            "sampling_decoding_params_sha256": "3" * 64,
            "calibration_dataset_version_id": ver_sp["id"],
            "source_eval_run_id": src_sp,
            "preset_overrides": {"max_critical_fpr_ci95_upper": "0.050000"},
            "adjudications": adjs_sp,
        },
    )
    assert res_sp.status_code == 201
    assert res_sp.json()["status"] == "INSUFFICIENT_EVIDENCE"

    # 3. Unverified citation support (support_passed=None) yields INSUFFICIENT_EVIDENCE (never QUALIFIED)
    unv_specs = [
        {
            "case_key": f"unv-case-{i}",
            "group_id": f"unv-fam-{i}",
            "is_critical": True,
            "human": "FAIL",
            "raw_judge": "FAIL",
            "hybrid_judge": "FAIL",
            "cit_sup": None,
        }
        for i in range(60)
    ]
    ver_u, src_u, _, adjs_u = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-unv-cit",
        sample_specs=unv_specs,
        judge_model="judge-pkg1",
        resolved_model_revision="judge-pkg1-r1",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    res_u = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-pkg1",
            "resolved_model_revision": "judge-pkg1-r1",
            "scoring_prompt_sha256": "1" * 64,
            "rubric_sha256": "2" * 64,
            "sampling_decoding_params_sha256": "3" * 64,
            "calibration_dataset_version_id": ver_u["id"],
            "source_eval_run_id": src_u,
            "preset_overrides": {"max_critical_fpr_ci95_upper": "0.050000"},
            "adjudications": adjs_u,
        },
    )
    assert res_u.status_code == 201
    assert res_u.json()["status"] == "INSUFFICIENT_EVIDENCE"

    # 4. runs.py:aggregate rejects mismatched aof_judge_config vs judge_fingerprint_sha256
    with pytest.raises(ValueError, match="judge_fingerprint_sha256 mismatches aof_judge_config"):
        aggregate_eval(
            {
                "total_trials": 1,
                "metrics_json": {},
                "env_fingerprint_json": {
                    "judge_fingerprint_sha256": "f" * 64,
                    "aof_judge_config": {
                        "judge_model": "m",
                        "resolved_model_revision": "r1",
                        "scoring_prompt_sha256": "1" * 64,
                        "rubric_sha256": "2" * 64,
                        "sampling_decoding_params_sha256": "3" * 64,
                        "calibration_dataset_version_id": ver["id"],
                    },
                },
            },
            [],
            {},
            SimpleNamespace(critical_case_count=0),
            strict_protected=True,
        )

    # 5. Strict protected assertion coverage rejects Faithfulness without judge_assessment_status
    member_out = SimpleNamespace(
        expected_output_json={"text": "ok"}, expected_tools_json=None, expected_contexts_json=None
    )
    derived_no_j, reasons_no_j = derive_case_status(
        reported_status="PASS",
        metric_scores={"Faithfulness": "1.000000"},
        judge_assessment_status=None,
        member=member_out,
        strict_protected=True,
    )
    assert derived_no_j == "ERROR" and "MISSING_REQUIRED_ASSERTION_EVIDENCE" in reasons_no_j

    # 6. Bidirectional multi-trial Judge contradiction rejected by eval adapter
    with pytest.raises(ValueError, match="Contradictory top-level and trial Judge assessment"):
        validate_eval_samples(
            {
                "status": "PASS",
                "metric_scores_json": {"AnswerRelevancy": Decimal("1")},
                "evidence_json": {
                    "aof_judge_v2": {"verdict": "PASS", "confidence": "0.9"},
                    "aof_trials": [
                        {
                            "trial_index": 1,
                            "status": "PASS",
                            "metric_scores_json": {"AnswerRelevancy": "1"},
                            "failure_reason": None,
                            "judge_v2": {"verdict": "PASS", "confidence": "0.9"},
                        },
                        {
                            "trial_index": 2,
                            "status": "PASS",
                            "metric_scores_json": {"AnswerRelevancy": "1"},
                            "failure_reason": None,
                            "judge_v2": {"verdict": "FAIL", "confidence": "0.9"},
                        },
                    ],
                },
            },
            2,
            require_confidence=True,
        )

    # 7. Blueprint generator accepts valid 64-hex sut_artifact_sha256 & judge_fingerprint_sha256 and rejects invalid
    valid_stages = (
        {"key": "checkout", "enabled": True, "parameters": {}},
        {
            "key": "eval",
            "enabled": True,
            "parameters": {
                "dataset_version_id": ver["id"],
                "sut_artifact_sha256": "a" * 64,
                "judge_fingerprint_sha256": "b" * 64,
            },
        },
    )
    assert "eval" in validate_blueprint_stages(valid_stages, existing=False)
    bad_stages = (
        {"key": "checkout", "enabled": True, "parameters": {}},
        {
            "key": "eval",
            "enabled": True,
            "parameters": {"dataset_version_id": ver["id"], "sut_artifact_sha256": "not-hex"},
        },
    )
    with pytest.raises(ServiceError) as bad_exc:
        validate_blueprint_stages(bad_stages, existing=False)
    assert bad_exc.value.code == "VALIDATION_ERROR"

    # 8. authority.validate_baseline_eligibility includes source_calls in evidence_digest
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        proj_row = db.get(Project, project["id"])
        src_row = db.get(EvalRun, src_sp)
        src_cases = list(db.scalars(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == src_sp)))
        src_calls = list(db.scalars(select(EvalCallRecord).where(EvalCallRecord.eval_run_id == src_sp)))
        src_row.report_sha256 = "d" * 64
        src_row.cache_key_sha256 = "e" * 64
        src_row.verified_evidence_sha256 = evidence_digest(src_row, src_cases, src_calls)
        db.flush()
        src_pr = db.get(PipelineRun, src_row.pipeline_run_id)
        clone_pr = PipelineRun(
            workspace_id=wid,
            project_id=project["id"],
            blueprint_id=src_pr.blueprint_id,
            policy_id=src_pr.policy_id,
            client_run_token=new_id(),
            commit_sha=src_pr.commit_sha,
            branch="main",
            parameters_json={},
            eval_plan_json={"cache_source_evidence_sha256": src_row.verified_evidence_sha256},
            status="SUCCEEDED",
            trigger_type="MANUAL",
        )
        db.add(clone_pr)
        db.flush()
        clone_eval = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=clone_pr.id,
            commit_sha=src_row.commit_sha,
            dataset_version_id=src_row.dataset_version_id,
            prompt_version=src_row.prompt_version,
            evaluator_type=src_row.evaluator_type,
            evaluator_version=src_row.evaluator_version,
            eval_config_hash=src_row.eval_config_hash,
            model_config_json=src_row.model_config_json,
            env_fingerprint_json=src_row.env_fingerprint_json,
            trial_index=src_row.trial_index,
            total_trials=src_row.total_trials,
            metrics_json=src_row.metrics_json,
            trial_stats_json=src_row.trial_stats_json,
            status=src_row.status,
            failure_reason=src_row.failure_reason,
            metric_registry_version=src_row.metric_registry_version,
            sut_artifact_sha256=src_row.sut_artifact_sha256,
            judge_fingerprint_sha256=src_row.judge_fingerprint_sha256,
            raw_llm_metrics_json=src_row.raw_llm_metrics_json,
            citation_summary_json=src_row.citation_summary_json,
            cache_source_eval_run_id=src_row.id,
            origin="CACHE",
            trust_level=src_row.trust_level,
            integrity_status="VERIFIED",
            wire_version=2,
        )
        db.add(clone_eval)
        db.flush()
        db.add_all(
            [
                EvalCaseResult(
                    workspace_id=wid,
                    eval_run_id=clone_eval.id,
                    case_id=c.case_id,
                    input_hash=c.input_hash,
                    status=c.status,
                    derived_status=c.derived_status,
                    metric_scores_json=c.metric_scores_json,
                    actual_tools_json=c.actual_tools_json,
                    failure_reason=c.failure_reason,
                    evidence_json=c.evidence_json,
                    trial_stats_json=c.trial_stats_json,
                    citation_verification_json=c.citation_verification_json,
                    judge_assessment_status=c.judge_assessment_status,
                    review_status="UNREVIEWED",
                )
                for c in src_cases
            ]
        )
        db.flush()
        # With matching source_calls, Baseline validation MUST succeed!
        validate_baseline_eligibility(db, ctx, proj_row, clone_eval.id)
        # Tampering a source call record MUST invalidate cached Baseline eligibility!
        src_calls[0].prompt_tokens = 9999
        db.flush()
        with pytest.raises(ServiceError) as tamper_exc:
            validate_baseline_eligibility(db, ctx, proj_row, clone_eval.id)
        assert tamper_exc.value.code == "BASELINE_INELIGIBLE"


def test_closure_pkg2_citation_three_state_and_authorized_source_binding():
    # 6-point generalization contrast for honest 3-state citation verification:
    # (1) Verbatim match (punctuation/case normalized) -> SUPPORTED (True)
    # (2) Valid English & Chinese paraphrases -> UNVERIFIED (None) -> derived_status UNKNOWN (never hard FAIL!)
    # (3) Contradictory entity/unit/scope/negation/and-or/hyphenated substitutions -> UNVERIFIED (all_passed=False)
    # (4) Structured factual contradiction / independent verifier False -> CONTRADICTED (False) -> FAIL
    def _run(quote: str, claim: str, **extra):
        qb = quote.encode("utf-8")
        return verify_citation_triplet(
            claims=[
                {
                    "claim_id": "c1",
                    "statement": claim,
                    **extra,
                    "citations": [{"source_id": "s1", "byte_start": 0, "byte_end": len(qb), "quote": quote}],
                }
            ],
            authorized_sources={"s1": quote},
        )

    assert _run("Refunds are allowed within 14 days", "refunds are   allowed within 14 days")["support_passed"] is True
    for q, para in (
        ("Customers are allowed to ask for a full refund within 14 days of delivery.", "Buyers can request a refund within 14 days."),
        ("购买后7天以内允许用户提交退款申请", "7天内可申请退款"),
    ):
        rep = _run(q, para)
        assert rep["support_passed"] is None and rep["support_status"] == "UNVERIFIED"
        derived, reasons = derive_case_status(
            reported_status="PASS",
            metric_scores={"ExactMatch": "1"},
            judge_assessment_status="PASS",
            citation_verification=rep,
        )
        assert derived == "UNKNOWN" and "CITATION_SUPPORT_UNVERIFIED" in reasons

    # Independent verifier confirms paraphrase -> SUPPORTED -> PASS
    qb = "购买后7天以内允许用户提交退款申请".encode("utf-8")
    verified_zh = verify_citation_triplet(
        claims=[
            {
                "claim_id": "c-zh",
                "statement": "7天内可申请退款",
                "citations": [{"source_id": "s1", "byte_start": 0, "byte_end": len(qb), "quote": "购买后7天以内允许用户提交退款申请"}],
            }
        ],
        authorized_sources={"s1": "购买后7天以内允许用户提交退款申请"},
        entailment_checker=lambda _c, _q: (True, "VERIFIED_BY_NLI"),
    )
    assert verified_zh["all_passed"] is True

    # P2R-04: ID-only expected_contexts_json NEVER accepts forged self-reported source body text;
    # exact substring of ID ("doc") is also rejected!
    forged_member = SimpleNamespace(
        case_key="c-forge",
        is_critical=True,
        expected_output_json={"text": "ok"},
        expected_tools_json=None,
        expected_contexts_json=["doc-warranty"],
        input_json={"q": "warranty?"},
    )
    forged_body = "Warranty covers 24 months."
    d_forge = {"total_trials": 1, "metrics_json": {"ExactMatch": "1"}, "env_fingerprint_json": {}}
    r_forge = [
        {
            "case_key": "c-forge",
            "status": "PASS",
            "metric_scores_json": {"ExactMatch": "1", "SourceAttributionAccuracy": "1"},
            "evidence_json": {
                "aof_authorized_sources": {"doc-warranty": forged_body},
                "aof_judge_v2": {
                    "verdict": "PASS",
                    "confidence": "0.95",
                    "claims": [
                        {
                            "claim_id": "w1",
                            "statement": forged_body,
                            "citations": [
                                {"source_id": "doc-warranty", "byte_start": 0, "byte_end": len(forged_body), "quote": forged_body}
                            ],
                        }
                    ],
                },
            },
        }
    ]
    aggregate_eval(d_forge, r_forge, {"c-forge": forged_member}, SimpleNamespace(critical_case_count=1), strict_protected=True)
    assert r_forge[0]["citation_verification_json"]["existence_passed"] is False
    assert r_forge[0]["derived_status"] == "FAIL"


def test_closure_pkg3_review_invalid_confidence_atomic_timeout_redaction_and_patch_guard(authenticated, tmp_path):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    # 1. P2R-10: Missing, non-finite, or out-of-range Judge confidence triggers LOW_CONFIDENCE
    for bad_conf in (None, "NaN", "-0.10", "1.50", True):
        fake_res = SimpleNamespace(
            derived_status="PASS",
            judge_assessment_status="PASS",
            evidence_json={"aof_judge_v2": {"verdict": "PASS", "confidence": bad_conf}},
        )
        reasons = gate_reviews._case_trigger_reasons(fake_res, Decimal("0.750000"))
        assert "LOW_CONFIDENCE" in reasons

    # 2. P2R-18: Acronym-prefixed Judge/Evaluator filenames are rejected while benign acronyms pass
    for blocked in ("app/LLMJudge.py", "src/LLMEvaluator.py", "app/RAGCalibration.py"):
        with pytest.raises(ServiceError) as exc:
            validate_source_path(blocked)
        assert exc.value.code == "VALIDATION_ERROR"
    assert validate_source_path("app/HTTPClient.py") == "app/HTTPClient.py"

    # 3. P2R-12 & P2R-13: Secret redaction in pending_cases_json (write + read) & atomic in-tx timeout rollback
    secret_val = "sk-ReviewCaseKeyCanary777666"
    cred_res = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "review-secret", "kind": "api_key", "secret": secret_val},
    )
    assert cred_res.status_code == 201
    repo_url = _init_local_repo(app, tmp_path / "pkg3-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "pkg3-review",
            "name": "Pkg3 Review",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={"project_id": project["id"], "name": "pkg3-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": f"case-with-{secret_val}",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": False,
                    "input_json": {"q": "hi"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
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
            "rules": [{"id": "f1", "source": "EVAL", "metric": "Faithfulness", "comparison": "GE", "threshold": "0.8", "severity": "BLOCK"}],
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
    run = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "pkg3-run"},
        json={"blueprint_id": bp["id"]},
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr = db.get(PipelineRun, run["id"])
        pr.status = "GATE_EVALUATING"
        pol_row = db.get(QualityGatePolicy, pol["id"])
        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        er = EvalRun(
            workspace_id=wid,
            project_id=project["id"],
            pipeline_run_id=pr.id,
            commit_sha=pr.commit_sha,
            dataset_version_id=ver["id"],
            evaluator_type="judge",
            evaluator_version="2",
            eval_config_hash="a" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.950000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            wire_version=2,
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
                derived_status="PASS",
                judge_assessment_status="PASS",
                metric_scores_json={"Faithfulness": "0.950000"},
                evidence_json={"aof_judge_v2": {"verdict": "PASS", "confidence": None}},
                review_status="UNREVIEWED",
            )
        )
        db.flush()
        red = StreamingRedactor([secret_val])
        trig, pending = gate_reviews.evaluate_review_triggers(db, ctx, policy=pol_row, eval_run=er, redactor=red)
        assert "LOW_CONFIDENCE" in trig
        assert secret_val not in pending[0]["case_key"]
        rev = gate_reviews.ensure_pending_review(
            db, ctx, run=pr, policy=pol_row, eval_run=er, trigger_reasons=trig, pending_cases=pending, redactor=red
        )
        # Also simulate legacy unredacted persisted row to verify API read-path defense-in-depth
        rev.pending_cases_json = [{"case_key": f"legacy-{secret_val}", "reasons": ["LOW_CONFIDENCE"]}]
        rev.due_at = utcnow() + timedelta(seconds=30)
        db.commit()

    get_one = client.get(f"/api/v1/runs/{run['id']}/gate-review", headers=headers)
    assert get_one.status_code == 200 and secret_val not in get_one.text
    get_list = client.get(f"/api/v1/projects/{project['id']}/gate-reviews", headers=headers)
    assert get_list.status_code == 200 and secret_val not in get_list.text

    # Simulate deadline expiring BETWEEN pre-check and accept() callback (P2R-12)
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        rev_row = db.scalar(select(GateHumanReview).where(GateHumanReview.pipeline_run_id == run["id"]))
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
                    run["id"],
                    decision_action="APPROVE",
                    note="too late",
                    expected_version=rev_row.version_no,
                    idempotency_key="atomic-timeout-key",
                    view_fn=lambda r, d, s: {"status": r.status},
                )
            assert to_exc.value.code == "HUMAN_REVIEW_TIMEOUT"
        finally:
            gate_reviews.utcnow = orig_utcnow
        # Verify ZERO provisional response_status=0 idempotency row was committed!
        idem = db.scalar(
            select(IdempotencyRecord).where(IdempotencyRecord.idempotency_key == "atomic-timeout-key")
        )
        assert idem is None
        db.expire_all()
        settled = db.scalar(select(GateHumanReview).where(GateHumanReview.pipeline_run_id == run["id"]))
        assert settled.status == "TIMED_OUT"
        settled_run = db.scalar(select(PipelineRun).where(PipelineRun.id == run["id"]))
        assert settled_run.status == "GATE_BLOCKED"
        assert settled_run.finished_at is not None
        transition_audit = db.scalar(
            select(AuditEntry).where(
                AuditEntry.operation == "pipeline_run.transition",
                AuditEntry.resource_id == run["id"],
            )
        )
        assert transition_audit is not None
        assert transition_audit.details_json.get("cause") == "HUMAN_REVIEW_TIMEOUT"


def test_closure_pkg4_protected_bundle_sut_binding_and_production_judge_adapter():
    signer = LocalEd25519Signer.generate()
    hmac_key = b"pkg4-hmac-key"
    sut_sha = hashlib.sha256(b"sut-binary-v1").hexdigest()
    other_sut_sha = hashlib.sha256(b"sut-binary-v2").hexdigest()
    doc_text = "Maximum retention is 90 days."
    q_end = len(doc_text.encode("utf-8"))

    expected_cases = {
        "c1": {
            "case_key": "c1",
            "category": "rag",
            "tags_json": [],
            "is_critical": True,
            "input_json": {"q": "retention?", "authorized_sources": {"doc-ret": doc_text}},
            "expected_output_json": {"answer": "90 days"},
            "expected_tools_json": None,
            "expected_contexts_json": ["doc-ret"],
        }
    }
    projected = [
        {
            "case_key": "c1",
            "category": "rag",
            "tags_json": [],
            "is_critical": True,
            "input_json": expected_cases["c1"]["input_json"],
            "input_hash": manifest_digest(expected_cases["c1"]["input_json"]),
        }
    ]

    class _StubSUT:
        def invoke(self, _case):
            body = json.dumps({"actual_output": {"answer": "90 days"}}).encode("utf-8")
            return SUTRawResponse(200, body, {"actual_output": {"answer": "90 days"}})

    recorder = IndependentRecorder(
        _StubSUT(),
        hmac_key=hmac_key,
        context_observer=lambda _ck, _t: ["doc-ret"],
    )
    verifier = ProtectedVerifier(signer=signer, hmac_key=hmac_key)
    exec_id = new_id()
    run_id = new_id()
    ds_ver_id = new_id()
    auth_sha = "a" * 64
    commit_sha = "1" * 40
    challenge = "challenge-token-1234567890"

    # 1. P2R-07: Caller cannot inject unbound or conflicting sut_artifact_sha256 into build_signed_report
    unbound_bundle = recorder.run(
        projected,
        execution_id=exec_id,
        challenge=challenge,
        authoritative_config_sha256=auth_sha,
        commit_sha=commit_sha,
    )
    with pytest.raises(ValueError, match="sut_artifact_sha256 must be bound inside ObservedBundle"):
        verifier.build_signed_report(
            bundle=unbound_bundle,
            expected_cases=expected_cases,
            execution_id=exec_id,
            challenge=challenge,
            pipeline_run_id=run_id,
            dataset_version_id=ds_ver_id,
            authoritative_config_sha256=auth_sha,
            commit_sha=commit_sha,
            sut_artifact_sha256=sut_sha,
        )
    bound_bundle = recorder.run(
        projected,
        execution_id=exec_id,
        challenge=challenge,
        authoritative_config_sha256=auth_sha,
        commit_sha=commit_sha,
        sut_artifact_sha256=sut_sha,
    )
    with pytest.raises(ValueError, match="sut_artifact_sha256 mismatches ObservedBundle"):
        verifier.build_signed_report(
            bundle=bound_bundle,
            expected_cases=expected_cases,
            execution_id=exec_id,
            challenge=challenge,
            pipeline_run_id=run_id,
            dataset_version_id=ds_ver_id,
            authoritative_config_sha256=auth_sha,
            commit_sha=commit_sha,
            sut_artifact_sha256=other_sut_sha,
        )

    # 2. P2R-14: Judge-enabled verification rejects missing or deterministic model_config_json
    profile = {
        "id": "j-oai",
        "protocol": "openai_compatible",
        "endpoint": "https://api.example.test/v1",
        "model": "gpt-judge",
        "is_local": False,
        "input_cost_per_1m_usd": "10.000000",
        "output_cost_per_1m_usd": "20.000000",
    }
    j_cfg = ProtectedJudgeConfig(
        profile=profile,
        resolved_model_revision="gpt-judge-2026-01",
        scoring_prompt="Judge strictly.",
        rubric="Verify retention.",
        calibration_dataset_version_id=ds_ver_id,
        decoding_params={"temperature": 0, "top_p": 1, "seed": 7},
    )
    with pytest.raises(ValueError, match="requires explicit live model_config_json"):
        verifier.build_signed_report(
            bundle=bound_bundle,
            expected_cases=expected_cases,
            execution_id=exec_id,
            challenge=challenge,
            pipeline_run_id=run_id,
            dataset_version_id=ds_ver_id,
            authoritative_config_sha256=auth_sha,
            commit_sha=commit_sha,
            judge_config=j_cfg.judge_config_dict,
        )

    # 3. ProtectedJudgeEvaluator enforces allow_external_llm, decoding injection, & revision match
    seen_bodies: list[dict] = []

    def _mock_oai_ok(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "gpt-judge-2026-01",
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "PASS",
                                    "confidence": 0.96,
                                    "claims": [
                                        {
                                            "claim_id": "r1",
                                            "statement": doc_text,
                                            "verdict": "PASS",
                                            "citations": [
                                                {"source_id": "doc-ret", "byte_start": 0, "byte_end": q_end, "quote": doc_text}
                                            ],
                                        }
                                    ],
                                    "rationale": "Grounded.",
                                }
                            )
                        },
                    }
                ],
            },
        )

    # 3a. Revision drift MUST fail closed to ERROR
    def _mock_oai_drifted(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "gpt-judge-2026-99-drifted",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"verdict": "PASS", "confidence": 0.99, "claims": [], "rationale": "ok"}
                            )
                        },
                    }
                ],
            },
        )

    drifted_eval = ProtectedJudgeEvaluator(
        j_cfg, api_key="k", allow_external_llm=True, transport=httpx.MockTransport(_mock_oai_drifted)
    )
    drifted_res = drifted_eval(bound_bundle.observations[0], expected_cases["c1"], {})
    assert drifted_res["judge_v2"]["verdict"] == "ERROR"
    assert drifted_res["call_records"][0]["error_code"] == "MODEL_REVISION_MISMATCH"

    # 3b. allow_external_llm=False blocks external Judge call fail-closed
    egress_eval = ProtectedJudgeEvaluator(
        j_cfg, api_key="k", allow_external_llm=False, transport=httpx.MockTransport(_mock_oai_ok)
    )
    egress_res = egress_eval(bound_bundle.observations[0], expected_cases["c1"], {})
    assert egress_res["judge_v2"]["verdict"] == "ERROR"
    assert egress_res["call_records"][0]["error_code"] == "PermissionError"

    # 3c. Full end-to-end run_protected_judge_evaluation succeeds and injects decoding params
    ok_eval = ProtectedJudgeEvaluator(
        j_cfg, api_key="k", allow_external_llm=True, transport=httpx.MockTransport(_mock_oai_ok)
    )
    signed_bytes = run_protected_judge_evaluation(
        recorder=recorder,
        verifier=verifier,
        judge_evaluator=ok_eval,
        projected_cases=projected,
        expected_cases=expected_cases,
        execution_id=exec_id,
        challenge=challenge,
        pipeline_run_id=run_id,
        dataset_version_id=ds_ver_id,
        authoritative_config_sha256=auth_sha,
        sut_artifact_sha256=sut_sha,
        commit_sha=commit_sha,
    )
    parsed = json.loads(signed_bytes.decode("utf-8"))
    assert parsed["run"]["status"] == "COMPLETED"
    assert parsed["run"]["env_fingerprint_json"]["sut_artifact_sha256"] == sut_sha
    assert parsed["run"]["env_fingerprint_json"]["judge_fingerprint_sha256"] == j_cfg.fingerprint_sha256
    assert parsed["run"]["model_config_json"]["mode"] == "live"
    assert parsed["call_records"][0]["call_role"] == "JUDGE"
    assert parsed["call_records"][0]["resolved_model_revision"] == "gpt-judge-2026-01"
    assert parsed["call_records"][0]["cost_usd"] == "0.002000"
    assert seen_bodies and seen_bodies[0]["temperature"] == 0 and seen_bodies[0]["seed"] == 7


# ---------------------------------------------------------------------------
# 8. Targeted Re-Review 10-Item Surgical Contract Regressions
# ---------------------------------------------------------------------------


def test_rereview_p0_contracts_score_ownership_operators_provenance_reviews_and_pins(
    authenticated, tmp_path
):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id
    signer = LocalEd25519Signer.generate()
    ring = VerifierKeyRing()
    ring.register_pem(signer.public_key_pem)
    hmac_key = b"p0-surgical-hmac"
    sut_sha = hashlib.sha256(b"sut-p0").hexdigest()

    # P0-02: Comparison operators (<, >, !, .) are preserved during verbatim normalization
    for src_q, bad_stmt in (
        ("< 5", "> 5"),
        ("!= 5", "= 5"),
        ("= 5", "!= 5"),
        (".5 mg", "5 mg"),
    ):
        qb = src_q.encode("utf-8")
        rep_op = verify_citation_triplet(
            claims=[
                {
                    "claim_id": "op1",
                    "statement": bad_stmt,
                    "citations": [{"source_id": "s1", "byte_start": 0, "byte_end": len(qb), "quote": src_q}],
                }
            ],
            authorized_sources={"s1": src_q},
        )
        assert rep_op["support_passed"] is None
        assert rep_op["all_passed"] is False

    # P0-01: Judge cannot select or overwrite deterministic metrics (e.g. ExactMatch)
    judge_profile = {
        "id": "j-p0",
        "name": "Judge P0",
        "vendor": "openai",
        "protocol": "openai_compatible",
        "endpoint": "https://api.example.test/v1",
        "model": "gpt-judge",
        "is_local": False,
        "supports_json_mode": True,
        "input_cost_per_1m_usd": "10.000000",
        "output_cost_per_1m_usd": "20.000000",
    }
    with pytest.raises(ValueError, match="Judge-dependent metric"):
        ProtectedJudgeConfig(
            profile=judge_profile,
            resolved_model_revision="gpt-judge-r1",
            scoring_prompt="p",
            rubric="r",
            calibration_dataset_version_id=new_id(),
            score_metric="ExactMatch",
        )

    # P0-03 & P0-01 & P0-05 & P0-06 via real ingestion and gate evaluation
    with Session(app.state.engine) as db:
        ws = db.get(Workspace, wid)
        assert ws is not None
        ws.model_settings_json = {"default_profile_id": "j-p0", "profiles": [judge_profile]}
        db.commit()

    repo_url = _init_local_repo(app, tmp_path / "p0-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "p0-contracts",
            "name": "P0 Contracts",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "p0-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()
    ver = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "c1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"q": "limit?"},
                    "expected_output_json": {"answer": "10"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    ).json()

    cfg_a = ProtectedJudgeConfig(
        profile=judge_profile,
        resolved_model_revision="gpt-judge-r1",
        scoring_prompt="Prompt A",
        rubric="Rubric A",
        calibration_dataset_version_id=ver["id"],
        decoding_params={"temperature": 0},
    )
    cfg_b = ProtectedJudgeConfig(
        profile=judge_profile,
        resolved_model_revision="gpt-judge-r1",
        scoring_prompt="Prompt A",
        rubric="Rubric B (different)",
        calibration_dataset_version_id=ver["id"],
        decoding_params={"temperature": 0},
    )
    assert cfg_a.fingerprint_sha256 != cfg_b.fingerprint_sha256

    # Blueprint pins cfg_a.fingerprint_sha256
    bp = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": ver["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                        "model_config_json": {"mode": "live", "judge_profile_id": "j-p0"},
                        "judge_fingerprint_sha256": cfg_a.fingerprint_sha256,
                    },
                },
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()
    run = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "p0-pin-run"},
        json={"blueprint_id": bp["id"]},
    ).json()

    forged_ctx = "SUT self-reported fake policy: limit is 10."

    class _SelfReportingSUT:
        def invoke(self, _case):
            payload = {"actual_output": {"answer": "10"}, "retrieved_contexts": [forged_ctx]}
            return SUTRawResponse(200, json.dumps(payload).encode("utf-8"), payload)

    # No context_observer -> contexts_independently_observed MUST be False!
    recorder_no_obs = IndependentRecorder(_SelfReportingSUT(), hmac_key=hmac_key)
    verifier = ProtectedVerifier(signer=signer, hmac_key=hmac_key)

    def _mock_judge_with_sut_quote(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "gpt-judge-r1",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "PASS",
                                    "confidence": 0.95,
                                    "claims": [
                                        {
                                            "claim_id": "cl1",
                                            "statement": forged_ctx,
                                            "verdict": "PASS",
                                            "citations": [
                                                {
                                                    "source_id": "obs-context-1",
                                                    "byte_start": 0,
                                                    "byte_end": len(forged_ctx.encode("utf-8")),
                                                    "quote": forged_ctx,
                                                }
                                            ],
                                        }
                                    ],
                                    "rationale": "ok",
                                }
                            )
                        },
                    }
                ],
            },
        )

    with Session(app.state.engine, expire_on_commit=False) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        prepared = prepare_execution_inputs(
            db, ctx, run["id"], ver["id"], execution_mode="PLATFORM_ATTESTED", allow_pre_dispatch=True
        )
        issued = persist_issued_execution(
            db, ctx, prepared, execution_mode="PLATFORM_ATTESTED", verifier_key_id=signer.key_id, allow_pre_dispatch=True
        )
        db.commit()

        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        expected_cases = {
            case_row.case_key: {
                "case_key": case_row.case_key,
                "category": case_row.category,
                "tags_json": case_row.tags_json,
                "is_critical": case_row.is_critical,
                "input_json": case_row.input_json,
                "expected_output_json": case_row.expected_output_json,
                "expected_tools_json": case_row.expected_tools_json,
                "expected_contexts_json": case_row.expected_contexts_json,
            }
        }
        projected = [
            {
                "case_key": case_row.case_key,
                "category": case_row.category,
                "tags_json": case_row.tags_json,
                "is_critical": case_row.is_critical,
                "input_json": case_row.input_json,
                "input_hash": manifest_digest(case_row.input_json),
            }
        ]

        # P0-01: Custom Judge returning ExactMatch MUST be rejected by ProtectedVerifier
        bad_bundle = recorder_no_obs.run(
            projected,
            execution_id=issued.execution.id,
            challenge=issued.challenge,
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            commit_sha=run["commit_sha"],
            sut_artifact_sha256=sut_sha,
        )
        with pytest.raises(ValueError, match="cannot write or overwrite deterministic metric"):
            verifier.build_signed_report(
                bundle=bad_bundle,
                expected_cases=expected_cases,
                execution_id=issued.execution.id,
                challenge=issued.challenge,
                pipeline_run_id=run["id"],
                dataset_version_id=ver["id"],
                authoritative_config_sha256=issued.execution.authoritative_config_sha256,
                commit_sha=run["commit_sha"],
                model_config_json=cfg_a.build_model_config_json(),
                judge_config=cfg_a.judge_config_dict,
                judge_evaluator=lambda _o, _e, _d: {
                    "scores": {"ExactMatch": "1.000000"},
                    "judge_v2": {"verdict": "PASS", "confidence": "0.95", "claims": [], "rationale": "x"},
                },
            )

        # P0-05: Signed report using cfg_b MUST be rejected by blueprint pinned to cfg_a
        eval_b = ProtectedJudgeEvaluator(
            cfg_b, api_key="k", allow_external_llm=True, transport=httpx.MockTransport(_mock_judge_with_sut_quote)
        )
        raw_b = run_protected_judge_evaluation(
            recorder=recorder_no_obs,
            verifier=verifier,
            judge_evaluator=eval_b,
            projected_cases=projected,
            expected_cases=expected_cases,
            execution_id=issued.execution.id,
            challenge=issued.challenge,
            pipeline_run_id=run["id"],
            dataset_version_id=ver["id"],
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            sut_artifact_sha256=sut_sha,
            commit_sha=run["commit_sha"],
        )
        with pytest.raises(ServiceError) as pin_exc:
            import_attested_report(
                db, ctx, issued.execution.id, raw_b, redactor_for(app.state, ctx), verifier_keys=ring
            )
        assert pin_exc.value.status == 422

        # P0-03 & P0-06: Signed report using cfg_a is accepted, has distinct default eval_config_hash
        # from raw_b, AND SUT-reported context fails citation existence (never trusted)!
        eval_a = ProtectedJudgeEvaluator(
            cfg_a, api_key="k", allow_external_llm=True, transport=httpx.MockTransport(_mock_judge_with_sut_quote)
        )
        raw_a = run_protected_judge_evaluation(
            recorder=recorder_no_obs,
            verifier=verifier,
            judge_evaluator=eval_a,
            projected_cases=projected,
            expected_cases=expected_cases,
            execution_id=issued.execution.id,
            challenge=issued.challenge,
            pipeline_run_id=run["id"],
            dataset_version_id=ver["id"],
            authoritative_config_sha256=issued.execution.authoritative_config_sha256,
            sut_artifact_sha256=sut_sha,
            commit_sha=run["commit_sha"],
        )
        assert json.loads(raw_a)["run"]["eval_config_hash"] != json.loads(raw_b)["run"]["eval_config_hash"]
        ingested = import_attested_report(
            db, ctx, issued.execution.id, raw_a, redactor_for(app.state, ctx), verifier_keys=ring
        )
        db.flush()
        assert ingested.env_fingerprint_json["contexts_independently_observed"] is False
        assert ingested.citation_summary_json["CitationExistenceRate"] == "0.000000"
        assert ingested.citation_summary_json["all_passed"] is False
        cr_row = db.scalar(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == ingested.id))
        assert cr_row.derived_status == "FAIL"

        # P0-06: Even with identical eval_config_hash, different judge_fingerprint_sha256 -> LIMITED
        ev_a = Evidence("p", "h", "same-cfg", 1, {"Faithfulness": "1.0"}, "COMPLETED", None, 1, None, cfg_a.fingerprint_sha256)
        ev_b = Evidence("p", "h", "same-cfg", 1, {"Faithfulness": "1.0"}, "COMPLETED", None, 1, None, cfg_b.fingerprint_sha256)
        assert gate_comparability(ev_b, ev_a) == "LIMITED"
        pol_delta = SimpleNamespace(
            enabled=True,
            block_warning=False,
            rules_json=[
                {
                    "id": "d1",
                    "source": "BASELINE_DELTA",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "-0.05",
                    "severity": "BLOCK",
                }
            ],
        )
        out_delta = GateEngine.evaluate(pol_delta, None, ev_b, ev_a)
        assert out_delta.comparability == "LIMITED" and out_delta.verdict == "ERROR"

        # P0-04: Citation-only policy triggers human review when a case has unverified citation support,
        # while pure deterministic policy still returns zero triggers.
        cr_row.derived_status = "UNKNOWN"
        cr_row.citation_verification_json = {
            "total_citations": 1,
            "existence_passed": True,
            "integrity_passed": True,
            "support_passed": None,
            "all_passed": False,
        }
        db.flush()
        cit_only_pol = SimpleNamespace(
            enabled=True,
            risk_tier="STANDARD_PRODUCTION",
            calibration_preset_json=None,
            rules_json=[
                {
                    "id": "cit-sup",
                    "source": "EVAL",
                    "metric": "CitationSupportRate",
                    "comparison": "GE",
                    "threshold": "0.9",
                    "severity": "BLOCK",
                }
            ],
        )
        cit_reasons, cit_pending = gate_reviews.evaluate_review_triggers(
            db, ctx, policy=cit_only_pol, eval_run=ingested
        )
        assert cit_reasons == ["UNKNOWN_REQUIRED_OUTCOME"] and len(cit_pending) == 1
        det_only_pol = SimpleNamespace(
            enabled=True,
            risk_tier="STANDARD_PRODUCTION",
            calibration_preset_json=None,
            rules_json=[
                {
                    "id": "em",
                    "source": "EVAL",
                    "metric": "ExactMatch",
                    "comparison": "GE",
                    "threshold": "1.0",
                    "severity": "BLOCK",
                }
            ],
        )
        assert gate_reviews.evaluate_review_triggers(db, ctx, policy=det_only_pol, eval_run=ingested) == ([], [])


def test_rereview_p1_contracts_family_citations_mixed_trials_cache_scale_and_timeout(
    authenticated, tmp_path
):
    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id

    # P1-01: Uncited sibling sharing a family with a cited case MUST NOT pass calibration
    repo_url = _init_local_repo(app, tmp_path / "p1-repo")
    project = client.post(
        "/api/v1/projects",
        headers=headers,
        json={
            "slug": "p1-contracts",
            "name": "P1 Contracts",
            "provider": "local",
            "repository_url": repo_url,
            "default_branch": "main",
        },
    ).json()
    dataset = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "p1-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()
    fam_specs = [
        {
            "case_key": f"f-case-{i}",
            "group_id": "fam-0" if i == 60 else f"fam-{i}",
            "is_critical": True,
            "human": "FAIL",
            "raw_judge": "FAIL",
            "hybrid_judge": "FAIL",
            "expected_contexts_json": None,
            "cit_ex": None if i == 60 else True,
            "cit_int": None if i == 60 else True,
            "cit_sup": None if i == 60 else True,
        }
        for i in range(61)
    ]
    ver_f, src_f, _, adjs_f = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-fam-missing",
        sample_specs=fam_specs,
        judge_model="judge-p1",
        resolved_model_revision="judge-p1-r1",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    cal_resp = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-p1",
            "resolved_model_revision": "judge-p1-r1",
            "scoring_prompt_sha256": "1" * 64,
            "rubric_sha256": "2" * 64,
            "sampling_decoding_params_sha256": "3" * 64,
            "calibration_dataset_version_id": ver_f["id"],
            "source_eval_run_id": src_f,
            "preset_overrides": {"max_critical_fpr_ci95_upper": "0.050000"},
            "adjudications": adjs_f,
        },
    )
    assert cal_resp.status_code == 201
    assert cal_resp.json()["status"] == "INSUFFICIENT_EVIDENCE"

    # P1-01b: Grounded zero-citation sibling (total_citations=0, all_passed=False) under permissive
    # min_citation_rate=0.99 MUST still be caught as missing case coverage (INSUFFICIENT_EVIDENCE)!
    zero_cit_specs = [
        {
            "case_key": f"z-case-{i}",
            "group_id": "zfam-0" if i == 60 else f"zfam-{i}",
            "is_critical": True,
            "human": "FAIL",
            "raw_judge": "FAIL",
            "hybrid_judge": "FAIL",
            "expected_contexts_json": ["doc-z"],
        }
        for i in range(61)
    ]
    ver_z, src_z, _, adjs_z = _seed_verified_calibration_source(
        app,
        client,
        headers,
        project_id=project["id"],
        dataset_id=dataset["id"],
        version_tag="v-zero-cit-sibling",
        sample_specs=zero_cit_specs,
        judge_model="judge-p1",
        resolved_model_revision="judge-p1-r1",
        scoring_prompt_sha256="1" * 64,
        rubric_sha256="2" * 64,
        sampling_decoding_params_sha256="3" * 64,
    )
    with Session(app.state.engine) as db:
        z_case_60 = db.scalar(
            select(EvalCase).where(
                EvalCase.dataset_version_id == ver_z["id"],
                EvalCase.case_key == "z-case-60",
            )
        )
        z_res_60 = db.scalar(
            select(EvalCaseResult).where(
                EvalCaseResult.eval_run_id == src_z,
                EvalCaseResult.case_id == z_case_60.id,
            )
        )
        z_res_60.citation_verification_json = {
            "total_citations": 0,
            "existence_passed": False,
            "integrity_passed": False,
            "support_passed": False,
            "all_passed": False,
        }
        db.commit()
    cal_z_resp = client.post(
        f"/api/v1/projects/{project['id']}/judge-calibrations",
        headers=headers,
        json={
            "risk_tier": "STANDARD_PRODUCTION",
            "judge_model": "judge-p1",
            "resolved_model_revision": "judge-p1-r1",
            "scoring_prompt_sha256": "1" * 64,
            "rubric_sha256": "2" * 64,
            "sampling_decoding_params_sha256": "3" * 64,
            "calibration_dataset_version_id": ver_z["id"],
            "source_eval_run_id": src_z,
            "preset_overrides": {
                "max_critical_fpr_ci95_upper": "0.050000",
                "min_citation_rate": "0.980000",
            },
            "adjudications": adjs_z,
        },
    )
    assert cal_z_resp.status_code == 201
    assert cal_z_resp.json()["status"] == "INSUFFICIENT_EVIDENCE"

    # P1-02: Mixed-trial (FAIL+PASS vs PASS+UNKNOWN) reduces top-level Judge verdict to UNKNOWN
    # in BOTH universal_llm_judge._aggregate_trials and ProtectedVerifier.build_signed_report
    sdk = _load_judge_sdk()
    agg_row = sdk._aggregate_trials(
        [
            {
                "case_key": "k1",
                "status": "FAIL",
                "metric_scores_json": {"AnswerRelevancy": "1.000000"},
                "failure_reason": "OUTPUT_MISMATCH",
                "evidence_json": {"aof_judge_v2": {"verdict": "PASS", "confidence": "0.950000"}},
            },
            {
                "case_key": "k1",
                "status": "PASS",
                "metric_scores_json": {"AnswerRelevancy": "0.500000"},
                "failure_reason": None,
                "evidence_json": {"aof_judge_v2": {"verdict": "UNKNOWN", "confidence": "0.400000"}},
            },
        ]
    )
    assert agg_row["status"] == "FAIL"
    assert agg_row["evidence_json"]["aof_judge_v2"]["verdict"] == "UNKNOWN"
    validate_eval_samples(
        {
            "status": agg_row["status"],
            "metric_scores_json": {"AnswerRelevancy": Decimal("0.750000")},
            "evidence_json": agg_row["evidence_json"],
        },
        2,
        require_confidence=True,
    )

    # P1-04: DecodingInjectingTransport preserves httpx request extensions (90s timeout)
    seen_extensions: list[dict] = []

    def _capture_ext(req: httpx.Request) -> httpx.Response:
        seen_extensions.append(dict(req.extensions))
        return httpx.Response(
            200,
            json={
                "model": "gpt-judge-r1",
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {"verdict": "PASS", "confidence": 0.9, "claims": [], "rationale": "ok"}
                            )
                        },
                    }
                ],
            },
        )

    cfg_ext = ProtectedJudgeConfig(
        profile={
            "id": "j-ext",
            "protocol": "openai_compatible",
            "endpoint": "https://api.example.test/v1",
            "model": "gpt-judge",
            "is_local": False,
        },
        resolved_model_revision="gpt-judge-r1",
        scoring_prompt="p",
        rubric="r",
        calibration_dataset_version_id=ver_f["id"],
        decoding_params={"temperature": 0},
    )
    ProtectedJudgeEvaluator(
        cfg_ext, api_key="k", allow_external_llm=True, transport=httpx.MockTransport(_capture_ext)
    )({"actual_output": "ok"}, {"input_json": {"q": "hi"}}, {})
    assert seen_extensions and "timeout" in seen_extensions[0]
    assert seen_extensions[0]["timeout"]["read"] == 90

    # P1-03: Full DB round-trip cache materialization with unpadded Wire decimals ("12", "0.1")
    ver_c = client.post(
        f"/api/v1/datasets/{dataset['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v-cache-scale",
            "cases": [
                {
                    "case_key": "c-scale",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": False,
                    "input_json": {"q": "2+2"},
                    "expected_output_json": {"a": "4"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    ).json()
    sut_sha = hashlib.sha256(b"cache-sut-v1").hexdigest()
    existing_bps = client.get(f"/api/v1/projects/{project['id']}/pipeline-blueprints", headers=headers).json()["items"]
    bp_c = client.post(
        f"/api/v1/projects/{project['id']}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": existing_bps[0]["revision"] if existing_bps else 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": ver_c["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                        "allow_cache": True,
                        "sut_artifact_sha256": sut_sha,
                    },
                },
                {"key": "gate", "enabled": True, "parameters": {}},
            ],
        },
    ).json()
    run1 = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "p1-cache-run-1"},
        json={"blueprint_id": bp_c["id"]},
    ).json()
    signer = LocalEd25519Signer.generate()
    ring = VerifierKeyRing()
    ring.register_pem(signer.public_key_pem)
    with Session(app.state.engine, expire_on_commit=False) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        prepared = prepare_execution_inputs(
            db, ctx, run1["id"], ver_c["id"], execution_mode="PLATFORM_ATTESTED", allow_pre_dispatch=True
        )
        issued = persist_issued_execution(
            db, ctx, prepared, execution_mode="PLATFORM_ATTESTED", verifier_key_id=signer.key_id, allow_pre_dispatch=True
        )
        case_row = db.scalar(select(EvalCase).where(EvalCase.dataset_version_id == ver_c["id"]))
        run_doc = {
            "pipeline_run_id": run1["id"],
            "commit_sha": run1["commit_sha"],
            "dataset_version_id": ver_c["id"],
            "prompt_version": None,
            "evaluator_type": "platform-det",
            "evaluator_version": "2.0",
            "eval_config_hash": "a" * 64,
            "model_config_json": {"mode": "deterministic"},
            "env_fingerprint_json": {"sut_artifact_sha256": sut_sha},
            "trial_index": 1,
            "total_trials": 1,
            "metrics_json": {"ExactMatch": "1"},
            "p50_latency_ms": "12",
            "p95_latency_ms": "12",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "estimated_cost_usd": "0.1",
            "status": "COMPLETED",
            "failure_reason": None,
        }
        cases_doc = [
            {
                "case_key": "c-scale",
                "input_hash": digest(case_row.input_json),
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"ExactMatch": "1"},
                "actual_tools_json": None,
                "latency_ms": "12",
                "tokens": 15,
                "cost_usd": "0.1",
                "failure_reason": None,
                "evidence_json": {},
            }
        ]
        obs_doc = [
            {
                "case_key": "c-scale",
                "trial_index": 1,
                "input_hash": digest(case_row.input_json),
                "request_sha256": "1" * 64,
                "response_sha256": "2" * 64,
                "observed_latency_ms": "12",
                "status_code": 200,
                "actual_output": {"a": "4"},
            }
        ]
        # Unpadded decimals "12" and "0.1" on CallRecordWire!
        calls_doc = [
            {
                "call_role": "TARGET",
                "trial_index": 1,
                "sequence_no": 0,
                "case_key": "c-scale",
                "model_name": "sut-v1",
                "status": "OK",
                "latency_ms": "12",
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "cost_usd": "0.1",
            }
        ]
        raw = _sign_wire_v2(
            signer=signer,
            issued=issued,
            run_doc=run_doc,
            cases_doc=cases_doc,
            observations_doc=obs_doc,
            call_records_doc=calls_doc,
        )
        pr1 = db.get(PipelineRun, run1["id"])
        pr1.eval_plan_json = plan_evaluation(
            db, ctx, project["id"], pr1.commit_sha, bp_c["stage_config_json"], []
        )
        db.flush()
        src_eval = import_report(
            db,
            ctx,
            raw,
            EvalBinding(run1["id"], ver_c["id"], 1),
            redactor_for(app.state, ctx),
            scheduled=True,
            stage=bp_c["stage_config_json"]["stages"][1]["parameters"],
            eval_plan=pr1.eval_plan_json,
            verifier_keys=ring,
        )
        assert src_eval.status == "COMPLETED", (
            src_eval.status,
            src_eval.failure_reason,
            src_eval.integrity_reasons_json,
            pr1.eval_plan_json,
        )
        assert src_eval.verified_evidence_sha256 is not None, pr1.eval_plan_json
        db.commit()

    # Second run hits cache after DB round-trip reload of Decimal("12.000000") / Decimal("0.100000")!
    run2 = client.post(
        f"/api/v1/projects/{project['id']}/runs",
        headers={**headers, "Idempotency-Key": "p1-cache-run-2"},
        json={"blueprint_id": bp_c["id"]},
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(_admin_id(client, headers), wid), wid, "admin", new_id())
        pr2 = db.get(PipelineRun, run2["id"])
        pr2.eval_plan_json = plan_evaluation(
            db, ctx, project["id"], pr2.commit_sha, bp_c["stage_config_json"], []
        )
        db.flush()
        assert pr2.eval_plan_json["cache_decision"] == "HIT"
        cached_eval = materialize_cached_run(db, ctx, pr2.id, pr2.eval_plan_json)
        assert cached_eval.status == "COMPLETED"
        assert cached_eval.origin == "CACHE"
        proj_row = db.get(Project, project["id"])
        validate_baseline_eligibility(db, ctx, proj_row, cached_eval.id)
