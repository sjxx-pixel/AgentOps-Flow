"""Tests for eval_executions, input-only ARTIFACT delivery, Wire v2 attestation, and Ed25519 verification."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
from typing import Any, Callable

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.ci import job_xml
from app.adapters.eval.deterministic_provider import (
    HttpSUTTarget,
    SUTTarget,
    compute_full_dataset_sha256,
    compute_projected_inputs_sha256,
    json_strict_equal,
    project_sut_request,
    score_deterministic_case,
)
from app.adapters.generator import (
    TEMPLATE_VERSION,
    DeclarativeJenkinsfileGenerator,
    JenkinsBlueprintSpec,
)
from app.adapters.protocols import EvalBinding
from app.core.attestation import (
    LocalEd25519Signer,
    canonical_manifest_bytes,
    load_or_bootstrap_verifier_public_key,
    manifest_digest,
)
from app.core.context import AccessContext, Principal
from app.core.redaction import Redactor
from app.core.statistics import nearest_rank_percentile
from app.domains.evaluations import datasets as ds, executions as execs, runs as eval_runs
from app.domains.evaluations.dispatch import MAX_INLINE_BYTES, parameters
from app.domains.pipelines.reconciler import _dispatch_spec
from app.domains.quality_gates.policy import evaluate_run_gate as evaluate_gate
from app.models import (
    EvalExecution,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGatePolicy,
    User,
)
from app.models.base import new_id, utcnow


def build_signed_wire_v2_report(
    *,
    sut: SUTTarget,
    projected_cases: list[dict[str, Any]],
    expected_cases: dict[str, dict[str, Any]],
    signer: LocalEd25519Signer,
    execution_id: str,
    challenge: str,
    pipeline_run_id: str,
    dataset_version_id: str,
    authoritative_config_sha256: str,
    commit_sha: str,
    dataset_input_sha256: str | None = None,
    dataset_full_sha256: str | None = None,
    total_trials: int = 1,
    eval_config_hash: str | None = None,
    sut_artifact_sha256: str | None = None,
    tool_observer: Callable[[str, int], list[dict[str, Any]] | None] | None = None,
    context_observer: Callable[[str, int], list[str] | None] | None = None,
    call_records: list[dict[str, Any]] | None = None,
    model_config_json: dict[str, Any] | None = None,
    extra_case_metrics: Callable[[str, int, dict[str, Any]], dict[str, Any]] | None = None,
    extra_case_evidence: Callable[[str, int, dict[str, Any]], dict[str, Any]] | None = None,
) -> bytes:
    """Test helper: invoke isolated SUTTarget, score deterministically, and sign a Wire v2 envelope."""
    ordered = sorted(projected_cases, key=lambda c: c["case_key"])
    input_sha = dataset_input_sha256 or compute_projected_inputs_sha256(ordered)
    full_sha = dataset_full_sha256 or compute_full_dataset_sha256(expected_cases)
    observations: list[dict[str, Any]] = []
    cases_out: list[dict[str, Any]] = []
    latencies: list[Decimal] = []
    metric_totals: dict[str, list[Decimal]] = {}
    any_error = False

    for pc in ordered:
        ck = pc["case_key"]
        exp = expected_cases[ck]
        trial_entries: list[dict[str, Any]] = []
        case_statuses: list[str] = []
        case_reasons: list[str] = []
        last_scores: dict[str, Any] = {}
        last_tools: list[dict[str, Any]] | None = None
        last_ev: dict[str, Any] = {}
        for t_idx in range(1, total_trials + 1):
            resp = sut.invoke(pc)
            req_bytes = resp.request_body or canonical_manifest_bytes(pc)
            parsed = resp.parsed if isinstance(resp.parsed, dict) else {}
            act_out = parsed.get("actual_output", parsed) if resp.error is None else None
            act_tools = (
                tool_observer(ck, t_idx)
                if tool_observer is not None
                else parsed.get("actual_tools")
            )
            ret_ctx = (
                context_observer(ck, t_idx)
                if context_observer is not None
                else parsed.get("retrieved_contexts")
            )
            obs_row = {
                "case_key": ck,
                "trial_index": t_idx,
                "input_hash": pc["input_hash"],
                "request_sha256": hashlib.sha256(req_bytes).hexdigest(),
                "response_sha256": hashlib.sha256(resp.raw_body).hexdigest(),
                "observed_latency_ms": "1.000000",
                "status_code": resp.status_code,
                "actual_output": act_out,
                "actual_tools": act_tools,
                "retrieved_contexts": ret_ctx,
                "error": resp.error,
            }
            observations.append(obs_row)
            latencies.append(Decimal("1.000000"))

            t_status, t_scores, t_reason = score_deterministic_case(obs_row, exp)
            if extra_case_metrics is not None:
                t_scores.update(extra_case_metrics(ck, t_idx, obs_row))
            t_ev: dict[str, Any] = {"actual_output": act_out}
            if extra_case_evidence is not None:
                t_ev.update(extra_case_evidence(ck, t_idx, obs_row))
            if t_status == "ERROR":
                any_error = True
            case_statuses.append(t_status)
            if t_reason:
                case_reasons.append(t_reason)
            last_scores = dict(t_scores)
            last_tools = act_tools
            last_ev = t_ev
            if total_trials > 1:
                trial_entries.append(
                    {
                        "trial_index": t_idx,
                        "status": t_status,
                        "metric_scores_json": dict(t_scores),
                        "failure_reason": t_reason,
                    }
                )
            for mk, mv in t_scores.items():
                if mv is not None:
                    metric_totals.setdefault(mk, []).append(Decimal(str(mv)))

        rank = {"ERROR": 0, "FAIL": 1, "SKIPPED": 2, "PASS": 3}
        final_status = min(case_statuses, key=lambda s: rank.get(s, 0))
        final_ev = dict(last_ev)
        if total_trials > 1:
            final_ev["aof_trials"] = trial_entries
        cases_out.append(
            {
                "case_key": ck,
                "input_hash": pc["input_hash"],
                "status": final_status,
                "actual_output_artifact_id": None,
                "metric_scores_json": last_scores,
                "actual_tools_json": last_tools,
                "latency_ms": "1.000000",
                "tokens": None,
                "cost_usd": None,
                "failure_reason": ("; ".join(dict.fromkeys(case_reasons)) or None)
                if final_status != "PASS"
                else None,
                "evidence_json": final_ev,
            }
        )

    run_metrics = {
        mk: str((sum(vals, Decimal("0")) / Decimal(len(vals))).quantize(Decimal("0.000001")))
        for mk, vals in sorted(metric_totals.items())
    }
    env_fp: dict[str, Any] = {}
    if sut_artifact_sha256:
        env_fp["sut_artifact_sha256"] = sut_artifact_sha256
    if total_trials > 1:
        env_fp["aof_sampling"] = {
            "version": 1,
            "total_trials": total_trials,
            "eval_concurrency": 1,
            "aggregation_policy": "strict-v1",
        }
    run_doc = {
        "pipeline_run_id": pipeline_run_id,
        "commit_sha": commit_sha,
        "dataset_version_id": dataset_version_id,
        "prompt_version": None,
        "evaluator_type": "deterministic",
        "evaluator_version": "1.0.0",
        "eval_config_hash": eval_config_hash or manifest_digest({"evaluator": "deterministic", "v": "1.0.0"}),
        "model_config_json": model_config_json,
        "env_fingerprint_json": env_fp or None,
        "trial_index": 1,
        "total_trials": total_trials,
        "metrics_json": run_metrics if not any_error else None,
        "p50_latency_ms": nearest_rank_percentile(latencies, 50),
        "p95_latency_ms": nearest_rank_percentile(latencies, 95),
        "prompt_tokens": None,
        "completion_tokens": None,
        "estimated_cost_usd": None,
        "status": "ERROR" if any_error else "COMPLETED",
        "failure_reason": "One or more Eval Cases errored" if any_error else None,
    }
    payload_doc: dict[str, Any] = {
        "schema_version": 2,
        "run": run_doc,
        "cases": cases_out,
    }
    if call_records is not None:
        payload_doc["call_records"] = call_records
    signed_at = utcnow().isoformat()
    manifest_body = {
        "schema_version": 2,
        "execution_id": execution_id,
        "challenge": challenge,
        "dataset_input_sha256": input_sha,
        "dataset_full_sha256": full_sha,
        "authoritative_config_sha256": authoritative_config_sha256,
        "observations_sha256": manifest_digest(observations),
        "report_payload_sha256": manifest_digest(payload_doc),
        "signed_at": signed_at,
    }
    sig = signer.sign_manifest(manifest_body)
    envelope: dict[str, Any] = {
        **payload_doc,
        "observations": observations,
        "attestation": {
            "execution_id": execution_id,
            "challenge": challenge,
            "dataset_input_sha256": input_sha,
            "dataset_full_sha256": full_sha,
            "authoritative_config_sha256": authoritative_config_sha256,
            "observations_sha256": manifest_body["observations_sha256"],
            "report_payload_sha256": manifest_body["report_payload_sha256"],
            "algorithm": "ed25519",
            "key_id": signer.key_id,
            "signature": sig,
            "signed_at": signed_at,
        },
    }
    return canonical_manifest_bytes(envelope)


def _setup_project_and_run(
    app,
    *,
    dataset_version_id: str | None = None,
    total_trials: int = 1,
    execution_mode: str = "PLATFORM_ATTESTED",
    eval_enabled: bool = True,
    run_status: str = "RUNNING",
) -> tuple[str, str, str]:
    wid = app.state.bootstrap_workspace_id
    with Session(app.state.engine) as db:
        project = Project(
            workspace_id=wid,
            name="Attested Eval Demo",
            slug=f"attested-{new_id()[:8]}",
            provider="local",
            repository_url="file:///mnt/demo-repos/attested-demo",
            default_branch="main",
        )
        db.add(project)
        db.flush()
        eval_params: dict[str, Any] = {
            "total_trials": total_trials,
            "execution_mode": execution_mode,
        }
        if dataset_version_id is not None:
            eval_params["dataset_version_id"] = dataset_version_id
        bp = PipelineBlueprint(
            workspace_id=wid,
            project_id=project.id,
            revision=1,
            stage_config_json={
                "stages": [
                    {"key": "checkout", "enabled": True, "parameters": {}},
                    {"key": "eval", "enabled": eval_enabled, "parameters": eval_params},
                ]
            },
            template_version="1",
            rendered_jenkinsfile="pipeline {}",
            existing_jenkinsfile_mode="GENERATED",
        )
        policy = QualityGatePolicy(
            workspace_id=wid,
            project_id=project.id,
            revision=1,
            rules_json=[
                {
                    "id": "exact-match-min",
                    "source": "EVAL",
                    "metric": "ExactMatch",
                    "comparison": "GE",
                    "threshold": "0.800000",
                    "severity": "BLOCK",
                }
            ],
            enabled=True,
        )
        db.add_all([bp, policy])
        db.flush()
        run = PipelineRun(
            workspace_id=wid,
            project_id=project.id,
            blueprint_id=bp.id,
            policy_id=policy.id,
            client_run_token=new_id(),
            commit_sha="a" * 40,
            branch="main",
            parameters_json={},
            status=run_status,
            trigger_type="MANUAL",
        )
        db.add(run)
        db.commit()
        return project.id, bp.id, run.id


def _bind_dataset_to_blueprint(app, bp_id: str, version_id: str, **extra_params):
    with Session(app.state.engine) as db:
        bp = db.scalar(select(PipelineBlueprint).where(PipelineBlueprint.id == bp_id))
        assert bp is not None
        cfg = json.loads(json.dumps(bp.stage_config_json))
        for stage in cfg["stages"]:
            if stage["key"] == "eval":
                stage["enabled"] = True
                stage["parameters"]["dataset_version_id"] = version_id
                stage["parameters"].update(extra_params)
        bp.stage_config_json = cfg
        db.commit()


def _create_dataset_and_version(client, headers, project_id, cases: list[dict[str, Any]], tag="v1"):
    r_ds = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": project_id,
            "name": f"ds-{tag}-{len(cases)}-{new_id()[:6]}",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
    )
    assert r_ds.status_code == 201, r_ds.text
    dataset_id = r_ds.json()["id"]
    r_ver = client.post(
        f"/api/v1/datasets/{dataset_id}/versions/import",
        headers=headers,
        json={"version_tag": tag, "cases": cases},
    )
    assert r_ver.status_code in (200, 201), r_ver.text
    return dataset_id, r_ver.json()["id"], r_ver.json()["content_sha256"]


def _sample_cases() -> list[dict[str, Any]]:
    return [
        {
            "case_key": "case-1",
            "category": "qa",
            "tags_json": ["core"],
            "is_critical": True,
            "input_json": {"question": "2+2?"},
            "expected_output_json": {"answer": "4"},
            "expected_tools_json": [{"name": "calc", "arguments": {"expr": "2+2"}}],
            "expected_contexts_json": ["doc-math-1"],
        },
        {
            "case_key": "case-2",
            "category": "qa",
            "tags_json": ["core"],
            "is_critical": False,
            "input_json": {"question": "capital of france?"},
            "expected_output_json": {"answer": "Paris"},
            "expected_tools_json": None,
            "expected_contexts_json": ["doc-geo-1"],
        },
    ]


def _isolated_verifier_signer(app) -> LocalEd25519Signer:
    """Create an isolated verifier Ed25519 signer and register ONLY its public key with the Control Plane."""
    assert not hasattr(app.state, "eval_signer")
    assert app.state.active_verifier_key_id is not None
    signer = LocalEd25519Signer.generate()
    app.state.eval_verifier_keys.register(signer.public_key)
    app.state.active_verifier_key_id = signer.key_id
    return signer


def test_http_sut_isolation_and_public_key_bootstrap(tmp_path):
    """Remote HTTP SUT rejected by default; pub-key bootstrap needs no private key; event-loop safe."""
    with pytest.raises(ValueError, match="Remote SUT endpoints"):
        HttpSUTTarget("https://93.184.216.34")

    pub_only_dir = tmp_path / "pub_only"
    pub_only_dir.mkdir()
    standalone_signer = LocalEd25519Signer.generate()
    (pub_only_dir / "eval_verifier_ed25519.pub").write_bytes(standalone_signer.public_key_pem)
    loaded_kid, _ = load_or_bootstrap_verifier_public_key(
        pub_only_dir / "eval_verifier_ed25519.key"
    )
    assert loaded_kid == standalone_signer.key_id
    assert not (pub_only_dir / "eval_verifier_ed25519.key").exists()

    async def _invoke_inside_loop():
        loop_sut = HttpSUTTarget(
            "http://127.0.0.1:9999",
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"actual_output": "ok"})),
        )
        return loop_sut.invoke(
            {"case_key": "loop-1", "input_json": {"q": "hi"}, "input_hash": ds.digest({"q": "hi"})}
        )

    loop_resp = asyncio.run(_invoke_inside_loop())
    assert loop_resp.error is None and loop_resp.parsed == {"actual_output": "ok"}

    projected = project_sut_request(
        {
            "case_key": "c1",
            "input_json": {"q": "hi"},
            "input_hash": ds.digest({"q": "hi"}),
            "expected_output_json": {"secret": "CANARY"},
        }
    )
    assert set(projected.keys()) == {"case_key", "input_hash", "input_json"}
    assert "CANARY" not in json.dumps(projected)


def test_deterministic_scoring_percentiles_and_strict_equality():
    """Fail closed on empty expectations, exact nearest-rank P95, strict JSON equality, and tool arg checks."""
    assert nearest_rank_percentile([Decimal("1"), Decimal("100")], 95) == "100.000000"
    assert nearest_rank_percentile([Decimal("1"), Decimal("100")], 50) == "1.000000"

    assert not json_strict_equal(True, 1)
    assert not json_strict_equal(False, 0)
    assert not json_strict_equal({"v": True}, {"v": 1})
    assert json_strict_equal({"v": True, "n": 1}, {"v": True, "n": 1})

    # Zero expectations -> ERROR (never fabricated PASS)
    st, sc, rsn = score_deterministic_case(
        {"actual_output": "arbitrary"},
        {"expected_output_json": None, "expected_tools_json": None, "expected_contexts_json": None},
    )
    assert st == "ERROR" and rsn == "NO_APPLICABLE_ASSERTIONS" and sc == {}

    # Missing tool observation on negative expectation ([]) -> ERROR
    st_t, _, rsn_t = score_deterministic_case(
        {"actual_output": "ok", "actual_tools": None},
        {"expected_output_json": None, "expected_tools_json": [], "expected_contexts_json": None},
    )
    assert st_t == "ERROR" and rsn_t == "MISSING_TOOL_OBSERVATION"

    # Wrong tool arguments -> FAIL ToolSequenceMatch
    st_a, sc_a, _ = score_deterministic_case(
        {
            "actual_output": "18",
            "actual_tools": [{"name": "calc", "arguments": {"expr": "9+9"}, "result": 18}],
        },
        {
            "expected_output_json": None,
            "expected_tools_json": [{"name": "calc", "arguments": {"expr": "2+2"}}],
            "expected_contexts_json": None,
        },
    )
    assert st_a == "FAIL" and sc_a["ToolSequenceMatch"] == "0.000000"

    # Tampered reference changes dataset_full_sha256
    orig = _sample_cases()
    orig_map = {c["case_key"]: c for c in orig}
    sub_map = json.loads(json.dumps(orig_map))
    sub_map["case-1"]["expected_output_json"] = {"answer": "TAMPERED"}
    assert compute_full_dataset_sha256(orig_map) != compute_full_dataset_sha256(sub_map)


def test_end_to_end_attested_execution_http_sut_and_anti_replay(authenticated):
    """Full issue -> workspace-scoped input-only fetch -> HTTP SUT -> Ed25519 Wire v2 submit -> GateEngine -> anti-replay."""
    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases()
    _, version_id, dataset_full_sha = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-attested"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id)

    r_issue = client.post(
        "/api/v1/eval-executions",
        headers=headers,
        json={
            "pipeline_run_id": run_id,
            "dataset_version_id": version_id,
            "execution_mode": "PLATFORM_ATTESTED",
            "ttl_seconds": 600,
        },
    )
    assert r_issue.status_code == 201, r_issue.text
    issued = r_issue.json()
    exec_id = issued["id"]
    challenge = issued["challenge"]
    fetch_token = issued["input_fetch_token"]
    assert issued["status"] == "ISSUED"
    assert issued["verifier_key_id"] == verifier_signer.key_id

    r_get = client.get(f"/api/v1/eval-executions/{exec_id}", headers=headers)
    assert r_get.status_code == 200
    assert "challenge" not in r_get.json()
    assert "input_fetch_token" not in r_get.json()

    assert (
        client.get(
            f"/api/v1/eval-executions/{exec_id}/dataset-inputs",
            headers={"X-AOF-Execution-Token": fetch_token},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/eval-executions/{exec_id}/dataset-inputs",
            headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": "wrong-token"},
        ).status_code
        == 403
    )

    r_inputs = client.get(
        f"/api/v1/eval-executions/{exec_id}/dataset-inputs",
        headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": fetch_token},
    )
    assert r_inputs.status_code == 200, r_inputs.text
    assert r_inputs.headers["X-AOF-Content-SHA256"] == issued["dataset_input_sha256"]
    projected_cases = [json.loads(line) for line in r_inputs.text.splitlines() if line.strip()]
    assert len(projected_cases) == 2
    for pc in projected_cases:
        assert "expected_output_json" not in pc
        assert "expected_tools_json" not in pc
        assert "expected_contexts_json" not in pc

    def sut_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert set(body.keys()) == {"case_key", "input_hash", "input_json"}
        if body["case_key"] == "case-1":
            return httpx.Response(
                200,
                json={
                    "actual_output": {"answer": "4"},
                    "actual_tools": [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}],
                    "retrieved_contexts": ["doc-math-1"],
                },
            )
        return httpx.Response(
            200,
            json={
                "actual_output": {"answer": "Paris"},
                "actual_tools": None,
                "retrieved_contexts": ["doc-geo-1"],
            },
        )

    sut = HttpSUTTarget("http://127.0.0.1:18999", transport=httpx.MockTransport(sut_handler))
    expected_map = {c["case_key"]: c for c in cases}
    signed_report = build_signed_wire_v2_report(
        sut=sut,
        projected_cases=projected_cases,
        expected_cases=expected_map,
        signer=verifier_signer,
        execution_id=exec_id,
        challenge=challenge,
        pipeline_run_id=run_id,
        dataset_version_id=version_id,
        dataset_input_sha256=issued["dataset_input_sha256"],
        dataset_full_sha256=dataset_full_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
    )

    # Manual /eval-runs/import MUST NOT elevate trust_level or consume execution
    r_manual = client.post(
        "/api/v1/eval-runs/import",
        headers={**headers, "Content-Type": "application/json"},
        content=signed_report,
    )
    assert r_manual.status_code == 201, r_manual.text
    manual_eval = r_manual.json()
    assert manual_eval["origin"] == "MANUAL_IMPORT"
    assert manual_eval["trust_level"] == "UNVERIFIED"
    assert manual_eval["execution_id"] is None

    # Direct attested submit consumes execution and sets trust_level=ATTESTED
    r_submit = client.post(
        f"/api/v1/eval-executions/{exec_id}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=signed_report,
    )
    assert r_submit.status_code == 201, r_submit.text
    attested = r_submit.json()
    assert attested["origin"] == "PLATFORM_RUNNER"
    assert attested["trust_level"] == "ATTESTED"
    assert attested["integrity_status"] == "VERIFIED"
    assert attested["wire_version"] == 2
    assert attested["execution_id"] == exec_id
    assert attested["evidence_manifest_sha256"] is not None
    assert attested["verified_at"] is not None
    assert attested["metrics_json"]["ExactMatch"] == "1.000000"
    assert attested["metrics_json"]["CriticalCasePassRate"] == "1.000000"

    with Session(app.state.engine) as db:
        actor_id = db.scalar(
            select(User.id).where(User.workspace_id == wid, User.subject == "system-reconciler")
        )
        gate_ctx = AccessContext(Principal(actor_id, wid, machine=True), wid, "admin", "corr-gate")
        pipe_row = db.scalar(select(PipelineRun).where(PipelineRun.id == run_id))
        pol_row = db.scalar(select(QualityGatePolicy).where(QualityGatePolicy.id == pipe_row.policy_id))
        eval_row = db.scalar(select(EvalRun).where(EvalRun.id == attested["id"]))
        decision, delivery = evaluate_gate(db, gate_ctx, pipe_row, pol_row, False, eval_row)
        assert decision.verdict == "PASS"
        assert delivery == "SUCCEEDED"

    # Anti-replay: second submit and post-consumption input fetch rejected (409)
    assert (
        client.post(
            f"/api/v1/eval-executions/{exec_id}/submit",
            headers={**headers, "Content-Type": "application/json"},
            content=signed_report,
        ).status_code
        == 409
    )
    assert (
        client.get(
            f"/api/v1/eval-executions/{exec_id}/dataset-inputs",
            headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": fetch_token},
        ).status_code
        == 409
    )


def test_attestation_rejects_tampering_wrong_key_wrong_challenge_expired_revoked_and_binding_drift(
    authenticated,
):
    """Rejects tampering, wrong key, wrong challenge, expiry, revocation, aborted run, and Wire v1 downgrade."""
    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases()
    _, version_id, dataset_full_sha = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-tamper"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id)
    expected_map = {c["case_key"]: c for c in cases}

    aborted_proj, aborted_bp_id, aborted_run_id = _setup_project_and_run(app, run_status="ABORTED")
    _, aborted_ver_id, _ = _create_dataset_and_version(
        client, headers, aborted_proj, cases, tag="v1-aborted"
    )
    _bind_dataset_to_blueprint(app, aborted_bp_id, aborted_ver_id)
    assert (
        client.post(
            "/api/v1/eval-executions",
            headers=headers,
            json={
                "pipeline_run_id": aborted_run_id,
                "dataset_version_id": aborted_ver_id,
                "execution_mode": "PLATFORM_ATTESTED",
            },
        ).status_code
        == 409
    )

    def issue_and_build(signer=None, override_challenge=None):
        with Session(app.state.engine) as db:
            for prev in db.scalars(
                select(EvalExecution).where(
                    EvalExecution.pipeline_run_id == run_id,
                    EvalExecution.status == "ISSUED",
                )
            ):
                prev.status = "REVOKED"
            db.commit()
        r_issue = client.post(
            "/api/v1/eval-executions",
            headers=headers,
            json={
                "pipeline_run_id": run_id,
                "dataset_version_id": version_id,
                "execution_mode": "PLATFORM_ATTESTED",
            },
        )
        assert r_issue.status_code == 201, r_issue.text
        issued = r_issue.json()
        r_in = client.get(
            f"/api/v1/eval-executions/{issued['id']}/dataset-inputs",
            headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": issued["input_fetch_token"]},
        )
        projected = [json.loads(line) for line in r_in.text.splitlines() if line.strip()]
        sut = HttpSUTTarget(
            "http://127.0.0.1:18999",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"actual_output": {"answer": "4"}})
            ),
        )
        raw = build_signed_wire_v2_report(
            sut=sut,
            projected_cases=projected,
            expected_cases=expected_map,
            signer=signer or verifier_signer,
            execution_id=issued["id"],
            challenge=override_challenge or issued["challenge"],
            pipeline_run_id=run_id,
            dataset_version_id=version_id,
            dataset_input_sha256=issued["dataset_input_sha256"],
            dataset_full_sha256=dataset_full_sha,
            authoritative_config_sha256=issued["authoritative_config_sha256"],
            commit_sha="a" * 40,
            tool_observer=lambda ck, _t: (
                [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
                if ck == "case-1"
                else None
            ),
            context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
        )
        assert json.loads(raw)["run"]["status"] == "COMPLETED"
        return issued, raw

    issued1, raw1 = issue_and_build()
    doc1 = json.loads(raw1)
    doc1["cases"][0]["metric_scores_json"]["ExactMatch"] = "0.500000"
    assert (
        client.post(
            f"/api/v1/eval-executions/{issued1['id']}/submit",
            headers={**headers, "Content-Type": "application/json"},
            content=json.dumps(doc1).encode(),
        ).status_code
        == 422
    )

    doc1_null = json.loads(raw1)
    doc1_null["attestation"] = None
    assert (
        client.post(
            f"/api/v1/eval-executions/{issued1['id']}/submit",
            headers={**headers, "Content-Type": "application/json"},
            content=json.dumps(doc1_null).encode(),
        ).status_code
        == 422
    )

    doc1b = json.loads(raw1)
    doc1b["observations"][0]["observed_latency_ms"] = "999.000000"
    assert (
        client.post(
            f"/api/v1/eval-executions/{issued1['id']}/submit",
            headers={**headers, "Content-Type": "application/json"},
            content=json.dumps(doc1b).encode(),
        ).status_code
        == 422
    )

    rogue_signer = LocalEd25519Signer.generate()
    issued2, raw2 = issue_and_build(signer=rogue_signer)
    r_rogue = client.post(
        f"/api/v1/eval-executions/{issued2['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=raw2,
    )
    assert r_rogue.status_code == 422 and "Unexpected verifier key_id" in r_rogue.text

    issued3, raw3 = issue_and_build(override_challenge="f" * 64)
    r_chal = client.post(
        f"/api/v1/eval-executions/{issued3['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=raw3,
    )
    assert r_chal.status_code == 422 and "CHALLENGE_MISMATCH" in r_chal.text

    issued4, raw4 = issue_and_build()
    r_rev = client.post(f"/api/v1/eval-executions/{issued4['id']}/revoke", headers=headers)
    assert r_rev.status_code == 200 and r_rev.json()["status"] == "REVOKED"
    assert (
        client.post(
            f"/api/v1/eval-executions/{issued4['id']}/submit",
            headers={**headers, "Content-Type": "application/json"},
            content=raw4,
        ).status_code
        == 409
    )

    issued5, _ = issue_and_build()
    with Session(app.state.engine) as db:
        row = db.scalar(select(EvalExecution).where(EvalExecution.id == issued5["id"]))
        assert row is not None
        row.expires_at = utcnow() - timedelta(seconds=10)
        db.commit()
    assert (
        client.get(
            f"/api/v1/eval-executions/{issued5['id']}/dataset-inputs",
            headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": issued5["input_fetch_token"]},
        ).status_code
        == 410
    )
    with Session(app.state.engine) as db:
        refreshed = db.scalar(select(EvalExecution).where(EvalExecution.id == issued5["id"]))
        assert refreshed is not None and refreshed.status == "EXPIRED"

    with Session(app.state.engine) as db:
        actor_id = db.scalar(
            select(User.id).where(User.workspace_id == wid, User.subject == "system-reconciler")
        )
        ctx = AccessContext(Principal(actor_id, wid, machine=True), wid, "admin", "corr-1")
        row = eval_runs.import_report(
            db,
            ctx,
            raw2,
            EvalBinding(run_id, version_id, 1),
            Redactor(),
            scheduled=True,
            stage={"dataset_version_id": version_id, "execution_mode": "PLATFORM_ATTESTED"},
            verifier_keys=app.state.eval_verifier_keys,
        )
        assert row.status == "ERROR"
        assert row.failure_reason == "ATTESTATION_FAILED"
        assert row.origin == "REPOSITORY_RUNNER"
        assert row.trust_level == "UNVERIFIED"
        assert row.integrity_status == "FAILED"
        assert row.execution_id is None


def test_large_dataset_artifact_delivery_preflight_and_jenkinsfile_rendering(authenticated):
    """>96 KiB dataset passes preflight, switches to ARTIFACT on dispatch, and Jenkinsfile renders aof_eval_runner.py."""
    app, client, headers = authenticated
    _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)

    big_text = "x" * 2048
    large_cases = [
        {
            "case_key": f"large-{i:03d}",
            "category": "qa",
            "tags_json": ["large"],
            "is_critical": i == 0,
            "input_json": {"prompt": f"{i}:{big_text}"},
            "expected_output_json": {"answer": f"SECRET_ANSWER_{i}"},
            "expected_tools_json": None,
            "expected_contexts_json": None,
        }
        for i in range(60)
    ]
    _, version_id, _ = _create_dataset_and_version(
        client, headers, project_id, large_cases, tag="v1-large"
    )
    assert sum(len(ds.canonical(c)) + 1 for c in large_cases) > MAX_INLINE_BYTES
    _bind_dataset_to_blueprint(app, bp_id, version_id, execution_mode="PLATFORM_ATTESTED")

    with Session(app.state.engine) as db:
        actor_id = db.scalar(
            select(User.id).where(User.workspace_id == wid, User.subject == "system-reconciler")
        )
        ctx = AccessContext(Principal(actor_id, wid, machine=True), wid, "admin", "corr-a19")
        run = db.scalar(select(PipelineRun).where(PipelineRun.id == run_id))
        bp = db.scalar(select(PipelineBlueprint).where(PipelineBlueprint.id == run.blueprint_id))
        assert run is not None and bp is not None

        rendered = DeclarativeJenkinsfileGenerator().render(
            ctx,
            JenkinsBlueprintSpec(
                stages=tuple(bp.stage_config_json["stages"]),
                jenkinsfile_mode="GENERATED",
                template_revision=TEMPLATE_VERSION,
                repository_url="file:///mnt/demo-repos/attested-demo",
                stack={"languages": ["python"], "frameworks": [], "package_managers": [], "test_runners": [], "container_manifests": [], "evidence": []},
                commit_sha="a" * 40,
                existing_jenkinsfile=None,
            ),
        )
        assert "AOF_DATASET_DELIVERY_MODE" in rendered.text
        assert "/opt/aof/aof_eval_runner.py" in rendered.text
        assert "password(name: 'AOF_EXECUTION_FETCH_TOKEN'" in rendered.text
        xml_bytes = job_xml(rendered.text, {"AOF_EXECUTION_FETCH_TOKEN": "tok", "AOF_EXECUTION_ID": "id"})
        assert b"PasswordParameterDefinition" in xml_bytes
        assert b"<hudson.model.PasswordParameterDefinition><name>AOF_EXECUTION_FETCH_TOKEN</name>" in xml_bytes

        pre = parameters(db, ctx, project_id, bp.stage_config_json, preflight=True)
        assert pre["AOF_DATASET_DELIVERY_MODE"] == "PREFLIGHT"

        prepared = execs.prepare_execution_inputs(
            db, ctx, run.id, version_id, execution_mode="PLATFORM_ATTESTED", allow_pre_dispatch=True
        )
        stored_art = execs.store_execution_inputs(ctx, prepared, app.state.artifacts)
        spec = _dispatch_spec(
            db,
            ctx,
            run,
            bp,
            state=app.state,
            prepared_exec=prepared,
            stored_exec_artifact=stored_art,
        )
        db.commit()

        assert spec.parameters["AOF_DATASET_DELIVERY_MODE"] == "ARTIFACT"
        assert spec.parameters["AOF_WORKSPACE_ID"] == wid
        assert spec.parameters["AOF_DATASET_JSONL_B64"] == ""
        exec_id = spec.parameters["AOF_EXECUTION_ID"]
        fetch_token = spec.parameters["AOF_EXECUTION_FETCH_TOKEN"]
        expected_sha = spec.parameters["AOF_DATASET_INPUT_SHA256"]
        assert run.execution_spec_sha256 is not None

    r_fetch = client.get(
        f"/api/v1/eval-executions/{exec_id}/dataset-inputs",
        headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": fetch_token},
    )
    assert r_fetch.status_code == 200, r_fetch.text
    assert r_fetch.headers["X-AOF-Content-SHA256"] == expected_sha
    assert len(r_fetch.content) > MAX_INLINE_BYTES
    assert "SECRET_ANSWER_" not in r_fetch.text
    assert len(r_fetch.text.splitlines()) == 60


def test_reconcile_once_dispatches_platform_attested_cleanly(authenticated):
    """reconcile_once() dispatches PLATFORM_ATTESTED cleanly and single-use challenge claim works."""
    from unittest.mock import MagicMock
    from app.adapters.protocols import ExecutionRef
    from app.reconciliation import reconcile_once

    app, client, headers = authenticated
    _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app, run_status="CREATED")
    cases = _sample_cases()
    _, version_id, _ = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-reconcile"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id, execution_mode="PLATFORM_ATTESTED")

    mock_ci = MagicMock()
    mock_ci.dispatch.return_value = ExecutionRef("ctrl-1", "tok", "q-1", 1)
    app.state.ci = mock_ci

    reconcile_once(app)

    assert mock_ci.dispatch.call_count == 1
    dispatched_spec = mock_ci.dispatch.call_args.args[1]
    assert dispatched_spec.parameters["AOF_DATASET_DELIVERY_MODE"] == "ARTIFACT"
    exec_id = dispatched_spec.parameters["AOF_EXECUTION_ID"]

    with Session(app.state.engine) as db:
        run = db.scalar(select(PipelineRun).where(PipelineRun.id == run_id))
        assert run is not None
        assert run.status == "QUEUED"
        assert run.execution_spec_sha256 is not None
        assert (run.eval_plan_json or {}).get("authoritative_execution_id") == exec_id
        ex = db.scalar(select(EvalExecution).where(EvalExecution.id == exec_id))
        assert ex is not None and ex.status == "ISSUED" and ex.workspace_id == wid
        assert ex.sealed_challenge is not None

    r_claim = client.post(f"/api/v1/eval-executions/{exec_id}/claim-challenge", headers=headers)
    assert r_claim.status_code == 200, r_claim.text
    assert r_claim.headers["Cache-Control"] == "no-store"
    assert len(r_claim.json()["challenge"]) == 64
    assert (
        client.post(f"/api/v1/eval-executions/{exec_id}/claim-challenge", headers=headers).status_code
        == 409
    )


def test_direct_attested_submit_attaches_cache_key_and_verified_evidence_digest(authenticated):
    """Direct /submit attaches cache_key_sha256 & verified_evidence_sha256 identically to scheduled import."""
    from app.domains.evaluations.dispatch import plan_evaluation
    from app.models import EvalCallRecord, EvalCaseResult

    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases()
    _, version_id, dataset_full_sha = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-attested-cache"
    )
    sut_sha = "d" * 64
    _bind_dataset_to_blueprint(
        app,
        bp_id,
        version_id,
        execution_mode="PLATFORM_ATTESTED",
        allow_cache=True,
        sut_artifact_sha256=sut_sha,
    )

    with Session(app.state.engine) as db:
        actor_id = db.scalar(select(User.id).where(User.workspace_id == wid, User.subject == "admin"))
        ctx = AccessContext(Principal(actor_id, wid), wid, "admin", new_id())
        bp = db.scalar(select(PipelineBlueprint).where(PipelineBlueprint.id == bp_id))
        run = db.scalar(select(PipelineRun).where(PipelineRun.id == run_id))
        assert bp is not None and run is not None
        run.eval_plan_json = plan_evaluation(
            db, ctx, project_id, run.commit_sha, bp.stage_config_json, []
        )
        assert run.eval_plan_json["cache_decision"] == "MISS"
        db.commit()

    issued = client.post(
        "/api/v1/eval-executions",
        headers=headers,
        json={"pipeline_run_id": run_id, "dataset_version_id": version_id},
    ).json()
    inputs_resp = client.get(
        f"/api/v1/eval-executions/{issued['id']}/dataset-inputs",
        headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": issued["input_fetch_token"]},
    )
    projected = [json.loads(line) for line in inputs_resp.text.splitlines() if line.strip()]
    expected_map = {c["case_key"]: c for c in cases}
    sut = HttpSUTTarget(
        "http://127.0.0.1:18999",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"actual_output": {"answer": "4"}})
        ),
    )
    raw = build_signed_wire_v2_report(
        sut=sut,
        projected_cases=projected,
        expected_cases=expected_map,
        signer=verifier_signer,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        pipeline_run_id=run_id,
        dataset_version_id=version_id,
        dataset_input_sha256=issued["dataset_input_sha256"],
        dataset_full_sha256=dataset_full_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        sut_artifact_sha256=sut_sha,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    )
    r_sub = client.post(
        f"/api/v1/eval-executions/{issued['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=raw,
    )
    assert r_sub.status_code == 201, r_sub.text

    with Session(app.state.engine) as db:
        row = db.scalar(select(EvalRun).where(EvalRun.id == r_sub.json()["id"]))
        assert row is not None
        assert row.origin == "PLATFORM_RUNNER" and row.trust_level == "ATTESTED"
        assert row.cache_key_sha256 is not None
        assert row.verified_evidence_sha256 is not None
        case_rows = list(db.scalars(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == row.id)))
        call_rows = list(db.scalars(select(EvalCallRecord).where(EvalCallRecord.eval_run_id == row.id)))
        assert row.verified_evidence_sha256 == eval_runs.evidence_digest(row, case_rows, call_rows)


def test_scheduled_import_preserves_schema_detail_and_guards_execution_on_aggregate_error(
    authenticated, monkeypatch
):
    """Redact before truncating, guard autoflush rollback, preserve 409 precedence, and block side effects on aggregate() failure."""
    from unittest.mock import MagicMock

    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases()
    _, version_id, _ = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-schema-err"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id, execution_mode="PLATFORM_ATTESTED")

    bad_v1 = {
        "schema_version": 1,
        "run": {
            "pipeline_run_id": run_id,
            "commit_sha": "a" * 40,
            "dataset_version_id": version_id,
            "prompt_version": None,
            "evaluator_type": "custom",
            "evaluator_version": "1",
            "eval_config_hash": "0" * 64,
            "model_config_json": {"mode": "deterministic"},
            "env_fingerprint_json": {},
            "trial_index": 1,
            "total_trials": 1,
            "metrics_json": {"ExactMatch": "0.000000"},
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
                "case_key": c["case_key"],
                "input_hash": ds.digest(c["input_json"]),
                "status": "FAIL",
                "actual_output_artifact_id": None,
                "metric_scores_json": {"ExactMatch": "0.000000"},
                "actual_tools_json": None,
                "latency_ms": None,
                "tokens": None,
                "cost_usd": None,
                "failure_reason": None,
                "evidence_json": {},
            }
            for c in cases
        ],
    }
    with Session(app.state.engine) as db:
        actor_id = db.scalar(select(User.id).where(User.workspace_id == wid, User.subject == "admin"))
        ctx = AccessContext(Principal(actor_id, wid), wid, "admin", new_id())
        err_row = eval_runs.import_report(
            db,
            ctx,
            json.dumps(bad_v1).encode(),
            EvalBinding(run_id, version_id, 1),
            Redactor(["SECRET_SHOULD_REDACT"]),
            scheduled=True,
            stage={"dataset_version_id": version_id},
        )
        assert err_row.status == "ERROR"
        assert err_row.failure_reason == "EVALUATOR_FAILURE"
        assert err_row.trust_level == "UNVERIFIED"
        assert err_row.integrity_status == "FAILED"
        assert err_row.integrity_reasons_json is not None
        assert any("Missing case reason" in msg for msg in err_row.integrity_reasons_json)
        secret = "SECRET_SHOULD_REDACT"
        boundary_exc = ValueError(("x" * 245) + secret + "tail")
        failed_payload = eval_runs._build_failed_ingestion_payload(
            exc=boundary_exc,
            raw=b"{}",
            binding=EvalBinding(run_id, version_id, 1),
            pipeline=db.scalar(select(PipelineRun).where(PipelineRun.id == run_id)),
            version=db.scalar(select(ds.EvalDatasetVersion).where(ds.EvalDatasetVersion.id == version_id)),
            total_trials=1,
            default_origin="REPOSITORY_RUNNER",
            evaluator_failed=False,
            failure_override=None,
            redactor=Redactor([secret]),
        )
        reasons_joined = " ".join(failed_payload["integrity_reasons_json"] or [])
        assert "SECRET_SHOULD_" not in reasons_joined and secret not in reasons_joined
        assert "********" in reasons_joined
        db.commit()

    project2_id, bp2_id, run2_id = _setup_project_and_run(app)
    _, ver2_id, ver2_sha = _create_dataset_and_version(
        client, headers, project2_id, cases, tag="v1-agg-fail"
    )
    _bind_dataset_to_blueprint(app, bp2_id, ver2_id, execution_mode="PLATFORM_ATTESTED")

    issued = client.post(
        "/api/v1/eval-executions",
        headers=headers,
        json={"pipeline_run_id": run2_id, "dataset_version_id": ver2_id},
    ).json()
    inputs_resp = client.get(
        f"/api/v1/eval-executions/{issued['id']}/dataset-inputs",
        headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": issued["input_fetch_token"]},
    )
    projected = [json.loads(line) for line in inputs_resp.text.splitlines() if line.strip()]
    expected_map = {c["case_key"]: c for c in cases}
    sut = HttpSUTTarget(
        "http://127.0.0.1:18999",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"actual_output": {"answer": "4"}})
        ),
    )
    raw = build_signed_wire_v2_report(
        sut=sut,
        projected_cases=projected,
        expected_cases=expected_map,
        signer=verifier_signer,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        pipeline_run_id=run2_id,
        dataset_version_id=ver2_id,
        dataset_input_sha256=issued["dataset_input_sha256"],
        dataset_full_sha256=ver2_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    )
    assert json.loads(raw)["run"]["status"] == "COMPLETED"
    from app.domains.evaluations import run_ingestion

    artifact_spy = MagicMock()
    consume_spy = MagicMock(side_effect=AssertionError("verify_and_consume_execution must not run"))
    monkeypatch.setattr(
        run_ingestion, "aggregate", MagicMock(side_effect=ValueError("AGGREGATE_STAGE_FAILURE"))
    )
    monkeypatch.setattr(run_ingestion, "verify_and_consume_execution", consume_spy)
    with Session(app.state.engine) as db:
        actor_id = db.scalar(select(User.id).where(User.workspace_id == wid, User.subject == "admin"))
        ctx = AccessContext(Principal(actor_id, wid), wid, "admin", new_id())
        bad_row = eval_runs.import_report(
            db,
            ctx,
            raw,
            EvalBinding(run2_id, ver2_id, 1),
            Redactor(),
            scheduled=True,
            stage={"dataset_version_id": ver2_id, "execution_mode": "PLATFORM_ATTESTED"},
            verifier_keys=app.state.eval_verifier_keys,
            artifact_store=artifact_spy,
        )
        db.commit()
        assert bad_row.status == "ERROR"
        assert bad_row.failure_reason == "EVALUATOR_FAILURE"
        assert bad_row.execution_id is None
        assert "AGGREGATE_STAGE_FAILURE" in (bad_row.integrity_reasons_json or [])
        assert artifact_spy.put.call_count == 0
        assert consume_spy.call_count == 0
        ex_after = db.scalar(select(EvalExecution).where(EvalExecution.id == issued["id"]))
        assert ex_after is not None and ex_after.status == "ISSUED"
    monkeypatch.undo()

    with Session(app.state.engine) as db:
        actor_id = db.scalar(select(User.id).where(User.workspace_id == wid, User.subject == "admin"))
        ctx = AccessContext(Principal(actor_id, wid), wid, "admin", new_id())
        pr2 = db.scalar(select(PipelineRun).where(PipelineRun.id == run2_id))
        assert pr2 is not None
        pr2.test_summary_json = {"passed": 7, "failed": 0}
        ingested = eval_runs.import_report(
            db,
            ctx,
            raw,
            EvalBinding(run2_id, ver2_id, 1),
            Redactor(),
            scheduled=True,
            stage={"dataset_version_id": ver2_id, "execution_mode": "PLATFORM_ATTESTED"},
            verifier_keys=app.state.eval_verifier_keys,
            artifact_store=app.state.artifacts,
        )
        assert ingested.status == "COMPLETED" and ingested.trust_level == "ATTESTED"
        db.commit()

    with Session(app.state.engine) as db:
        pr2_reloaded = db.scalar(select(PipelineRun).where(PipelineRun.id == run2_id))
        assert pr2_reloaded is not None
        assert pr2_reloaded.test_summary_json == {"passed": 7, "failed": 0}
        ex1 = db.scalar(select(EvalExecution).where(EvalExecution.id == issued["id"]))
        assert ex1 is not None
        ex1.status = "ISSUED"
        db.commit()

    wrong_commit_raw = build_signed_wire_v2_report(
        sut=sut,
        projected_cases=projected,
        expected_cases=expected_map,
        signer=verifier_signer,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        pipeline_run_id=run2_id,
        dataset_version_id=ver2_id,
        dataset_input_sha256=issued["dataset_input_sha256"],
        dataset_full_sha256=ver2_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="b" * 40,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    )
    r_dup = client.post(
        f"/api/v1/eval-executions/{issued['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=wrong_commit_raw,
    )
    assert r_dup.status_code == 409 and "EXECUTION_ALREADY_CONSUMED" in r_dup.text
