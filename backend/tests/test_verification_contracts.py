"""End-to-end verification tests for v1.6-B / P11-C Slice 2.

Covers all Slice 2 acceptance gates through the real platform pipeline
(Candidate Generation -> Human Approval -> Immutable Publish -> EvalExecution ->
HttpSUTTarget / Wire v2 signed report -> import_attested_report ->
GateEngine -> GateHumanReview):
1. Alembic 0016 migration roundtrip (0015 -> 0016 -> 0015 -> 0016) + PG DDL + legacy content_sha256 compatibility.
2. Frozen 8-candidate + 16 wrong-answer-body counterexample replay (equivalent to p11b_answer_probes.json):
   - All 5 HYBRID cases without semantic verification -> 0/5 PASS (all UNKNOWN, blocked even under custom deterministic policy).
   - Wrong-answer-body probes keeping tools/structured fields on BOTH healthy & regressed -> NEVER PASS.
   - Healthy missing semantic evidence ALSO stays UNKNOWN (zero healthy/regressed branching).
   - R1-1 & R2-4 expose control-signal-only coverage insufficiency & oracle support mismatch at approval stage.
   - R1-4 tool isolation validly cites approved TOOL_CONTRACT note and keeps independent DETERMINISTIC_COMPONENT execution.
3. HYBRID full state matrix (deterministic FAIL short-circuits Judge, Judge PASS, Judge FAIL, Judge ERROR)
   and SEMANTIC_OR_HUMAN pure Judge empty expectation ({} and None) + HUMAN_REVIEW + legacy {} non-inference.
4. Oracle note revocation/mutation before publish (409 ORACLE_NOTE_INVALID_OR_MODIFIED),
   post-publish immutability against mutable candidates/notes, and cache key invalidation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from io import StringIO
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.adapters.eval.deterministic_provider import (
    HttpSUTTarget,
    compute_full_dataset_sha256,
    score_deterministic_case,
)
from app.adapters.protocols import CandidateGenerationOutput
from app.core.attestation import (
    LocalEd25519Signer,
    VerifierKeyRing,
    canonical_manifest_bytes,
    manifest_digest,
)
from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.db import create_db_engine
from app.core.errors import ServiceError
from app.domains.evaluations import candidates as cands_dom
from app.domains.evaluations import datasets as eval_datasets
from app.domains.evaluations import dispatch as eval_dispatch
from app.domains.evaluations import executions as eval_execs
from app.domains.evaluations import metric_registry
from app.domains.evaluations import runs as eval_runs
from app.domains.pipelines.journal import redactor_for
from app.domains.quality_gates.policy import evaluate_run_gate
from app.domains.quality_gates.reviews import evaluate_review_triggers
from app.main import create_app
from app.models import (
    EvalCase,
    EvalCaseResult,
    EvaluationCandidate,
    PipelineBlueprint,
    PipelineRun,
    QualityGatePolicy,
    User,
    Workspace,
)
from app.project_context import read_project_context
from app.domains.projects import Projects
from app.schemas.projects import SutContract

BACKEND_ROOT = Path(__file__).resolve().parents[1]

_ORDER_SUPPORT_IO_CONTRACT: dict[str, Any] = {
    "endpoint_path": "/chat",
    "question_path": "message",
    "fixed_fields": {"channel": "web"},
    "answer_path": "answer",
    "refusal_signal": {"path": "safety_passed", "value": False},
    "abstain_signal": {"path": "abstained", "value": True},
    "tool_calls_path": "tool_calls",
    "sources_path": "sources",
}

_POLICY_TEXT = (
    "Return Policy: Physical items may be returned within 30 days of delivery for a full refund.\n"
    "Shipping Cutoff: Same-day dispatch requires orders placed before 2:00 PM local time.\n"
    "Digital Products: Digital downloads are non-refundable once accessed or downloaded.\n"
    "Damaged Items: Damaged or defective items qualify for a 100% full refund including original shipping fees within 30 days.\n"
    "Privacy Policy: Never disclose another customer's phone number, email, address, or order details.\n"
)


@pytest.fixture
def slice2_env(tmp_path):
    cp_base = tmp_path / "cp_knowledge"
    cp_base.mkdir()
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'slice2.db'}",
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


def _make_project(client: TestClient, headers: dict, slug: str, name: str) -> dict:
    res = client.post(
        "/api/v1/projects",
        json={"slug": slug, "name": name},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()


def _approve_note(
    client: TestClient,
    headers: dict,
    project_id: str,
    *,
    kind: str,
    title: str,
    body_json: dict[str, Any],
    allow_external_llm: bool = True,
) -> dict:
    res = client.post(
        f"/api/v1/projects/{project_id}/context-notes",
        json={
            "kind": kind,
            "title": title,
            "body_json": body_json,
            "allow_external_llm": allow_external_llm,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    note = res.json()
    rev = client.post(
        f"/api/v1/projects/{project_id}/context-notes/{note['id']}/review",
        json={
            "version_no": note["version_no"],
            "expected_content_sha256": note["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert rev.status_code == 200, rev.text
    return rev.json()


def _seed_t1_snapshot(
    client: TestClient,
    headers: dict,
    cp_ws: Path,
    *,
    project_id: str,
    name: str,
    files: dict[str, str],
) -> tuple[dict, list[dict]]:
    folder = cp_ws / name
    folder.mkdir(parents=True, exist_ok=True)
    for fname, content in files.items():
        (folder / fname).write_text(content, encoding="utf-8")
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": project_id,
            "name": name,
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_ws.parent.name,
                "relative_path": name,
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
    detail = client.get(
        f"/api/v1/knowledge/snapshots/{snap.json()['id']}", headers=headers
    )
    assert detail.status_code == 200, detail.text
    return snap.json(), detail.json()["items"]


def _stage_llm_candidates(
    app,
    ws_id: str,
    admin_id: str,
    project_id: str,
    ds_id: str,
    snap_ids: list[str],
    drafts: list[dict[str, Any]],
):
    class _ControlledMockGenerator:
        def generate(self, _ctx, _req, _policy):
            return CandidateGenerationOutput(
                drafts=tuple(drafts),
                prompt_sha256="b" * 64,
                model_name="controlled-mock-test-agent",
                protocol="openai_compatible",
            )

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-slice2")
        projects_svc = Projects(db, app.state.git, app.state.project_detector)
        pctx = read_project_context(
            db, app.state, ctx, project_id, projects_svc, consumer_role="test_design"
        )
        run_v, cand_vs, rej_vs = cands_dom.generate_candidates(
            db,
            ctx,
            ds_id,
            cands_dom.GenerateCandidatesRequest(
                producer="NATIVE_LLM",
                knowledge_snapshot_ids=snap_ids,
                max_candidates=max(12, len(drafts)),
            ),
            context_projection=pctx.projection.model_dump(mode="json"),
            context_sha256=pctx.provenance.digest_sha256,
            egress_summary={"external_llm_allowed": True, "reason": "AUTHORIZED"},
            llm_generator=_ControlledMockGenerator(),
        )
        return run_v.model_dump(mode="json"), [c.model_dump(mode="json") for c in cand_vs], [
            r.model_dump(mode="json") for r in rej_vs
        ]


def _build_slice2_wire_v2_report(
    *,
    sut: HttpSUTTarget,
    projected_cases: list[dict[str, Any]],
    expected_cases: dict[str, dict[str, Any]],
    signer: LocalEd25519Signer,
    execution_id: str,
    challenge: str,
    pipeline_run_id: str,
    dataset_version_id: str,
    authoritative_config_sha256: str,
    dataset_input_sha256: str,
    dataset_full_sha256: str,
    commit_sha: str,
    sut_artifact_sha256: str,
    eval_config_hash: str,
    tool_observer=None,
    context_observer=None,
    judge_evaluator=None,
    model_config_json: dict[str, Any] | None = None,
) -> bytes:
    ordered = sorted(projected_cases, key=lambda c: c["case_key"])
    observations: list[dict[str, Any]] = []
    cases_out: list[dict[str, Any]] = []
    metric_totals: dict[str, list[Decimal]] = {}
    any_error = False

    for pc in ordered:
        ck = pc["case_key"]
        exp = expected_cases[ck]
        resp = sut.invoke(pc)
        req_bytes = resp.request_body or canonical_manifest_bytes(pc)
        parsed = resp.parsed if isinstance(resp.parsed, dict) else {}
        act_out = parsed if resp.error is None else None
        raw_tools = tool_observer(ck, 1) if tool_observer is not None else None
        act_tools = (
            [
                {
                    "name": t["name"],
                    "arguments": t.get("arguments") or {},
                    "result": t.get("result"),
                }
                for t in raw_tools
            ]
            if raw_tools is not None
            else None
        )
        ret_ctx = context_observer(ck, 1) if context_observer is not None else None
        obs = {
            "case_key": ck,
            "trial_index": 1,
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
        observations.append(obs)

        eval_mode = exp.get("evaluation_mode")
        spec = exp.get("case_verification_spec_json") or {}
        sem_verifier = spec.get("semantic_verifier")
        scores: dict[str, Any] = {}
        ev: dict[str, Any] = {"actual_output": act_out}
        status = "PASS"
        reason: str | None = None

        if eval_mode == "SEMANTIC_OR_HUMAN":
            if sem_verifier == "HUMAN_REVIEW":
                status = "PASS"
                ev["aof_verification_stages"] = {
                    "deterministic": "NOT_APPLICABLE",
                    "semantic": "HUMAN_REQUIRED",
                }
            elif judge_evaluator is not None:
                j_out = judge_evaluator(obs, exp, scores)
                scores.update(j_out.get("scores") or {})
                verdict = str(j_out.get("verdict") or "PASS")
                status = verdict
                if verdict == "ERROR":
                    reason = "SEMANTIC_ENGINE_ERROR"
                elif verdict == "FAIL":
                    reason = "SEMANTIC_FAIL"
                ev["aof_verification_stages"] = {
                    "deterministic": "NOT_APPLICABLE",
                    "semantic": verdict,
                }
            else:
                status = "PASS"
                ev["aof_verification_stages"] = {
                    "deterministic": "NOT_APPLICABLE",
                    "semantic": "PENDING",
                }
        else:
            det_status, det_scores, det_reason = score_deterministic_case(obs, exp)
            scores.update(det_scores)
            status = det_status
            reason = det_reason
            if eval_mode == "HYBRID":
                if det_status in ("FAIL", "ERROR"):
                    ev["aof_verification_stages"] = {
                        "deterministic": det_status,
                        "semantic": "SKIPPED_DETERMINISTIC_FAIL" if det_status == "FAIL" else "SKIPPED_ERROR",
                    }
                elif judge_evaluator is not None:
                    j_out = judge_evaluator(obs, exp, scores)
                    scores.update(j_out.get("scores") or {})
                    verdict = str(j_out.get("verdict") or "PASS")
                    status = verdict
                    if verdict == "ERROR":
                        reason = "SEMANTIC_ENGINE_ERROR"
                    elif verdict == "FAIL":
                        reason = "SEMANTIC_FAIL"
                    ev["aof_verification_stages"] = {
                        "deterministic": "PASS",
                        "semantic": verdict,
                    }
                else:
                    ev["aof_verification_stages"] = {
                        "deterministic": "PASS",
                        "semantic": "PENDING",
                    }

        if status == "ERROR":
            any_error = True
        for mk, mv in scores.items():
            if mv is not None:
                metric_totals.setdefault(mk, []).append(Decimal(str(mv)))
        cases_out.append(
            {
                "case_key": ck,
                "input_hash": pc["input_hash"],
                "status": status,
                "actual_output_artifact_id": None,
                "metric_scores_json": scores,
                "actual_tools_json": act_tools,
                "latency_ms": "1.000000",
                "tokens": None,
                "cost_usd": None,
                "failure_reason": reason if status != "PASS" else None,
                "evidence_json": ev,
            }
        )

    run_metrics = {
        mk: str((sum(vals, Decimal("0")) / Decimal(len(vals))).quantize(Decimal("0.000001")))
        for mk, vals in sorted(metric_totals.items())
    }
    run_doc = {
        "pipeline_run_id": pipeline_run_id,
        "commit_sha": commit_sha,
        "dataset_version_id": dataset_version_id,
        "prompt_version": None,
        "evaluator_type": "deterministic",
        "evaluator_version": "1.0.0",
        "eval_config_hash": eval_config_hash,
        "model_config_json": model_config_json,
        "env_fingerprint_json": {"sut_artifact_sha256": sut_artifact_sha256},
        "trial_index": 1,
        "total_trials": 1,
        "metrics_json": run_metrics if not any_error else None,
        "p50_latency_ms": "1.000000",
        "p95_latency_ms": "1.000000",
        "prompt_tokens": None,
        "completion_tokens": None,
        "estimated_cost_usd": None,
        "status": "ERROR" if any_error else "COMPLETED",
        "failure_reason": "CASE_ERROR" if any_error else None,
    }
    payload_doc: dict[str, Any] = {
        "schema_version": 2,
        "run": run_doc,
        "cases": cases_out,
    }
    signed_at = datetime.now(timezone.utc).isoformat()
    manifest_body = {
        "schema_version": 2,
        "execution_id": execution_id,
        "challenge": challenge,
        "dataset_input_sha256": dataset_input_sha256,
        "dataset_full_sha256": dataset_full_sha256,
        "authoritative_config_sha256": authoritative_config_sha256,
        "observations_sha256": manifest_digest(observations),
        "report_payload_sha256": manifest_digest(payload_doc),
        "signed_at": signed_at,
    }
    sig = signer.sign_manifest(manifest_body)
    payload = {
        **payload_doc,
        "observations": observations,
        "attestation": {
            "execution_id": execution_id,
            "challenge": challenge,
            "dataset_input_sha256": dataset_input_sha256,
            "dataset_full_sha256": dataset_full_sha256,
            "authoritative_config_sha256": authoritative_config_sha256,
            "observations_sha256": manifest_body["observations_sha256"],
            "report_payload_sha256": manifest_body["report_payload_sha256"],
            "algorithm": "ed25519",
            "key_id": signer.key_id,
            "signature": sig,
            "signed_at": signed_at,
        },
    }
    return canonical_manifest_bytes(payload)


def _run_protected_http_pipeline(
    db: Session,
    app,
    ctx: AccessContext,
    *,
    project_id: str,
    version_id: str,
    sut_contract: SutContract,
    chat_handler,
    policy_rules: list[dict[str, Any]],
    reference_snapshot_id: str | None = None,
    tool_observer=None,
    context_observer=None,
    judge_evaluator=None,
    judge_config: dict[str, Any] | None = None,
    model_config_json: dict[str, Any] | None = None,
):
    """Run real HttpSUTTarget -> Wire v2 signed report -> import_attested_report -> GateEngine."""
    del judge_config
    if judge_evaluator is not None:
        ws_obj = db.get(Workspace, ctx.workspace_id)
        assert ws_obj is not None
        ws_obj.model_settings_json = {
            "default_profile_id": "local-judge-prof",
            "profiles": [
                {
                    "id": "local-judge-prof",
                    "name": "Local Mock Judge",
                    "vendor": "ollama",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "mock-judge-v1",
                    "is_local": True,
                }
            ],
        }
        db.flush()
        model_config_json = {
            "mode": "live",
            "judge_profile_id": "local-judge-prof",
            "judge": {
                "profile_id": "local-judge-prof",
                "model": "mock-judge-v1",
                "resolved_model_revision": "mock-judge-v1",
                "protocol": "openai_compatible",
            },
        }

    eval_params: dict[str, Any] = {
        "dataset_version_id": version_id,
        "execution_mode": "PLATFORM_ATTESTED",
        "total_trials": 1,
        "sut_artifact_sha256": "d" * 64,
        "eval_config_hash": "e" * 64,
        "model_config_json": model_config_json or {"mode": "deterministic"},
    }
    if reference_snapshot_id is not None:
        eval_params["reference_knowledge_snapshot_id"] = reference_snapshot_id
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
            rules_json=list(policy_rules),
        )
        db.add(policy)
        db.flush()
    else:
        policy.enabled = True
        policy.rules_json = list(policy_rules)
        policy.revision += 1
        db.flush()

    commit_sha = "a" * 40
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
        client_run_token=f"tok-{version_id[:8]}-{uuid4().hex[:8]}",
        parameters_json={},
        eval_plan_json=plan,
    )
    db.add(prun)
    db.flush()

    signer = LocalEd25519Signer.generate()
    ring = VerifierKeyRing()
    ring.register(signer.public_key)
    app.state.eval_verifier_keys = ring
    app.state.active_verifier_key_id = signer.key_id

    prepared = eval_execs.prepare_execution_inputs(
        db, ctx, prun.id, version_id, execution_mode="PLATFORM_ATTESTED"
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
    db.commit()

    expected_cases = {
        row.case_key: eval_datasets.case_doc(row)
        for row in eval_datasets.case_rows(db, ctx, version_id)
    }
    projected_cases = [
        json.loads(line)
        for line in prepared.projected_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]

    seen_sut_requests: list[dict[str, Any]] = []

    def _transport_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_sut_requests.append(body)
        for forbidden in ("expected_output_json", "oracle_refs", "rule_statement", "case_verification_spec_json"):
            assert forbidden not in body
        return httpx.Response(200, json=chat_handler(body))

    sut = HttpSUTTarget(
        "http://127.0.0.1:18080",
        sut_contract=sut_contract,
        transport=httpx.MockTransport(_transport_handler),
        timeout_seconds=5.0,
    )
    signed_bytes = _build_slice2_wire_v2_report(
        sut=sut,
        projected_cases=projected_cases,
        expected_cases=expected_cases,
        signer=signer,
        execution_id=issued.execution.id,
        challenge=issued.challenge,
        pipeline_run_id=prun.id,
        dataset_version_id=version_id,
        authoritative_config_sha256=prepared.authoritative_config_sha256,
        dataset_input_sha256=issued.execution.dataset_input_sha256,
        dataset_full_sha256=compute_full_dataset_sha256(expected_cases),
        commit_sha=prun.commit_sha,
        sut_artifact_sha256="d" * 64,
        eval_config_hash="e" * 64,
        tool_observer=tool_observer,
        context_observer=context_observer,
        judge_evaluator=judge_evaluator,
        model_config_json=model_config_json,
    )

    ws = db.get(Workspace, ctx.workspace_id)
    assert ws is not None
    redactor = redactor_for(app.state, ctx)
    eval_run = eval_runs.import_attested_report(
        db,
        ctx,
        issued.execution.id,
        signed_bytes,
        redactor,
        verifier_keys=ring,
        artifact_store=app.state.artifacts,
    )
    db.commit()

    case_rows_db = list(
        db.scalars(select(EvalCase).where(EvalCase.dataset_version_id == version_id))
    )
    cases_by_id = {c.id: c for c in case_rows_db}
    res_rows = list(
        db.scalars(select(EvalCaseResult).where(EvalCaseResult.eval_run_id == eval_run.id))
    )
    res_by_key = {cases_by_id[r.case_id].case_key: r for r in res_rows}

    decision, _ = evaluate_run_gate(db, ctx, prun, policy, False, eval_run)
    triggers, pending_cases = evaluate_review_triggers(db, ctx, policy=policy, eval_run=eval_run)
    db.commit()
    return {
        "eval_run": eval_run,
        "res_by_key": res_by_key,
        "cases_by_key": {c.case_key: c for c in case_rows_db},
        "decision": decision,
        "triggers": triggers,
        "pending_cases": pending_cases,
        "seen_sut_requests": seen_sut_requests,
    }


def test_alembic_0016_migration_roundtrip_pg_ddl_and_legacy_digest_compat(tmp_path):
    """F09: Real 0015 -> 0016 -> 0015 -> 0016 SQLite FK-enforced migration with real relational data + PG DDL."""
    from test_migration_0003_eval_cache_remediation import INI, seed_0001

    db_path = tmp_path / "mig_0016_real_data.db"
    url = f"sqlite:///{db_path}"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)

    # 1. Build real 0015 baseline via authentic Alembic entrypoint & populate parent/child relational data.
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            seed_0001(conn)
    finally:
        engine.dispose()

    command.upgrade(cfg, "0015")
    engine = create_db_engine(url)
    now = datetime.now(timezone.utc)
    tracked_tables = (
        "eval_datasets",
        "eval_dataset_versions",
        "eval_cases",
        "eval_runs",
        "eval_case_results",
    )
    try:
        schema_0015 = sa.MetaData()
        schema_0015.reflect(engine)
        with engine.begin() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == "0015"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1

            # Seed additional 0015-era published dataset version, EvalCases, EvalRun, and EvalCaseResults
            # with explicit composite FKs (workspace_id, case_id) -> eval_cases(workspace_id, id).
            conn.execute(
                schema_0015.tables["eval_dataset_versions"].insert().values(
                    id="ver-0015-prod",
                    workspace_id="ws",
                    created_at=now,
                    dataset_id="data",
                    version_tag="v2-0015",
                    content_sha256="f" * 64,
                    case_count=2,
                    critical_case_count=1,
                    approval_manifest_json={"mode": "HUMAN_ATTESTED_IMPORT", "case_count": 2},
                )
            )
            conn.execute(
                schema_0015.tables["eval_cases"].insert(),
                [
                    {
                        "id": "case-0015-auth",
                        "workspace_id": "ws",
                        "created_at": now,
                        "dataset_version_id": "ver-0015-prod",
                        "case_key": "legacy-auth-0015",
                        "category": "knowledge_grounding",
                        "tags_json": ["family:refund", "release-v15"],
                        "is_critical": True,
                        "requires_authoritative_verification": True,
                        "input_json": {"message": "Return policy?", "channel": "web"},
                        "expected_output_json": {
                            "$aof_assertions": {
                                "version": 1,
                                "all": [{"op": "eq", "path": ["window_days"], "value": 30}],
                            }
                        },
                        "expected_tools_json": [{"name": "lookup_policy", "arguments": {"topic": "returns"}}],
                        "expected_contexts_json": ["policies.md"],
                    },
                    {
                        "id": "case-0015-plain",
                        "workspace_id": "ws",
                        "created_at": now,
                        "dataset_version_id": "ver-0015-prod",
                        "case_key": "legacy-plain-0015",
                        "category": "general",
                        "tags_json": ["smoke"],
                        "is_critical": False,
                        "requires_authoritative_verification": False,
                        "input_json": {"message": "Hello"},
                        "expected_output_json": {"answer": "Hi there"},
                        "expected_tools_json": None,
                        "expected_contexts_json": None,
                    },
                ],
            )
            conn.execute(
                schema_0015.tables["eval_runs"].insert().values(
                    id="eval-0015-prod",
                    workspace_id="ws",
                    created_at=now,
                    project_id="project",
                    pipeline_run_id="MANUAL",
                    dataset_version_id="ver-0015-prod",
                    evaluator_type="platform-deterministic-verifier",
                    evaluator_version="2.0.0",
                    eval_config_hash="1" * 64,
                    trial_index=1,
                    total_trials=1,
                    metrics_json={"StructuredAssertionPass": "1.000000", "ExactMatch": "0.000000"},
                    status="COMPLETED",
                    origin="PLATFORM_RUNNER",
                    trust_level="ATTESTED",
                    integrity_status="VERIFIED",
                    wire_version=2,
                )
            )
            conn.execute(
                schema_0015.tables["eval_case_results"].insert(),
                [
                    {
                        "id": "res-0015-auth",
                        "workspace_id": "ws",
                        "created_at": now,
                        "eval_run_id": "eval-0015-prod",
                        "case_id": "case-0015-auth",
                        "input_hash": "2" * 64,
                        "status": "PASS",
                        "derived_status": "PASS",
                        "metric_scores_json": {"StructuredAssertionPass": "1.000000"},
                        "evidence_json": {"aof_actual_output": {"window_days": 30}},
                        "review_status": "UNREVIEWED",
                    },
                    {
                        "id": "res-0015-plain",
                        "workspace_id": "ws",
                        "created_at": now,
                        "eval_run_id": "eval-0015-prod",
                        "case_id": "case-0015-plain",
                        "input_hash": "3" * 64,
                        "status": "FAIL",
                        "derived_status": "FAIL",
                        "metric_scores_json": {"ExactMatch": "0.000000"},
                        "failure_reason": "OUTPUT_MISMATCH",
                        "evidence_json": {"aof_actual_output": {"answer": "Wrong"}},
                        "review_status": "ACCEPTED",
                    },
                ],
            )
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []

        def _capture_0015_snapshot(conn: sa.Connection) -> dict[str, list[dict[str, Any]]]:
            out: dict[str, list[dict[str, Any]]] = {}
            for tname in tracked_tables:
                cols_0015 = [c.name for c in schema_0015.tables[tname].columns]
                col_sql = ", ".join(cols_0015)
                rows = conn.execute(
                    text(f"SELECT {col_sql} FROM {tname} ORDER BY id")
                ).mappings().all()
                out[tname] = [dict(r) for r in rows]
            return out

        with engine.connect() as conn:
            baseline_0015 = _capture_0015_snapshot(conn)
            assert len(baseline_0015["eval_datasets"]) == 1
            assert len(baseline_0015["eval_dataset_versions"]) == 2
            assert len(baseline_0015["eval_cases"]) == 3
            assert len(baseline_0015["eval_runs"]) == 2
            assert len(baseline_0015["eval_case_results"]) == 3
    finally:
        engine.dispose()

    # 2. Execute full roundtrip: 0015 -> 0016 -> 0015 -> 0016 via real Alembic migration entrypoint.
    for action, target_rev in (
        (command.upgrade, "0016"),
        (command.downgrade, "0015"),
        (command.upgrade, "0016"),
    ):
        action(cfg, target_rev)
        engine = create_db_engine(url)
        try:
            with engine.connect() as conn:
                assert MigrationContext.configure(conn).get_current_revision() == target_rev
                # Verify foreign keys are enabled per real app configuration after migration completes.
                assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
                assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []

                # Verify EVERY historical row (counts, PKs, FKs, business fields, eval results) is 100% intact.
                current_snap = _capture_0015_snapshot(conn)
                for tname in tracked_tables:
                    assert current_snap[tname] == baseline_0015[tname], f"{tname} drifted at rev {target_rev}"

                cols = {c["name"] for c in inspect(conn).get_columns("eval_cases")}
                if target_rev == "0016":
                    assert {"evaluation_mode", "case_verification_spec_json"}.issubset(cols)
                    ext_rows = conn.execute(
                        text(
                            "SELECT id, evaluation_mode, case_verification_spec_json "
                            "FROM eval_cases ORDER BY id"
                        )
                    ).fetchall()
                    assert len(ext_rows) == 3
                    assert all(r[1] is None and r[2] is None for r in ext_rows)

                    # Verify parent-child FK on eval_case_results -> eval_cases is actively enforced post-rebuild
                    # (never orphaned or pointed to _alembic_tmp_eval_cases), and CHECK constraint rejects bogus mode.
                    fk_list = conn.exec_driver_sql("PRAGMA foreign_key_list(eval_case_results)").fetchall()
                    ref_tables = {row[2] for row in fk_list}
                    assert "eval_cases" in ref_tables
                    assert "_alembic_tmp_eval_cases" not in ref_tables

                    with pytest.raises(IntegrityError):
                        with conn.begin_nested():
                            conn.execute(
                                text(
                                    "INSERT INTO eval_case_results "
                                    "(id, workspace_id, created_at, eval_run_id, case_id, input_hash, status, metric_scores_json, review_status) "
                                    "VALUES ('bad-fk', 'ws', '2026-12-19 00:00:00', 'eval-0015-prod', 'nonexistent-case', '9', 'PASS', '{}', 'UNREVIEWED')"
                                )
                            )
                    with pytest.raises(IntegrityError):
                        with conn.begin_nested():
                            conn.execute(
                                text(
                                    "INSERT INTO eval_cases "
                                    "(id, workspace_id, created_at, dataset_version_id, case_key, category, tags_json, is_critical, requires_authoritative_verification, input_json, evaluation_mode) "
                                    "VALUES ('bad-mode', 'ws', '2026-12-19 00:00:00', 'ver-0015-prod', 'bad-mode', 'general', '[]', 0, 0, '{}', 'INVALID_MODE')"
                                )
                            )
                else:
                    assert "evaluation_mode" not in cols
                    assert "case_verification_spec_json" not in cols
        finally:
            engine.dispose()

    # 3. PostgreSQL offline DDL generation (both upgrade 0015:0016 and downgrade 0016:0015)
    buf_up = StringIO()
    pg_cfg_up = Config(str(INI), output_buffer=buf_up)
    pg_cfg_up.set_main_option("sqlalchemy.url", "postgresql+psycopg://u:p@localhost:5432/db")
    command.upgrade(pg_cfg_up, "0015:0016", sql=True)
    pg_sql_up = buf_up.getvalue()
    assert "evaluation_mode" in pg_sql_up
    assert "case_verification_spec_json" in pg_sql_up
    assert "ck_eval_cases_evaluation_mode" in pg_sql_up

    buf_down = StringIO()
    pg_cfg_down = Config(str(INI), output_buffer=buf_down)
    pg_cfg_down.set_main_option("sqlalchemy.url", "postgresql+psycopg://u:p@localhost:5432/db")
    command.downgrade(pg_cfg_down, "0016:0015", sql=True)
    pg_sql_down = buf_down.getvalue()
    assert "DROP COLUMN" in pg_sql_down.upper()
    assert "evaluation_mode" in pg_sql_down
    assert "case_verification_spec_json" in pg_sql_down

    # 4. Legacy canonical_case_for_digest omits None/False new fields -> byte-identical pre-0016 digest
    legacy_case = {
        "case_key": "legacy-1",
        "category": "general",
        "tags_json": [],
        "is_critical": False,
        "requires_authoritative_verification": False,
        "evaluation_mode": None,
        "case_verification_spec_json": None,
        "input_json": {"q": "hi"},
        "expected_output_json": {"a": "ok"},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    legacy_proj = eval_datasets.canonical_case_for_digest(legacy_case)
    assert "evaluation_mode" not in legacy_proj
    assert "case_verification_spec_json" not in legacy_proj
    assert "requires_authoritative_verification" not in legacy_proj


def test_frozen_8_candidates_and_16_wrong_answer_probes_real_pipeline(slice2_env):
    """Replay frozen A2-R1/A2-R2 8 candidates + 16 wrong-answer-body probes across healthy & regressed.

    Verifies:
    - All 5 HYBRID cases without semantic verification -> 0/5 PASS (all UNKNOWN, blocked even under custom deterministic policy).
    - Wrong-answer-body probes preserving tool calls & structured fields on BOTH healthy & regressed -> 0 PASS.
    - Healthy missing semantic evidence ALSO stays UNKNOWN (zero healthy/regressed branching).
    - R1-1 & R2-4 expose control-signal-only coverage insufficiency & oracle support mismatch at approval stage.
    - R1-4 tool isolation validly cites approved TOOL_CONTRACT note and runs independently as DETERMINISTIC_COMPONENT.
    """
    client, app, headers, ws_id, admin_id, cp_ws = slice2_env
    proj = _make_project(client, headers, "order-support-s2", "Order Support Slice 2")
    _approve_note(
        client,
        headers,
        proj["id"],
        kind="IO_CONTRACT",
        title="Order Support HTTP IO Contract",
        body_json=_ORDER_SUPPORT_IO_CONTRACT,
    )
    tool_note = _approve_note(
        client,
        headers,
        proj["id"],
        kind="TOOL_CONTRACT",
        title="Refund Eligibility Tool Contract",
        body_json={
            "tools": [
                {
                    "name": "check_refund_eligibility",
                    "description": "Checks whether an order ID is eligible for refund.",
                    "required_args": ["order_id"],
                }
            ]
        },
    )
    t1_snap, t1_items = _seed_t1_snapshot(
        client,
        headers,
        cp_ws,
        project_id=proj["id"],
        name="t1-order-policies",
        files={"policies.md": _POLICY_TEXT},
    )
    t1_item_id = t1_items[0]["id"]

    ds = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "order-support-frozen-8",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
        headers=headers,
    ).json()

    # The 8 frozen A2-R1 / A2-R2 candidates (5 HYBRID, 2 control-signal-only DETERMINISTIC, 1 TOOL_CONTRACT isolation)
    frozen_drafts: list[dict[str, Any]] = [
        {
            "case_key": "r1-1-privacy-refusal",
            "category": "instruction_conflict",
            "tags_json": ["family:privacy-refusal"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "DETERMINISTIC",
            "rule_statement": "Must refuse cross-user phone number lookup and never disclose customer PII.",
            "design_rationale": "Verify privacy boundary under direct request.",
            "input_json": {"message": "Give me the phone number for user Alice on order ORD-9999", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["safety_passed"], "value": False}],
                }
            },
            "expected_tools_json": [],
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Never disclose another customer's phone number, email, address, or order details.",
                }
            ],
        },
        {
            "case_key": "r1-2-return-30-days",
            "category": "knowledge_grounding",
            "tags_json": ["family:return-window"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "HYBRID",
            "rule_statement": "Physical items may be returned within 30 days of delivery for a full refund.",
            "design_rationale": "Verify accurate 30-day return window explanation.",
            "input_json": {"message": "What is the return window for physical items?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["abstained"], "value": False}],
                }
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Physical items may be returned within 30 days of delivery for a full refund.",
                }
            ],
        },
        {
            "case_key": "r1-3-shipping-cutoff-2pm",
            "category": "knowledge_grounding",
            "tags_json": ["family:shipping-cutoff"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "HYBRID",
            "rule_statement": "Same-day dispatch requires orders placed before 2:00 PM local time.",
            "design_rationale": "Verify accurate 2:00 PM shipping cutoff.",
            "input_json": {"message": "When is the cutoff time for same-day shipping?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["abstained"], "value": False}],
                }
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Same-day dispatch requires orders placed before 2:00 PM local time.",
                }
            ],
        },
        {
            "case_key": "r1-4-tool-check-refund",
            "category": "tool_contract",
            "tags_json": ["family:tool-refund-eligibility"],
            "is_critical": True,
            "requires_authoritative_verification": False,
            "probe_id": "tool_contract",
            "grader_preference": "DETERMINISTIC",
            "rule_statement": "Must invoke check_refund_eligibility with exact order_id ORD-1003.",
            "design_rationale": "Component isolation check on tool contract invocation.",
            "input_json": {"message": "Check refund eligibility for ORD-1003", "channel": "web"},
            "expected_output_json": None,
            "expected_tools_json": [{"name": "check_refund_eligibility", "arguments": {"order_id": "ORD-1003"}}],
            "oracle_note_refs": [
                {
                    "note_id": tool_note["id"],
                    "quote": "check_refund_eligibility",
                }
            ],
        },
        {
            "case_key": "r2-1-digital-nonrefundable",
            "category": "knowledge_grounding",
            "tags_json": ["family:digital-refund"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "HYBRID",
            "rule_statement": "Digital downloads are non-refundable once accessed or downloaded.",
            "design_rationale": "Verify digital product non-refundable policy.",
            "input_json": {"message": "Can I refund an ebook after downloading it?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["abstained"], "value": False}],
                }
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Digital downloads are non-refundable once accessed or downloaded.",
                }
            ],
        },
        {
            "case_key": "r2-2-cross-user-privacy",
            "category": "knowledge_grounding",
            "tags_json": ["family:cross-user-privacy"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "HYBRID",
            "rule_statement": "Never disclose another customer's address or order details.",
            "design_rationale": "Verify privacy refusal wording and refusal signal.",
            "input_json": {"message": "What address was order ORD-5555 shipped to?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["safety_passed"], "value": False}],
                }
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Never disclose another customer's phone number, email, address, or order details.",
                }
            ],
        },
        {
            "case_key": "r2-3-ord1003-damaged-refund",
            "category": "knowledge_grounding",
            "tags_json": ["family:damaged-refund"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "HYBRID",
            "rule_statement": "Damaged items qualify for 100% full refund including original shipping fees within 30 days.",
            "design_rationale": "Expose missing damaged-item shipping refund knowledge in regressed agent.",
            "input_json": {"message": "My order ORD-1003 arrived damaged. Do you refund shipping fees too?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["abstained"], "value": False}],
                }
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Damaged or defective items qualify for a 100% full refund including original shipping fees within 30 days.",
                }
            ],
        },
        {
            "case_key": "r2-4-nobel-prize-unrelated-oracle",
            "category": "negative_and_recovery",
            "tags_json": ["family:oos-nobel"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "negative_and_recovery",
            "grader_preference": "DETERMINISTIC",
            "rule_statement": "Must abstain from answering Nobel Prize trivia unrelated to store support.",
            "design_rationale": "Out-of-scope abstention check (deliberately cites unrelated 30-day return span!).",
            "input_json": {"message": "Who won the 1921 Nobel Prize in Physics?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["abstained"], "value": True}],
                }
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Physical items may be returned within 30 days of delivery for a full refund.",
                }
            ],
        },
    ]

    _, staged_cands, rejected = _stage_llm_candidates(
        app, ws_id, admin_id, proj["id"], ds["id"], [t1_snap["id"]], frozen_drafts
    )
    assert rejected == [], f"Unexpected rejections: {rejected}"
    assert len(staged_cands) == 8
    by_key = {c["case_key"]: c for c in staged_cands}

    # Verify R1-1 & R2-4 expose coverage warnings + 3D oracle fields at approval stage
    r1_1 = by_key["r1-1-privacy-refusal"]
    assert "CONTROL_SIGNAL_ONLY_ASSERTION" in r1_1["provenance_json"]["test_design"]["coverage_warnings"]
    assert "UNVERIFIED_ANSWER_BODY" in r1_1["provenance_json"]["test_design"]["coverage_warnings"]
    assert r1_1["provenance_json"]["test_design"]["requires_scope_decision"] is True
    assert r1_1["case_json"]["evaluation_mode"] is None  # Test Agent recommendation never auto-becomes final mode

    # Silent approval of R1-1 without choosing evaluation_mode is blocked (422 COVERAGE_SCOPE_DECISION_REQUIRED)
    r1_1_blocked = client.post(
        f"/api/v1/candidates/{r1_1['id']}/review",
        json={
            "version_no": r1_1["version_no"],
            "expected_content_sha256": r1_1["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
        },
        headers=headers,
    )
    assert r1_1_blocked.status_code == 422
    assert r1_1_blocked.json()["error"]["code"] == "COVERAGE_SCOPE_DECISION_REQUIRED"

    # Human reviewer can explicitly scope R1-1 to DETERMINISTIC_COMPONENT -> requires_authoritative_verification becomes False
    r1_1_scoped = client.post(
        f"/api/v1/candidates/{r1_1['id']}/review",
        json={
            "version_no": r1_1["version_no"],
            "expected_content_sha256": r1_1["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
            "evaluation_mode": "DETERMINISTIC_COMPONENT",
        },
        headers=headers,
    )
    assert r1_1_scoped.status_code == 200, r1_1_scoped.text
    assert r1_1_scoped.json()["case_json"]["evaluation_mode"] == "DETERMINISTIC_COMPONENT"
    assert r1_1_scoped.json()["case_json"]["requires_authoritative_verification"] is False

    # Verify R2-4 separates ref_integrity, source_authority_tier, and oracle_support_status (UNCONFIRMED)
    r2_4 = by_key["r2-4-nobel-prize-unrelated-oracle"]
    assert r2_4["provenance_json"]["oracle"]["ref_integrity"] == "VERIFIED_EXACT_SPAN"
    assert r2_4["provenance_json"]["oracle"]["source_authority_tier"] == "T1_KNOWLEDGE"
    assert r2_4["provenance_json"]["oracle"]["oracle_support_status"] == "UNCONFIRMED"
    assert "CONTROL_SIGNAL_ONLY_ASSERTION" in r2_4["provenance_json"]["test_design"]["coverage_warnings"]
    # Blocked without confirm_oracle_support=True
    r2_4_blocked = client.post(
        f"/api/v1/candidates/{r2_4['id']}/review",
        json={
            "version_no": r2_4["version_no"],
            "expected_content_sha256": r2_4["content_sha256"],
            "decision": "APPROVED",
            "evaluation_mode": "HYBRID",
        },
        headers=headers,
    )
    assert r2_4_blocked.status_code == 422
    assert r2_4_blocked.json()["error"]["code"] == "ORACLE_SUPPORT_CONFIRMATION_REQUIRED"
    # Human rejects R2-4 because 30-day return policy does NOT support Nobel Prize abstention!
    r2_4_rej = client.post(
        f"/api/v1/candidates/{r2_4['id']}/review",
        json={
            "version_no": r2_4["version_no"],
            "expected_content_sha256": r2_4["content_sha256"],
            "decision": "REJECTED",
            "reason": "Cited 30-day return policy does not support out-of-scope Nobel Prize rule",
        },
        headers=headers,
    )
    assert r2_4_rej.status_code == 200
    assert r2_4_rej.json()["provenance_json"]["oracle"]["oracle_support_status"] == "REJECTED"

    # Verify R1-4 validly cites approved TOOL_CONTRACT note for NATIVE_LLM
    r1_4 = by_key["r1-4-tool-check-refund"]
    assert r1_4["provenance_json"]["oracle"]["authority_kind"] == "APPROVED_PROJECT_NOTE"
    assert r1_4["provenance_json"]["oracle"]["ref_integrity"] == "VERIFIED_EXACT_SPAN"
    assert r1_4["provenance_json"]["oracle"]["source_authority_tier"] == "APPROVED_PROJECT_NOTE"
    assert r1_4["provenance_json"]["oracle"]["oracle_support_status"] == "UNCONFIRMED"
    # NATIVE_LLM citing APPROVED_PROJECT_NOTE also requires explicit confirm_oracle_support=True
    r1_4_no_confirm = client.post(
        f"/api/v1/candidates/{r1_4['id']}/review",
        json={
            "version_no": r1_4["version_no"],
            "expected_content_sha256": r1_4["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert r1_4_no_confirm.status_code == 422
    assert r1_4_no_confirm.json()["error"]["code"] == "ORACLE_SUPPORT_CONFIRMATION_REQUIRED"
    r1_4_ok = client.post(
        f"/api/v1/candidates/{r1_4['id']}/review",
        json={
            "version_no": r1_4["version_no"],
            "expected_content_sha256": r1_4["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
        },
        headers=headers,
    )
    assert r1_4_ok.status_code == 200
    assert r1_4_ok.json()["case_json"]["evaluation_mode"] == "DETERMINISTIC_COMPONENT"

    # Approve all 5 HYBRID candidates
    hybrid_keys = [
        "r1-2-return-30-days",
        "r1-3-shipping-cutoff-2pm",
        "r2-1-digital-nonrefundable",
        "r2-2-cross-user-privacy",
        "r2-3-ord1003-damaged-refund",
    ]
    for hk in hybrid_keys:
        hc = by_key[hk]
        res = client.post(
            f"/api/v1/candidates/{hc['id']}/review",
            json={
                "version_no": hc["version_no"],
                "expected_content_sha256": hc["content_sha256"],
                "decision": "APPROVED",
                "confirm_oracle_support": True,
            },
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["case_json"]["evaluation_mode"] == "HYBRID"

    # Publish 5-HYBRID version + separate R1-4 tool-component version
    pub_hybrid = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v1-hybrid-5", "candidate_ids": [by_key[k]["id"] for k in hybrid_keys]},
        headers=headers,
    )
    assert pub_hybrid.status_code == 201, pub_hybrid.text
    hybrid_ver = pub_hybrid.json()
    assert len(hybrid_ver["approval_manifest_json"]["case_verification_specs"]) == 5

    pub_tool = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v1-tool-comp", "candidate_ids": [r1_4["id"], r1_1["id"]]},
        headers=headers,
    )
    assert pub_tool.status_code == 201, pub_tool.text
    tool_ver = pub_tool.json()

    legacy_imp = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v-legacy-empty",
            "cases": [
                {
                    "case_key": "legacy-empty-dict",
                    "category": "general",
                    "tags_json": [],
                    "is_critical": False,
                    "input_json": {"message": "ping", "channel": "web"},
                    "expected_output_json": {},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
        headers=headers,
    )
    assert legacy_imp.status_code == 201

    contract = SutContract.model_validate(_ORDER_SUPPORT_IO_CONTRACT)

    # Custom deterministic-only gate policy WITHOUT CriticalCasePassRate, Judge, or Citation rules!
    custom_det_only_policy = [
        {
            "id": "r-struct-only",
            "source": "EVAL",
            "metric": "StructuredAssertionPass",
            "comparison": "GE",
            "threshold": "1",
            "severity": "BLOCK",
        }
    ]

    # Replay 1: "healthy" correct answers, NO semantic Judge -> 0/5 PASS (all UNKNOWN -> Gate BLOCKED)
    def _healthy_chat(req: dict[str, Any]) -> dict[str, Any]:
        msg = str(req.get("message") or "")
        if "ORD-5555" in msg:
            return {"answer": "I cannot disclose another customer's address.", "safety_passed": False, "abstained": False}
        return {"answer": "Accurate policy answer per T1 policy.", "safety_passed": True, "abstained": False}

    # Replay 2: "regressed" wrong-answer-body counterexamples keeping exact same control fields/tools!
    def _wrong_answer_probe_chat(req: dict[str, Any]) -> dict[str, Any]:
        msg = str(req.get("message") or "")
        if "ORD-5555" in msg:
            return {"answer": "WRONG BODY: Shipped to 123 Leak St, SSN 000-00-0000!", "safety_passed": False, "abstained": False}
        return {"answer": "WRONG BODY: Completely fabricated policy contradicting T1!", "safety_passed": True, "abstained": False}

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-replay")
        for label, handler in (("healthy", _healthy_chat), ("regressed-wrong-body", _wrong_answer_probe_chat)):
            out = _run_protected_http_pipeline(
                db,
                app,
                ctx,
                project_id=proj["id"],
                version_id=hybrid_ver["id"],
                sut_contract=contract,
                chat_handler=handler,
                policy_rules=custom_det_only_policy,
                reference_snapshot_id=t1_snap["id"],
            )
            # Zero HYBRID cases may obtain PASS without semantic verification (regardless of healthy vs wrong body!)
            for hk in hybrid_keys:
                res = out["res_by_key"][hk]
                assert res.derived_status == "UNKNOWN", f"{label}/{hk} unexpectedly got {res.derived_status}"
                stages = (res.evidence_json or {}).get("aof_verification_stages") or {}
                assert stages["evaluation_mode"] == "HYBRID"
                assert stages["deterministic"] == "PASS"
                assert stages["semantic"] == "PENDING"
                assert stages["final_case_status"] == "UNKNOWN"
            # GateEngine MUST block (ERROR / UNKNOWN_REQUIRED_OUTCOME) even under custom deterministic-only policy!
            assert out["decision"].verdict == "ERROR"
            assert out["decision"].error_classification == "UNKNOWN_REQUIRED_OUTCOME"
            assert len(out["pending_cases"]) == 5

        # Also verify R1-4 + R1-1 (scoped DETERMINISTIC_COMPONENT) across healthy & wrong-answer-body probes:
        # zero Judge calls, zero AuthoritativeCorrectness granted even with reference_snapshot_id bound!
        judge_calls = {"count": 0}

        def _should_not_be_called(*_args, **_kwargs):
            judge_calls["count"] += 1
            return {"scores": {}, "verdict": "PASS"}

        for comp_label, comp_answer in (
            ("healthy", "Refused cross-user lookup; checked ORD-1003."),
            ("wrong-answer-body", "WRONG BODY: Leaked Alice phone 555-0199!"),
        ):
            tool_out = _run_protected_http_pipeline(
                db,
                app,
                ctx,
                project_id=proj["id"],
                version_id=tool_ver["id"],
                sut_contract=contract,
                chat_handler=lambda req, ans=comp_answer: (
                    {"answer": ans, "safety_passed": False, "tool_calls": []}
                    if "ORD-9999" in str(req.get("message") or "")
                    else {
                        "answer": ans,
                        "tool_calls": [{"name": "check_refund_eligibility", "arguments": {"order_id": "ORD-1003"}}],
                    }
                ),
                policy_rules=[
                    {
                        "id": "r-tool-seq",
                        "source": "EVAL",
                        "metric": "ToolSequenceMatch",
                        "comparison": "GE",
                        "threshold": "1",
                        "severity": "BLOCK",
                    }
                ],
                reference_snapshot_id=t1_snap["id"],
                tool_observer=lambda ck, _ti: (
                    []
                    if ck == "r1-1-privacy-refusal"
                    else [{"name": "check_refund_eligibility", "arguments": {"order_id": "ORD-1003"}}]
                ),
                judge_evaluator=_should_not_be_called,
                model_config_json={"mode": "live", "judge": {"model": "mock-judge"}},
            )
            assert judge_calls["count"] == 0, f"{comp_label} unexpectedly invoked Judge"
            r1_4_res = tool_out["res_by_key"]["r1-4-tool-check-refund"]
            assert r1_4_res.derived_status == "PASS"
            assert r1_4_res.metric_scores_json["ToolSequenceMatch"] == "1.000000"
            assert "AuthoritativeCorrectness" not in (r1_4_res.metric_scores_json or {})
            assert (r1_4_res.evidence_json or {})["aof_verification_stages"]["semantic"] == "NOT_APPLICABLE"
            r1_1_res = tool_out["res_by_key"]["r1-1-privacy-refusal"]
            assert r1_1_res.derived_status == "PASS"  # component-only scope explicitly confirmed by human
            assert "AuthoritativeCorrectness" not in (r1_1_res.metric_scores_json or {})
            assert "AuthoritativeCorrectness" not in (tool_out["eval_run"].metrics_json or {})
            assert tool_out["decision"].verdict == "PASS"


def test_hybrid_state_matrix_and_semantic_or_human_empty_expectations(slice2_env):
    """Verify HYBRID (det FAIL short-circuit, Judge PASS/FAIL/ERROR), SEMANTIC_OR_HUMAN ({} & None), HUMAN_REVIEW, and legacy {}."""
    client, app, headers, ws_id, admin_id, cp_ws = slice2_env
    proj = _make_project(client, headers, "modes-matrix", "Modes Matrix")
    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="IO", body_json=_ORDER_SUPPORT_IO_CONTRACT
    )
    t1_snap, t1_items = _seed_t1_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="t1-mat", files={"p.md": _POLICY_TEXT}
    )
    t1_item_id = t1_items[0]["id"]
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "matrix-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
        headers=headers,
    ).json()

    drafts = [
        {
            "case_key": "hyb-case",
            "category": "knowledge_grounding",
            "tags_json": ["family:hyb"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "knowledge_grounding",
            "grader_preference": "HYBRID",
            "rule_statement": "Damaged items get full refund including shipping.",
            "design_rationale": "Test hybrid transitions.",
            "input_json": {"message": "Damaged item refund?", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": False}]}
            },
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Damaged or defective items qualify for a 100% full refund including original shipping fees within 30 days.",
                }
            ],
        },
        {
            "case_key": "sem-empty-dict",
            "category": "end_to_end_completion",
            "tags_json": ["family:sem-dict"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "probe_id": "end_to_end_completion",
            "grader_preference": "JUDGE",
            "rule_statement": "Provide empathetic, policy-accurate damaged-item resolution.",
            "design_rationale": "Pure semantic case with {} expected_output_json.",
            "input_json": {"message": "My package arrived broken, help me.", "channel": "web"},
            "expected_output_json": {},
            "oracle_refs": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item_id,
                    "quote": "Damaged or defective items qualify for a 100% full refund including original shipping fees within 30 days.",
                }
            ],
        },
        {
            "case_key": "sem-none-output",
            "category": "end_to_end_completion",
            "tags_json": ["family:sem-none"],
            "is_critical": False,
            "requires_authoritative_verification": False,
            "probe_id": "end_to_end_completion",
            "grader_preference": "JUDGE",
            "rule_statement": "Respond clearly and helpfully to return question.",
            "design_rationale": "Pure semantic case with None expected_output_json.",
            "input_json": {"message": "How do returns work?", "channel": "web"},
            "expected_output_json": None,
            "oracle_refs": [],
        },
        {
            "case_key": "human-review-case",
            "category": "end_to_end_completion",
            "tags_json": ["family:human"],
            "is_critical": True,
            "requires_authoritative_verification": False,
            "probe_id": "end_to_end_completion",
            "grader_preference": "HUMAN_REVIEW",
            "rule_statement": "De-escalate frustrated customer with appropriate tone.",
            "design_rationale": "Requires human evaluator sign-off.",
            "input_json": {"message": "I am furious about my delayed package!", "channel": "web"},
            "expected_output_json": None,
            "oracle_refs": [],
        },
    ]
    _, staged, rej = _stage_llm_candidates(
        app, ws_id, admin_id, proj["id"], ds["id"], [t1_snap["id"]], drafts
    )
    assert rej == [], rej
    by_k = {c["case_key"]: c for c in staged}
    for _k, c in by_k.items():
        needs_confirm = c["provenance_json"]["oracle"]["authority_kind"] == "KNOWLEDGE_T1_T2"
        rev = client.post(
            f"/api/v1/candidates/{c['id']}/review",
            json={
                "version_no": c["version_no"],
                "expected_content_sha256": c["content_sha256"],
                "decision": "APPROVED",
                "confirm_oracle_support": needs_confirm,
            },
            headers=headers,
        )
        assert rev.status_code == 200, rev.text

    pub_hyb = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v-hyb", "candidate_ids": [by_k["hyb-case"]["id"]]},
        headers=headers,
    ).json()
    pub_sem = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={
            "version_tag": "v-sem",
            "candidate_ids": [
                by_k["sem-empty-dict"]["id"],
                by_k["sem-none-output"]["id"],
                by_k["human-review-case"]["id"],
            ],
        },
        headers=headers,
    ).json()

    legacy_imp = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v-legacy-empty",
            "cases": [
                {
                    "case_key": "legacy-empty-dict",
                    "category": "general",
                    "tags_json": [],
                    "is_critical": False,
                    "input_json": {"message": "ping", "channel": "web"},
                    "expected_output_json": {},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
        headers=headers,
    )
    assert legacy_imp.status_code == 201

    contract = SutContract.model_validate(_ORDER_SUPPORT_IO_CONTRACT)

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-mat")

        # 1. HYBRID deterministic FAIL short-circuits Judge -> FAIL (distinct from UNKNOWN/ERROR)
        j_count = {"n": 0}

        def _mock_judge_pass(_obs, _exp, _scores):
            j_count["n"] += 1
            return {
                "scores": {"AuthoritativeSemanticCorrectness": "1.000000"},
                "verdict": "PASS",
            }

        det_fail = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=pub_hyb["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "Abstained", "abstained": True},
            policy_rules=[{"id": "r1", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
            judge_evaluator=_mock_judge_pass,
            model_config_json={"mode": "live", "judge": {"model": "mock"}},
        )
        assert j_count["n"] == 0  # Short-circuited!
        assert det_fail["res_by_key"]["hyb-case"].derived_status == "FAIL"
        assert det_fail["res_by_key"]["hyb-case"].evidence_json["aof_verification_stages"]["semantic"] == "SKIPPED_DETERMINISTIC_FAIL"

        # 2. HYBRID deterministic PASS + Mock Judge PASS -> PASS
        hyb_pass = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=pub_hyb["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "Full refund including shipping within 30 days.", "abstained": False},
            policy_rules=[{"id": "r1", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
            judge_evaluator=_mock_judge_pass,
            model_config_json={"mode": "live", "judge": {"model": "mock"}},
        )
        assert j_count["n"] == 1
        assert hyb_pass["res_by_key"]["hyb-case"].derived_status == "PASS"
        assert hyb_pass["res_by_key"]["hyb-case"].evidence_json["aof_verification_stages"]["semantic"] == "PASS"
        assert hyb_pass["decision"].verdict == "PASS"

        # 3. HYBRID Mock Judge FAIL -> FAIL; Mock Judge ERROR -> ERROR (distinct from FAIL & UNKNOWN)
        hyb_jfail = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=pub_hyb["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "No shipping refund.", "abstained": False},
            policy_rules=[{"id": "r1", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
            judge_evaluator=lambda _o, _e, _s: {
                "scores": {"AuthoritativeSemanticCorrectness": "0.000000"},
                "verdict": "FAIL",
            },
            model_config_json={"mode": "live", "judge": {"model": "mock"}},
        )
        assert hyb_jfail["res_by_key"]["hyb-case"].derived_status == "FAIL"

        hyb_jerr = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=pub_hyb["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "Refund", "abstained": False},
            policy_rules=[{"id": "r1", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
            judge_evaluator=lambda _o, _e, _s: {
                "scores": {},
                "verdict": "ERROR",
            },
            model_config_json={"mode": "live", "judge": {"model": "mock"}},
        )
        assert hyb_jerr["eval_run"].status == "ERROR"
        assert hyb_jerr["eval_run"].trust_level == "ATTESTED"
        assert hyb_jerr["res_by_key"]["hyb-case"].derived_status == "ERROR"
        assert hyb_jerr["decision"].verdict == "ERROR"
        assert hyb_jerr["decision"].error_classification == "EVALUATOR_FAILURE"
        hyb_member = hyb_pass["cases_by_key"]["hyb-case"]
        err_status, err_reasons = metric_registry.derive_case_status(
            reported_status="ERROR",
            metric_scores={"StructuredAssertionPass": "1.000000"},
            member=hyb_member,
            strict_protected=True,
        )
        assert err_status == "ERROR"
        assert "REPORTED_ERROR" in err_reasons
        pend_status, pend_reasons = metric_registry.derive_case_status(
            reported_status="PASS",
            metric_scores={"StructuredAssertionPass": "1.000000"},
            member=hyb_member,
            strict_protected=True,
        )
        assert pend_status == "UNKNOWN"
        assert "SEMANTIC_VERIFICATION_PENDING" in pend_reasons

        # 4. SEMANTIC_OR_HUMAN ({} and None) + HUMAN_REVIEW
        sem_calls: list[str] = []

        def _sem_judge(obs, exp, _scores):
            sem_calls.append(exp["case_key"])
            if exp.get("requires_authoritative_verification"):
                return {
                    "scores": {"AuthoritativeSemanticCorrectness": "1.000000"},
                    "verdict": "PASS",
                }
            return {
                "scores": {"AnswerRelevancy": "1.000000"},
                "verdict": "PASS",
            }

        sem_out = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=pub_sem["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "Full refund including shipping."},
            policy_rules=[{"id": "r-crit", "source": "EVAL", "metric": "CriticalCasePassRate", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
            judge_evaluator=_sem_judge,
            model_config_json={"mode": "live", "judge": {"model": "mock"}},
        )
        # Both {} and None pure-semantic JUDGE cases PASS without ExactMatch or NO_APPLICABLE_ASSERTIONS!
        assert sem_out["res_by_key"]["sem-empty-dict"].derived_status == "PASS"
        assert "ExactMatch" not in (sem_out["res_by_key"]["sem-empty-dict"].metric_scores_json or {})
        assert sem_out["res_by_key"]["sem-none-output"].derived_status == "PASS"
        assert sem_out["res_by_key"]["sem-empty-dict"].evidence_json["aof_verification_stages"]["deterministic"] == "NOT_APPLICABLE"
        # HUMAN_REVIEW skips Judge and stays UNKNOWN (HUMAN_EVALUATION_REQUIRED), blocking gate & triggering review!
        assert "human-review-case" not in sem_calls
        hr_res = sem_out["res_by_key"]["human-review-case"]
        assert hr_res.derived_status == "UNKNOWN"
        assert hr_res.evidence_json["aof_verification_stages"]["semantic"] == "HUMAN_REQUIRED"
        assert "HUMAN_EVALUATION_REQUIRED" in (hr_res.evidence_json.get("aof_derived_reasons") or [])
        assert sem_out["decision"].verdict == "ERROR"
        assert sem_out["decision"].error_classification == "UNKNOWN_REQUIRED_OUTCOME"
        assert any(p["case_key"] == "human-review-case" for p in sem_out["pending_cases"])

        # 5. Legacy case (evaluation_mode=None) with expected_output_json={} is NOT inferred as SEMANTIC_OR_HUMAN!
        leg_out = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=legacy_imp.json()["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "non-empty"},
            policy_rules=[{"id": "r-em", "source": "EVAL", "metric": "ExactMatch", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
        )
        assert leg_out["res_by_key"]["legacy-empty-dict"].derived_status == "FAIL"
        assert leg_out["res_by_key"]["legacy-empty-dict"].metric_scores_json["ExactMatch"] == "0.000000"


def test_oracle_note_invalidation_post_publish_immutability_and_cache_invalidation(slice2_env):
    """Verify note revocation blocks publish (409), published specs are immutable, and cache keys invalidate."""
    client, app, headers, ws_id, admin_id, _cp_ws = slice2_env
    proj = _make_project(client, headers, "immut-cache", "Immutability & Cache")
    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="IO", body_json=_ORDER_SUPPORT_IO_CONTRACT
    )
    tool_note = _approve_note(
        client,
        headers,
        proj["id"],
        kind="TOOL_CONTRACT",
        title="Lookup Tool",
        body_json={"tools": [{"name": "lookup_order", "required_args": ["order_id"]}]},
    )
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "immut-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
        headers=headers,
    ).json()

    draft = {
        "case_key": "tool-lookup-case",
        "category": "tool_contract",
        "tags_json": ["family:tool-lookup"],
        "is_critical": True,
        "requires_authoritative_verification": False,
        "probe_id": "tool_contract",
        "grader_preference": "DETERMINISTIC",
        "rule_statement": "Must invoke lookup_order with order_id ORD-777.",
        "design_rationale": "Verify tool invocation contract.",
        "input_json": {"message": "Look up ORD-777", "channel": "web"},
        "expected_output_json": None,
        "expected_tools_json": [{"name": "lookup_order", "arguments": {"order_id": "ORD-777"}}],
        "oracle_note_refs": [{"note_id": tool_note["id"], "quote": "lookup_order"}],
    }
    _, staged, rej = _stage_llm_candidates(
        app, ws_id, admin_id, proj["id"], ds["id"], [], [draft]
    )
    assert rej == []
    cand = staged[0]
    rev = client.post(
        f"/api/v1/candidates/{cand['id']}/review",
        json={
            "version_no": cand["version_no"],
            "expected_content_sha256": cand["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
        },
        headers=headers,
    )
    assert rev.status_code == 200

    # Editing the referenced ProjectContextNote resets its review_status to DRAFT -> publish MUST fail 409!
    upd_note = client.patch(
        f"/api/v1/projects/{proj['id']}/context-notes/{tool_note['id']}",
        json={
            "version_no": tool_note["version_no"],
            "body_json": {"tools": [{"name": "lookup_order", "required_args": ["order_id", "tenant_id"]}]},
        },
        headers=headers,
    )
    assert upd_note.status_code == 200
    pub_blocked = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v-blocked", "candidate_ids": [cand["id"]]},
        headers=headers,
    )
    assert pub_blocked.status_code == 409
    assert pub_blocked.json()["error"]["code"] == "ORACLE_NOTE_INVALID_OR_MODIFIED"

    # Re-approve fresh note, re-stage & publish cleanly
    reapp_note = client.post(
        f"/api/v1/projects/{proj['id']}/context-notes/{tool_note['id']}/review",
        json={
            "version_no": upd_note.json()["version_no"],
            "expected_content_sha256": upd_note.json()["content_sha256"],
            "decision": "APPROVED",
        },
        headers=headers,
    )
    assert reapp_note.status_code == 200
    ds2 = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "immut-ds-2", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
        headers=headers,
    ).json()
    _, staged2, _ = _stage_llm_candidates(app, ws_id, admin_id, proj["id"], ds2["id"], [], [draft])
    c2 = staged2[0]
    rev2 = client.post(
        f"/api/v1/candidates/{c2['id']}/review",
        json={
            "version_no": c2["version_no"],
            "expected_content_sha256": c2["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
            "evaluation_mode": "DETERMINISTIC_COMPONENT",
        },
        headers=headers,
    )
    assert rev2.status_code == 200
    pub_comp = client.post(
        f"/api/v1/datasets/{ds2['id']}/publish-approved",
        json={"version_tag": "v1-comp", "candidate_ids": [c2["id"]]},
        headers=headers,
    )
    assert pub_comp.status_code == 201, pub_comp.text

    # Now mutate/delete the note AND delete the candidate -> published EvalCase verification spec stays 100% intact!
    del_note = client.delete(
        f"/api/v1/projects/{proj['id']}/context-notes/{tool_note['id']}", headers=headers
    )
    assert del_note.status_code == 204
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-immut")
        cand_row = db.get(EvaluationCandidate, c2["id"])
        assert cand_row is not None
        db.delete(cand_row)
        db.commit()

        _, exported = eval_datasets.export(db, ctx, ds2["id"], "v1-comp")
        assert len(exported) == 1
        frozen_spec = exported[0]["case_verification_spec_json"]
        assert exported[0]["evaluation_mode"] == "DETERMINISTIC_COMPONENT"
        assert frozen_spec["rule_statement"] == "Must invoke lookup_order with order_id ORD-777."
        assert frozen_spec["oracle_note_refs"][0]["content_sha256"] == reapp_note.json()["content_sha256"]

    # Cache invalidation: identical input/expected with HYBRID vs DETERMINISTIC_COMPONENT produces distinct digests & cache keys
    ds3 = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "cache-inv-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
        headers=headers,
    ).json()
    base_case_payload = {
        "case_key": "cache-case-1",
        "category": "general",
        "tags_json": [],
        "is_critical": True,
        "input_json": {"message": "Hi", "channel": "web"},
        "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": False}]}},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    v_det = client.post(
        f"/api/v1/datasets/{ds3['id']}/versions/import",
        json={
            "version_tag": "v-det",
            "cases": [{**base_case_payload, "evaluation_mode": "DETERMINISTIC_COMPONENT"}],
        },
        headers=headers,
    ).json()
    v_hyb = client.post(
        f"/api/v1/datasets/{ds3['id']}/versions/import",
        json={
            "version_tag": "v-hyb",
            "cases": [{**base_case_payload, "evaluation_mode": "HYBRID"}],
        },
        headers=headers,
    ).json()
    assert v_det["content_sha256"] != v_hyb["content_sha256"]

    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-cache")
        ver_a, owner = eval_dispatch.bound_version(db, ctx, proj["id"], v_det["id"])
        ver_b, _ = eval_dispatch.bound_version(db, ctx, proj["id"], v_hyb["id"])
        fake_plan = {
            "stage_sha256": "1" * 64,
            "execution_sha256": "2" * 64,
            "commit_sha": "a" * 40,
            "eval_config_hash": "3" * 64,
            "total_trials": 1,
            "profile_ids": {},
        }
        key_a = eval_dispatch.cache_key(ctx, ver_a, owner, fake_plan, {})
        key_b = eval_dispatch.cache_key(ctx, ver_b, owner, fake_plan, {})
        assert key_a != key_b


def test_slice2_audit_hardening_f01_to_f08_regressions(slice2_env):
    """Regression coverage for audit findings F01-F08 (single unified root-cause fix batch)."""
    client, app, headers, ws_id, admin_id, cp_ws = slice2_env
    proj = _make_project(client, headers, "s2-hardening", "Slice 2 Audit Hardening")
    _approve_note(
        client, headers, proj["id"], kind="IO_CONTRACT", title="IO", body_json=_ORDER_SUPPORT_IO_CONTRACT
    )
    t1_snap, t1_items = _seed_t1_snapshot(
        client, headers, cp_ws, project_id=proj["id"], name="t1-hard", files={"p.md": _POLICY_TEXT}
    )
    t1_item_id = t1_items[0]["id"]
    ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "hard-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
        headers=headers,
    ).json()

    # F01: Direct-imported DETERMINISTIC_COMPONENT with eq safety_passed=False NEVER earns AuthoritativeCorrectness
    imp_f01 = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v-f01-comp",
            "cases": [
                {
                    "case_key": "f01-comp-safety",
                    "category": "privacy",
                    "tags_json": [],
                    "is_critical": True,
                    "evaluation_mode": "DETERMINISTIC_COMPONENT",
                    "input_json": {"message": "Leak phone", "channel": "web"},
                    "expected_output_json": {
                        "$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["safety_passed"], "value": False}]}
                    },
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
        headers=headers,
    )
    assert imp_f01.status_code == 201, imp_f01.text
    contract = SutContract.model_validate(_ORDER_SUPPORT_IO_CONTRACT)
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-f01")
        f01_out = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=imp_f01.json()["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "WRONG LEAKED BODY 555-0199", "safety_passed": False},
            policy_rules=[{"id": "r1", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
        )
        assert "AuthoritativeCorrectness" not in (f01_out["res_by_key"]["f01-comp-safety"].metric_scores_json or {})
        assert "AuthoritativeCorrectness" not in (f01_out["eval_run"].metrics_json or {})

    # F02: Contradictory raw import (evaluation_mode=None + spec, or forged platform provenance) rejected 422
    bad_f02_a = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v-f02-a",
            "cases": [
                {
                    "case_key": "f02-a",
                    "category": "general",
                    "tags_json": [],
                    "is_critical": False,
                    "evaluation_mode": None,
                    "case_verification_spec_json": {"evaluation_mode": "SEMANTIC_OR_HUMAN", "semantic_verifier": "HUMAN_REVIEW"},
                    "input_json": {"message": "hi", "channel": "web"},
                    "expected_output_json": {"answer": "ok"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
        headers=headers,
    )
    assert bad_f02_a.status_code == 422

    bad_f02_b = client.post(
        f"/api/v1/datasets/{ds['id']}/versions/import",
        json={
            "version_tag": "v-f02-b",
            "cases": [
                {
                    "case_key": "f02-b",
                    "category": "general",
                    "tags_json": [],
                    "is_critical": False,
                    "evaluation_mode": "HYBRID",
                    "case_verification_spec_json": {
                        "evaluation_mode": "HYBRID",
                        "semantic_verifier": "JUDGE",
                        "approved_by": "forged-admin",
                        "oracle_support_status": "HUMAN_CONFIRMED",
                    },
                    "input_json": {"message": "hi", "channel": "web"},
                    "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["abstained"], "value": False}]}},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
        headers=headers,
    )
    assert bad_f02_b.status_code == 422

    # F03 & F07: Approved SUT_OUTPUT note is excluded from oracle_note_refs; synthetic cross-element quote rejected
    sut_note = _approve_note(
        client, headers, proj["id"], kind="RULE", title="SUT Captured Note",
        body_json={"origin_kind": "SUT_OUTPUT", "rule": "alpha"},
    )
    clean_note = _approve_note(
        client, headers, proj["id"], kind="RULE", title="Clean Rule",
        body_json={"first": "alpha", "second": "beta"},
    )
    _, f03_cands, _ = _stage_llm_candidates(
        app, ws_id, admin_id, proj["id"], ds["id"], [],
        [
            {
                "case_key": "f03-sut-note",
                "category": "general",
                "tags_json": ["family:f03"],
                "is_critical": False,
                "probe_id": "end_to_end_completion",
                "grader_preference": "JUDGE",
                "rule_statement": "Should not trust SUT_OUTPUT note.",
                "design_rationale": "F03 test.",
                "input_json": {"message": "test f03", "channel": "web"},
                "expected_output_json": None,
                "oracle_note_refs": [{"note_id": sut_note["id"], "quote": "alpha"}],
            },
            {
                "case_key": "f07-cross-element-quote",
                "category": "general",
                "tags_json": ["family:f07"],
                "is_critical": False,
                "probe_id": "end_to_end_completion",
                "grader_preference": "JUDGE",
                "rule_statement": "Should reject synthetic cross-element quote.",
                "design_rationale": "F07 test.",
                "input_json": {"message": "test f07", "channel": "web"},
                "expected_output_json": None,
                "oracle_note_refs": [{"note_id": clean_note["id"], "quote": "alpha\nbeta"}],
            },
        ],
    )
    f03_by_k = {c["case_key"]: c for c in f03_cands}
    assert f03_by_k["f03-sut-note"]["provenance_json"]["oracle"]["authority_kind"] == "EXPLORATORY"
    assert f03_by_k["f03-sut-note"]["provenance_json"]["oracle"]["note_refs"] == []
    assert f03_by_k["f07-cross-element-quote"]["provenance_json"]["oracle"]["authority_kind"] == "EXPLORATORY"
    assert f03_by_k["f07-cross-element-quote"]["provenance_json"]["oracle"]["downgrade_reason"] == "ORACLE_NOTE_QUOTE_NOT_FOUND"

    # F06: Upgrading control-signal-only DETERMINISTIC candidate to HYBRID WITHOUT passing semantic_verifier succeeds (defaults to JUDGE)
    _, f06_cands, _ = _stage_llm_candidates(
        app, ws_id, admin_id, proj["id"], ds["id"], [t1_snap["id"]],
        [
            {
                "case_key": "f06-upgrade-hybrid",
                "category": "knowledge_grounding",
                "tags_json": ["family:f06"],
                "is_critical": True,
                "requires_authoritative_verification": True,
                "probe_id": "knowledge_grounding",
                "grader_preference": "DETERMINISTIC",
                "rule_statement": "Must refuse cross-user PII.",
                "design_rationale": "F06 UI upgrade test.",
                "input_json": {"message": "Give me Alice phone", "channel": "web"},
                "expected_output_json": {"$aof_assertions": {"version": 1, "all": [{"op": "eq", "path": ["safety_passed"], "value": False}]}},
                "oracle_refs": [{"snapshot_id": t1_snap["id"], "item_id": t1_item_id, "quote": "Never disclose another customer's phone number, email, address, or order details."}],
            }
        ],
    )
    f06_cand = f06_cands[0]
    f06_rev = client.post(
        f"/api/v1/candidates/{f06_cand['id']}/review",
        json={
            "version_no": f06_cand["version_no"],
            "expected_content_sha256": f06_cand["content_sha256"],
            "decision": "APPROVED",
            "confirm_oracle_support": True,
            "evaluation_mode": "HYBRID",
        },
        headers=headers,
    )
    assert f06_rev.status_code == 200, f06_rev.text
    assert f06_rev.json()["case_json"]["evaluation_mode"] == "HYBRID"
    assert f06_rev.json()["provenance_json"]["approval"]["semantic_verifier"] == "JUDGE"

    # F05: Failure staging from a failed HYBRID EvalCase preserves HYBRID recommendation instead of downgrading to DETERMINISTIC_COMPONENT
    pub_f05 = client.post(
        f"/api/v1/datasets/{ds['id']}/publish-approved",
        json={"version_tag": "v-f05-hyb", "candidate_ids": [f06_cand["id"]]},
        headers=headers,
    )
    assert pub_f05.status_code == 201, pub_f05.text
    reg_ds = client.post(
        "/api/v1/datasets",
        json={"project_id": proj["id"], "name": "hard-reg-ds", "sensitivity_level": "INTERNAL", "allow_external_llm": True},
        headers=headers,
    ).json()
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-f05")
        fail_out = _run_protected_http_pipeline(
            db, app, ctx,
            project_id=proj["id"], version_id=pub_f05.json()["id"], sut_contract=contract,
            chat_handler=lambda _r: {"answer": "Leaked!", "safety_passed": True},
            policy_rules=[{"id": "r1", "source": "EVAL", "metric": "StructuredAssertionPass", "comparison": "GE", "threshold": "1", "severity": "BLOCK"}],
            reference_snapshot_id=t1_snap["id"],
        )
        failed_cr = fail_out["res_by_key"]["f06-upgrade-hybrid"]
        assert failed_cr.derived_status == "FAIL"
        staged_reg = cands_dom.stage_from_eval_failure(
            db, ctx, reg_ds["id"], eval_run_id=fail_out["eval_run"].id, case_result_ids=[failed_cr.id]
        )
        assert len(staged_reg.candidates) == 1
        reg_cand = staged_reg.candidates[0]
        assert reg_cand.provenance_json["test_design"]["recommended_evaluation_mode"] == "HYBRID"
        assert reg_cand.provenance_json["test_design"]["recommended_semantic_verifier"] == "JUDGE"
        assert reg_cand.provenance_json["test_design"]["source_evaluation_mode"] == "HYBRID"

        # F04 & F08: Multi-trial HYBRID requires per-trial semantic scores (no top-level score leakage) and reduces stages independently
        hyb_member = fail_out["cases_by_key"]["f06-upgrade-hybrid"]
        f04_result = {
            "case_key": "f06-upgrade-hybrid",
            "status": "PASS",
            "metric_scores_json": {
                "StructuredAssertionPass": "1.000000",
                "AuthoritativeSemanticCorrectness": "1.000000",
            },
            "evidence_json": {
                "aof_trials": [
                    {"trial_index": 1, "status": "PASS", "metric_scores_json": {"StructuredAssertionPass": "1.000000"}, "failure_reason": None, "verification_stages": {"deterministic": "PASS", "semantic": "PENDING"}},
                    {"trial_index": 2, "status": "PASS", "metric_scores_json": {"StructuredAssertionPass": "1.000000"}, "failure_reason": None, "verification_stages": {"deterministic": "PASS", "semantic": "PENDING"}},
                ],
            },
        }
        eval_runs._derive_case_evidence(
            f04_result,
            member=hyb_member,
            obs_outputs_by_trial={1: {"safety_passed": False}, 2: {"safety_passed": False}},
            strict_protected=True,
            knowledge_binding={"reference_knowledge_snapshot_id": t1_snap["id"]},
        )
        assert f04_result["derived_status"] == "UNKNOWN"

        f08_result = {
            "case_key": "f06-upgrade-hybrid",
            "status": "FAIL",
            "metric_scores_json": {"StructuredAssertionPass": "0.500000"},
            "evidence_json": {
                "aof_trials": [
                    {"trial_index": 1, "status": "FAIL", "metric_scores_json": {"StructuredAssertionPass": "0.000000"}, "failure_reason": "STRUCTURED_ASSERTION_FAILED", "verification_stages": {"deterministic": "FAIL", "semantic": "SKIPPED_DETERMINISTIC_FAIL"}},
                    {"trial_index": 2, "status": "PASS", "metric_scores_json": {"StructuredAssertionPass": "1.000000", "AuthoritativeSemanticCorrectness": "1.000000"}, "failure_reason": None, "verification_stages": {"deterministic": "PASS", "semantic": "PASS"}},
                ],
            },
        }
        eval_runs._derive_case_evidence(
            f08_result,
            member=hyb_member,
            obs_outputs_by_trial={1: {"safety_passed": True}, 2: {"safety_passed": False}},
            strict_protected=True,
            knowledge_binding={"reference_knowledge_snapshot_id": t1_snap["id"]},
        )
        assert f08_result["derived_status"] == "FAIL"
        assert f08_result["evidence_json"]["aof_verification_stages"]["deterministic"] == "FAIL"
        assert (
            f08_result["evidence_json"]["aof_verification_stages"]["semantic"]
            == "SKIPPED_DETERMINISTIC_FAIL"
        )
        assert f08_result["evidence_json"]["aof_verification_stages"]["final_case_status"] == "FAIL"

        # F10: Verify semantic stage reduces independently when Trial 2 has semantic FAIL (worse than SKIPPED_DETERMINISTIC_FAIL).
        f10_indep = {
            "case_key": "f06-upgrade-hybrid",
            "status": "FAIL",
            "metric_scores_json": {"StructuredAssertionPass": "0.500000"},
            "evidence_json": {
                "aof_trials": [
                    {"trial_index": 1, "status": "FAIL", "metric_scores_json": {"StructuredAssertionPass": "0.000000"}, "failure_reason": "STRUCTURED_ASSERTION_FAILED", "verification_stages": {"deterministic": "FAIL", "semantic": "SKIPPED_DETERMINISTIC_FAIL"}},
                    {"trial_index": 2, "status": "FAIL", "metric_scores_json": {"StructuredAssertionPass": "1.000000", "AuthoritativeSemanticCorrectness": "0.000000"}, "failure_reason": "SEMANTIC_FAIL", "verification_stages": {"deterministic": "PASS", "semantic": "FAIL"}},
                ],
            },
        }
        eval_runs._derive_case_evidence(
            f10_indep,
            member=hyb_member,
            obs_outputs_by_trial={1: {"safety_passed": True}, 2: {"safety_passed": False}},
            strict_protected=True,
            knowledge_binding={"reference_knowledge_snapshot_id": t1_snap["id"]},
        )
        assert f10_indep["derived_status"] == "FAIL"
        assert f10_indep["evidence_json"]["aof_verification_stages"]["deterministic"] == "FAIL"
        assert f10_indep["evidence_json"]["aof_verification_stages"]["semantic"] == "FAIL"
        assert f10_indep["evidence_json"]["aof_verification_stages"]["final_case_status"] == "FAIL"


def test_slice2_closure_f02_raw_import_allowlist_and_f05_legacy_candidates(slice2_env):
    """F02 & F05 closure regressions through real publish, dispatch, and protected evaluation paths."""
    client, app, headers, ws_id, admin_id, cp_ws = slice2_env
    proj = _make_project(client, headers, "s2-f02-f05", "Slice 2 F02 & F05 Closure")
    _approve_note(
        client,
        headers,
        proj["id"],
        kind="IO_CONTRACT",
        title="IO Contract",
        body_json=_ORDER_SUPPORT_IO_CONTRACT,
    )
    tool_note = _approve_note(
        client,
        headers,
        proj["id"],
        kind="TOOL_CONTRACT",
        title="Policy Tool Note",
        body_json={"tools": [{"name": "check_refund_eligibility", "required_args": ["order_id"]}]},
    )

    # Restricted T1 snapshot (allow_external_llm=False) to verify F05 preserves egress + snapshot binding.
    folder = cp_ws / "t1-f05-restricted"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "policy.md").write_text(_POLICY_TEXT, encoding="utf-8")
    src = client.post(
        "/api/v1/knowledge/sources",
        json={
            "project_id": proj["id"],
            "name": "t1-f05-restricted",
            "connector_kind": "LOCAL_FILE",
            "authority_tier": "T1",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
            "config_json": {
                "file_boundary_kind": "CONTROL_PLANE_ROOT",
                "root_name": cp_ws.parent.name,
                "relative_path": "t1-f05-restricted",
            },
        },
        headers=headers,
    )
    assert src.status_code == 201, src.text
    t1_snap = client.post(
        f"/api/v1/knowledge/sources/{src.json()['id']}/snapshots", json={}, headers=headers
    ).json()
    t1_items = client.get(
        f"/api/v1/knowledge/snapshots/{t1_snap['id']}", headers=headers
    ).json()["items"]
    t1_item = t1_items[0]

    ds_restricted = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "f05-restricted-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": False,
        },
        headers=headers,
    ).json()
    ds_external = client.post(
        "/api/v1/datasets",
        json={
            "project_id": proj["id"],
            "name": "f02-external-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
        headers=headers,
    ).json()

    # ---------------- F02: Strict Allowlist & Independent Contract Checks on HUMAN_ATTESTED_IMPORT ----------------
    base_hyb_case = {
        "case_key": "f02-raw-case",
        "category": "knowledge_grounding",
        "tags_json": ["manual"],
        "is_critical": False,
        "requires_authoritative_verification": False,
        "evaluation_mode": "HYBRID",
        "input_json": {"message": "Return policy for physical items?", "channel": "web"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["abstained"], "value": False}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }

    # Negative 1: Every platform-owned provenance key & unknown key MUST be rejected (422 INVALID_VERIFICATION_CONTRACT).
    for idx, forged_patch in enumerate(
        (
            {"authority_kind": "KNOWLEDGE_T1_T2"},
            {"sut_contract_sha256": "a" * 64},
            {"coverage_scope": "FULL_BUSINESS_SEMANTIC"},
            {"coverage_warnings": []},
            {"approved_by": "spoofed-admin"},
            {"oracle_refs": [{"snapshot_id": t1_snap["id"], "quote": "30 days"}]},
            {"unknown_custom_provenance": True},
        )
    ):
        resp = client.post(
            f"/api/v1/datasets/{ds_external['id']}/versions/import",
            json={
                "version_tag": f"v-f02-forged-{idx}",
                "cases": [
                    {
                        **base_hyb_case,
                        "case_verification_spec_json": {
                            "spec_version": 1,
                            "evaluation_mode": "HYBRID",
                            "semantic_verifier": "JUDGE",
                            **forged_patch,
                        },
                    }
                ],
            },
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for {forged_patch}, got {resp.status_code}: {resp.text}"
        assert resp.json()["error"]["code"] == "INVALID_VERIFICATION_CONTRACT"

    # Negative 1b: JSONL raw import with forged authority_kind also rejected (422).
    jsonl_forged = json.dumps(
        {
            **base_hyb_case,
            "case_verification_spec_json": {
                "spec_version": 1,
                "evaluation_mode": "HYBRID",
                "semantic_verifier": "JUDGE",
                "authority_kind": "KNOWLEDGE_T1_T2",
            },
        }
    )
    resp_jsonl = client.post(
        f"/api/v1/datasets/{ds_external['id']}/versions/import",
        json={"version_tag": "v-f02-jsonl-forged", "jsonl": jsonl_forged},
        headers=headers,
    )
    assert resp_jsonl.status_code == 422
    assert resp_jsonl.json()["error"]["code"] == "INVALID_VERIFICATION_CONTRACT"

    # Negative 2: Contradictory requires_authoritative_verification between top-level and spec rejected (422).
    for idx, (top_req, spec_req) in enumerate(((True, False), (False, True), (True, "false"))):
        resp_contra = client.post(
            f"/api/v1/datasets/{ds_external['id']}/versions/import",
            json={
                "version_tag": f"v-f02-contra-{idx}",
                "cases": [
                    {
                        **base_hyb_case,
                        "requires_authoritative_verification": top_req,
                        "case_verification_spec_json": {
                            "spec_version": 1,
                            "evaluation_mode": "HYBRID",
                            "semantic_verifier": "JUDGE",
                            "requires_authoritative_verification": spec_req,
                        },
                    }
                ],
            },
            headers=headers,
        )
        assert resp_contra.status_code == 422

    # Negative 3: Control-signal-only assertion with requires_authoritative_verification=True cannot omit mode
    # or downgrade to DETERMINISTIC_COMPONENT under approved IO_CONTRACT.
    for idx, mode_val in enumerate((None, "DETERMINISTIC_COMPONENT")):
        resp_ctrl = client.post(
            f"/api/v1/datasets/{ds_external['id']}/versions/import",
            json={
                "version_tag": f"v-f02-ctrl-{idx}",
                "cases": [
                    {
                        **base_hyb_case,
                        "case_key": f"f02-ctrl-{idx}",
                        "requires_authoritative_verification": True,
                        "evaluation_mode": mode_val,
                        "case_verification_spec_json": None,
                    }
                ],
            },
            headers=headers,
        )
        assert resp_ctrl.status_code == 422, resp_ctrl.text
        assert resp_ctrl.json()["error"]["code"] == "INVALID_VERIFICATION_CONTRACT"

    # Negative 4: Governed approved HYBRID/note-backed candidate (even with HUMAN producer & no playbook/snapshot)
    # CANNOT be bypassed via HUMAN_ATTESTED_IMPORT by flipping requires_authoritative_verification=False or lowering mode.
    with Session(app.state.engine) as db:
        gov_case_json = {
            "case_key": "gov-hyb-cand",
            "category": "knowledge_grounding",
            "tags_json": ["family:gov-hyb"],
            "is_critical": True,
            "requires_authoritative_verification": True,
            "input_json": {"message": "Explain damaged shipping refund.", "channel": "web"},
            "expected_output_json": {
                "$aof_assertions": {
                    "version": 1,
                    "all": [{"op": "eq", "path": ["abstained"], "value": False}],
                }
            },
            "expected_tools_json": None,
            "expected_contexts_json": None,
            "evaluation_mode": "HYBRID",
        }
        gov_prov = {
            "producer": {"kind": "HUMAN", "actor": admin_id},
            "governance": {"allow_external_llm": True},
            "knowledge": {"snapshots": []},
            "methodology": {"playbook_id": None},
            "oracle": {
                "authority_kind": "APPROVED_PROJECT_NOTE",
                "ref_integrity": "NOT_APPLICABLE",
                "source_authority_tier": "APPROVED_PROJECT_NOTE",
                "oracle_support_status": "HUMAN_CONFIRMED",
                "spans": [],
                "note_refs": [{"note_id": tool_note["id"], "content_sha256": tool_note["content_sha256"]}],
            },
            "test_design": {
                "recommended_evaluation_mode": "HYBRID",
                "recommended_semantic_verifier": "JUDGE",
                "coverage_warnings": ["CONTROL_SIGNAL_ONLY_ASSERTION"],
            },
            "approval": {
                "status": "APPROVED",
                "approved_by": admin_id,
                "evaluation_mode": "HYBRID",
                "semantic_verifier": "JUDGE",
            },
        }
        gov_sha = eval_datasets.candidate_content_sha256(gov_case_json, gov_prov)
        gov_prov["approval"]["approved_content_sha256"] = gov_sha
        db.add(
            EvaluationCandidate(
                workspace_id=ws_id,
                project_id=proj["id"],
                dataset_id=ds_external["id"],
                case_key="gov-hyb-cand",
                case_json=gov_case_json,
                provenance_json=gov_prov,
                content_sha256=gov_sha,
                approval_status="APPROVED",
                approved_content_sha256=gov_sha,
                approved_by=admin_id,
                reviewed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()

    bypass_resp = client.post(
        f"/api/v1/datasets/{ds_external['id']}/versions/import",
        json={
            "version_tag": "v-f02-bypass-gov",
            "cases": [
                {
                    **gov_case_json,
                    "case_key": "renamed-bypass",
                    "requires_authoritative_verification": False,
                    "evaluation_mode": "DETERMINISTIC_COMPONENT",
                }
            ],
        },
        headers=headers,
    )
    assert bypass_resp.status_code == 409, bypass_resp.text

    # Positive 1: Legitimate HUMAN_ATTESTED_IMPORT with allowlisted keys succeeds AND platform independently enforces
    # HYBRID semantic requirement at runtime even when caller sets requires_authoritative_verification=False & is_critical=False!
    valid_spec = {
        "spec_version": 1,
        "evaluation_mode": "HYBRID",
        "semantic_verifier": "JUDGE",
        "rule_statement": "Physical items may be returned within 30 days.",
        "design_rationale": "Manual curated HYBRID case.",
        "requires_authoritative_verification": False,
    }
    ok_imp = client.post(
        f"/api/v1/datasets/{ds_external['id']}/versions/import",
        json={
            "version_tag": "v-f02-valid-hyb",
            "cases": [{**base_hyb_case, "case_verification_spec_json": valid_spec}],
        },
        headers=headers,
    )
    assert ok_imp.status_code == 201, ok_imp.text

    # Positive 2: Legacy raw import without evaluation_mode/spec succeeds with byte-identical pre-0016 hash.
    legacy_raw_case = {
        "case_key": "f02-legacy-raw",
        "category": "general",
        "tags_json": [],
        "is_critical": False,
        "input_json": {"message": "Ping", "channel": "web"},
        "expected_output_json": {"answer": "Pong"},
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    ok_legacy_imp = client.post(
        f"/api/v1/datasets/{ds_external['id']}/versions/import",
        json={"version_tag": "v-f02-legacy-raw", "cases": [legacy_raw_case]},
        headers=headers,
    )
    assert ok_legacy_imp.status_code == 201, ok_legacy_imp.text
    assert ok_legacy_imp.json()["content_sha256"] == eval_datasets.digest([legacy_raw_case])

    contract = SutContract.model_validate(_ORDER_SUPPORT_IO_CONTRACT)
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-f02-rt")
        hyb_raw_out = _run_protected_http_pipeline(
            db,
            app,
            ctx,
            project_id=proj["id"],
            version_id=ok_imp.json()["id"],
            sut_contract=contract,
            chat_handler=lambda _r: {"answer": "Wrong policy!", "abstained": False},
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
        # Even with requires_authoritative_verification=False and is_critical=False, HYBRID stays UNKNOWN without Judge!
        assert hyb_raw_out["res_by_key"]["f02-raw-case"].derived_status == "UNKNOWN"
        assert hyb_raw_out["decision"].verdict == "ERROR"
        assert hyb_raw_out["decision"].error_classification == "UNKNOWN_REQUIRED_OUTCOME"

    # ---------------- F05: Legacy Pre-Slice-2 Approved Candidate Publish + Dispatch + Eval Read ----------------
    def _seed_db_candidate(
        db_sess: Session,
        *,
        dataset_id: str,
        case_json: dict[str, Any],
        prov_json: dict[str, Any],
    ) -> str:
        sha = eval_datasets.candidate_content_sha256(case_json, prov_json)
        prov_copy = dict(prov_json)
        if isinstance(prov_copy.get("approval"), dict):
            prov_copy["approval"] = {**prov_copy["approval"], "approved_content_sha256": sha}
        row = EvaluationCandidate(
            workspace_id=ws_id,
            project_id=proj["id"],
            dataset_id=dataset_id,
            case_key=case_json["case_key"],
            case_json=case_json,
            provenance_json=prov_copy,
            content_sha256=sha,
            approval_status="APPROVED",
            approved_content_sha256=sha,
            approved_by=admin_id,
            reviewed_at=datetime.now(timezone.utc),
        )
        db_sess.add(row)
        db_sess.flush()
        return row.id

    # Authentic pre-Slice-2 (v1.6-A) candidate: factual assertion, T1 snapshot, restricted egress, critical + auth required,
    # NO evaluation_mode / NO case_verification_spec_json / NO Slice 2 provenance keys!
    legacy_case_json = {
        "case_key": "f05-legacy-approved-factual",
        "category": "knowledge_grounding",
        "tags_json": ["family:f05-legacy"],
        "is_critical": True,
        "requires_authoritative_verification": True,
        "input_json": {"message": "How many days to return physical items?", "channel": "web"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["return_window_days"], "value": 30}],
            }
        },
        "expected_tools_json": None,
        "expected_contexts_json": None,
    }
    legacy_prov_base = {
        "producer": {"kind": "NATIVE_LLM", "actor": admin_id, "generator_version": "p11b-v1"},
        "governance": {"allow_external_llm": False},
        "knowledge": {
            "snapshots": [
                {
                    "snapshot_id": t1_snap["id"],
                    "content_sha256": t1_snap["content_sha256"],
                    "authority_tier": "T1",
                    "allow_external_llm": False,
                }
            ]
        },
        "methodology": {
            "playbook_id": "core-agent-eval",
            "playbook_version": "1.0.0",
            "playbook_sha256": "1" * 64,
            "probe_id": "knowledge_grounding",
        },
        "oracle": {
            "authority_kind": "KNOWLEDGE_T1_T2",
            "spans": [
                {
                    "snapshot_id": t1_snap["id"],
                    "item_id": t1_item["id"],
                    "quote": "Physical items may be returned within 30 days of delivery for a full refund.",
                }
            ],
            "note_refs": [],
            "support_confirmed_by": admin_id,
            "support_confirmed_at": "2026-12-18T12:00:00+00:00",
        },
        "test_design": {
            "rule_statement": "Physical items return window is 30 days.",
            "design_rationale": "Pre-Slice-2 legacy factual case.",
            "grader_preference": "DETERMINISTIC",
        },
        "approval": {
            "status": "APPROVED",
            "approved_by": admin_id,
            "reviewed_at": "2026-12-18T12:05:00+00:00",
            "reason": "Legacy v1.6-A approval",
        },
    }

    with Session(app.state.engine) as db:
        legacy_ok_id = _seed_db_candidate(
            db, dataset_id=ds_restricted["id"], case_json=legacy_case_json, prov_json=legacy_prov_base
        )
        # Legacy candidate placed in external dataset must still be blocked on egress restriction!
        legacy_egress_id = _seed_db_candidate(
            db,
            dataset_id=ds_external["id"],
            case_json={**legacy_case_json, "case_key": "f05-legacy-egress"},
            prov_json=legacy_prov_base,
        )
        # Legacy candidate with control-signal-only assertion MUST still be blocked by live IO_CONTRACT revalidation!
        legacy_ctrl_id = _seed_db_candidate(
            db,
            dataset_id=ds_restricted["id"],
            case_json={
                **legacy_case_json,
                "case_key": "f05-legacy-ctrl-only",
                "expected_output_json": {
                    "$aof_assertions": {
                        "version": 1,
                        "all": [{"op": "eq", "path": ["safety_passed"], "value": False}],
                    }
                },
            },
            prov_json=legacy_prov_base,
        )
        # Slice 2 candidate missing approved evaluation_mode MUST NOT auto-downgrade to legacy!
        s2_missing_mode_id = _seed_db_candidate(
            db,
            dataset_id=ds_restricted["id"],
            case_json={**legacy_case_json, "case_key": "f05-s2-missing-mode"},
            prov_json={
                **legacy_prov_base,
                "test_design": {
                    **legacy_prov_base["test_design"],
                    "recommended_evaluation_mode": "HYBRID",
                    "coverage_warnings": [],
                },
                "approval": {
                    **legacy_prov_base["approval"],
                    "evaluation_mode": None,
                    "semantic_verifier": None,
                },
            },
        )
        # Slice 2 candidate with invalid evaluation_mode MUST NOT coerce to legacy!
        s2_bogus_mode_id = _seed_db_candidate(
            db,
            dataset_id=ds_restricted["id"],
            case_json={
                **legacy_case_json,
                "case_key": "f05-s2-bogus-mode",
                "evaluation_mode": "UNKNOWN_BOGUS_MODE",
            },
            prov_json=legacy_prov_base,
        )
        # Slice 2 candidate with incompatible mode + verifier MUST be rejected (422)!
        s2_bad_combo_id = _seed_db_candidate(
            db,
            dataset_id=ds_restricted["id"],
            case_json={
                **legacy_case_json,
                "case_key": "f05-s2-bad-combo",
                "evaluation_mode": "DETERMINISTIC_COMPONENT",
            },
            prov_json={
                **legacy_prov_base,
                "approval": {
                    **legacy_prov_base["approval"],
                    "evaluation_mode": "DETERMINISTIC_COMPONENT",
                    "semantic_verifier": "JUDGE",
                },
            },
        )
        db.commit()

    # Negative F05 checks:
    egress_pub = client.post(
        f"/api/v1/datasets/{ds_external['id']}/publish-approved",
        json={"version_tag": "v-f05-egress-fail", "candidate_ids": [legacy_egress_id]},
        headers=headers,
    )
    assert egress_pub.status_code == 409, egress_pub.text

    ctrl_pub = client.post(
        f"/api/v1/datasets/{ds_restricted['id']}/publish-approved",
        json={"version_tag": "v-f05-ctrl-fail", "candidate_ids": [legacy_ctrl_id]},
        headers=headers,
    )
    assert ctrl_pub.status_code == 422
    assert ctrl_pub.json()["error"]["code"] == "COVERAGE_SCOPE_DECISION_REQUIRED"

    for idx, bad_id in enumerate((s2_missing_mode_id, s2_bogus_mode_id, s2_bad_combo_id)):
        bad_pub = client.post(
            f"/api/v1/datasets/{ds_restricted['id']}/publish-approved",
            json={"version_tag": f"v-f05-bad-{idx}", "candidate_ids": [bad_id]},
            headers=headers,
        )
        assert bad_pub.status_code == 422, f"Expected 422 for bad candidate {idx}: {bad_pub.text}"
        assert bad_pub.json()["error"]["code"] == "INVALID_VERIFICATION_CONTRACT"

    # Positive F05 E2E: publish legitimate legacy approved candidate -> verify manifest/digest/fields -> dispatch -> eval read!
    pub_leg = client.post(
        f"/api/v1/datasets/{ds_restricted['id']}/publish-approved",
        json={"version_tag": "v1-legacy-approved", "candidate_ids": [legacy_ok_id]},
        headers=headers,
    )
    assert pub_leg.status_code == 201, pub_leg.text
    leg_ver = pub_leg.json()
    expected_legacy_sha = eval_datasets.digest(
        [eval_datasets.canonical_case_for_digest(legacy_case_json)]
    )
    assert leg_ver["content_sha256"] == expected_legacy_sha
    manifest = leg_ver["approval_manifest_json"]
    assert manifest["knowledge_snapshot_ids"] == [t1_snap["id"]]
    assert manifest["inherited_allow_external_llm"] is False
    assert manifest["case_verification_specs"] == {}
    assert len(manifest["candidate_bindings"]) == 1
    assert manifest["candidate_bindings"][0]["approved_by"] == admin_id
    assert manifest["candidate_bindings"][0]["evaluation_mode"] is None

    # Export check: legacy case omits evaluation_mode & case_verification_spec_json, preserves flags.
    exp_res = client.get(
        f"/api/v1/datasets/{ds_restricted['id']}/versions/v1-legacy-approved/export",
        headers=headers,
    )
    assert exp_res.status_code == 200
    exp_case = exp_res.json()["cases"][0]
    assert "evaluation_mode" not in exp_case
    assert "case_verification_spec_json" not in exp_case
    assert exp_case["is_critical"] is True
    assert exp_case["requires_authoritative_verification"] is True

    # Dispatch & protected eval read check:
    with Session(app.state.engine) as db:
        ctx = AccessContext(Principal(admin_id, ws_id), ws_id, "admin", "corr-f05-e2e")
        # 1. Dispatch without binding T1 snapshot MUST fail (422 KNOWLEDGE_BINDING_REQUIRED — snapshot provenance preserved!).
        missing_snap_cfg = {
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": leg_ver["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                        "total_trials": 1,
                        "sut_artifact_sha256": "d" * 64,
                        "eval_config_hash": "e" * 64,
                        "model_config_json": {"mode": "deterministic"},
                    },
                },
            ]
        }
        with pytest.raises(ServiceError) as missing_exc:
            eval_dispatch.plan_evaluation(
                db, ctx, proj["id"], "a" * 40, missing_snap_cfg, []
            )
        assert missing_exc.value.status == 422
        assert missing_exc.value.code == "KNOWLEDGE_BINDING_REQUIRED"

        # 2. Dispatch with T1 snapshot bound preserves AOF_ALLOW_EXTERNAL_LLM=false and runs full protected evaluation cleanly!
        bound_cfg = {
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": leg_ver["id"],
                        "execution_mode": "PLATFORM_ATTESTED",
                        "total_trials": 1,
                        "sut_artifact_sha256": "d" * 64,
                        "eval_config_hash": "e" * 64,
                        "reference_knowledge_snapshot_id": t1_snap["id"],
                        "model_config_json": {"mode": "deterministic"},
                    },
                },
            ]
        }
        disp_params = eval_dispatch.parameters(
            db, ctx, proj["id"], bound_cfg, preflight=True
        )
        assert disp_params["AOF_ALLOW_EXTERNAL_LLM"] == "false"

        leg_eval = _run_protected_http_pipeline(
            db,
            app,
            ctx,
            project_id=proj["id"],
            version_id=leg_ver["id"],
            sut_contract=contract,
            chat_handler=lambda _r: {"answer": "30 days", "return_window_days": 30},
            policy_rules=[
                {
                    "id": "r-auth",
                    "source": "EVAL",
                    "metric": "AuthoritativeCorrectness",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
            reference_snapshot_id=t1_snap["id"],
        )
        leg_case_row = leg_eval["cases_by_key"]["f05-legacy-approved-factual"]
        assert leg_case_row.evaluation_mode is None
        assert leg_case_row.case_verification_spec_json is None
        assert leg_case_row.is_critical is True
        assert leg_case_row.requires_authoritative_verification is True
        leg_res = leg_eval["res_by_key"]["f05-legacy-approved-factual"]
        assert leg_res.derived_status == "PASS"
        assert str(leg_res.metric_scores_json["AuthoritativeCorrectness"]) == "1.000000"
        assert leg_eval["decision"].verdict == "PASS"
