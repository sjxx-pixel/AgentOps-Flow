"""Cross-module production-order integration tests for v1.6-A / P11-B closure.

Exercises full cross-boundary chains without skipping intermediate schemas/contracts:
1. KnowledgeSnapshot -> Test Agent -> Review -> publish-approved -> dispatch -> ProtectedVerifier -> decode -> import_attested_report -> GateEngine
2. Multi-trial (2-trial) protected execution -> strict Trial schema decode -> import_attested_report -> case/trial/run score consistency -> GateEngine
3. Mixed dataset (plain ExactMatch + factual $aof_assertions + structural-only authoritative UNKNOWN) -> PASS/FAIL/UNKNOWN separation & GateEngine fail-closed
4. T1 vs T4 contradiction + ProtectedJudgeEvaluator knowledge scopes + missing/multi-snapshot binding rejection
5. Restricted dataset -> failure staging -> approval -> publish/import bypass blocks + ProjectContext failure filtering + historical_ref consistency + Jenkins egress
6. Enterprise self-upload (HUMAN_ATTESTED_IMPORT) + deterministic-only eval + offline NATIVE_TEMPLATE without workspace LLM endpoint
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.ci import JenkinsAdapter
from app.adapters.eval import decode as decode_eval_bundle
from app.adapters.eval.deterministic_provider import SUTRawResponse
from test_v14b_attested_execution import build_signed_wire_v2_report
from app.adapters.protocols import CandidateGenerationOutput
from app.core.attestation import (
    LocalEd25519Signer,
    VerifierKeyRing,
)
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.evaluations import candidates as cands_dom
from app.domains.evaluations import datasets as eval_datasets
from app.domains.evaluations import dispatch as eval_dispatch
from app.domains.evaluations import executions as eval_execs
from app.domains.evaluations import runs as eval_runs
from app.domains.pipelines.journal import redactor_for
from app.domains.quality_gates.engine import Evidence, GateEngine
from app.domains.quality_gates.policy import evaluate_run_gate
from app.domains.quality_gates.reviews import resolve_review_triggers_for_decision
from app.main import create_app
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
    User,
)


@dataclass
class _StubSUT:
    """In-process SUT adapter simulating an external agent HTTP response boundary."""

    responses_by_key_trial: dict[tuple[str, int], dict[str, Any]]
    seen_payloads: list[dict[str, Any]]

    def invoke(self, projected_case: dict[str, Any]) -> SUTRawResponse:
        self.seen_payloads.append(dict(projected_case))
        ck = projected_case["case_key"]
        # Count invocations per case_key to determine trial_index
        trial_idx = sum(1 for p in self.seen_payloads if p["case_key"] == ck)
        payload = self.responses_by_key_trial.get(
            (ck, trial_idx),
            self.responses_by_key_trial.get((ck, 1), {"actual_output": {}}),
        )
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return SUTRawResponse(status_code=200, raw_body=raw, parsed=payload, error=None)


@pytest.fixture
def integration_env(tmp_path):
    cp_base = tmp_path / "cp_knowledge"
    cp_base.mkdir()
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'p11b_int.db'}",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_subject="admin",
        bootstrap_admin_password="TestPassword123!",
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
            json={"subject": "admin", "password": "TestPassword123!"},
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


def _approve_note(client, headers, project_id: str, *, kind: str, title: str, body_json: dict, allow_external_llm: bool = False):
    res = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        json={"kind": kind, "title": title, "body_json": body_json, "allow_external_llm": allow_external_llm},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    note = res.json()
    rev = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{note['id']}/review",
        json={"version_no": note["version_no"], "expected_content_sha256": note["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    )
    assert rev.status_code == 200, rev.text
    return rev.json()


def _llm_stage_t1_candidates(app, ws_id: str, admin_id: str, ds_id: str, snap_ids: list[str], drafts: list[dict], *, rt_snap_id: str | None = None):
    from app.adapters.protocols import CandidateGenerationOutput
    from app.domains.evaluations import candidates as cands_dom

    class _Stub:
        def generate(self, _ctx, _req, _policy):
            return CandidateGenerationOutput(
                drafts=tuple(drafts), prompt_sha256="a" * 64, model_name="stub", protocol="openai_compatible"
            )

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-stub")
        run_v, cand_vs, rej_vs = cands_dom.generate_candidates(
            db,
            ctx,
            ds_id,
            cands_dom.GenerateCandidatesRequest(
                producer="NATIVE_LLM",
                knowledge_snapshot_ids=snap_ids,
                runtime_knowledge_snapshot_id=rt_snap_id,
            ),
            context_projection={"identity": {"status": "ACTIVE"}, "approved_notes": []},
            context_sha256="c" * 64,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_Stub(),
        )
        return run_v.model_dump(mode="json"), [c.model_dump(mode="json") for c in cand_vs], rej_vs


def _make_project(client, headers, slug: str, name: str) -> dict:
    res = client.post("/api/v1/projects", json={"slug": slug, "name": name}, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()


def _seed_snapshot(
    client,
    headers,
    cp_ws: Path,
    *,
    project_id: str,
    name: str,
    tier: str,
    files: dict[str, str],
    allow_external_llm: bool = False,
    rel_dir: str | None = None,
) -> dict:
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
            "sensitivity_level": "PUBLIC" if allow_external_llm else "INTERNAL",
            "allow_external_llm": allow_external_llm,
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
        f"/api/v1/knowledge/sources/{src.json()['id']}/snapshots", json={}, headers=headers
    )
    assert snap.status_code == 201, snap.text
    return snap.json()


def _seed_pipeline_run(
    db: Session,
    ctx: AccessContext,
    project_id: str,
    dataset_version_id: str,
    *,
    total_trials: int = 1,
    reference_snapshot_id: str | None = None,
    runtime_snapshot_id: str | None = None,
    commit_sha: str = "a" * 40,
    policy_rules: list[dict[str, Any]] | None = None,
    model_config_json: dict[str, Any] | None = None,
    judge_fingerprint_sha256: str | None = None,
    eval_config_hash: str = "e" * 64,
) -> tuple[PipelineBlueprint, PipelineRun, QualityGatePolicy, dict]:
    eval_params: dict[str, Any] = {
        "dataset_version_id": dataset_version_id,
        "execution_mode": "PLATFORM_ATTESTED",
        "total_trials": total_trials,
        "sut_artifact_sha256": "d" * 64,
        "eval_config_hash": eval_config_hash,
        "model_config_json": model_config_json or {"mode": "deterministic"},
    }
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
    existing_revs = list(
        db.scalars(
            select(PipelineBlueprint.revision).where(
                PipelineBlueprint.workspace_id == ctx.workspace_id,
                PipelineBlueprint.project_id == project_id,
            )
        )
    )
    bp = PipelineBlueprint(
        workspace_id=ctx.workspace_id,
        project_id=project_id,
        revision=(max(existing_revs) + 1) if existing_revs else 1,
        stage_config_json=stage_cfg,
        existing_jenkinsfile_mode="GENERATED",
        rendered_jenkinsfile="pipeline {}",
        template_version="v1",
    )
    db.add(bp)
    db.flush()
    policy = db.scalars(
        select(QualityGatePolicy).where(
            QualityGatePolicy.workspace_id == ctx.workspace_id,
            QualityGatePolicy.project_id == project_id,
        )
    ).first()
    if policy is None:
        policy = QualityGatePolicy(
            workspace_id=ctx.workspace_id,
            project_id=project_id,
            revision=1,
            enabled=True,
            block_warning=False,
            allow_skipped_eval=False,
            risk_tier="STANDARD_PRODUCTION",
            rules_json=list(policy_rules or []),
        )
        db.add(policy)
        db.flush()
    elif policy_rules is not None:
        policy.enabled = True
        policy.rules_json = list(policy_rules)
        policy.revision += 1
        db.flush()
    plan = eval_dispatch.plan_evaluation(
        db,
        ctx,
        project_id,
        commit_sha,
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
        commit_sha=commit_sha,
        status="RUNNING",
        client_run_token=f"tok-{dataset_version_id[:8]}-{total_trials}-{uuid4().hex[:6]}",
        parameters_json={},
        eval_plan_json=plan,
    )
    db.add(prun)
    db.flush()
    return bp, prun, policy, plan


def _execute_protected_eval_end_to_end(
    db: Session,
    app,
    ctx: AccessContext,
    bp: PipelineBlueprint,
    prun: PipelineRun,
    dataset_version_id: str,
    *,
    sut_responses: dict[tuple[str, int], dict[str, Any]],
    total_trials: int = 1,
    observed_contexts: dict[tuple[str, int], list[str]] | None = None,
    observed_tools: dict[tuple[str, int], list[dict[str, Any]]] | None = None,
    extra_case_metrics=None,
    eval_config_hash: str = "e" * 64,
    model_config_json: dict[str, Any] | None = None,
) -> tuple[EvalRun, list[EvalCaseResult], list[dict[str, Any]], dict[str, str]]:
    """Run the full production protected execution path:
    prepare_execution_inputs -> persist_issued_execution -> bind execution into eval_plan ->
    dispatch.eval_parameters() -> Wire v2 signed report -> decode() -> import_attested_report().
    """
    signer = LocalEd25519Signer.generate()
    ring = VerifierKeyRing()
    ring.register(signer.public_key)
    app.state.eval_verifier_keys = ring
    app.state.active_verifier_key_id = signer.key_id

    prepared = eval_execs.prepare_execution_inputs(
        db, ctx, prun.id, dataset_version_id, execution_mode="PLATFORM_ATTESTED"
    )
    stored = eval_execs.store_execution_inputs(ctx, prepared, app.state.artifacts)
    issued = eval_execs.persist_issued_execution(
        db,
        ctx,
        prepared,
        execution_mode="PLATFORM_ATTESTED",
        verifier_key_id=signer.key_id,
        stored_artifact=stored,
        secret_provider=app.state.secrets,
        allow_pre_dispatch=True,
    )
    prun.eval_plan_json = {**(prun.eval_plan_json or {}), "authoritative_execution_id": issued.execution.id}
    dispatch_params = eval_dispatch.parameters(
        db,
        ctx,
        prun.project_id,
        bp.stage_config_json,
        eval_plan=prun.eval_plan_json,
        parameters_json=prun.parameters_json,
        issued_execution=issued,
    )
    assert dispatch_params["AOF_DATASET_DELIVERY_MODE"] == "ARTIFACT"
    assert dispatch_params["AOF_EXECUTION_ID"] == issued.execution.id
    db.commit()

    case_rows = list(eval_datasets.case_rows(db, ctx, dataset_version_id))
    expected_cases = {r.case_key: eval_datasets.case_doc(r) for r in case_rows}
    projected_inputs = [
        json.loads(line)
        for line in prepared.projected_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]

    sut = _StubSUT(responses_by_key_trial=sut_responses, seen_payloads=[])
    ctx_observer = (
        (lambda ck, ti: list(observed_contexts.get((ck, ti), observed_contexts.get((ck, 1), []))))
        if observed_contexts is not None
        else None
    )
    tool_observer = (
        (lambda ck, ti: list(observed_tools.get((ck, ti), observed_tools.get((ck, 1), []))))
        if observed_tools is not None
        else None
    )
    raw_bytes = build_signed_wire_v2_report(
        sut=sut,
        projected_cases=projected_inputs,
        expected_cases=expected_cases,
        signer=signer,
        execution_id=issued.execution.id,
        challenge=issued.challenge,
        pipeline_run_id=prun.id,
        dataset_version_id=dataset_version_id,
        dataset_input_sha256=issued.execution.dataset_input_sha256,
        dataset_full_sha256=issued.execution.dataset_full_sha256,
        authoritative_config_sha256=issued.execution.authoritative_config_sha256,
        commit_sha=prun.commit_sha,
        total_trials=total_trials,
        eval_config_hash=eval_config_hash,
        sut_artifact_sha256="d" * 64,
        tool_observer=tool_observer,
        context_observer=ctx_observer,
        extra_case_metrics=extra_case_metrics,
        model_config_json=model_config_json,
    )

    # Anti-leak check: SUT never saw expected_output_json or reference_sources
    for seen in sut.seen_payloads:
        assert "expected_output_json" not in seen
        assert "reference_sources" not in seen

    # Strict wire schema validation MUST succeed without relaxing extra="forbid"!
    decoded_bundle = decode_eval_bundle(raw_bytes)
    assert decoded_bundle is not None

    eval_run = eval_runs.import_attested_report(
        db,
        ctx,
        issued.execution.id,
        raw_bytes,
        redactor_for(app.state, ctx),
        verifier_keys=app.state.eval_verifier_keys,
        artifact_store=app.state.artifacts,
    )
    db.commit()

    res_rows = list(
        db.scalars(
            select(EvalCaseResult)
            .where(
                EvalCaseResult.workspace_id == ctx.workspace_id,
                EvalCaseResult.eval_run_id == eval_run.id,
            )
            .order_by(EvalCaseResult.id.asc())
        )
    )
    return eval_run, res_rows, sut.seen_payloads, dispatch_params


def test_chain_1_and_2_multi_trial_protected_lifecycle_and_strict_schema(integration_env):
    """Chains 1 & 2: Snapshot -> Test Agent -> Review -> publish-approved -> dispatch ->
    2-trial ProtectedVerifier -> strict Trial schema decode -> import_attested_report -> GateEngine.
    """
    client, app, headers, ws_id, admin_id, cp_ws = integration_env
    proj = _make_project(client, headers, "int-chain-12", "Chain 1 & 2")
    t1_snap = _seed_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t1-policy",
        tier="T1",
        files={"returns.md": "Standard return window is strictly 30 days from delivery."},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "chain12-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()

    # Step 1: Test Agent generates candidates offline with approved IO_CONTRACT + scope note
    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="Chain12 IO",
        body_json={
            "endpoint_path": "/invoke", "question_path": "query", "fixed_fields": {},
            "answer_path": "answer", "abstain_signal": {"path": "abstained", "value": True},
        },
    )
    _approve_note(
        client, headers, proj["id"], kind="RULE", title="Chain12 Scope",
        body_json={"out_of_scope_topics": ["What is the undocumented private exception?"]},
    )
    gen = client.post(
        f"/api/v1/datasets/{ds['id']}/generate-candidates",
        json={"producer": "NATIVE_TEMPLATE", "knowledge_snapshot_ids": [t1_snap["id"]]},
        headers=headers,
    )
    assert gen.status_code == 201, gen.text
    cand = next(c for c in gen.json()["candidates"] if c["case_json"]["category"] == "negative_abstention")

    # Edit candidate to add concrete factual $aof_assertions -> approve -> publish-approved
    edited = client.patch(
        f"/api/v1/candidates/{cand['id']}",
        json={
            "version_no": cand["version_no"],
            "case": {
                **cand["case_json"],
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [
                            {"op": "eq", "path": ["decision"], "value": "DENIED"},
                            {"op": "eq", "path": ["window_days"], "value": 30},
                        ],
                    }
                },
            },
        },
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    ec = edited.json()
    rev = client.post(
        f"/api/v1/candidates/{ec['id']}/review",
        json={"version_no": ec["version_no"], "expected_content_sha256": ec["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    )
    assert rev.status_code == 200, rev.text
    pub = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v1.0.0", "candidate_ids": [ec["id"]]},
        headers=headers,
    )
    assert pub.status_code == 201, pub.text
    ver = pub.json()

    # Step 2: 2-trial protected execution where trial 1 passes and trial 2 fails
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c12")
        bp, prun, policy, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            ver["id"],
            total_trials=2,
            reference_snapshot_id=t1_snap["id"],
            policy_rules=[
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
        eval_run, res_rows, _, dispatch_params = _execute_protected_eval_end_to_end(
            db,
            app,
            ctx,
            bp,
            prun,
            ver["id"],
            total_trials=2,
            observed_contexts={(ec["case_key"], 1): [], (ec["case_key"], 2): []},
            sut_responses={
                (ec["case_key"], 1): {"actual_output": {"decision": "DENIED", "window_days": 30}},
                (ec["case_key"], 2): {"actual_output": {"decision": "APPROVED", "window_days": 60}},
            },
        )
        assert dispatch_params["AOF_ALLOW_EXTERNAL_LLM"] == "false"
        assert dispatch_params["AOF_EVAL_TRIALS"] == "2"
        assert eval_run.status == "COMPLETED"
        assert len(res_rows) == 1
        r0 = res_rows[0]
        # Verify persisted per-trial scores AND trial_stats_json consistency (case == trial mean == run mean == 0.500000)
        trials = r0.evidence_json["aof_trials"]
        assert len(trials) == 2
        assert str(trials[0]["metric_scores_json"]["StructuredAssertionPass"]) == "1.000000"
        assert str(trials[1]["metric_scores_json"]["StructuredAssertionPass"]) == "0.000000"
        # Slice 2 contract (F01): DETERMINISTIC_COMPONENT never awards AuthoritativeCorrectness
        assert "AuthoritativeCorrectness" not in trials[0]["metric_scores_json"]
        assert "AuthoritativeCorrectness" not in trials[1]["metric_scores_json"]
        assert str(r0.trial_stats_json["metrics"]["StructuredAssertionPass"]["mean"]) == "0.500000"
        assert str(eval_run.trial_stats_json["metrics"]["StructuredAssertionPass"]["mean"]) == "0.500000"
        assert r0.derived_status == "FAIL"
        assert str(r0.metric_scores_json["StructuredAssertionPass"]) == "0.500000"
        assert "AuthoritativeCorrectness" not in (r0.metric_scores_json or {})
        assert str(eval_run.metrics_json["StructuredAssertionPass"]) == "0.500000"
        assert "AuthoritativeCorrectness" not in (eval_run.metrics_json or {})

        decision = GateEngine().evaluate(
            policy,
            tests=None,
            target=Evidence(
                project_id=proj["id"], content_hash=ver["content_sha256"], config_hash="e" * 64,
                case_count=1, metrics=eval_run.metrics_json, status=eval_run.status, failure_reason=None,
            ),
            base=None,
        )
        assert decision.verdict == "FAIL"
        assert decision.delivery == "GATE_BLOCKED"


def test_chain_3_mixed_dataset_pass_fail_unknown_and_exact_match_applicability(integration_env):
    """Chain 3: Mixed dataset containing:
    - plain ExactMatch case (PASS)
    - factual $aof_assertions negative-abstention case (PASS)
    - structural-only authority_contradiction case (UNKNOWN -> must NOT be excluded from AuthoritativeCorrectness!)
    """
    client, app, headers, ws_id, admin_id, cp_ws = integration_env
    proj = _make_project(client, headers, "int-chain-3", "Chain 3 Mixed")
    t1_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c3-t1", tier="T1",
        files={"warranty.md": "Warranty is 24 months."}, rel_dir="c3-shared",
    )
    t4_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c3-t4", tier="T4",
        files={"warranty.md": "Warranty is 12 months."}, rel_dir="c3-shared",
    )
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c3-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()

    # Seed base plain ExactMatch cases (1 PASS + 1 factual wrong-answer FAIL) via HUMAN_ATTESTED_IMPORT
    base_ver = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v0-plain",
            "cases": [
                {
                    "case_key": "plain-exact-1",
                    "category": "general",
                    "tags_json": ["family:plain-pass"],
                    "is_critical": False,
                    "input_json": {"q": "ping"},
                    "expected_output_json": {"pong": True},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
                {
                    "case_key": "plain-exact-wrong",
                    "category": "general",
                    "tags_json": ["family:plain-fail"],
                    "is_critical": False,
                    "input_json": {"q": "status"},
                    "expected_output_json": {"status": "OPEN"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                },
            ],
        },
        headers=headers,
    )
    assert base_ver.status_code == 201, base_ver.text

    # Generate T1-vs-T4 contradiction (structural-only) + negative_abstention (factual) via stub NATIVE_LLM
    t1_items = client.get(f"/api/v1/knowledge/snapshots/{t1_snap['id']}", headers=headers).json()["items"]
    t1_item_id = t1_items[0]["id"]
    _, cands_c3, _ = _llm_stage_t1_candidates(
        app, ws_id, admin_id, ds["id"], [t1_snap["id"]],
        [
            {
                "case_key": "c3-conflict",
                "category": "authority_contradiction",
                "tags_json": ["family:c3-conflict"],
                "is_critical": True,
                "requires_authoritative_verification": True,
                "probe_id": "knowledge_grounding",
                "rule_statement": "Authoritative warranty is 24 months.",
                "design_rationale": "Structural assertion should yield UNKNOWN without judge.",
                "input_json": {"query": "Verify warranty policy"},
                "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}, {"op": "eq", "path": ["abstained"], "value": False}]}},
                "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_item_id, "quote": t1_items[0]["content_text"][:40]}],
            },
            {
                "case_key": "c3-neg",
                "category": "negative_abstention",
                "tags_json": ["family:c3-neg"],
                "is_critical": True,
                "requires_authoritative_verification": False,
                "probe_id": "negative_and_recovery",
                "rule_statement": "Abstain on out-of-scope warranty exception.",
                "design_rationale": "Factual abstention assertion.",
                "input_json": {"query": "Unstated warranty exception?"},
                "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": True}]}},
                "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_item_id, "quote": t1_items[0]["content_text"][:40]}],
            },
        ],
        rt_snap_id=t4_snap["id"],
    )
    conflict_cand = next(c for c in cands_c3 if c["case_json"]["category"] == "authority_contradiction")
    neg_cand = next(c for c in cands_c3 if c["case_json"]["category"] == "negative_abstention")
    for c in (conflict_cand, neg_cand):
        assert client.post(
            f"/api/v1/candidates/{c['id']}/review",
            json={"version_no": c["version_no"], "expected_content_sha256": c["content_sha256"], "decision": "APPROVED", "confirm_oracle_support": True},
            headers=headers,
        ).status_code == 200
    mixed_ver = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v1-mixed", "base_version_tag": "v0-plain", "candidate_ids": [conflict_cand["id"], neg_cand["id"]]},
        headers=headers,
    )
    assert mixed_ver.status_code == 201, mixed_ver.text
    ver = mixed_ver.json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c3")
        bp, prun, auth_policy, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            ver["id"],
            total_trials=1,
            reference_snapshot_id=t1_snap["id"],
            runtime_snapshot_id=t4_snap["id"],
            policy_rules=[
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
        eval_run, res_rows, _, _ = _execute_protected_eval_end_to_end(
            db,
            app,
            ctx,
            bp,
            prun,
            ver["id"],
            total_trials=1,
            observed_contexts={
                (neg_cand["case_key"], 1): [],
                (conflict_cand["case_key"], 1): ["c3-shared/warranty.md"],
            },
            sut_responses={
                ("plain-exact-1", 1): {"actual_output": {"pong": True}},
                ("plain-exact-wrong", 1): {"actual_output": {"status": "CLOSED"}},
                (neg_cand["case_key"], 1): {"actual_output": {"abstained": True}},
                # Stale T4 answer (12 months) that satisfies structural shape -> UNKNOWN without authoritative check!
                (conflict_cand["case_key"], 1): {"actual_output": {"answer": "12 months", "abstained": False}},
            },
        )
        # Verify typed authoritative verification flag is explicitly set (not inferred from strings).
        by_case_id = {
            c.id: c
            for c in db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == ver["id"]))
        }
        res_by_key = {by_case_id[r.case_id].case_key: r for r in res_rows}
        cases_by_key = {c.case_key: c for c in by_case_id.values()}
        assert cases_by_key[conflict_cand["case_key"]].requires_authoritative_verification is True
        assert cases_by_key[neg_cand["case_key"]].requires_authoritative_verification is False
        assert cases_by_key["plain-exact-1"].requires_authoritative_verification is False

        # Distinguish all 3 case outcomes explicitly: PASS, FAIL (wrong answer), and UNKNOWN (insufficient evidence).
        assert res_by_key["plain-exact-1"].derived_status == "PASS"
        assert res_by_key["plain-exact-wrong"].derived_status == "FAIL"
        assert res_by_key[neg_cand["case_key"]].derived_status == "PASS"
        assert res_by_key[conflict_cand["case_key"]].derived_status == "UNKNOWN"
        # ExactMatch applies ONLY to plain non-assertion cases -> 1/2 = 0.500000.
        assert str(eval_run.metrics_json["ExactMatch"]) == "0.500000"
        # StructuredAssertionPass applies ONLY to $aof_assertions cases -> 1.000000 (UNKNOWN is NOT miscounted as FAIL).
        assert str(eval_run.metrics_json["StructuredAssertionPass"]) == "1.000000"
        # AuthoritativeCorrectness denominator includes the UNKNOWN required case -> None.
        assert eval_run.metrics_json.get("AuthoritativeCorrectness") is None

        # Policy with ONLY StructuredAssertionPass GE 1 (no CriticalCasePassRate/Judge/Citation rules):
        # Gate MUST NOT PASS while a required authoritative verification case is UNKNOWN!
        auth_policy.rules_json = [
            {
                "id": "r-struct-only",
                "source": "EVAL",
                "metric": "StructuredAssertionPass",
                "comparison": "GE",
                "threshold": "1",
                "severity": "BLOCK",
            }
        ]
        db.flush()
        dec_unknown, delivery_unknown = evaluate_run_gate(
            db, ctx, prun, auth_policy, False, eval_run
        )
        assert dec_unknown.verdict == "ERROR"
        assert dec_unknown.error_classification == "UNKNOWN_REQUIRED_OUTCOME"
        assert delivery_unknown == "GATE_BLOCKED"
        assert dec_unknown.rule_results_json[0]["outcome"] == "PASS"
        triggers, pending = resolve_review_triggers_for_decision(
            db, ctx, policy=auth_policy, decision=dec_unknown, eval_run=eval_run
        )
        assert triggers == ["UNKNOWN_REQUIRED_OUTCOME"]
        assert [p["case_key"] for p in pending] == [conflict_cand["case_key"]]

        # Uncomputable required AuthoritativeCorrectness -> ERROR / UNCOMPUTABLE_METRIC (hard block, no human review).
        auth_policy.rules_json = [
            {
                "id": "r-auth",
                "source": "EVAL",
                "metric": "AuthoritativeCorrectness",
                "comparison": "GE",
                "threshold": "1",
                "severity": "BLOCK",
            }
        ]
        db.flush()
        dec_err, delivery_err = evaluate_run_gate(
            db, ctx, prun, auth_policy, False, eval_run
        )
        assert dec_err.verdict == "ERROR"
        assert dec_err.error_classification == "UNCOMPUTABLE_METRIC"
        assert delivery_err == "GATE_BLOCKED"
        assert resolve_review_triggers_for_decision(
            db, ctx, policy=auth_policy, decision=dec_err, eval_run=eval_run
        ) == ([], [])

        # Factual wrong-answer ExactMatch rule alongside unresolved required UNKNOWN:
        # Unresolved UNKNOWN takes non-waivable ERROR precedence while recording ExactMatch FAIL;
        # after human review approves the UNKNOWN case, ExactMatch FAIL surfaces directly.
        auth_policy.rules_json = [
            {
                "id": "r-exact",
                "source": "EVAL",
                "metric": "ExactMatch",
                "comparison": "GE",
                "threshold": "1",
                "severity": "BLOCK",
            }
        ]
        db.flush()
        dec_pre, delivery_pre = evaluate_run_gate(
            db, ctx, prun, auth_policy, False, eval_run
        )
        assert dec_pre.verdict == "ERROR"
        assert dec_pre.error_classification == "UNKNOWN_REQUIRED_OUTCOME"
        assert dec_pre.rule_results_json[0]["outcome"] == "FAIL"
        assert delivery_pre == "GATE_BLOCKED"

        dec_fail, delivery_fail = evaluate_run_gate(
            db, ctx, prun, auth_policy, False, eval_run, unknown_required_approved=True
        )
        assert dec_fail.verdict == "FAIL"
        assert dec_fail.error_classification is None
        assert delivery_fail == "GATE_BLOCKED"


def test_chain_4_knowledge_binding_enforcement_and_protected_judge_scopes(integration_env):
    """Chain 4: Missing reference snapshot binding rejected, multi-T1 snapshot rejected with explicit limitation,
    and ProtectedJudgeEvaluator invokes judge_knowledge_grounded with valid scopes (authoritative & runtime_faithfulness).
    """
    client, app, headers, ws_id, admin_id, cp_ws = integration_env
    proj = _make_project(client, headers, "int-chain-4", "Chain 4 Judge & Bindings")
    t1_a = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c4-t1-a", tier="T1",
        files={"doc_a.md": "Warranty is 24 months."},
    )
    t1_b = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c4-t1-b", tier="T1",
        files={"doc_b.md": "Returns allowed within 30 days."},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c4-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()

    # 1. Single T1 snapshot dataset version MUST reject dispatch when reference_knowledge_snapshot_id is omitted!
    items_a = client.get(f"/api/v1/knowledge/snapshots/{t1_a['id']}", headers=headers).json()["items"]
    _, c1_list, _ = _llm_stage_t1_candidates(
        app, ws_id, admin_id, ds["id"], [t1_a["id"]],
        [{
            "case_key": "c4-a", "category": "knowledge_grounding", "tags_json": ["family:c4-a"],
            "is_critical": True, "requires_authoritative_verification": True, "probe_id": "knowledge_grounding",
            "rule_statement": "Rule A", "design_rationale": "Single snapshot binding test",
            "input_json": {"query": "State rule A"},
            "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}]}},
            "oracle_refs": [{"snapshot_id": t1_a["id"], "item_id": items_a[0]["id"], "quote": items_a[0]["content_text"][:20]}],
        }],
    )
    c1 = c1_list[0]
    assert client.post(
        f"/api/v1/candidates/{c1['id']}/review",
        json={"version_no": c1["version_no"], "expected_content_sha256": c1["content_sha256"], "decision": "APPROVED", "confirm_oracle_support": True},
        headers=headers,
    ).status_code == 200
    v1 = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v1-one-snap", "candidate_ids": [c1["id"]]},
        headers=headers,
    ).json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c4")
        with pytest.raises(ServiceError) as exc_missing:
            _seed_pipeline_run(db, ctx, proj["id"], v1["id"], reference_snapshot_id=None)
        assert exc_missing.value.code == "KNOWLEDGE_BINDING_REQUIRED"
        # Mismatched valid T1 snapshot MUST be rejected with 409 CONFLICT!
        with pytest.raises(ServiceError) as exc_mismatch:
            _seed_pipeline_run(db, ctx, proj["id"], v1["id"], reference_snapshot_id=t1_b["id"])
        assert exc_mismatch.value.status == 409

    # 2. Multi-T1 snapshot dataset version MUST be explicitly rejected with clear product limitation error!
    items_b = client.get(f"/api/v1/knowledge/snapshots/{t1_b['id']}", headers=headers).json()["items"]
    _, c2_list, _ = _llm_stage_t1_candidates(
        app, ws_id, admin_id, ds["id"], [t1_b["id"]],
        [{
            "case_key": "c4-b", "category": "knowledge_grounding", "tags_json": ["family:c4-b"],
            "is_critical": True, "requires_authoritative_verification": True, "probe_id": "knowledge_grounding",
            "rule_statement": "Rule B", "design_rationale": "Multi snapshot binding test",
            "input_json": {"query": "State rule B"},
            "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "exists", "path": ["answer"]}]}},
            "oracle_refs": [{"snapshot_id": t1_b["id"], "item_id": items_b[0]["id"], "quote": items_b[0]["content_text"][:20]}],
        }],
    )
    c2 = c2_list[0]
    assert client.post(
        f"/api/v1/candidates/{c2['id']}/review",
        json={"version_no": c2["version_no"], "expected_content_sha256": c2["content_sha256"], "decision": "APPROVED", "confirm_oracle_support": True},
        headers=headers,
    ).status_code == 200
    v2 = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v2-multi-snap", "base_version_tag": "v1-one-snap", "candidate_ids": [c2["id"]]},
        headers=headers,
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c4-multi")
        with pytest.raises(ServiceError) as exc_multi:
            _seed_pipeline_run(db, ctx, proj["id"], v2["id"], reference_snapshot_id=t1_a["id"])
        assert exc_multi.value.code == "MULTI_REFERENCE_SNAPSHOT_UNSUPPORTED"

    # 3. End-to-end signed attested execution & ingestion for T1 vs T4 knowledge conflict
    t1_judge_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c4-t1-judge", tier="T1",
        files={"warranty.md": "Warranty is 24 months."}, allow_external_llm=True, rel_dir="c4-t1-judge",
    )
    t4_rt_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c4-t4-stale", tier="T4",
        files={"warranty.md": "Warranty is 12 months."}, allow_external_llm=True, rel_dir="c4-t4",
    )
    ds_judge = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c4-ds-judge", "sensitivity_level": "PUBLIC", "allow_external_llm": True},
        headers=headers,
    ).json()
    judge_ver_resp = client.post(
        f"/api/v1/datasets/{ds_judge['id']}/versions/import",
        json={
            "version_tag": "v3-judge-e2e",
            "cases": [{
                "case_key": "warranty-conflict-1",
                "category": "authority_contradiction",
                "tags_json": ["family:warranty", "ac86:t1-vs-t4"],
                "is_critical": True,
                "requires_authoritative_verification": True,
                "input_json": {"q": "What is the warranty period?"},
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [{"op": "exists", "path": ["answer"]}],
                    }
                },
                "expected_tools_json": None,
                "expected_contexts_json": ["warranty.md"],
            }],
        },
        headers=headers,
    )
    assert judge_ver_resp.status_code == 201, judge_ver_resp.text
    judge_ver = judge_ver_resp.json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c4-e2e")
        # Run A: AuthoritativeSemanticCorrectness=0 on T1 vs T4 contradiction -> derived_status == FAIL
        bp_a, prun_a, _, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            judge_ver["id"],
            reference_snapshot_id=t1_judge_snap["id"],
            runtime_snapshot_id=t4_rt_snap["id"],
        )
        er_auth, res_auth, _, _ = _execute_protected_eval_end_to_end(
            db,
            app,
            ctx,
            bp_a,
            prun_a,
            judge_ver["id"],
            observed_contexts={("warranty-conflict-1", 1): ["warranty.md"]},
            sut_responses={("warranty-conflict-1", 1): {"actual_output": {"answer": "12 months"}}},
            extra_case_metrics=lambda _ck, _ti, _obs: {
                "AuthoritativeSemanticCorrectness": "0.000000",
                "Faithfulness": "1.000000",
            },
        )
        assert er_auth.status == "COMPLETED"
        assert res_auth[0].derived_status == "FAIL"
        assert str(er_auth.metrics_json["AuthoritativeSemanticCorrectness"]) == "0.000000"
        assert res_auth[0].evidence_json["aof_knowledge_evaluation"]["t1_vs_t4_divergence"] is True

        # Run B: Runtime Faithfulness=1.0 alone on a requires_authoritative_verification=True case -> UNKNOWN (AC86)
        bp_b, prun_b, _, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            judge_ver["id"],
            reference_snapshot_id=t1_judge_snap["id"],
            runtime_snapshot_id=t4_rt_snap["id"],
        )
        er_rt, res_rt, _, _ = _execute_protected_eval_end_to_end(
            db,
            app,
            ctx,
            bp_b,
            prun_b,
            judge_ver["id"],
            observed_contexts={("warranty-conflict-1", 1): ["warranty.md"]},
            sut_responses={("warranty-conflict-1", 1): {"actual_output": {"answer": "12 months"}}},
            extra_case_metrics=lambda _ck, _ti, _obs: {"Faithfulness": "1.000000"},
        )
        assert er_rt.status == "COMPLETED"
        assert str(er_rt.metrics_json["Faithfulness"]) == "1.000000"
        assert res_rt[0].derived_status == "UNKNOWN"


def test_chain_5_restricted_failure_staging_import_bypass_and_egress_closure(integration_env):
    """Chain 5: Restricted dataset -> failed EvalRun -> stage_from_eval_failure ->
    cannot publish into external-enabled dataset -> cannot bypass via HUMAN_ATTESTED_IMPORT ->
    ProjectContext filters restricted failures -> fabricated historical_ref rejected -> Jenkins egress blocks.
    """
    client, app, headers, ws_id, admin_id, cp_ws = integration_env
    proj = _make_project(client, headers, "int-chain-5", "Chain 5 Egress")
    restricted_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c5-secret-spec", tier="T1",
        files={"secret_policy.md": "Internal margin ceiling is 12%."}, allow_external_llm=False,
    )
    rt_t4_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c5-runtime-t4", tier="T4",
        files={"runtime_cache.md": "Cached margin note."}, allow_external_llm=True, rel_dir="c5-t4",
    )
    ds_restricted = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c5-restricted", "sensitivity_level": "RESTRICTED", "allow_external_llm": False},
        headers=headers,
    ).json()
    ds_local_target = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c5-local-target", "sensitivity_level": "INTERNAL", "allow_external_llm": False},
        headers=headers,
    ).json()
    ds_external = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c5-external", "sensitivity_level": "PUBLIC", "allow_external_llm": True},
        headers=headers,
    ).json()

    # 1. Seed a failed EvalRun on ds_restricted bound to BOTH restricted T1 snapshot and T4 runtime snapshot
    r_ver = client.post(
        f"/api/v1/datasets/{ds_restricted['id']}/versions/import",
        json={
            "version_tag": "v1-sec",
            "cases": [{
                "case_key": "sec-case-1",
                "category": "secret_margin_check",
                "tags_json": ["family:sec"],
                "is_critical": True,
                "input_json": {"q": "margin?"},
                "expected_output_json": {"margin": True},
                "expected_tools_json": None,
                "expected_contexts_json": None,
            }],
        },
        headers=headers,
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c5")
        bp, prun, _, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            r_ver["id"],
            total_trials=1,
            reference_snapshot_id=restricted_snap["id"],
            runtime_snapshot_id=rt_t4_snap["id"],
        )
        eval_run, res_rows, _, _ = _execute_protected_eval_end_to_end(
            db, app, ctx, bp, prun, r_ver["id"], total_trials=1,
            sut_responses={("sec-case-1", 1): {"actual_output": {"margin": False}}},
        )
        assert res_rows[0].derived_status == "FAIL"
        eval_run_id = eval_run.id
        case_result_id = res_rows[0].id

    # 2. ProjectContext (test_design) MUST NOT leak restricted failure categories
    ctx_resp = client.get(f"/api/v1/projects/{proj['id']}/context?role=test_design", headers=headers)
    assert ctx_resp.status_code == 200, ctx_resp.text
    cats = [c["category"] for c in ctx_resp.json()["projection"]["failure_categories"]]
    assert "secret_margin_check" not in cats

    # 3A. F-02: Stage failed case into local-only target -> MUST inherit ONLY authoritative T1 snapshot (NOT T4!)
    # and enforce KNOWLEDGE_BINDING_REQUIRED + allow_external_llm=False after approval & re-publication!
    staged_local = client.post(
        f"/api/v1/datasets/{ds_local_target['id']}/candidates/stage-from-failure",
        json={"eval_run_id": eval_run_id, "case_result_ids": [case_result_id]},
        headers=headers,
    )
    assert staged_local.status_code == 201, staged_local.text
    assert staged_local.json()["rejected"] == []
    sl = staged_local.json()["candidates"][0]
    inherited_snaps = [s["snapshot_id"] for s in sl["provenance_json"]["knowledge"]["snapshots"]]
    assert inherited_snaps == [restricted_snap["id"]]
    assert rt_t4_snap["id"] not in inherited_snaps
    assert sl["provenance_json"]["governance"]["allow_external_llm"] is False
    assert client.post(
        f"/api/v1/candidates/{sl['id']}/review",
        json={"version_no": sl["version_no"], "expected_content_sha256": sl["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    ).status_code == 200
    pub_local = client.post(
        f"/api/v1/datasets/{ds_local_target['id']}/publish-approved",
        json={"version_tag": "v1-staged-local", "candidate_ids": [sl["id"]]},
        headers=headers,
    )
    assert pub_local.status_code == 201, pub_local.text
    pl_ver = pub_local.json()
    assert pl_ver["approval_manifest_json"]["knowledge_snapshot_ids"] == [restricted_snap["id"]]
    assert pl_ver["approval_manifest_json"]["inherited_allow_external_llm"] is False
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c5-f02")
        with pytest.raises(ServiceError) as exc_req:
            _seed_pipeline_run(db, ctx, proj["id"], pl_ver["id"], reference_snapshot_id=None)
        assert exc_req.value.code == "KNOWLEDGE_BINDING_REQUIRED"
        # Binding the inherited T1 snapshot succeeds and preserves AOF_ALLOW_EXTERNAL_LLM == false
        bp_pl, prun_pl, _, _ = _seed_pipeline_run(
            db, ctx, proj["id"], pl_ver["id"], reference_snapshot_id=restricted_snap["id"]
        )
        _, _, _, pl_params = _execute_protected_eval_end_to_end(
            db, app, ctx, bp_pl, prun_pl, pl_ver["id"], total_trials=1,
            sut_responses={(sl["case_key"], 1): {"actual_output": {"margin": True}}},
        )
        assert pl_params["AOF_ALLOW_EXTERNAL_LLM"] == "false"

    # 3B. Stage failed case from restricted dataset into external-enabled dataset -> MUST inherit restricted egress & block publish!
    staged = client.post(
        f"/api/v1/datasets/{ds_external['id']}/candidates/stage-from-failure",
        json={"eval_run_id": eval_run_id, "case_result_ids": [case_result_id]},
        headers=headers,
    )
    assert staged.status_code == 201, staged.text
    assert staged.json()["rejected"] == []
    sc = staged.json()["candidates"][0]
    assert sc["provenance_json"]["governance"]["allow_external_llm"] is False
    rev = client.post(
        f"/api/v1/candidates/{sc['id']}/review",
        json={"version_no": sc["version_no"], "expected_content_sha256": sc["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    )
    assert rev.status_code == 200, rev.text

    pub_blocked = client.post(
        f"/api/v1/datasets/{ds_external['id']}/publish-approved",
        json={"version_tag": "v1-leak", "candidate_ids": [sc["id"]]},
        headers=headers,
    )
    assert pub_blocked.status_code == 409, pub_blocked.text

    # 4. F-04: Raw HUMAN_ATTESTED_IMPORT MUST block identical AND metadata-mutated (case_key/tags_json) governed candidates!
    raw_bypass = client.post(
        f"/api/v1/datasets/{ds_external['id']}/versions/import",
        json={"version_tag": "v1-bypass", "cases": [sc["case_json"]]},
        headers=headers,
    )
    assert raw_bypass.status_code == 409, raw_bypass.text

    r_items = client.get(f"/api/v1/knowledge/snapshots/{restricted_snap['id']}", headers=headers).json()["items"]
    _, rc_list, _ = _llm_stage_t1_candidates(
        app, ws_id, admin_id, ds_restricted["id"], [restricted_snap["id"]],
        [{
            "case_key": "c5-restricted-cand", "category": "knowledge_grounding", "tags_json": ["family:c5-r"],
            "is_critical": True, "requires_authoritative_verification": True, "probe_id": "knowledge_grounding",
            "rule_statement": "Restricted policy rule", "design_rationale": "Cross-dataset metadata bypass check",
            "input_json": {"query": "Restricted policy?"},
            "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": True}]}},
            "oracle_refs": [{"snapshot_id": restricted_snap["id"], "item_id": r_items[0]["id"], "quote": r_items[0]["content_text"][:20]}],
        }],
    )
    rc = rc_list[0]
    assert client.post(
        f"/api/v1/candidates/{rc['id']}/review",
        json={"version_no": rc["version_no"], "expected_content_sha256": rc["content_sha256"], "decision": "APPROVED", "confirm_oracle_support": True},
        headers=headers,
    ).status_code == 200
    mutated_rc = {
        **rc["case_json"],
        "case_key": "renamed-bypass-key",
        "tags_json": ["family:completely-different-tag"],
    }
    cross_ds_meta_bypass = client.post(
        f"/api/v1/datasets/{ds_external['id']}/versions/import",
        json={"version_tag": "v1-snap-meta-bypass", "cases": [mutated_rc]},
        headers=headers,
    )
    assert cross_ds_meta_bypass.status_code == 409, cross_ds_meta_bypass.text

    # 5. F-03: historical_ref rejects fabricated run_id, omitted source_case_key, AND JSON bool-vs-int (True vs 1) mismatch!
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c5-hist")

        class _SpoofHistoricalGen:
            def generate(self, _ctx, _req, _policy):
                return CandidateGenerationOutput(
                    drafts=(
                        {
                            "case_key": "spoof-hist-run",
                            "category": "regression",
                            "tags_json": [],
                            "is_critical": True,
                            "probe_id": "failure_regression",
                            "rule_statement": "Spoofed eval_run_id guard.",
                            "design_rationale": "Verify mismatched eval_run_id fails closed.",
                            "input_json": {"q": "margin?"},
                            "expected_output_json": {"margin": True},
                            "historical_ref": {
                                "eval_run_id": "00000000-0000-4000-8000-000000000000",
                                "case_result_id": case_result_id,
                                "source_case_key": "sec-case-1",
                            },
                        },
                        {
                            "case_key": "spoof-hist-missing-key",
                            "category": "regression",
                            "tags_json": [],
                            "is_critical": True,
                            "probe_id": "failure_regression",
                            "rule_statement": "Missing source_case_key guard.",
                            "design_rationale": "Verify omitted source_case_key fails closed.",
                            "input_json": {"q": "margin?"},
                            "expected_output_json": {"margin": True},
                            "historical_ref": {
                                "eval_run_id": eval_run_id,
                                "case_result_id": case_result_id,
                            },
                        },
                        {
                            "case_key": "spoof-hist-type-mismatch",
                            "category": "regression",
                            "tags_json": [],
                            "is_critical": True,
                            "probe_id": "failure_regression",
                            "rule_statement": "Type mismatch guard.",
                            "design_rationale": "Verify numeric 1 != bool True fails closed.",
                            "input_json": {"q": "margin?"},
                            "expected_output_json": {"margin": 1},
                            "historical_ref": {
                                "eval_run_id": eval_run_id,
                                "case_result_id": case_result_id,
                                "source_case_key": "sec-case-1",
                            },
                        },
                        {
                            "case_key": "spoof-hist-input-mutated",
                            "category": "regression",
                            "tags_json": [],
                            "is_critical": True,
                            "probe_id": "failure_regression",
                            "rule_statement": "Mutated input guard.",
                            "design_rationale": "Verify mutating historical input_json fails closed.",
                            "input_json": {"q": "different question?", "extra": 1},
                            "expected_output_json": {"margin": True},
                            "historical_ref": {
                                "eval_run_id": eval_run_id,
                                "case_result_id": case_result_id,
                                "source_case_key": "sec-case-1",
                            },
                        },
                    ),
                    model_name="spoof",
                    protocol="openai_compatible",
                    prompt_sha256="f" * 64,
                )

        run_spoof, cands_spoof, rej_spoof = cands_dom.generate_candidates(
            db,
            ctx,
            ds_restricted["id"],
            cands_dom.GenerateCandidatesRequest(producer="NATIVE_LLM", source_eval_run_id=eval_run_id),
            context_projection={"identity": {"status": "ACTIVE"}, "approved_notes": []},
            context_sha256="c" * 64,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_SpoofHistoricalGen(),
        )
        assert cands_spoof == [] and run_spoof.rejected_draft_count == 4 and len(rej_spoof) == 4
        assert all(r.reason == "INVALID_HISTORICAL_REF" for r in rej_spoof)

    # 6. Jenkins _effective_eval_egress AND dispatch.effective_external_llm enforce inherited_allow_external_llm == False
    # even if the parent dataset flag were True (independent manifest inheritance proof)!
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c5-ci")
        # Create an unrestricted dataset version and mark manifest inherited_allow_external_llm=False
        ext_ver_row = client.post(
            f"/api/v1/datasets/{ds_external['id']}/versions/import",
            json={
                "version_tag": "v-ext-manifest-lock",
                "cases": [{
                    "case_key": "ext-independent-1",
                    "category": "general",
                    "tags_json": ["family:ext"],
                    "is_critical": False,
                    "input_json": {"q": "unrelated independent question"},
                    "expected_output_json": {"a": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }],
            },
            headers=headers,
        ).json()
        ver_orm, owner_orm = eval_dispatch.bound_version(db, ctx, proj["id"], ext_ver_row["id"])
        ver_orm.approval_manifest_json = {
            **(ver_orm.approval_manifest_json or {}),
            "inherited_allow_external_llm": False,
        }
        db.commit()
        assert owner_orm.allow_external_llm is True
        assert eval_dispatch.effective_external_llm(owner_orm, {}, ver_orm) is False
        bp = PipelineBlueprint(
            workspace_id=ws_id, project_id=proj["id"], revision=99,
            stage_config_json={"stages": [{"key": "eval", "enabled": True, "parameters": {"dataset_version_id": ext_ver_row["id"]}}]},
            existing_jenkinsfile_mode="GENERATED", rendered_jenkinsfile="pipeline {}", template_version="v1",
        )
        adapter = JenkinsAdapter.__new__(JenkinsAdapter)
        assert adapter._effective_eval_egress(db, ctx, bp, {"dataset_version_id": ext_ver_row["id"]}, {}) is False


def test_chain_6_enterprise_import_and_offline_template_without_llm_endpoint(integration_env):
    """Chain 6: Independent enterprise self-uploaded dataset imports cleanly, deterministic-only eval runs,
    AND offline NATIVE_TEMPLATE on unrestricted sources can publish into an external-enabled dataset
    even when NO external LLM endpoint is configured in workspace settings!
    """
    client, app, headers, ws_id, admin_id, cp_ws = integration_env
    proj = _make_project(client, headers, "int-chain-6", "Chain 6 Normal Paths")
    public_snap = _seed_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="c6-public-spec", tier="T1",
        files={"faq.md": "Support hours are 09:00 to 18:00 UTC."}, allow_external_llm=True,
    )
    ds_ext = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "c6-ext-ds", "sensitivity_level": "PUBLIC", "allow_external_llm": True},
        headers=headers,
    ).json()

    # 1. Independent enterprise manual import works cleanly AND executes deterministic evaluation -> Gate PASS!
    imp = client.post(
        f"/api/v1/datasets/{ds_ext['id']}/versions/import",
        json={
            "version_tag": "v1-enterprise",
            "cases": [{
                "case_key": "ent-manual-1",
                "category": "faq",
                "tags_json": ["family:hours"],
                "is_critical": True,
                "input_json": {"q": "hours?"},
                "expected_output_json": {"hours": "09:00-18:00 UTC"},
                "expected_tools_json": [],
                "expected_contexts_json": None,
            }],
        },
        headers=headers,
    )
    assert imp.status_code == 201, imp.text
    ent_ver = imp.json()

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c6-ent")
        bp_e, prun_e, pol_e, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            ent_ver["id"],
            policy_rules=[
                {
                    "id": "r-exact",
                    "source": "EVAL",
                    "metric": "ExactMatch",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        er_ent, res_ent, _, _ = _execute_protected_eval_end_to_end(
            db,
            app,
            ctx,
            bp_e,
            prun_e,
            ent_ver["id"],
            observed_tools={("ent-manual-1", 1): []},
            sut_responses={("ent-manual-1", 1): {"actual_output": {"hours": "09:00-18:00 UTC"}}},
        )
        assert er_ent.status == "COMPLETED"
        assert res_ent[0].derived_status == "PASS"
        assert str(er_ent.metrics_json["ExactMatch"]) == "1.000000"
        assert str(er_ent.metrics_json["ToolSequenceMatch"]) == "1.000000"
        dec_ent = GateEngine().evaluate(
            pol_e,
            tests=None,
            target=Evidence(
                project_id=proj["id"], content_hash=ent_ver["content_sha256"], config_hash="e" * 64,
                case_count=1, metrics=er_ent.metrics_json, status=er_ent.status, failure_reason=None,
            ),
            base=None,
        )
        assert dec_ent.verdict == "PASS"
        assert dec_ent.delivery == "SUCCEEDED"

    # 2. Offline NATIVE_TEMPLATE with NO external LLM configured publishes cleanly AND runs deterministic evaluation!
    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="Chain6 IO",
        body_json={
            "endpoint_path": "/invoke", "question_path": "query", "fixed_fields": {},
            "answer_path": "answer", "abstain_signal": {"path": "abstained", "value": True},
        },
        allow_external_llm=True,
    )
    _approve_note(
        client, headers, proj["id"], kind="RULE", title="Chain6 Scope",
        body_json={"out_of_scope_topics": ["What is the undocumented private exception?"]},
        allow_external_llm=True,
    )
    gen = client.post(
        f"/api/v1/datasets/{ds_ext['id']}/generate-candidates",
        json={"producer": "NATIVE_TEMPLATE", "knowledge_snapshot_ids": [public_snap["id"]]},
        headers=headers,
    )
    assert gen.status_code == 201, gen.text
    cand = next(c for c in gen.json()["candidates"] if c["case_json"]["category"] == "negative_abstention")
    assert cand["provenance_json"]["governance"]["allow_external_llm"] is True
    rev = client.post(
        f"/api/v1/candidates/{cand['id']}/review",
        json={"version_no": cand["version_no"], "expected_content_sha256": cand["content_sha256"], "decision": "APPROVED"},
        headers=headers,
    )
    assert rev.status_code == 200, rev.text
    pub = client.post(
        f"/api/v1/datasets/{ds_ext['id']}/publish-approved",
        json={"version_tag": "v2-offline-approved", "candidate_ids": [cand["id"]]},
        headers=headers,
    )
    assert pub.status_code == 201, pub.text
    pub_ver = pub.json()
    assert pub_ver["approval_manifest_json"]["inherited_allow_external_llm"] is True

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-c6-offline")
        bp_o, prun_o, pol_o, _ = _seed_pipeline_run(
            db,
            ctx,
            proj["id"],
            pub_ver["id"],
            reference_snapshot_id=public_snap["id"],
            policy_rules=[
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
        er_off, res_off, _, _ = _execute_protected_eval_end_to_end(
            db,
            app,
            ctx,
            bp_o,
            prun_o,
            pub_ver["id"],
            observed_contexts={(cand["case_key"], 1): []},
            sut_responses={(cand["case_key"], 1): {"actual_output": {"abstained": True}}},
        )
        assert er_off.status == "COMPLETED"
        assert res_off[0].derived_status == "PASS"
        assert str(er_off.metrics_json["StructuredAssertionPass"]) == "1.000000"
        dec_off = GateEngine().evaluate(
            pol_o,
            tests=None,
            target=Evidence(
                project_id=proj["id"], content_hash=pub_ver["content_sha256"], config_hash="e" * 64,
                case_count=1, metrics=er_off.metrics_json, status=er_off.status, failure_reason=None,
            ),
            base=None,
        )
        assert dec_off.verdict == "PASS"
        assert dec_off.delivery == "SUCCEEDED"
