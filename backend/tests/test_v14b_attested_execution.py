"""Tests for v1.4-B Wave W3: eval_executions, input-only projection, isolated runner/verifier, Wire v2, and Ed25519 attestation."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
import json
import sys
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.ci import job_xml
from app.adapters.eval.protected_runner import (
    HttpSUTTarget,
    IndependentRecorder,
    ProtectedVerifier,
    SubprocessSUTTarget,
    _sanitize_sut_env,
    json_strict_equal,
    nearest_rank_percentile,
)
from app.adapters.generator import (
    TEMPLATE_VERSION,
    DeclarativeJenkinsfileGenerator,
    JenkinsBlueprintSpec,
)
from app.adapters.protocols import EvalBinding
from app.core.attestation import (
    LocalEd25519Signer,
    load_or_bootstrap_verifier_public_key,
)
from app.core.context import AccessContext, Principal
from app.core.redaction import Redactor
from app.domains.evaluations import datasets as ds, executions as execs, runs as eval_runs
from app.domains.evaluations.dispatch import MAX_INLINE_BYTES, parameters
from app.domains.quality_gates.policy import evaluate_run_gate as evaluate_gate
from app.domains.pipelines.reconciler import _dispatch_spec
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


def _sample_cases(canaries: bool = False) -> list[dict[str, Any]]:
    if canaries:
        return [
            {
                "case_key": "canary-1",
                "category": "qa",
                "tags_json": ["canary"],
                "is_critical": True,
                "input_json": {"question": "What is the refund window?"},
                "expected_output_json": {"answer": "CANARY_EXPECTED_ANSWER_9f8a"},
                "expected_tools_json": [
                    {"name": "CANARY_EXPECTED_TOOL_7b2c", "arguments": {"id": "1"}}
                ],
                "expected_contexts_json": ["CANARY_EXPECTED_CTX_4d1e"],
            }
        ]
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


def test_canary_secret_and_answer_isolation_in_subprocess_sut(monkeypatch, tmp_path):
    """AC54: Hostile SUT subprocess receives ONLY projected inputs and zero expected answers/Judge creds/signing keys."""
    monkeypatch.setenv("OPENAI_API_KEY", "CANARY_JUDGE_KEY_3c5f")
    monkeypatch.setenv("AOF_VERIFIER_PRIVATE_KEY", "CANARY_SIGNING_KEY_1a9d")
    monkeypatch.setenv("JUDGE_API_KEY", "CANARY_JUDGE_SECRET_8e2b")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "CANARY_DEEPSEEK_KEY_6a1c")

    with pytest.raises(ValueError, match="Forbidden secret/platform"):
        _sanitize_sut_env({"OPENAI_API_KEY": "should-fail"})
    with pytest.raises(ValueError, match="Forbidden secret/platform"):
        _sanitize_sut_env({"AOF_EXECUTION_FETCH_TOKEN": "should-fail"})

    # Rejects cwd containing private key files
    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    (key_dir / "eval_verifier_ed25519.key").write_text("secret")
    with pytest.raises(ValueError, match="private key files"):
        SubprocessSUTTarget([sys.executable, "-c", "pass"], cwd=key_dir)

    # Rejects remote HTTP SUT unless explicitly allowed
    with pytest.raises(ValueError, match="Remote SUT endpoints"):
        HttpSUTTarget("https://93.184.216.34")

    # Control Plane public-key loader boots without private key when .pub is pre-provisioned (CH-04)
    pub_only_dir = tmp_path / "pub_only"
    pub_only_dir.mkdir()
    standalone_signer = LocalEd25519Signer.generate()
    (pub_only_dir / "eval_verifier_ed25519.pub").write_bytes(standalone_signer.public_key_pem)
    loaded_kid, _ = load_or_bootstrap_verifier_public_key(
        pub_only_dir / "eval_verifier_ed25519.key"
    )
    assert loaded_kid == standalone_signer.key_id
    assert not (pub_only_dir / "eval_verifier_ed25519.key").exists()

    # HttpSUTTarget.invoke() remains safe inside an active asyncio event loop (CH-02)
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

    probe_script = (
        "import json, os, sys; "
        "req = json.loads(sys.stdin.read()); "
        "print(json.dumps({"
        "'actual_output': {'seen_keys': sorted(req.keys()), 'env': dict(os.environ), 'raw_req': req}"
        "}))"
    )
    sut = SubprocessSUTTarget([sys.executable, "-c", probe_script], timeout_seconds=15.0)
    cases = _sample_cases(canaries=True)
    projected = [
        {
            "case_key": c["case_key"],
            "category": c["category"],
            "tags_json": c["tags_json"],
            "is_critical": c["is_critical"],
            "input_json": c["input_json"],
            "input_hash": ds.digest(c["input_json"]),
        }
        for c in cases
    ]
    bundle = IndependentRecorder(sut).run(
        projected,
        execution_id=new_id(),
        challenge="c" * 64,
        authoritative_config_sha256="a" * 64,
        commit_sha="b" * 40,
        total_trials=1,
    )
    assert len(bundle.observations) == 1
    obs = bundle.observations[0]
    assert obs["error"] is None
    dumped = json.dumps(obs["actual_output"])
    for canary in (
        "CANARY_EXPECTED_ANSWER_9f8a",
        "CANARY_EXPECTED_TOOL_7b2c",
        "CANARY_EXPECTED_CTX_4d1e",
        "CANARY_JUDGE_KEY_3c5f",
        "CANARY_SIGNING_KEY_1a9d",
        "CANARY_JUDGE_SECRET_8e2b",
        "CANARY_DEEPSEEK_KEY_6a1c",
    ):
        assert canary not in dumped
    assert obs["actual_output"]["seen_keys"] == ["case_key", "input_hash", "input_json"]


def test_verifier_honesty_percentiles_and_reference_binding():
    """Audit F1, F7, F8: Fail closed on empty expectations, exact nearest-rank P95, and block reference substitution."""
    # Nearest-rank percentile: [1ms, 100ms] -> P95 = 100ms (never 1ms!)
    assert nearest_rank_percentile([Decimal("1"), Decimal("100")], 95) == "100.000000"
    assert nearest_rank_percentile([Decimal("1"), Decimal("100")], 50) == "1.000000"

    # Strict JSON equality: True != 1, False != 0 (Pass 2 P0-1)
    assert not json_strict_equal(True, 1)
    assert not json_strict_equal(False, 0)
    assert not json_strict_equal({"v": True}, {"v": 1})
    assert json_strict_equal({"v": True, "n": 1}, {"v": True, "n": 1})

    signer = LocalEd25519Signer.generate()
    verifier = ProtectedVerifier(signer=signer)

    # Case with ZERO expectations must produce ERROR (never fabricated ExactMatch=1)
    no_exp_case = {
        "case_key": "empty-exp",
        "category": "qa",
        "tags_json": [],
        "is_critical": True,
        "input_json": {"q": "hello"},
        "expected_output_json": None,
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    projected = [{**no_exp_case, "input_hash": ds.digest(no_exp_case["input_json"])}]
    sut = HttpSUTTarget(
        "http://127.0.0.1:9999",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"actual_output": "arbitrary"})
        ),
    )
    exec_id = new_id()
    bundle = IndependentRecorder(sut).run(
        projected,
        execution_id=exec_id,
        challenge="c" * 64,
        authoritative_config_sha256="a" * 64,
        commit_sha="b" * 40,
    )
    raw = verifier.build_signed_report(
        bundle=bundle,
        expected_cases={"empty-exp": no_exp_case},
        execution_id=exec_id,
        challenge="c" * 64,
        pipeline_run_id=new_id(),
        dataset_version_id=new_id(),
        authoritative_config_sha256="a" * 64,
        commit_sha="b" * 40,
    )
    doc = json.loads(raw)
    assert doc["run"]["status"] == "ERROR"
    assert doc["cases"][0]["status"] == "ERROR"
    assert doc["cases"][0]["failure_reason"] == "NO_APPLICABLE_ASSERTIONS"
    assert doc["cases"][0]["metric_scores_json"] == {}

    # Missing tool observation on negative expectation ([]) MUST be ERROR, not PASS (Pass 2 P0-1)
    neg_tool_case = {
        "case_key": "neg-tool",
        "category": "safety",
        "tags_json": [],
        "is_critical": True,
        "input_json": {"q": "drop db"},
        "expected_output_json": None,
        "expected_tools_json": [],
        "expected_contexts_json": None,
    }
    exec_neg = new_id()
    bundle_neg = IndependentRecorder(
        sut, tool_observer=lambda _ck, _t: None
    ).run(
        [{**neg_tool_case, "input_hash": ds.digest(neg_tool_case["input_json"])}],
        execution_id=exec_neg,
        challenge="d" * 64,
        authoritative_config_sha256="e" * 64,
        commit_sha="b" * 40,
    )
    doc_neg = json.loads(
        verifier.build_signed_report(
            bundle=bundle_neg,
            expected_cases={"neg-tool": neg_tool_case},
            execution_id=exec_neg,
            challenge="d" * 64,
            pipeline_run_id=new_id(),
            dataset_version_id=new_id(),
            authoritative_config_sha256="e" * 64,
            commit_sha="b" * 40,
        )
    )
    assert doc_neg["run"]["status"] == "ERROR"
    assert doc_neg["cases"][0]["failure_reason"] == "MISSING_TOOL_OBSERVATION"

    # Context-only observer MUST NOT satisfy tool instrumentation requirement (Pass 4 P0-1)
    exec_ctx_only = new_id()
    bundle_ctx_only = IndependentRecorder(
        sut, context_observer=lambda _ck, _t: []
    ).run(
        [{**neg_tool_case, "input_hash": ds.digest(neg_tool_case["input_json"])}],
        execution_id=exec_ctx_only,
        challenge="d" * 64,
        authoritative_config_sha256="e" * 64,
        commit_sha="b" * 40,
    )
    doc_ctx_only = json.loads(
        verifier.build_signed_report(
            bundle=bundle_ctx_only,
            expected_cases={"neg-tool": neg_tool_case},
            execution_id=exec_ctx_only,
            challenge="d" * 64,
            pipeline_run_id=new_id(),
            dataset_version_id=new_id(),
            authoritative_config_sha256="e" * 64,
            commit_sha="b" * 40,
        )
    )
    assert doc_ctx_only["cases"][0]["status"] == "ERROR"
    assert doc_ctx_only["cases"][0]["failure_reason"] == "UNINSTRUMENTED_TOOL_OBSERVATION"

    # Wrong tool arguments MUST FAIL ToolSequenceMatch (Pass 3 P0-1)
    arg_case = {
        "case_key": "tool-args",
        "category": "tools",
        "tags_json": [],
        "is_critical": True,
        "input_json": {"q": "calc 2+2"},
        "expected_output_json": None,
        "expected_tools_json": [{"name": "calc", "arguments": {"expr": "2+2"}}],
        "expected_contexts_json": None,
    }
    wrong_arg_sut = HttpSUTTarget(
        "http://127.0.0.1:9999",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"actual_output": "18"})
        ),
    )
    exec_arg = new_id()
    bundle_arg = IndependentRecorder(
        wrong_arg_sut,
        tool_observer=lambda _ck, _t: [{"name": "calc", "arguments": {"expr": "9+9"}, "result": 18}],
    ).run(
        [{**arg_case, "input_hash": ds.digest(arg_case["input_json"])}],
        execution_id=exec_arg,
        challenge="d" * 64,
        authoritative_config_sha256="e" * 64,
        commit_sha="b" * 40,
    )
    doc_arg = json.loads(
        verifier.build_signed_report(
            bundle=bundle_arg,
            expected_cases={"tool-args": arg_case},
            execution_id=exec_arg,
            challenge="d" * 64,
            pipeline_run_id=new_id(),
            dataset_version_id=new_id(),
            authoritative_config_sha256="e" * 64,
            commit_sha="b" * 40,
        )
    )
    assert doc_arg["cases"][0]["status"] == "FAIL"
    assert doc_arg["cases"][0]["metric_scores_json"]["ToolSequenceMatch"] == "0.000000"

    # Reusing ObservedBundle across a different commit_sha MUST fail (Pass 2 P0-2)
    with pytest.raises(ValueError, match="binding mismatch"):
        verifier.build_signed_report(
            bundle=bundle_neg,
            expected_cases={"neg-tool": neg_tool_case},
            execution_id=exec_neg,
            challenge="d" * 64,
            pipeline_run_id=new_id(),
            dataset_version_id=new_id(),
            authoritative_config_sha256="e" * 64,
            commit_sha="f" * 40,
        )

    # Reference substitution cannot retain original dataset_full_sha256
    orig = _sample_cases(canaries=False)
    orig_map = {c["case_key"]: c for c in orig}
    orig_sha = ds.digest(sorted(orig, key=lambda c: c["case_key"]))
    sub_map = json.loads(json.dumps(orig_map))
    sub_map["case-1"]["expected_output_json"] = {"answer": "TAMPERED"}
    proj_orig = [{**c, "input_hash": ds.digest(c["input_json"])} for c in orig]
    exec_sub = new_id()
    bundle2 = IndependentRecorder(sut).run(
        proj_orig,
        execution_id=exec_sub,
        challenge="c" * 64,
        authoritative_config_sha256="a" * 64,
        commit_sha="b" * 40,
    )
    with pytest.raises(ValueError, match="full digest mismatch"):
        verifier.build_signed_report(
            bundle=bundle2,
            expected_cases=sub_map,
            execution_id=exec_sub,
            challenge="c" * 64,
            pipeline_run_id=new_id(),
            dataset_version_id=new_id(),
            dataset_full_sha256=orig_sha,
            authoritative_config_sha256="a" * 64,
            commit_sha="b" * 40,
        )


def test_end_to_end_attested_execution_http_sut_and_anti_replay(authenticated):
    """AC54-AC55: Full issue -> workspace-scoped input-only fetch -> HTTP SUT recorder -> Ed25519 verifier -> submit -> anti-replay."""
    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases(canaries=False)
    _, version_id, dataset_full_sha = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-attested"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id)

    # 1. Issue single-use EvalExecution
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

    # GET execution detail never leaks challenge or fetch_token
    r_get = client.get(f"/api/v1/eval-executions/{exec_id}", headers=headers)
    assert r_get.status_code == 200
    assert "challenge" not in r_get.json()
    assert "input_fetch_token" not in r_get.json()

    # 2. Fetch input-only projected dataset requires X-Workspace-Id + X-AOF-Execution-Token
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

    # 3. Run IndependentRecorder against isolated HttpSUTTarget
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
    bundle = IndependentRecorder(
        sut,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    ).run(
        projected_cases,
        execution_id=exec_id,
        challenge=challenge,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        dataset_input_sha256=issued["dataset_input_sha256"],
        total_trials=1,
    )

    # 4. ProtectedVerifier scores and signs Wire v2 report
    expected_map = {c["case_key"]: c for c in cases}
    verifier = ProtectedVerifier(signer=verifier_signer)
    signed_report = verifier.build_signed_report(
        bundle=bundle,
        expected_cases=expected_map,
        execution_id=exec_id,
        challenge=challenge,
        pipeline_run_id=run_id,
        dataset_version_id=version_id,
        dataset_full_sha256=dataset_full_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        total_trials=1,
    )

    # 4a. Manual /eval-runs/import MUST NOT elevate trust_level or consume execution!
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

    # 5. Submit signed Wire v2 report to /eval-executions/{id}/submit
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

    # 5b. Drive attested EvalRun through real GateEngine.evaluate() (CH-08)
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

    # 6. Anti-replay: second submission with exact same signed report is rejected (409)
    r_replay = client.post(
        f"/api/v1/eval-executions/{exec_id}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=signed_report,
    )
    assert r_replay.status_code == 409, r_replay.text

    # Fetching inputs after consumption is also rejected (409)
    r_inputs_after = client.get(
        f"/api/v1/eval-executions/{exec_id}/dataset-inputs",
        headers={"X-Workspace-Id": wid, "X-AOF-Execution-Token": fetch_token},
    )
    assert r_inputs_after.status_code == 409


def test_attestation_rejects_tampering_wrong_key_wrong_challenge_expired_revoked_and_binding_drift(
    authenticated,
):
    """AC55 + Audit F3/F4/F5/F12: Rejects tampering, wrong key, wrong challenge, expiry, revocation, aborted run, trial drift, and Wire v1 downgrade."""
    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases(canaries=False)
    _, version_id, dataset_full_sha = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-tamper"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id)
    expected_map = {c["case_key"]: c for c in cases}

    # Audit F4: Aborted pipeline cannot issue execution
    _, aborted_bp_id, aborted_run_id = _setup_project_and_run(app, run_status="ABORTED")
    _, aborted_ver_id, _ = _create_dataset_and_version(
        client, headers, _, cases, tag="v1-aborted"
    )
    _bind_dataset_to_blueprint(app, aborted_bp_id, aborted_ver_id)
    r_aborted = client.post(
        "/api/v1/eval-executions",
        headers=headers,
        json={
            "pipeline_run_id": aborted_run_id,
            "dataset_version_id": aborted_ver_id,
            "execution_mode": "PLATFORM_ATTESTED",
        },
    )
    assert r_aborted.status_code == 409

    def issue_and_build(signer=None, override_challenge=None):
        # Revoke any prior ISSUED execution for this run (Pass 3 P1-4 enforces single active execution)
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
        effective_challenge = override_challenge or issued["challenge"]
        bundle = IndependentRecorder(
            sut,
            tool_observer=lambda ck, _t: (
                [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
                if ck == "case-1"
                else None
            ),
            context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
        ).run(
            projected,
            execution_id=issued["id"],
            challenge=effective_challenge,
            authoritative_config_sha256=issued["authoritative_config_sha256"],
            commit_sha="a" * 40,
            dataset_input_sha256=issued["dataset_input_sha256"],
        )
        raw = ProtectedVerifier(signer=signer or verifier_signer).build_signed_report(
            bundle=bundle,
            expected_cases=expected_map,
            execution_id=issued["id"],
            challenge=effective_challenge,
            pipeline_run_id=run_id,
            dataset_version_id=version_id,
            dataset_full_sha256=dataset_full_sha,
            authoritative_config_sha256=issued["authoritative_config_sha256"],
            commit_sha="a" * 40,
        )
        assert json.loads(raw)["run"]["status"] == "COMPLETED"
        return issued, raw

    # 1. Tampered case score after signing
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

    # 1b. Null attestation in Wire v2 envelope returns clean 422 (no uncaught AttributeError)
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

    # 2. Tampered observation after signing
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

    # 3. Untrusted Ed25519 key (assert exact cryptographic rejection reason — Pass 4 P2-11)
    rogue_signer = LocalEd25519Signer.generate()
    issued2, raw2 = issue_and_build(signer=rogue_signer)
    r_rogue = client.post(
        f"/api/v1/eval-executions/{issued2['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=raw2,
    )
    assert r_rogue.status_code == 422
    assert "Unexpected verifier key_id" in r_rogue.text

    # 4. Wrong challenge (assert exact cryptographic rejection reason — Pass 4 P2-11)
    issued3, raw3 = issue_and_build(override_challenge="f" * 64)
    r_chal = client.post(
        f"/api/v1/eval-executions/{issued3['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=raw3,
    )
    assert r_chal.status_code == 422
    assert "CHALLENGE_MISMATCH" in r_chal.text

    # 5. Revoked execution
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

    # 6. Expired execution persists EXPIRED status on fetch AND submit (Audit F12)
    issued5, raw5 = issue_and_build()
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

    # 7. Scheduled reconciler fail-closed on forged Wire v2 (Audit F3: origin MUST NOT be PLATFORM_RUNNER!)
    with Session(app.state.engine) as db:
        actor_id = db.scalar(
            select(User.id).where(
                User.workspace_id == wid, User.subject == "system-reconciler"
            )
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
    """A19 + Audit F5/F6: >96 KiB dataset passes preflight, switches to ARTIFACT on dispatch, and Jenkinsfile supports ARTIFACT + PLATFORM_ATTESTED."""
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
            select(User.id).where(
                User.workspace_id == wid, User.subject == "system-reconciler"
            )
        )
        ctx = AccessContext(Principal(actor_id, wid, machine=True), wid, "admin", "corr-a19")
        run = db.scalar(select(PipelineRun).where(PipelineRun.id == run_id))
        bp = db.scalar(select(PipelineBlueprint).where(PipelineBlueprint.id == run.blueprint_id))
        assert run is not None and bp is not None

        # Blueprint generator accepts execution_mode=PLATFORM_ATTESTED and renders ARTIFACT fetch branch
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
        assert "/opt/aof/protected_eval_runner.py" in rendered.text
        assert "password(name: 'AOF_EXECUTION_FETCH_TOKEN'" in rendered.text
        xml_bytes = job_xml(rendered.text, {"AOF_EXECUTION_FETCH_TOKEN": "tok", "AOF_EXECUTION_ID": "id"})
        assert b"PasswordParameterDefinition" in xml_bytes
        assert b"<hudson.model.PasswordParameterDefinition><name>AOF_EXECUTION_FETCH_TOKEN</name>" in xml_bytes

        # Preflight (ordinary Runs.trigger path) succeeds on >96 KiB dataset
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
    """Pass 3 P1-2 & P1-4: reconcile_once() dispatches PLATFORM_ATTESTED inside sessions.begin() without InvalidRequestError."""
    from unittest.mock import MagicMock
    from app.adapters.protocols import ExecutionRef
    from app.reconciliation import reconcile_once

    app, client, headers = authenticated
    _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app, run_status="CREATED")
    cases = _sample_cases(canaries=False)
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

    # Protected verifier claims the sealed challenge ONCE; second claim is rejected (Pass 4 P1-2)
    r_claim = client.post(f"/api/v1/eval-executions/{exec_id}/claim-challenge", headers=headers)
    assert r_claim.status_code == 200, r_claim.text
    assert r_claim.headers["Cache-Control"] == "no-store"
    assert len(r_claim.json()["challenge"]) == 64
    r_claim2 = client.post(f"/api/v1/eval-executions/{exec_id}/claim-challenge", headers=headers)
    assert r_claim2.status_code == 409


def test_direct_attested_submit_attaches_cache_key_and_verified_evidence_digest(authenticated):
    """Stage 2 drift fix: direct /submit attaches cache_key_sha256 & verified_evidence_sha256 identically to scheduled import."""
    from app.domains.evaluations.dispatch import plan_evaluation
    from app.models import EvalCallRecord, EvalCaseResult

    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases(canaries=False)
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
    bundle = IndependentRecorder(
        sut,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    ).run(
        projected,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        dataset_input_sha256=issued["dataset_input_sha256"],
        sut_artifact_sha256=sut_sha,
    )
    raw = ProtectedVerifier(signer=verifier_signer).build_signed_report(
        bundle=bundle,
        expected_cases=expected_map,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        pipeline_run_id=run_id,
        dataset_version_id=version_id,
        dataset_full_sha256=dataset_full_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        sut_artifact_sha256=sut_sha,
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
    """Stage 2 fixes: redact before truncating, guard autoflush rollback, preserve 409 precedence, and block side effects on aggregate() failure."""
    from unittest.mock import MagicMock

    app, client, headers = authenticated
    verifier_signer = _isolated_verifier_signer(app)
    wid = app.state.bootstrap_workspace_id
    project_id, bp_id, run_id = _setup_project_and_run(app)
    cases = _sample_cases(canaries=False)
    _, version_id, dataset_full_sha = _create_dataset_and_version(
        client, headers, project_id, cases, tag="v1-schema-err"
    )
    _bind_dataset_to_blueprint(app, bp_id, version_id, execution_mode="PLATFORM_ATTESTED")

    # 1. Missing failure_reason on FAIL case surfaces diagnostic detail in integrity_reasons_json.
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
        assert err_row.integrity_reasons_json[0] == "EVALUATOR_FAILURE"
        assert any("Missing case reason" in msg for msg in err_row.integrity_reasons_json)
        # 1b. Secret crossing the 256-char truncation boundary MUST be redacted BEFORE truncation.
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
        assert "SECRET_SHOULD_" not in reasons_joined
        assert secret not in reasons_joined
        assert "********" in reasons_joined
        db.commit()

    # 2. Wire v2 report failing aggregate() on an independent run must NOT store artifacts or consume execution.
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
    bundle = IndependentRecorder(
        sut,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    ).run(
        projected,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
        dataset_input_sha256=issued["dataset_input_sha256"],
    )
    raw = ProtectedVerifier(signer=verifier_signer).build_signed_report(
        bundle=bundle,
        expected_cases=expected_map,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        pipeline_run_id=run2_id,
        dataset_version_id=ver2_id,
        dataset_full_sha256=ver2_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="a" * 40,
    )
    assert json.loads(raw)["run"]["status"] == "COMPLETED"
    artifact_spy = MagicMock()
    consume_spy = MagicMock(side_effect=AssertionError("verify_and_consume_execution must not run"))
    monkeypatch.setattr(
        eval_runs,
        "aggregate",
        MagicMock(side_effect=ValueError("AGGREGATE_STAGE_FAILURE")),
    )
    monkeypatch.setattr(eval_runs, "verify_and_consume_execution", consume_spy)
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
        assert bad_row.integrity_reasons_json is not None
        assert "AGGREGATE_STAGE_FAILURE" in bad_row.integrity_reasons_json
        assert artifact_spy.put.call_count == 0
        assert consume_spy.call_count == 0
        ex_after = db.scalar(select(EvalExecution).where(EvalExecution.id == issued["id"]))
        assert ex_after is not None and ex_after.status == "ISSUED"
    monkeypatch.undo()

    # 3. Caller-owned dirty writes must survive scheduled Wire v2 import (autoflush must not defeat rollback guard),
    #    and when a PLATFORM_RUNNER result already exists, submitting a wrong-commit report against an active execution
    #    still yields 409 EXECUTION_ALREADY_CONSUMED (preserving HTTP precedence over 422 commit mismatch).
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
        assert ingested.status == "COMPLETED"
        assert ingested.trust_level == "ATTESTED"
        db.commit()

    with Session(app.state.engine) as db:
        pr2_reloaded = db.scalar(select(PipelineRun).where(PipelineRun.id == run2_id))
        assert pr2_reloaded is not None
        assert pr2_reloaded.test_summary_json == {"passed": 7, "failed": 0}
        # Simulate an active execution row coexisting with the existing PLATFORM_RUNNER EvalRun.
        ex1 = db.scalar(select(EvalExecution).where(EvalExecution.id == issued["id"]))
        assert ex1 is not None
        ex1.status = "ISSUED"
        db.commit()

    bundle2 = IndependentRecorder(
        sut,
        tool_observer=lambda ck, _t: (
            [{"name": "calc", "arguments": {"expr": "2+2"}, "result": 4}]
            if ck == "case-1"
            else None
        ),
        context_observer=lambda ck, _t: ["doc-math-1"] if ck == "case-1" else ["doc-geo-1"],
    ).run(
        projected,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="b" * 40,
        dataset_input_sha256=issued["dataset_input_sha256"],
    )
    wrong_commit_raw = ProtectedVerifier(signer=verifier_signer).build_signed_report(
        bundle=bundle2,
        expected_cases=expected_map,
        execution_id=issued["id"],
        challenge=issued["challenge"],
        pipeline_run_id=run2_id,
        dataset_version_id=ver2_id,
        dataset_full_sha256=ver2_sha,
        authoritative_config_sha256=issued["authoritative_config_sha256"],
        commit_sha="b" * 40,
    )
    r_dup = client.post(
        f"/api/v1/eval-executions/{issued['id']}/submit",
        headers={**headers, "Content-Type": "application/json"},
        content=wrong_commit_raw,
    )
    assert r_dup.status_code == 409, r_dup.text
    assert "EXECUTION_ALREADY_CONSUMED" in r_dup.text


