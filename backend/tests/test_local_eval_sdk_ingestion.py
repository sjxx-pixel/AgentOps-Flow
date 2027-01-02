"""Contract tests for Local Eval SDK ingestion & Fail-Closed LOCAL_SDK trust boundaries (P0 #2).

Tests public HTTP API seams:
- POST /api/v1/projects/{id}/local-eval-runs (JWT & narrow AgentApiToken auth, Idempotency-Key,
  inline content-hashed DatasetVersion reuse, existing DatasetVersion binding, secret redaction,
  and deterministic GateEngine POLICY_PREVIEW).
- GET /api/v1/projects/{id}/compare & GET /api/v1/projects/{id}/case-diff (DIRECT comparability
  and side-by-side workbench diffing across consecutive local SDK runs).
- Strict Fail-Closed boundaries:
  - 409 BASELINE_INELIGIBLE when attempting to pin a LOCAL_SDK EvalRun as Project Baseline.
  - 409 rejection when attempting to authorize a Release from a LOCAL_SDK PipelineRun (even on
    STANDARD environments with minimum_evidence_trust = UNVERIFIED or SELF_REPORTED).
  - 409 rejection on POST /api/v1/runs/{id}/retry for LOCAL_SDK runs.
  - Zero CI evaluation cache attachment on LOCAL_SDK runs.
  - AgentApiToken (aof_tok_...) blocked from non-SDK governance/release/waiver mutations.
"""

from __future__ import annotations

import hashlib
import json
import uuid

from app.models import EvalRun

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


def _canonical_sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _make_wire_v1_report(
    cases_spec: list[dict],
    outputs_by_key: dict[str, dict],
    *,
    commit_sha: str | None = None,
    prompt_version: str | None = "local-v1",
) -> dict:
    cfg_sha = _canonical_sha256({"provider": "deterministic", "sdk": "test"})
    engine_block = {
        "provider": "deterministic",
        "version": "1.0.0",
        "version_source": "pinned_default",
        "status": "COMPLETED",
        "config_sha256": cfg_sha,
        "failure_reason": None,
    }
    eval_cfg_hash = _canonical_sha256(
        {
            "engines": [
                {
                    "provider": "deterministic",
                    "version": "1.0.0",
                    "config_sha256": cfg_sha,
                }
            ]
        }
    )
    case_entries = []
    assertion_scores = []
    custom_scores = []
    for c in cases_spec:
        key = c["case_key"]
        obs = outputs_by_key[key]
        passed = bool(obs["passed"])
        score_str = "1.000000" if passed else "0.000000"
        custom_str = obs.get("custom_score", "1.000000")
        assertion_scores.append(1 if passed else 0)
        custom_scores.append(float(custom_str))
        metrics = {
            "StructuredAssertionPass": score_str,
            "ToolSequenceMatch": score_str,
            "custom.concise_reply": custom_str,
        }
        eng_res = {
            "deterministic": {
                "status": "PASS" if passed else "FAIL",
                "metrics": metrics,
                "failure_reason": None if passed else "STRUCTURED_ASSERTION_FAILED",
            }
        }
        case_entries.append(
            {
                "case_key": key,
                "input_hash": _canonical_sha256(c["input_json"]),
                "status": "PASS" if passed else "FAIL",
                "actual_output_artifact_id": None,
                "metric_scores_json": metrics,
                "actual_tools_json": obs.get("tools", []),
                "latency_ms": obs.get("latency_ms", "12.500000"),
                "tokens": obs.get("tokens", 60),
                "cost_usd": obs.get("cost_usd", "0.000120"),
                "failure_reason": None if passed else obs.get("failure_reason", "STRUCTURED_ASSERTION_FAILED"),
                "evidence_json": {
                    "engines": eng_res,
                    "aof_actual_output": obs["actual_output"],
                    "trajectory": {
                        "total_steps": len(obs.get("tools", [])),
                        "max_steps": 4,
                        "identical_retries": 0,
                        "error_calls": 0,
                        "recovered_errors": 0,
                        "unrecovered_errors": 0,
                        "ToolSequenceMatch": score_str,
                    },
                },
                "engine_results": eng_res,
            }
        )

    mean_assert = f"{sum(assertion_scores) / len(assertion_scores):.6f}"
    mean_custom = f"{sum(custom_scores) / len(custom_scores):.6f}"
    return {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": str(uuid.uuid4()),
            "dataset_version_id": str(uuid.uuid4()),
            "commit_sha": commit_sha,
            "prompt_version": prompt_version,
            "evaluator_type": "deterministic",
            "evaluator_version": "1.0.0",
            "eval_config_hash": eval_cfg_hash,
            "model_config_json": None,
            "env_fingerprint_json": {
                "aof_engines": [engine_block],
                "aof_local_sdk": {"language": "python", "sdk_version": "0.9.2"},
            },
            "engines": [engine_block],
            "engine_versions": {"deterministic": "1.0.0"},
            "trial_index": 1,
            "total_trials": 1,
            "metrics_json": {
                "StructuredAssertionPass": mean_assert,
                "ToolSequenceMatch": mean_assert,
                "custom.concise_reply": mean_custom,
            },
            "p50_latency_ms": "12.500000",
            "p95_latency_ms": "15.000000",
            "prompt_tokens": 80,
            "completion_tokens": 40,
            "estimated_cost_usd": "0.000240",
            "status": "COMPLETED",
            "failure_reason": None,
        },
        "cases": case_entries,
    }


