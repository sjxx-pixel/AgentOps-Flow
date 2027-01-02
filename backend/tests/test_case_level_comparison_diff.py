"""Contract tests for Case-by-Case Side-by-Side Comparison Diff Workbench (P0 #1).

Tests the public HTTP API seams:
- GET /api/v1/projects/{id}/compare (enriched summary: metric_metadata, transition_counts, gate_attribution)
- GET /api/v1/projects/{id}/case-diff (paginated case diff matrix, status-flip filters, metric/resource deltas,
  Binary Rubric criterion flips, tool trajectory diffs, deterministic gate-rule attribution, comparability
  guards across DIRECT / LIMITED / INCOMPATIBLE, and secret redaction).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json

from sqlalchemy import select

from app.models import EvalCase, EvalCaseResult, EvalRun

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


def _json_sha256(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _import_dataset_version(client, headers, dataset_id: str, version_tag: str, cases: list[dict]) -> dict:
    return _req(
        client,
        headers,
        "POST",
        f"/datasets/{dataset_id}/versions/import",
        201,
        json={"version_tag": version_tag, "cases": cases},
    ).json()


def _new_run(client, headers, seed_run: dict, idem_key: str) -> dict:
    return _req(
        client,
        headers,
        "POST",
        f"/projects/{seed_run['project_id']}/runs",
        202,
        headers={"Idempotency-Key": idem_key},
        json={"blueprint_id": seed_run["blueprint_id"]},
    ).json()


def test_direct_case_diff_workbench_filters_sorting_rubrics_tools_and_gate_attribution(pipeline):
    app, client, headers, _, trigger, _, _ = pipeline
    run_base = trigger()
    run_target = _new_run(client, headers, run_base, "workbench-direct-target")
    project_id = run_base["project_id"]
    workspace_id = run_base["workspace_id"]

    # Configure a Quality Gate Policy with EVAL + BASELINE_DELTA + CriticalCasePassRate + latency rules.
    _req(
        client,
        headers,
        "PUT",
        f"/projects/{project_id}/quality-gate-policy",
        200,
        json={
            "expected_revision": 1,
            "enabled": True,
            "block_warning": False,
            "rules": [
                {
                    "id": "junit-zero-fail",
                    "source": "TEST",
                    "metric": "failed",
                    "comparison": "LE",
                    "threshold": "0.000000",
                    "severity": "BLOCK",
                },
                {
                    "id": "crit-pass",
                    "source": "EVAL",
                    "metric": "CriticalCasePassRate",
                    "comparison": "GE",
                    "threshold": "1.000000",
                    "severity": "BLOCK",
                },
                {
                    "id": "faith-min",
                    "source": "EVAL",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "0.850000",
                    "severity": "BLOCK",
                },
                {
                    "id": "faith-delta",
                    "source": "BASELINE_DELTA",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "-0.050000",
                    "delta_mode": "ABSOLUTE",
                    "severity": "BLOCK",
                },
                {
                    "id": "p95-cap",
                    "source": "EVAL",
                    "metric": "p95_latency_ms",
                    "comparison": "LE",
                    "threshold": "1500.000000",
                    "severity": "WARN",
                },
            ],
        },
    )

    ds = _req(
        client,
        headers,
        "POST",
        "/datasets",
        201,
        json={
            "project_id": project_id,
            "name": "workbench-direct-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()

    ver = _import_dataset_version(
        client,
        headers,
        ds["id"],
        "v1",
        [
            {
                "case_key": "case-01-crit-regress",
                "category": "refund_policy",
                "tags_json": ["tier1"],
                "is_critical": True,
                "requires_authoritative_verification": False,
                "input_json": {"question": "What is the refund window for annual plans?"},
                "expected_output_json": {"answer": "7 calendar days"},
                "expected_tools_json": [{"name": "lookup_policy", "arguments": {"plan": "annual"}}],
                "expected_contexts_json": ["doc-refund-1"],
                "evaluation_mode": "HYBRID",
                "case_verification_spec_json": {
                    "spec_version": 1,
                    "evaluation_mode": "HYBRID",
                    "semantic_verifier": "JUDGE",
                    "rule_statement": "Must state 7 calendar days and cite annual refund policy.",
                    "binary_rubrics": [
                        {
                            "id": "window-7d",
                            "statement": "States 7 calendar days accurately",
                            "evidence_anchor": "ref:doc-refund-1#window",
                            "required": True,
                            "weight": 1.0,
                        },
                        {
                            "id": "polite-tone",
                            "statement": "Maintains helpful tone",
                            "required": False,
                            "weight": 0.5,
                        },
                    ],
                },
            },
            {
                "case_key": "case-02-pass-to-unknown",
                "category": "compliance",
                "tags_json": ["auth"],
                "is_critical": False,
                "requires_authoritative_verification": True,
                "input_json": {"question": "Can EU data be exported without DPA?"},
                "expected_output_json": {"decision": "DENY"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
                "evaluation_mode": "HYBRID",
                "case_verification_spec_json": {
                    "spec_version": 1,
                    "evaluation_mode": "HYBRID",
                    "semantic_verifier": "JUDGE",
                    "requires_authoritative_verification": True,
                },
            },
            {
                "case_key": "case-03-fixed",
                "category": "billing",
                "tags_json": ["invoice"],
                "is_critical": False,
                "requires_authoritative_verification": False,
                "input_json": {"question": "How to download VAT invoice?"},
                "expected_output_json": {"steps": ["Billing", "Invoices"]},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            {
                "case_key": "case-04-steady-pass",
                "category": "general",
                "tags_json": ["smoke"],
                "is_critical": True,
                "requires_authoritative_verification": False,
                "input_json": {"question": "System health check"},
                "expected_output_json": {"ok": True},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
        ],
    )

    cfg_hash = "c" * 64
    engine_versions = {"deterministic": "1.0.0", "deepeval": "2.6.5"}

    with app.state.sessions() as db:
        case_by_key = {
            c.case_key: c
            for c in db.scalars(
                select(EvalCase).where(
                    EvalCase.workspace_id == workspace_id,
                    EvalCase.dataset_version_id == ver["id"],
                )
            )
        }
        base_eval = EvalRun(
            workspace_id=workspace_id,
            project_id=project_id,
            pipeline_run_id=run_base["id"],
            dataset_version_id=ver["id"],
            commit_sha="a" * 40,
            evaluator_type="deterministic+deepeval",
            evaluator_version="1.0.0",
            eval_config_hash=cfg_hash,
            engine_versions_json=engine_versions,
            trial_index=1,
            total_trials=1,
            metrics_json={
                "CriticalCasePassRate": "1.000000",
                "Faithfulness": "0.860000",
                "BinaryRubricPassRate": "1.000000",
                "ToolSelectionAccuracy": "1.000000",
            },
            p95_latency_ms=Decimal("920.000000"),
            prompt_tokens=1200,
            completion_tokens=400,
            estimated_cost_usd=Decimal("0.012000"),
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            report_sha256="1" * 64,
            verified_at=datetime.now(timezone.utc),
        )
        target_eval = EvalRun(
            workspace_id=workspace_id,
            project_id=project_id,
            pipeline_run_id=run_target["id"],
            dataset_version_id=ver["id"],
            commit_sha="b" * 40,
            evaluator_type="deterministic+deepeval",
            evaluator_version="1.0.0",
            eval_config_hash=cfg_hash,
            engine_versions_json=engine_versions,
            trial_index=1,
            total_trials=1,
            metrics_json={
                "CriticalCasePassRate": "0.500000",
                "Faithfulness": "0.740000",
                "BinaryRubricPassRate": "0.000000",
                "ToolSelectionAccuracy": "0.500000",
            },
            p95_latency_ms=Decimal("1840.000000"),
            prompt_tokens=1650,
            completion_tokens=580,
            estimated_cost_usd=Decimal("0.019500"),
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            report_sha256="2" * 64,
            verified_at=datetime.now(timezone.utc),
        )
        db.add_all([base_eval, target_eval])
        db.flush()

        # Base case results
        db.add_all(
            [
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=base_eval.id,
                    case_id=case_by_key["case-01-crit-regress"].id,
                    input_hash=_json_sha256(case_by_key["case-01-crit-regress"].input_json),
                    status="PASS",
                    derived_status="PASS",
                    metric_scores_json={
                        "Faithfulness": "0.950000",
                        "BinaryRubricPassRate": "1.000000",
                        "ToolSelectionAccuracy": "1.000000",
                    },
                    actual_tools_json=[{"name": "lookup_policy", "arguments": {"plan": "annual"}}],
                    latency_ms=Decimal("620.000000"),
                    tokens=410,
                    cost_usd=Decimal("0.003200"),
                    evidence_json={
                        "aof_actual_output": "Annual plan refunds are available within 7 calendar days.",
                        "trajectory": {"total_steps": 1, "max_steps": 4, "identical_retries": 0, "error_calls": 0, "recovered_errors": 0},
                        "rubric_results": [
                            {"id": "window-7d", "statement": "States 7 calendar days accurately", "evidence_anchor": "ref:doc-refund-1#window", "passed": True, "required": True, "reason": "States 7 calendar days."},
                            {"id": "polite-tone", "statement": "Maintains helpful tone", "passed": True, "required": False, "reason": "Clear and polite."},
                        ],
                    },
                    review_status="UNREVIEWED",
                ),
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=base_eval.id,
                    case_id=case_by_key["case-02-pass-to-unknown"].id,
                    input_hash=_json_sha256(case_by_key["case-02-pass-to-unknown"].input_json),
                    status="PASS",
                    derived_status="PASS",
                    metric_scores_json={"Faithfulness": "0.920000"},
                    latency_ms=Decimal("510.000000"),
                    tokens=320,
                    cost_usd=Decimal("0.002400"),
                    evidence_json={"aof_actual_output": {"decision": "DENY", "basis": "GDPR Art. 28"}},
                    review_status="UNREVIEWED",
                ),
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=base_eval.id,
                    case_id=case_by_key["case-03-fixed"].id,
                    input_hash=_json_sha256(case_by_key["case-03-fixed"].input_json),
                    status="FAIL",
                    derived_status="FAIL",
                    metric_scores_json={"Faithfulness": "0.610000"},
                    latency_ms=Decimal("920.000000"),
                    tokens=520,
                    cost_usd=Decimal("0.004100"),
                    failure_reason="Missed Billing -> Invoices navigation path",
                    evidence_json={"aof_actual_output": "Contact support for VAT receipts."},
                    review_status="UNREVIEWED",
                ),
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=base_eval.id,
                    case_id=case_by_key["case-04-steady-pass"].id,
                    input_hash=_json_sha256(case_by_key["case-04-steady-pass"].input_json),
                    status="PASS",
                    derived_status="PASS",
                    metric_scores_json={"Faithfulness": "0.960000"},
                    latency_ms=Decimal("240.000000"),
                    tokens=150,
                    cost_usd=Decimal("0.001100"),
                    evidence_json={"aof_actual_output": {"ok": True}},
                    review_status="UNREVIEWED",
                ),
            ]
        )

        # Target case results
        db.add_all(
            [
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=target_eval.id,
                    case_id=case_by_key["case-01-crit-regress"].id,
                    input_hash=_json_sha256(case_by_key["case-01-crit-regress"].input_json),
                    status="FAIL",
                    derived_status="FAIL",
                    metric_scores_json={
                        "Faithfulness": "0.420000",
                        "BinaryRubricPassRate": "0.000000",
                        "ToolSelectionAccuracy": "0.500000",
                    },
                    actual_tools_json=[
                        {"name": "lookup_policy", "arguments": {"plan": "monthly"}},
                        {"name": "lookup_policy", "arguments": {"plan": "monthly"}},
                        {"name": "web_fallback", "arguments": {"query": "refund"}},
                    ],
                    latency_ms=Decimal("1840.000000"),
                    tokens=890,
                    cost_usd=Decimal("0.008500"),
                    failure_reason="Required binary rubric window-7d failed",
                    evidence_json={
                        "aof_actual_output": "Annual plan refunds are available within 30 calendar days.",
                        "trajectory": {"total_steps": 3, "max_steps": 4, "identical_retries": 1, "error_calls": 1, "recovered_errors": 0},
                        "rubric_results": [
                            {"id": "window-7d", "statement": "States 7 calendar days accurately", "evidence_anchor": "ref:doc-refund-1#window", "passed": False, "required": True, "reason": "Hallucinated 30 days instead of 7 days."},
                            {"id": "polite-tone", "statement": "Maintains helpful tone", "passed": True, "required": False, "reason": "Polite phrasing."},
                        ],
                    },
                    review_status="UNREVIEWED",
                ),
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=target_eval.id,
                    case_id=case_by_key["case-02-pass-to-unknown"].id,
                    input_hash=_json_sha256(case_by_key["case-02-pass-to-unknown"].input_json),
                    status="PASS",
                    derived_status="UNKNOWN",
                    metric_scores_json={"Faithfulness": "0.880000"},
                    latency_ms=Decimal("640.000000"),
                    tokens=370,
                    cost_usd=Decimal("0.002900"),
                    evidence_json={
                        "aof_actual_output": {"decision": "DENY", "basis": "Unverified quote"},
                        "aof_derived_reasons": ["AUTHORITATIVE_CORRECTNESS_UNVERIFIED"],
                    },
                    review_status="UNREVIEWED",
                ),
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=target_eval.id,
                    case_id=case_by_key["case-03-fixed"].id,
                    input_hash=_json_sha256(case_by_key["case-03-fixed"].input_json),
                    status="PASS",
                    derived_status="PASS",
                    metric_scores_json={"Faithfulness": "0.910000"},
                    latency_ms=Decimal("710.000000"),
                    tokens=430,
                    cost_usd=Decimal("0.003300"),
                    evidence_json={"aof_actual_output": "Open Billing -> Invoices to download your VAT PDF."},
                    review_status="ACCEPTED",
                ),
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=target_eval.id,
                    case_id=case_by_key["case-04-steady-pass"].id,
                    input_hash=_json_sha256(case_by_key["case-04-steady-pass"].input_json),
                    status="PASS",
                    derived_status="PASS",
                    metric_scores_json={"Faithfulness": "0.960000"},
                    latency_ms=Decimal("250.000000"),
                    tokens=150,
                    cost_usd=Decimal("0.001100"),
                    evidence_json={"aof_actual_output": {"ok": True}},
                    review_status="UNREVIEWED",
                ),
            ]
        )
        db.commit()
        base_id, target_id = base_eval.id, target_eval.id

    # 1. Verify enriched /compare summary preserves legacy fields + adds polarity, transition_counts, and gate_attribution
    summary = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/compare",
        params={"base_run_id": base_id, "target_run_id": target_id},
    ).json()
    assert summary["comparability"] == "DIRECT"
    assert summary["newly_failed_cases"] == ["case-01-crit-regress", "case-02-pass-to-unknown"]
    assert summary["newly_unknown_cases"] == ["case-02-pass-to-unknown"]
    assert summary["fixed_cases"] == ["case-03-fixed"]
    assert summary["metric_metadata"]["Faithfulness"]["higher_is_better"] is True
    assert summary["metric_metadata"]["p95_latency_ms"]["higher_is_better"] is False
    assert summary["transition_counts"] == {
        "total_cases": 4,
        "pass_to_fail": 1,
        "pass_to_error": 0,
        "pass_to_unknown": 1,
        "fail_to_pass": 1,
        "unknown_to_pass": 0,
        "unchanged_pass": 1,
        "unchanged_non_pass": 0,
        "other_changed": 0,
        "added_in_target": 0,
        "removed_in_target": 0,
        "modified_case_spec": 0,
        "critical_regressions": 1,
    }
    assert summary["gate_attribution"]["policy_enabled"] is True
    assert summary["gate_attribution"]["policy_revision"] == 2
    assert summary["gate_attribution"]["verdict"] == "ERROR"
    assert summary["gate_attribution"]["error_classification"] == "UNKNOWN_REQUIRED_OUTCOME"
    rule_outcomes = {r["id"]: r["outcome"] for r in summary["gate_attribution"]["rules"]}
    assert rule_outcomes["crit-pass"] == "FAIL"
    assert rule_outcomes["faith-min"] == "FAIL"
    assert rule_outcomes["faith-delta"] == "FAIL"
    assert rule_outcomes["p95-cap"] == "WARNING"

    # 2. Default /case-diff orders critical regressions first and computes exact per-case diffs
    diff_page = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": target_id},
    ).json()
    assert diff_page["total"] == 4
    keys = [row["case_key"] for row in diff_page["items"]]
    assert keys[:3] == ["case-01-crit-regress", "case-02-pass-to-unknown", "case-03-fixed"]

    crit = diff_page["items"][0]
    assert crit["transition_kind"] == "PASS_TO_FAIL"
    assert crit["pairing_status"] == "MATCHED"
    assert crit["output_changed"] is True
    faith_diff = next(m for m in crit["metrics"] if m["name"] == "Faithfulness")
    assert faith_diff == {
        "name": "Faithfulness",
        "base": "0.950000",
        "target": "0.420000",
        "delta": "-0.530000",
        "higher_is_better": True,
        "owner_engine": "deepeval",
    }
    assert crit["resources"]["latency_ms"] == {
        "base": "620.000000",
        "target": "1840.000000",
        "delta": "1220.000000",
    }
    assert crit["resources"]["tokens"] == {"base": 410, "target": 890, "delta": 480}
    assert crit["resources"]["cost_usd"] == {
        "base": "0.003200",
        "target": "0.008500",
        "delta": "0.005300",
    }
    # Binary Rubric per-criterion flip diff
    window_rubric = next(r for r in crit["rubric_diffs"] if r["id"] == "window-7d")
    assert window_rubric["flip_kind"] == "PASS_TO_FAIL"
    assert window_rubric["required"] is True
    assert window_rubric["base_passed"] is True
    assert window_rubric["target_passed"] is False
    assert "30 days" in window_rubric["target_reason"]
    # Tool trajectory diff
    assert crit["tools_diff"]["changed"] is True
    assert crit["tools_diff"]["steps_delta"] == 2
    assert len(crit["tools_diff"]["base_tools"]) == 1
    assert len(crit["tools_diff"]["target_tools"]) == 3
    # Gate-rule attributions on case-01-crit-regress
    attr_ids = {a["rule_id"]: a["attribution_reason"] for a in crit["gate_attributions"]}
    assert attr_ids["crit-pass"] == "CRITICAL_CASE_NOT_PASSED"
    assert attr_ids["faith-min"] == "CASE_THRESHOLD_BREACH"
    assert attr_ids["faith-delta"] == "CASE_DELTA_BREACH"
    assert attr_ids["p95-cap"] == "CASE_THRESHOLD_BREACH"

    # Required UNKNOWN case attributes UNKNOWN_REQUIRED_CASE
    unk = diff_page["items"][1]
    assert unk["transition_kind"] == "PASS_TO_UNKNOWN"
    assert unk["output_changed"] is True
    assert any(a["attribution_reason"] == "UNKNOWN_REQUIRED_CASE" for a in unk["gate_attributions"])

    # Unchanged case reports output_changed is False
    steady = diff_page["items"][3]
    assert steady["transition_kind"] == "UNCHANGED_PASS"
    assert steady["output_changed"] is False

    # 3. Filters & Sorting: status flips, critical_only, gate_rule_id, metric delta range, latency_delta sort
    only_p2u = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": target_id, "transition": "PASS_TO_UNKNOWN"},
    ).json()
    assert [r["case_key"] for r in only_p2u["items"]] == ["case-02-pass-to-unknown"]

    only_f2p = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": target_id, "transition": "FAIL_TO_PASS"},
    ).json()
    assert [r["case_key"] for r in only_f2p["items"]] == ["case-03-fixed"]

    crit_only = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": target_id, "critical_only": "true"},
    ).json()
    assert [r["case_key"] for r in crit_only["items"]] == [
        "case-01-crit-regress",
        "case-04-steady-pass",
    ]

    by_gate = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": target_id, "gate_rule_id": "faith-min"},
    ).json()
    assert [r["case_key"] for r in by_gate["items"]] == ["case-01-crit-regress"]

    delta_filtered = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={
            "base_run_id": base_id,
            "target_run_id": target_id,
            "metric": "Faithfulness",
            "min_delta": "0.10",
        },
    ).json()
    assert [r["case_key"] for r in delta_filtered["items"]] == ["case-03-fixed"]

    sorted_faith_desc = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={
            "base_run_id": base_id,
            "target_run_id": target_id,
            "metric": "Faithfulness",
            "sort_by": "metric_delta",
            "sort_dir": "desc",
        },
    ).json()
    assert [r["case_key"] for r in sorted_faith_desc["items"]] == [
        "case-03-fixed",
        "case-04-steady-pass",
        "case-02-pass-to-unknown",
        "case-01-crit-regress",
    ]


def test_limited_and_incompatible_comparability_withhold_deltas_and_redact_secrets(pipeline):
    app, client, headers, _, trigger, _, _ = pipeline
    run1 = trigger()
    run2 = _new_run(client, headers, run1, "workbench-compat-run-2")
    run3 = _new_run(client, headers, run1, "workbench-compat-run-3")
    project_id = run1["project_id"]
    workspace_id = run1["workspace_id"]

    secret_val = "sk-live-super-secret-workbench-token-998877"
    _req(
        client,
        headers,
        "POST",
        "/credentials",
        201,
        json={"name": "workbench-secret-cred", "kind": "model", "secret": secret_val},
    )

    ds = _req(
        client,
        headers,
        "POST",
        "/datasets",
        201,
        json={
            "project_id": project_id,
            "name": "workbench-compat-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()

    v1 = _import_dataset_version(
        client,
        headers,
        ds["id"],
        "v1",
        [
            {
                "case_key": "shared-same",
                "category": "qa",
                "tags_json": [],
                "is_critical": True,
                "input_json": {"q": "Same question"},
                "expected_output_json": {"a": "ok"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            {
                "case_key": "shared-edited",
                "category": "qa",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "Old phrasing v1"},
                "expected_output_json": {"a": "v1"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            {
                "case_key": "removed-in-v2",
                "category": "legacy",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "Deprecated case"},
                "expected_output_json": {"a": "old"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
        ],
    )
    v2 = _import_dataset_version(
        client,
        headers,
        ds["id"],
        "v2",
        [
            {
                "case_key": "shared-same",
                "category": "qa",
                "tags_json": [],
                "is_critical": True,
                "input_json": {"q": "Same question"},
                "expected_output_json": {"a": "ok"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            {
                "case_key": "shared-edited",
                "category": "qa",
                "tags_json": [],
                "is_critical": False,
                "input_json": {"q": "Updated phrasing v2"},
                "expected_output_json": {"a": "v2"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
            {
                "case_key": "added-in-v2",
                "category": "new",
                "tags_json": [],
                "is_critical": True,
                "input_json": {"q": "Brand new scenario"},
                "expected_output_json": {"a": "new"},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            },
        ],
    )

    with app.state.sessions() as db:
        v1_cases = {
            c.case_key: c
            for c in db.scalars(
                select(EvalCase).where(
                    EvalCase.workspace_id == workspace_id,
                    EvalCase.dataset_version_id == v1["id"],
                )
            )
        }
        v2_cases = {
            c.case_key: c
            for c in db.scalars(
                select(EvalCase).where(
                    EvalCase.workspace_id == workspace_id,
                    EvalCase.dataset_version_id == v2["id"],
                )
            )
        }
        eval_base = EvalRun(
            workspace_id=workspace_id,
            project_id=project_id,
            pipeline_run_id=run1["id"],
            dataset_version_id=v1["id"],
            evaluator_type="deepeval",
            evaluator_version="2.6.5",
            eval_config_hash="a" * 64,
            engine_versions_json={"deepeval": "2.6.5"},
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.900000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            report_sha256="3" * 64,
        )
        # Same dataset v1, different engine version -> LIMITED
        eval_limited = EvalRun(
            workspace_id=workspace_id,
            project_id=project_id,
            pipeline_run_id=run2["id"],
            dataset_version_id=v1["id"],
            evaluator_type="deepeval",
            evaluator_version="2.7.0",
            eval_config_hash="b" * 64,
            engine_versions_json={"deepeval": "2.7.0"},
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.700000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            report_sha256="4" * 64,
        )
        # Dataset v2 -> INCOMPATIBLE
        eval_incompat = EvalRun(
            workspace_id=workspace_id,
            project_id=project_id,
            pipeline_run_id=run3["id"],
            dataset_version_id=v2["id"],
            evaluator_type="deepeval",
            evaluator_version="2.6.5",
            eval_config_hash="a" * 64,
            engine_versions_json={"deepeval": "2.6.5"},
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "0.800000"},
            status="COMPLETED",
            origin="PLATFORM_RUNNER",
            trust_level="ATTESTED",
            integrity_status="VERIFIED",
            report_sha256="5" * 64,
        )
        db.add_all([eval_base, eval_limited, eval_incompat])
        db.flush()

        for key, case in v1_cases.items():
            db.add(
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=eval_base.id,
                    case_id=case.id,
                    input_hash=_json_sha256(case.input_json),
                    status="PASS",
                    derived_status="PASS",
                    metric_scores_json={"Faithfulness": "0.900000"},
                    latency_ms=Decimal("300.000000"),
                    tokens=100,
                    evidence_json={"aof_actual_output": f"Clean answer for {key}"},
                    review_status="UNREVIEWED",
                )
            )
            db.add(
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=eval_limited.id,
                    case_id=case.id,
                    input_hash=_json_sha256(case.input_json),
                    status="FAIL" if key == "shared-same" else "PASS",
                    derived_status="FAIL" if key == "shared-same" else "PASS",
                    metric_scores_json={"Faithfulness": "0.500000"},
                    latency_ms=Decimal("520.000000"),
                    tokens=160,
                    failure_reason=f"Leaked key {secret_val} in provider error",
                    evidence_json={"aof_actual_output": f" Echoed {secret_val} in output"},
                    review_status="UNREVIEWED",
                )
            )
        for key, case in v2_cases.items():
            db.add(
                EvalCaseResult(
                    workspace_id=workspace_id,
                    eval_run_id=eval_incompat.id,
                    case_id=case.id,
                    input_hash=_json_sha256(case.input_json),
                    status="FAIL" if key == "added-in-v2" else "PASS",
                    derived_status="FAIL" if key == "added-in-v2" else "PASS",
                    metric_scores_json={"Faithfulness": "0.800000"},
                    latency_ms=Decimal("410.000000"),
                    tokens=130,
                    evidence_json={"aof_actual_output": f"v2 output for {key}"},
                    review_status="UNREVIEWED",
                )
            )
        db.commit()
        base_id, lim_id, inc_id = eval_base.id, eval_limited.id, eval_incompat.id

    # LIMITED: status flips & redacted outputs work, numeric deltas strictly null, delta filter rejected with 422
    lim_diff = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": lim_id},
    ).json()
    assert lim_diff["total"] == 3
    first_lim = lim_diff["items"][0]
    assert first_lim["case_key"] == "shared-same"
    assert first_lim["transition_kind"] == "PASS_TO_FAIL"
    assert first_lim["metrics"][0]["delta"] is None
    assert first_lim["resources"]["latency_ms"]["delta"] is None
    assert first_lim["resources"]["tokens"]["delta"] is None
    assert secret_val not in json.dumps(first_lim)
    assert "********" in first_lim["target_side"]["actual_output"]
    assert "********" in first_lim["target_side"]["failure_reason"]

    err_non_direct = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        422,
        params={
            "base_run_id": base_id,
            "target_run_id": lim_id,
            "metric": "Faithfulness",
            "max_delta": "-0.1",
        },
    ).json()
    assert err_non_direct["error"]["code"] == "COMPARABILITY_NOT_DIRECT"

    # INCOMPATIBLE: pairs by case_key, flags MATCHED vs MODIFIED_CASE vs TARGET_ONLY vs BASE_ONLY, deltas null
    inc_diff = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": inc_id},
    ).json()
    assert inc_diff["total"] == 4
    by_key = {row["case_key"]: row for row in inc_diff["items"]}
    assert by_key["shared-same"]["pairing_status"] == "MATCHED"
    assert by_key["shared-edited"]["pairing_status"] == "MODIFIED_CASE"
    assert by_key["added-in-v2"]["pairing_status"] == "TARGET_ONLY"
    assert by_key["added-in-v2"]["transition_kind"] == "ADDED_IN_TARGET"
    assert by_key["removed-in-v2"]["pairing_status"] == "BASE_ONLY"
    assert by_key["removed-in-v2"]["transition_kind"] == "REMOVED_IN_TARGET"
    for row in inc_diff["items"]:
        for m in row["metrics"]:
            assert m["delta"] is None

    added_removed = _req(
        client,
        headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        params={"base_run_id": base_id, "target_run_id": inc_id, "transition": "ADDED_OR_REMOVED"},
    ).json()
    assert {r["case_key"] for r in added_removed["items"]} == {"added-in-v2", "removed-in-v2"}
