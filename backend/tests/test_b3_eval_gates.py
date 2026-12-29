"""Batch 3 regression tests for Evaluations, Quality Gates, and Comparison fixes.

Covers:
- P0-13: Published & superseded EvaluationCandidate immutability in review_candidate()/edit_candidate().
- P1-16: Bounded, redacted case input/expected/actual outputs and EvalRun provenance fields.
- P1-5: QualityGatePolicy canonical TEST metric validation against junit_parser outputs.
- P1-14: Comparison PASS -> UNKNOWN regression tracking in newly_failed_cases / newly_unknown_cases.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

from app.domains.evaluations.datasets import digest
from app.domains.evaluations.run_evidence import _derive_case_evidence
from app.domains.pipelines.junit_parser import parse_junit
from app.models import EvalCase, EvalCaseResult, EvalRun, EvaluationCandidate
from app.schemas.quality_gates import SUPPORTED_TEST_METRICS

pytest_plugins = ["test_pipeline_runs_and_jenkins"]


def _req(client, base_headers, method: str, path: str, expected: int = 200, **kwargs):
    extra = kwargs.pop("headers", {})
    resp = client.request(
        method,
        "/api/v1" + path,
        headers=base_headers | extra,
        **kwargs,
    )
    assert resp.status_code == expected, f"{method} {path} -> {resp.status_code}: {resp.text}"
    return resp


def _setup_dataset_and_run(pipeline):
    app, client, headers, _, trigger, _, _ = pipeline
    run = trigger()
    ds = _req(
        client,
        headers,
        "POST",
        "/datasets",
        201,
        json={
            "project_id": run["project_id"],
            "name": "b3-eval-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()
    return app, client, headers, run, ds


def _seed_candidate(app, workspace_id: str, project_id: str, dataset_id: str, case_key: str):
    from app.domains.evaluations.datasets import candidate_content_sha256

    case_json = {
        "case_key": case_key,
        "category": "boundary_values",
        "tags_json": ["family:b3"],
        "is_critical": True,
        "requires_authoritative_verification": False,
        "input_json": {"question": "Check boundary 10"},
        "expected_output_json": {"decision": "ACCEPT"},
        "expected_tools_json": None,
        "expected_contexts_json": None,
        "evaluation_mode": None,
        "case_verification_spec_json": None,
    }
    provenance_json = {
        "producer": {"kind": "HUMAN"},
        "oracle": {
            "authority_kind": "HUMAN_ADJUDICATION",
            "oracle_support_status": "HUMAN_CONFIRMED",
        },
        "test_design": {
            "recommended_evaluation_mode": "DETERMINISTIC_COMPONENT",
            "control_signal_only": False,
            "requires_scope_decision": False,
        },
        "approval": {"status": "DRAFT"},
    }
    sha = candidate_content_sha256(case_json, provenance_json)
    with app.state.sessions() as db:
        row = EvaluationCandidate(
            workspace_id=workspace_id,
            project_id=project_id,
            dataset_id=dataset_id,
            version_no=1,
            case_key=case_key,
            case_json=case_json,
            provenance_json=provenance_json,
            content_sha256=sha,
            approval_status="DRAFT",
        )
        db.add(row)
        db.commit()
        return row.id, sha


def test_p0_13_published_and_superseded_candidates_are_immutable_on_review(pipeline):
    app, client, headers, run, ds = _setup_dataset_and_run(pipeline)
    cand_id, sha = _seed_candidate(app, run["workspace_id"], run["project_id"], ds["id"], "cand-pub-1")

    approved = _req(
        client,
        headers,
        "POST",
        f"/candidates/{cand_id}/review",
        200,
        json={
            "version_no": 1,
            "expected_content_sha256": sha,
            "decision": "APPROVED",
            "reason": "Looks good",
            "evaluation_mode": "DETERMINISTIC_COMPONENT",
        },
    ).json()
    assert approved["approval_status"] == "APPROVED"

    published = _req(
        client,
        headers,
        "POST",
        f"/datasets/{ds['id']}/publish-approved",
        201,
        json={"version_tag": "v1-pub", "candidate_ids": [cand_id]},
    ).json()
    assert published["version_tag"] == "v1-pub"

    with app.state.sessions() as db:
        row = db.get(EvaluationCandidate, cand_id)
        assert row is not None
        assert row.published_dataset_version_id == published["id"]
        pub_version_no = row.version_no
        pub_sha = row.content_sha256
        pub_approved_by = row.approved_by
        pub_approved_sha = row.approved_content_sha256

    # Rejecting a published candidate MUST fail with 409 CANDIDATE_ALREADY_PUBLISHED
    rej = _req(
        client,
        headers,
        "POST",
        f"/candidates/{cand_id}/review",
        409,
        json={
            "version_no": pub_version_no,
            "expected_content_sha256": pub_sha,
            "decision": "REJECTED",
            "reason": "Try to mutate published lineage",
        },
    ).json()
    assert rej["error"]["code"] == "CANDIDATE_ALREADY_PUBLISHED"

    # Re-approving a published candidate MUST also fail with 409 CANDIDATE_ALREADY_PUBLISHED
    re_app = _req(
        client,
        headers,
        "POST",
        f"/candidates/{cand_id}/review",
        409,
        json={
            "version_no": pub_version_no,
            "expected_content_sha256": pub_sha,
            "decision": "APPROVED",
            "reason": "Re-approve",
        },
    ).json()
    assert re_app["error"]["code"] == "CANDIDATE_ALREADY_PUBLISHED"

    # Lineage in DB must remain completely intact
    with app.state.sessions() as db:
        row = db.get(EvaluationCandidate, cand_id)
        assert row is not None
        assert row.approval_status == "APPROVED"
        assert row.approved_by == pub_approved_by
        assert row.approved_content_sha256 == pub_approved_sha

    # Superseded candidate MUST fail with 409 CANDIDATE_SUPERSEDED on both review and edit
    sup_id, sup_sha = _seed_candidate(app, run["workspace_id"], run["project_id"], ds["id"], "cand-sup-1")
    with app.state.sessions() as db:
        sup_row = db.get(EvaluationCandidate, sup_id)
        assert sup_row is not None
        sup_row.approval_status = "SUPERSEDED"
        db.commit()
        sup_version_no = sup_row.version_no

    sup_rev = _req(
        client,
        headers,
        "POST",
        f"/candidates/{sup_id}/review",
        409,
        json={
            "version_no": sup_version_no,
            "expected_content_sha256": sup_sha,
            "decision": "REJECTED",
            "reason": "Should fail",
        },
    ).json()
    assert sup_rev["error"]["code"] == "CANDIDATE_SUPERSEDED"

    sup_edit = _req(
        client,
        headers,
        "PATCH",
        f"/candidates/{sup_id}",
        409,
        json={
            "version_no": sup_version_no,
            "case": {
                "case_key": "cand-sup-1",
                "category": "boundary_values",
                "tags_json": ["family:b3"],
                "is_critical": True,
                "requires_authoritative_verification": False,
                "input_json": {"question": "Updated"},
                "expected_output_json": {"decision": "ACCEPT"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
        },
    ).json()
    assert sup_edit["error"]["code"] == "CANDIDATE_SUPERSEDED"


def test_p1_16_eval_cases_expose_bounded_redacted_outputs_and_provenance(pipeline):
    app, client, headers, run, ds = _setup_dataset_and_run(pipeline)
    oversized_text = "x" * 6000
    secret_token = "sk-test-secret-token-999999"
    cases_payload = [
        {
            "case_key": "case-normal",
            "category": "qa",
            "tags_json": ["smoke"],
            "is_critical": True,
            "requires_authoritative_verification": False,
            "input_json": {"prompt": f"Use key {secret_token}"},
            "expected_output_json": {"answer": "Refund approved"},
            "expected_tools_json": [{"name": "lookup_order", "arguments": {"id": "o-1"}}],
            "expected_contexts_json": ["policy-v1"],
        },
        {
            "case_key": "case-huge-unknown",
            "category": "qa",
            "tags_json": ["unknown"],
            "is_critical": True,
            "requires_authoritative_verification": False,
            "input_json": {"prompt": oversized_text},
            "expected_output_json": {"answer": "Needs verification"},
            "expected_tools_json": None,
            "expected_contexts_json": None,
        },
    ]
    ver = _req(
        client,
        headers,
        "POST",
        f"/datasets/{ds['id']}/versions/import",
        201,
        json={"version_tag": "v1-cases", "cases": cases_payload},
    ).json()

    report = {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": run["id"],
            "commit_sha": None,
            "dataset_version_id": ver["id"],
            "prompt_version": None,
            "evaluator_type": "deterministic",
            "evaluator_version": "1.0.0",
            "eval_config_hash": digest({"mode": "offline"}),
            "model_config_json": None,
            "env_fingerprint_json": None,
            "trial_index": 1,
            "total_trials": 1,
            "p50_latency_ms": None,
            "p95_latency_ms": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "estimated_cost_usd": None,
            "status": "COMPLETED",
            "failure_reason": None,
            "metrics_json": {"ExactMatch": "0.500000"},
        },
        "cases": [
            {
                "case_key": "case-normal",
                "input_hash": digest(cases_payload[0]["input_json"]),
                "status": "PASS",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"ExactMatch": "1.000000"},
                "actual_tools_json": None,
                "latency_ms": None,
                "tokens": None,
                "cost_usd": None,
                "failure_reason": None,
                "evidence_json": {
                    "aof_actual_output": {"answer": f"Refund approved (Bearer {secret_token})"}
                },
            },
            {
                "case_key": "case-huge-unknown",
                "input_hash": digest(cases_payload[1]["input_json"]),
                "status": "FAIL",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"ExactMatch": "0.000000"},
                "actual_tools_json": None,
                "latency_ms": None,
                "tokens": None,
                "cost_usd": None,
                "failure_reason": "ExactMatch mismatch",
                "evidence_json": {"actual_output": {"answer": "y" * 6000}},
            },
        ],
    }
    eval_run = _req(client, headers, "POST", "/eval-runs/import", 201, json=report).json()

    # EvalRun detail exposes provenance fields
    detail = _req(client, headers, "GET", f"/eval-runs/{eval_run['id']}").json()
    assert detail["origin"] == "MANUAL_IMPORT"
    assert detail["trust_level"] == "UNVERIFIED"
    assert detail["integrity_status"] == "VERIFIED"

    # Mark second case derived_status=UNKNOWN to verify ?status=UNKNOWN filter
    with app.state.sessions() as db:
        case_row = db.query(EvalCase).filter_by(case_key="case-huge-unknown").one()
        res_row = (
            db.query(EvalCaseResult)
            .filter_by(eval_run_id=eval_run["id"], case_id=case_row.id)
            .one()
        )
        res_row.derived_status = "UNKNOWN"
        db.commit()

    all_cases = _req(client, headers, "GET", f"/eval-runs/{eval_run['id']}/cases").json()
    by_key = {item["case_key"]: item for item in all_cases["items"]}

    normal = by_key["case-normal"]
    assert normal["output_truncated"] is False
    assert secret_token not in json.dumps(normal)
    assert "********" in normal["input"]["prompt"]
    assert normal["expected_output"] == {"answer": "Refund approved"}
    assert normal["expected_tools"] == [{"name": "lookup_order", "arguments": {"id": "o-1"}}]
    assert normal["expected_contexts"] == ["policy-v1"]
    assert "********" in normal["actual_output"]["answer"]

    huge = by_key["case-huge-unknown"]
    assert huge["output_truncated"] is True
    assert huge["input"]["prompt"].endswith("... [truncated]")
    assert huge["actual_output"]["answer"].endswith("... [truncated]")

    # Verify status=UNKNOWN and review_status filters
    unknown_only = _req(
        client, headers, "GET", f"/eval-runs/{eval_run['id']}/cases?status=UNKNOWN"
    ).json()
    assert [i["case_key"] for i in unknown_only["items"]] == ["case-huge-unknown"]

    _req(
        client,
        headers,
        "PATCH",
        f"/eval-runs/{eval_run['id']}/cases/{normal['result']['case_id']}",
        200,
        json={"review_status": "ACCEPTED"},
    )
    accepted_only = _req(
        client, headers, "GET", f"/eval-runs/{eval_run['id']}/cases?review_status=ACCEPTED"
    ).json()
    assert [i["case_key"] for i in accepted_only["items"]] == ["case-normal"]


def test_p1_16_wire_v2_observed_output_preview_attached_during_derivation():
    result = {
        "case_key": "c-obs",
        "status": "PASS",
        "metric_scores_json": {"ExactMatch": "1.000000"},
        "evidence_json": {},
    }
    member = SimpleNamespace(
        case_key="c-obs",
        is_critical=True,
        requires_authoritative_verification=False,
        evaluation_mode="DETERMINISTIC_COMPONENT",
        case_verification_spec_json=None,
        expected_output_json={"answer": "42"},
        expected_tools_json=None,
        expected_contexts_json=None,
    )
    _derive_case_evidence(
        result,
        member=member,
        obs_outputs_by_trial={1: {"answer": "42", "detail": "z" * 10000}},
        strict_protected=True,
        attested_authoritative=True,
    )
    preview = result["evidence_json"]["aof_actual_output"]
    assert isinstance(preview, str)
    assert preview.endswith("... [truncated]")


def test_p1_5_quality_gate_policy_validates_canonical_test_metrics(pipeline):
    _, client, headers, run, _ = _setup_dataset_and_run(pipeline)
    project_id = run["project_id"]

    # Cross-check canonical list matches junit_parser.parse_junit() emitted keys exactly
    parsed = parse_junit(
        b'<testsuite tests="3" failures="1" skipped="1" errors="0" time="1.25"></testsuite>'
    )
    assert set(parsed.keys()) == set(SUPPORTED_TEST_METRICS)

    pol = _req(client, headers, "GET", f"/projects/{project_id}/quality-gate-policy").json()

    # Unsupported TEST metric (e.g. pass_rate) MUST be rejected with 422 and clear supported list
    bad = _req(
        client,
        headers,
        "PUT",
        f"/projects/{project_id}/quality-gate-policy",
        422,
        json={
            "expected_revision": pol["revision"],
            "enabled": True,
            "block_warning": False,
            "rules": [
                {
                    "id": "unit-pass-rate",
                    "source": "TEST",
                    "metric": "pass_rate",
                    "comparison": "GE",
                    "threshold": "0.95",
                    "severity": "BLOCK",
                }
            ],
        },
    ).json()
    assert bad["error"]["code"] == "UNSUPPORTED_TEST_METRIC"
    assert "pass_rate" in bad["error"]["message"]
    for metric_name in SUPPORTED_TEST_METRICS:
        assert metric_name in bad["error"]["message"]
    assert bad["error"]["details"]["supported_metrics"] == list(SUPPORTED_TEST_METRICS)

    # All 5 canonical TEST metrics + EVAL rules MUST succeed with 200
    ok = _req(
        client,
        headers,
        "PUT",
        f"/projects/{project_id}/quality-gate-policy",
        200,
        json={
            "expected_revision": pol["revision"],
            "enabled": True,
            "block_warning": False,
            "rules": [
                {
                    "id": f"t-{name}",
                    "source": "TEST",
                    "metric": name,
                    "comparison": "LE" if name in ("failed", "errors", "skipped", "duration_ms") else "GE",
                    "threshold": "0",
                    "severity": "BLOCK",
                }
                for name in SUPPORTED_TEST_METRICS
            ]
            + [
                {
                    "id": "eval-em",
                    "source": "EVAL",
                    "metric": "ExactMatch",
                    "comparison": "GE",
                    "threshold": "0.9",
                    "severity": "BLOCK",
                }
            ],
        },
    ).json()
    assert ok["revision"] == pol["revision"] + 1
    assert len(ok["rules_json"]) == len(SUPPORTED_TEST_METRICS) + 1


def test_p1_14_compare_tracks_pass_to_unknown_regressions(pipeline):
    app, client, headers, run, ds = _setup_dataset_and_run(pipeline)
    run2 = _req(
        client,
        headers,
        "POST",
        f"/projects/{run['project_id']}/runs",
        202,
        headers={"Idempotency-Key": "b3-cmp-run-2"},
        json={"blueprint_id": run["blueprint_id"]},
    ).json()
    cases_payload = [
        {
            "case_key": key,
            "category": "qa",
            "tags_json": ["cmp"],
            "is_critical": True,
            "requires_authoritative_verification": False,
            "input_json": {"q": key},
            "expected_output_json": {"a": key},
            "expected_tools_json": None,
            "expected_contexts_json": None,
        }
        for key in ("c1-pass-to-unknown", "c2-pass-to-fail", "c3-unknown-to-pass", "c4-fail-to-pass")
    ]
    ver = _req(
        client,
        headers,
        "POST",
        f"/datasets/{ds['id']}/versions/import",
        201,
        json={"version_tag": "v1-cmp", "cases": cases_payload},
    ).json()

    cfg_hash = digest({"mode": "offline", "cmp": 1})
    with app.state.sessions() as db:
        case_by_key = {
            c.case_key: c
            for c in db.query(EvalCase).filter_by(dataset_version_id=ver["id"]).all()
        }
        base_run = EvalRun(
            workspace_id=run["workspace_id"],
            project_id=run["project_id"],
            pipeline_run_id=run["id"],
            dataset_version_id=ver["id"],
            evaluator_type="deterministic",
            evaluator_version="1.0.0",
            eval_config_hash=cfg_hash,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "0.500000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            verified_at=datetime.now(timezone.utc),
        )
        target_run = EvalRun(
            workspace_id=run["workspace_id"],
            project_id=run["project_id"],
            pipeline_run_id=run2["id"],
            dataset_version_id=ver["id"],
            evaluator_type="deterministic",
            evaluator_version="1.0.0",
            eval_config_hash=cfg_hash,
            trial_index=1,
            total_trials=1,
            metrics_json={"ExactMatch": "0.500000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            verified_at=datetime.now(timezone.utc),
        )
        db.add_all([base_run, target_run])
        db.flush()

        base_statuses = {
            "c1-pass-to-unknown": ("PASS", "PASS"),
            "c2-pass-to-fail": ("PASS", "PASS"),
            "c3-unknown-to-pass": ("PASS", "UNKNOWN"),
            "c4-fail-to-pass": ("FAIL", "FAIL"),
        }
        target_statuses = {
            "c1-pass-to-unknown": ("PASS", "UNKNOWN"),
            "c2-pass-to-fail": ("FAIL", "FAIL"),
            "c3-unknown-to-pass": ("PASS", "PASS"),
            "c4-fail-to-pass": ("PASS", "PASS"),
        }
        for eval_id, mapping in ((base_run.id, base_statuses), (target_run.id, target_statuses)):
            for key, (raw_st, derived_st) in mapping.items():
                db.add(
                    EvalCaseResult(
                        workspace_id=run["workspace_id"],
                        eval_run_id=eval_id,
                        case_id=case_by_key[key].id,
                        input_hash=digest({"q": key}),
                        status=raw_st,
                        derived_status=derived_st,
                        metric_scores_json={"ExactMatch": "1" if derived_st == "PASS" else "0"},
                        review_status="UNREVIEWED",
                    )
                )
        db.commit()
        base_id, target_id = base_run.id, target_run.id

    compared = _req(
        client,
        headers,
        "GET",
        f"/projects/{run['project_id']}/compare?base_run_id={base_id}&target_run_id={target_id}",
    ).json()
    assert compared["comparability"] == "DIRECT"
    assert compared["newly_failed_cases"] == ["c1-pass-to-unknown", "c2-pass-to-fail"]
    assert compared["newly_unknown_cases"] == ["c1-pass-to-unknown"]
    assert compared["fixed_cases"] == ["c3-unknown-to-pass", "c4-fail-to-pass"]
    assert Decimal(compared["metrics"][0]["delta"]) == Decimal("0")