def test_local_sdk_inner_loop_submission_direct_diff_and_agent_token_scope(authenticated):
    app, client, admin_headers = authenticated

    # Create a brand-new LOCAL_ONLY project (no Git repo, no saved PipelineBlueprint, no SourceSnapshot).
    project = _req(
        client,
        admin_headers,
        "POST",
        "/projects",
        201,
        json={"slug": "local-order-agent", "name": "Local Order Agent"},
    ).json()
    project_id = project["id"]

    # Configure QualityGatePolicy with JUnit TEST + deterministic EVAL + custom.* rules.
    _req(
        client,
        admin_headers,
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
                    "id": "concise-custom",
                    "source": "EVAL",
                    "metric": "custom.concise_reply",
                    "comparison": "GE",
                    "threshold": "0.900000",
                    "severity": "BLOCK",
                },
            ],
        },
    )

    # Issue operator & viewer AgentApiTokens (`aof_tok_...`).
    op_tok = _req(
        client,
        admin_headers,
        "POST",
        "/agent-tokens",
        201,
        json={"name": "local-cli-op", "role": "operator"},
    ).json()["token"]
    viewer_tok = _req(
        client,
        admin_headers,
        "POST",
        "/agent-tokens",
        201,
        json={"name": "local-cli-viewer", "role": "viewer"},
    ).json()["token"]

    op_headers = {
        "X-Workspace-Id": admin_headers["X-Workspace-Id"],
        "Authorization": f"Bearer {op_tok}",
    }
    viewer_headers = {
        "X-Workspace-Id": admin_headers["X-Workspace-Id"],
        "Authorization": f"Bearer {viewer_tok}",
    }

    # AgentApiToken can list projects & datasets for CLI resolution, but CANNOT hit admin/governance routes.
    listed = _req(client, op_headers, "GET", "/projects", 200).json()
    assert any(p["slug"] == "local-order-agent" for p in listed["items"])
    _req(
        client,
        op_headers,
        "POST",
        "/agent-tokens",
        401,
        json={"name": "escalate", "role": "operator"},
    )

    cases_spec = [
        {
            "case_key": "order-1024",
            "category": "orders",
            "tags_json": ["smoke"],
            "is_critical": True,
            "input_json": {"query": "Where is order 1024?"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [
                        {"op": "eq", "path": ["order_id"], "value": "1024"},
                        {"op": "length", "path": ["answer"], "min": 5, "max": 280},
                    ],
                }
            },
            "expected_tools_json": [{"name": "lookup_order", "arguments": {"order_id": "1024"}}],
            "expected_contexts_json": None,
        },
        {
            "case_key": "refund-policy",
            "category": "policy",
            "tags_json": ["policy"],
            "is_critical": False,
            "input_json": {"query": "Refund window?"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["window_days"], "value": 30}],
                }
            },
            "expected_tools_json": [],
            "expected_contexts_json": None,
        },
    ]

    secret_leak = "sk-live-local-sdk-secret-token-1234567890abcdef"
    report_v1 = _make_wire_v1_report(
        cases_spec,
        {
            "order-1024": {
                "passed": True,
                "actual_output": {"order_id": "1024", "answer": f"Order 1024 shipped ({secret_leak})"},
                "tools": [{"name": "lookup_order", "arguments": {"order_id": "1024"}, "result": {"ok": True}}],
                "custom_score": "1.000000",
            },
            "refund-policy": {
                "passed": True,
                "actual_output": {"window_days": 30, "answer": "Refunds are accepted within 30 days."},
                "tools": [],
                "custom_score": "1.000000",
            },
        },
        prompt_version="prompt-v1",
    )
    payload_1 = {
        "suite_name": "order-support-smoke",
        "branch": "feat/prompt-tune",
        "dataset": {"name": "order-support-smoke", "cases": cases_spec},
        "report": report_v1,
    }

    # Viewer token is forbidden from submitting local eval runs.
    _req(
        client,
        viewer_headers,
        "POST",
        f"/projects/{project_id}/local-eval-runs",
        403,
        json=payload_1,
    )

    # Run 1 submitted via operator AgentApiToken (`aof_tok_...`) with Idempotency-Key.
    sub_1 = _req(
        client,
        op_headers,
        "POST",
        f"/projects/{project_id}/local-eval-runs",
        201,
        headers={"Idempotency-Key": "sdk-run-1"},
        json=payload_1,
    ).json()
    replay_1 = _req(
        client,
        op_headers,
        "POST",
        f"/projects/{project_id}/local-eval-runs",
        201,
        headers={"Idempotency-Key": "sdk-run-1"},
        json=payload_1,
    ).json()
    assert replay_1["eval_run"]["id"] == sub_1["eval_run"]["id"]

    eval_1 = sub_1["eval_run"]
    assert eval_1["origin"] == "LOCAL_SDK"
    assert eval_1["trust_level"] == "SELF_REPORTED"
    assert eval_1["integrity_status"] == "VERIFIED"
    assert eval_1["cache_source_eval_run_id"] is None
    assert sub_1["comparison_base_eval_run_id"] is None
    assert sub_1["comparability"] == "NO_BASELINE"
    assert sub_1["gate_preview"]["verdict"] == "PASS"
    assert sub_1["gate_preview"]["source"] == "POLICY_PREVIEW"
    assert sub_1["workbench_path"] == f"/evaluations/{eval_1['id']}"

    # Verify zero CI cache attachment & full secret redaction in stored DB row.
    with app.state.sessions() as db:
        row_1 = db.get(EvalRun, eval_1["id"])
        assert row_1 is not None
        assert row_1.cache_key_sha256 is None
        assert row_1.verified_evidence_sha256 is None
    cases_page = _req(client, admin_headers, "GET", f"/eval-runs/{eval_1['id']}/cases", 200).json()
    serialized_cases = json.dumps(cases_page)
    assert secret_leak not in serialized_cases

    # Run 2: critical regression on order-1024 with IDENTICAL inline cases -> reuses DatasetVersion -> DIRECT!
    report_v2 = _make_wire_v1_report(
        cases_spec,
        {
            "order-1024": {
                "passed": False,
                "actual_output": {"order_id": "UNKNOWN", "answer": "I could not find your order."},
                "tools": [],
                "custom_score": "0.500000",
                "failure_reason": "STRUCTURED_ASSERTION_FAILED",
            },
            "refund-policy": {
                "passed": True,
                "actual_output": {"window_days": 30, "answer": "Refunds are accepted within 30 days."},
                "tools": [],
                "custom_score": "1.000000",
            },
        },
        prompt_version="prompt-v2",
    )
    sub_2 = _req(
        client,
        op_headers,
        "POST",
        f"/projects/{project_id}/local-eval-runs",
        201,
        headers={"Idempotency-Key": "sdk-run-2"},
        json={
            "suite_name": "order-support-smoke",
            "branch": "feat/prompt-tune",
            "dataset": {"name": "order-support-smoke", "cases": cases_spec},
            "report": report_v2,
        },
    ).json()

    eval_2 = sub_2["eval_run"]
    assert sub_2["dataset_version_id"] == sub_1["dataset_version_id"]
    assert sub_2["comparison_base_eval_run_id"] == eval_1["id"]
    assert sub_2["comparability"] == "DIRECT"
    assert sub_2["gate_preview"]["verdict"] == "FAIL"
    assert (
        sub_2["workbench_path"]
        == f"/projects/{project_id}/comparison?base_run_id={eval_1['id']}&target_run_id={eval_2['id']}"
    )

    # Immediately queryable in P0 #1 Side-by-Side Diff Workbench (`GET /compare` & `GET /case-diff`)!
    cmp = _req(
        client,
        op_headers,
        "GET",
        f"/projects/{project_id}/compare",
        200,
        params={"base_run_id": eval_1["id"], "target_run_id": eval_2["id"]},
    ).json()
    assert cmp["comparability"] == "DIRECT"
    assert cmp["transition_counts"]["pass_to_fail"] == 1
    assert cmp["transition_counts"]["critical_regressions"] == 1

    diff = _req(
        client,
        op_headers,
        "GET",
        f"/projects/{project_id}/case-diff",
        200,
        params={
            "base_run_id": eval_1["id"],
            "target_run_id": eval_2["id"],
            "transition": "PASS_TO_FAIL",
        },
    ).json()
    assert diff["total"] == 1
    assert diff["items"][0]["case_key"] == "order-1024"
    assert diff["items"][0]["transition_kind"] == "PASS_TO_FAIL"
    assert any(
        a["attribution_reason"] == "CRITICAL_CASE_NOT_PASSED"
        for a in diff["items"][0]["gate_attributions"]
    )

    # Human-published dataset governance guard: machine token (`aof_tok_...`) cannot append
    # a new modified inline version onto a human-attested dataset!
    human_ds = _req(
        client,
        admin_headers,
        "POST",
        "/datasets",
        201,
        json={
            "project_id": project_id,
            "name": "golden-human-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    ).json()
    _req(
        client,
        admin_headers,
        "POST",
        f"/datasets/{human_ds['id']}/versions/import",
        201,
        json={"version_tag": "v1", "cases": cases_spec[:1]},
    )
    gov_reject = _req(
        client,
        op_headers,
        "POST",
        f"/projects/{project_id}/local-eval-runs",
        403,
        json={
            "suite_name": "attempt-mutate-golden",
            "dataset": {"name": "golden-human-ds", "cases": cases_spec},
            "report": report_v1,
        },
    ).json()
    assert gov_reject["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"


def test_local_sdk_runs_fail_closed_for_baseline_pinning_releases_and_ci_retry(pipeline):
    app, client, headers, _, trigger, _, _ = pipeline
    seed_ci_run = trigger()
    project_id = seed_ci_run["project_id"]

    cases_spec = [
        {
            "case_key": "smoke-1",
            "category": "general",
            "tags_json": ["local"],
            "is_critical": True,
            "input_json": {"query": "ping"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["reply"], "value": "pong"}],
                }
            },
            "expected_tools_json": [],
            "expected_contexts_json": None,
        }
    ]
    local_sub = _req(
        client,
        headers,
        "POST",
        f"/projects/{project_id}/local-eval-runs",
        201,
        json={
            "suite_name": "smoke",
            "branch": "main",
            "commit_sha": seed_ci_run["commit_sha"],
            "dataset": {"name": "local-smoke", "cases": cases_spec},
            "report": _make_wire_v1_report(
                cases_spec,
                {
                    "smoke-1": {
                        "passed": True,
                        "actual_output": {"reply": "pong"},
                        "tools": [],
                    }
                },
                commit_sha=seed_ci_run["commit_sha"],
            ),
        },
    ).json()
    local_eval_id = local_sub["eval_run"]["id"]
    local_pipe_id = local_sub["pipeline_run_id"]

    # 1. Fail-Closed: Cannot pin LOCAL_SDK EvalRun as Project Baseline.
    fresh_proj = _req(client, headers, "GET", f"/projects/{project_id}", 200).json()
    pin_resp = _req(
        client,
        headers,
        "PATCH",
        f"/projects/{project_id}",
        409,
        json={
            "baseline_eval_run_id": local_eval_id,
            "version_no": fresh_proj["version_no"],
        },
    ).json()
    assert pin_resp["error"]["code"] == "BASELINE_INELIGIBLE"

    # 2. Fail-Closed: Cannot retry LOCAL_SDK PipelineRun on Jenkins CI.
    _req(
        client,
        headers,
        "POST",
        f"/runs/{local_pipe_id}/retry",
        409,
        headers={"Idempotency-Key": "retry-local-sdk"},
        json={},
    )

    # 3. Fail-Closed: Cannot create a Release from a LOCAL_SDK PipelineRun even on a STANDARD
    # environment with minimum_evidence_trust = UNVERIFIED or SELF_REPORTED!
    env = _req(
        client,
        headers,
        "POST",
        f"/projects/{project_id}/environments",
        201,
        json={
            "name": "dev-local-compose",
            "deploy_mode": "REPO_COMPOSE",
            "target_type": "LOCAL_COMPOSE",
            "compose_file": "docker-compose.yml",
            "entry_service": "app",
            "container_port": 8080,
            "probe_mode": "HTTP",
            "health_path": "/health",
            "require_manual_approval": False,
            "protection_level": "STANDARD",
            "minimum_evidence_trust": "UNVERIFIED",
            "require_evaluation": False,
            "allow_skipped_gate": True,
        },
    ).json()
    rel_resp = _req(
        client,
        headers,
        "POST",
        f"/projects/{project_id}/releases",
        409,
        headers={"Idempotency-Key": "rel-from-local-sdk"},
        json={
            "environment_id": env["id"],
            "pipeline_run_id": local_pipe_id,
        },
    ).json()
    assert rel_resp["error"]["code"] in ("UNTRUSTED_EXECUTION_AUTHORITY", "GATE_BLOCKED")
