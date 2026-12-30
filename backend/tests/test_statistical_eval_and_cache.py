import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

import test_eval_and_quality_gates as phase2
from test_multillm_and_baseline_gates import context, PROFILE
from app.adapters.protocols import EvalBinding
from app.core.errors import ServiceError
from app.core.eval_policy import evaluation_options, compute_cache_key
from app.core.redaction import Redactor
from app.domains.evaluations.dispatch import parameters, plan_evaluation
from app.domains.evaluations.runs import import_report, materialize_cached_run
from app.domains.quality_gates.engine import GateEngine, RESOURCE_METRICS, comparability
from app.domains.quality_gates.service import evidence
from app.models import EvalCaseResult, EvalDataset, EvalRun, PipelineRun, Workspace
from app.schemas.evaluations import TrialStats

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("demo", ["grounded-qa-agent", "order-support-agent"])
def test_demos_parallel(demo, tmp_path):
    root = ROOT / "examples" / demo
    run_id, version_id = str(uuid4()), str(uuid4())
    path = tmp_path / "report.json"

    def execute(width, trials):
        env = {
            **os.environ,
            "PYTHONPATH": str(root),
            "AGENT_PROFILE": "healthy",
            "LLM_MODE": "mock",
            "AOF_EVAL_CONCURRENCY": str(width),
            "AOF_EVAL_TRIALS": str(trials),
        }
        # Freeze the target clock, never the code which collects the measurements.
        script = (
            "from app import main; main.perf_counter=lambda: 1.0; "
            "from eval.run_eval import main; raise SystemExit(main())"
        )
        subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                "--dataset",
                "eval/dataset_v1.jsonl",
                "--pipeline-run-id",
                run_id,
                "--dataset-version-id",
                version_id,
                "--output",
                str(path),
            ],
            cwd=root,
            env=env,
            check=True,
        )
        report = json.loads(path.read_bytes())
        keys = [c["case_key"] for c in report["cases"]]
        assert keys and keys == sorted(keys)
        fingerprint = report["run"].pop("env_fingerprint_json")
        if trials > 1:
            assert fingerprint == {
                "aof_sampling": dict(
                    version=1,
                    total_trials=trials,
                    eval_concurrency=width,
                    aggregation_policy="strict-v1",
                )
            }
            for case in report["cases"]:
                assert [
                    s["trial_index"] for s in case["evidence_json"]["aof_trials"]
                ] == [1, 2, 3]
        else:
            assert fingerprint is None
            assert all("aof_trials" not in c["evidence_json"] for c in report["cases"])
        return report

    for trials in (1, 3):
        assert execute(1, trials) == execute(4, trials)


def test_options_and_key():
    assert evaluation_options({}) == dict(
        eval_concurrency=1,
        total_trials=1,
        allow_cache=False,
        aggregation_policy="strict-v1",
    )
    assert (
        evaluation_options({"model_config_json": {"mode": "live"}})["eval_concurrency"]
        == 4
    )
    invalid_options: list[dict] = [
        dict(eval_concurrency=False),
        dict(eval_concurrency=0),
        dict(eval_concurrency=17),
        dict(total_trials="1"),
        dict(total_trials=True),
        dict(total_trials=6),
        dict(allow_cache=1),
        dict(aggregation_policy="best"),
    ]
    for bad in invalid_options:
        with pytest.raises(ValueError):
            evaluation_options(bad)
    args = dict(
        workspace_id="workspace",
        project_id="project",
        dataset_version_id="version",
        dataset_content_sha256="hash",
        commit_sha="commit",
        eval_config_hash="config",
        total_trials=3,
        allow_external_llm=True,
        sensitivity_level="PUBLIC",
        model_config_public={"b": 2, "a": 1},
        pricing_snapshot={"price": "1"},
    )
    key = compute_cache_key(**args)
    assert key == compute_cache_key(**dict(args, model_config_public={"a": 1, "b": 2}))
    for field in args:
        assert key != compute_cache_key(**{**args, field: None})
    assert key != compute_cache_key(**args, engines_plan_sha256="a" * 64)
    assert compute_cache_key(**args, engines_plan_sha256="a" * 64) != compute_cache_key(
        **args, engines_plan_sha256="b" * 64
    )


def config(stage):
    return {"stages": [dict(key="eval", enabled=True, parameters=stage)]}


def another(request, run):
    return request(
        "POST",
        f"/projects/{run['project_id']}/runs",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"blueprint_id": run["blueprint_id"]},
    ).json()


def scheduled(db, ctx, report, stage):
    header = report["run"]
    pipeline = db.get(PipelineRun, header["pipeline_run_id"])
    pipeline.eval_plan_json = plan_evaluation(
        db, ctx, pipeline.project_id, pipeline.commit_sha, config(stage), [],
        parameters_json=pipeline.parameters_json,
    )
    return import_report(
        db,
        ctx,
        json.dumps(report).encode(),
        EvalBinding(header["pipeline_run_id"], header["dataset_version_id"], 1),
        Redactor(),
        scheduled=True,
        stage=stage,
    )


@pytest.fixture
def sample(api, tmp_path, monkeypatch):
    app, request, run, version, *_ = api
    monkeypatch.setenv("AOF_EVAL_TRIALS", "3")
    report = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    report["run"].update(
        commit_sha=run["commit_sha"],
        estimated_cost_usd="1.000000",
        prompt_tokens=25,
        completion_tokens=20,
    )
    stage = dict(
        dataset_version_id=version["id"],
        allow_cache=True,
        total_trials=3,
        eval_config_hash=report["run"]["eval_config_hash"],
    )
    return context(app), stage, report


def test_statistics_and_gates(api, sample):
    app, _, run, *_ = api
    ctx, stage, report = sample
    report["run"]["metrics_json"]["quality"] = "1"
    for case in report["cases"]:
        case["metric_scores_json"]["quality"] = "1"
        for trial, value in zip(
            case["evidence_json"]["aof_trials"], ["0", "0.5", "1"], strict=True
        ):
            trial["metric_scores_json"]["quality"] = value
    expected = dict(
        count=3, mean="0.500000", min="0.000000", max="1.000000", stddev="0.408248"
    )
    with app.state.sessions.begin() as db:
        row = scheduled(db, ctx, report, stage)
        case = db.scalar(
            select(EvalCaseResult).where(EvalCaseResult.eval_run_id == row.id)
        )
        for result in (row, case):
            assert TrialStats.model_validate(result.trial_stats_json).total_trials == 3
            assert result.trial_stats_json["metrics"]["quality"] == expected
        assert (
            row.metrics_json["quality"]
            == case.metric_scores_json["quality"]
            == expected["mean"]
        )
        target = evidence(db, ctx, row)
        assert (target.total_trials, target.aggregation_policy) == (3, "strict-v1")
        rule = dict(phase2.RULE, source="BASELINE_DELTA")
        policy = SimpleNamespace(enabled=True, rules_json=[rule], block_warning=False)
        for base in [
            replace(target, total_trials=1),
            replace(target, aggregation_policy=None),
            replace(target, engine_versions={"deterministic": "1.0.0", "deepeval": "2.9.9"}),
        ]:
            assert comparability(target, base) == "LIMITED"
            gate = GateEngine.evaluate(policy, target=target, base=base)
            assert (gate.verdict, gate.classification) == (
                "ERROR",
                "INCOMPATIBLE_BASELINE",
            )


def test_bad_trials(api, sample):
    app, _, _, *_ = api
    ctx, stage, report = sample
    with app.state.sessions.begin() as db:
        for total in (2, 3):
            if total == 3:
                report["cases"][0]["evidence_json"]["aof_trials"].pop()
            with db.begin_nested() as txn:
                row = scheduled(db, ctx, report, dict(stage, total_trials=total))
                assert (row.status, row.failure_reason, row.total_trials) == (
                    "ERROR",
                    "EVALUATOR_FAILURE",
                    total,
                )
                assert row.cache_key_sha256 is row.verified_evidence_sha256 is None
                txn.rollback()


def test_cache_and_projection(api, sample):
    app, request, run, version, path, _ = api
    ctx, stage, report = sample
    pid, sha = run["project_id"], run["commit_sha"]
    target = another(request, run)
    manual = another(request, run)
    version2 = request(
        "POST", path + "/import", 201, json=dict(version_tag="empty", cases=[])
    ).json()
    stage["model_config_json"] = {"mode": "mock", "target_profile_id": "one"}
    request(
        "PUT", "/settings/models", json={"profiles": [dict(PROFILE, is_local=True)]}
    )
    manual_report = dict(report, run=dict(report["run"], pipeline_run_id=manual["id"]))
    imported = request("POST", "/eval-runs/import", 201, json=manual_report).json()
    assert (
        "cache_key_sha256" not in imported
        and "verified_evidence_sha256" not in imported
    )

    with app.state.sessions.begin() as db:

        def plan(commit=sha, rules=(), **overrides):
            return plan_evaluation(
                db, ctx, pid, commit, config(stage | overrides), rules
            )

        def dispatch(snapshot):
            return parameters(db, ctx, pid, config(stage), snapshot)

        assert db.get(EvalRun, imported["id"]).verified_evidence_sha256 is None
        assert plan(allow_cache=False)["cache_decision"] == "DISABLED"
        miss = plan()
        assert miss["cache_decision"] == "MISS"
        assert {"AOF_DATASET_JSONL_B64", "AOF_EVAL_LLM_CONFIG_B64"} <= dispatch(
            miss
        ).keys()
        source = scheduled(db, ctx, report, stage)
        assert source.status == "COMPLETED"
        assert source.cache_key_sha256 == miss["cache_key_sha256"]
        assert source.verified_evidence_sha256
        hit = plan()
        assert hit["cache_decision"] == "HIT"
        assert hit["cache_source_eval_run_id"] == source.id
        args = dispatch(hit)
        assert args["AOF_EVAL_CACHE_ENABLED"] == args["AOF_EVAL_CACHE_HIT"] == "true"
        assert (
            args["AOF_EVAL_TRIALS"],
            args["AOF_EVAL_CONCURRENCY"],
            args["AOF_EVAL_AGGREGATION_POLICY"],
        ) == ("3", "1", "strict-v1")
        assert (
            "AOF_DATASET_JSONL_B64" not in args
            and "AOF_EVAL_LLM_CONFIG_B64" not in args
        )
        for metric in RESOURCE_METRICS:
            assert plan(rules=[dict(metric=metric)])["cache_decision"] == "BYPASS"
        for ref in ("main", sha[:10], None):
            assert plan(commit=ref)["cache_decision"] == "BYPASS"
        changes: list[dict] = [
            dict(commit="b" * 40),
            dict(dataset_version_id=version2["id"]),
            dict(total_trials=2),
            dict(model_config_json={}),
            dict(eval_config_hash="c" * 64),
            dict(
                engines=[
                    {
                        "provider": "promptfoo",
                        "enabled": True,
                        "version": "0.109.1",
                        "metrics": ["PromptInjectionPassRate"],
                        "config": {},
                    }
                ]
            ),
        ]
        for changed in changes:
            assert plan(**changed)["cache_decision"] == "MISS"
        other = replace(ctx, workspace_id=str(uuid4()))
        with pytest.raises(ServiceError) as exc:
            plan_evaluation(db, other, pid, sha, config(stage), [])
        assert exc.value.status == 404
        with pytest.raises(ServiceError) as exc:
            materialize_cached_run(db, other, target["id"], hit)
        assert exc.value.status == 404

        owner = db.get(EvalDataset, version["dataset_id"])
        owner.sensitivity_level = "PUBLIC"
        db.flush()
        assert plan()["cache_decision"] == "MISS"
        owner.allow_external_llm = True
        db.flush()
        assert plan()["cache_decision"] == "MISS"
        owner.sensitivity_level = "RESTRICTED"
        owner.allow_external_llm = False
        workspace = db.get(Workspace, ctx.workspace_id)
        original = workspace.model_settings_json
        for change in (
            dict(model="replacement"),
            dict(input_cost_per_1m_usd="3"),
            dict(thinking_mode="disabled"),
            dict(billing_currency="CNY", input_cost_per_1m="2.00"),
            dict(tiered_pricing_enabled=True, off_peak_input_cost_per_1m="0.15"),
        ):
            workspace.model_settings_json = {
                "profiles": [dict(PROFILE, is_local=True, **change)]
            }
            db.flush()
            assert plan()["cache_decision"] == "MISS"
        workspace.model_settings_json = original
        case = db.scalar(
            select(EvalCaseResult).where(EvalCaseResult.eval_run_id == source.id)
        )
        case.review_status = "ACCEPTED"
        db.flush()
        isolated = materialize_cached_run(db, ctx, manual["id"], hit)
        assert isolated.id != imported["id"]
        assert isolated.origin == "CACHE"
        assert isolated.status == "COMPLETED"
        assert isolated.cache_source_eval_run_id == source.id
        assert isolated.trust_level == source.trust_level
        clone = materialize_cached_run(db, ctx, target["id"], hit)
        assert clone.status == "COMPLETED"
        assert clone.id == materialize_cached_run(db, ctx, target["id"], hit).id
        assert clone.metrics_json == source.metrics_json
        assert clone.trial_stats_json == source.trial_stats_json
        assert clone.verified_evidence_sha256 is None
        assert all(getattr(clone, k) is None for k in RESOURCE_METRICS)
        assert plan()["cache_source_eval_run_id"] == source.id
        cid = clone.id
        sid = source.id
    detail = request("GET", f"/eval-runs/{cid}").json()
    assert detail["cache_status"] == "HIT" and detail["cache_source_eval_run_id"] == sid
    assert detail["estimated_cost_usd"] is None
    for response in (detail, *request("GET", "/eval-runs").json()["items"]):
        assert (
            "cache_key_sha256" not in response
            and "verified_evidence_sha256" not in response
        )
    cases = request("GET", f"/eval-runs/{cid}/cases").json()
    assert cases["total"] == version["case_count"]
    for item in cases["items"]:
        result = item["result"]
        assert (
            result["review_status"] == "UNREVIEWED"
            and result["actual_output_artifact_id"] is None
        )
        assert result["tokens"] is result["cost_usd"] is result["latency_ms"] is None
        assert result["trial_stats_json"]["total_trials"] == 3


def test_invalidate_after_planning(api, sample):
    app, request, run, version, *_ = api
    ctx, stage, report = sample
    target = another(request, run)
    intermediate = another(request, run)
    with app.state.sessions.begin() as db:
        source = scheduled(db, ctx, report, stage)
        hit = plan_evaluation(
            db, ctx, run["project_id"], run["commit_sha"], config(stage), []
        )
        assert hit["cache_decision"] == "HIT"
        for change in (
            "hash",
            "evidence",
            "verification",
            "chain",
            "missing",
        ):
            with db.begin_nested() as txn:
                if change == "hash":
                    source.verified_evidence_sha256 = "0" * 64
                if change == "evidence":
                    source.metrics_json = {"CriticalCasePassRate": "0"}
                if change == "verification":
                    db.get(PipelineRun, run["id"]).trigger_type = "REMEDIATION"
                plan = hit.copy()
                if change == "missing":
                    plan["cache_source_eval_run_id"] = str(uuid4())
                if change == "chain":
                    cached = materialize_cached_run(db, ctx, intermediate["id"], hit)
                    assert cached.status == "COMPLETED"
                    plan["cache_source_eval_run_id"] = cached.id
                db.flush()
                invalid = materialize_cached_run(db, ctx, target["id"], plan)
                assert (invalid.status, invalid.failure_reason) == (
                    "ERROR",
                    "CACHE_SOURCE_INVALID",
                )
                txn.rollback()

    # Live egress tightening after planning invalidates a cache HIT on a version
    # originally published with allow_external_llm=True.
    exported = request(
        "GET", f"/datasets/{version['dataset_id']}/versions/{version['version_tag']}/export"
    ).json()
    open_ds = request(
        "POST",
        "/datasets",
        201,
        json={
            "project_id": run["project_id"],
            "name": "open-egress-cache-ds",
            "sensitivity_level": "INTERNAL",
            "allow_external_llm": True,
        },
    ).json()
    open_ver = request(
        "POST",
        f"/datasets/{open_ds['id']}/versions/import",
        201,
        json={"version_tag": "v1-open", "cases": exported["cases"]},
    ).json()
    open_source_run = another(request, run)
    open_target_run = another(request, run)
    open_stage = dict(stage, dataset_version_id=open_ver["id"])
    open_report = json.loads(json.dumps(report))
    open_report["run"]["pipeline_run_id"] = open_source_run["id"]
    open_report["run"]["dataset_version_id"] = open_ver["id"]
    with app.state.sessions.begin() as db:
        scheduled(db, ctx, open_report, open_stage)
        open_hit = plan_evaluation(
            db, ctx, run["project_id"], run["commit_sha"], config(open_stage), []
        )
        assert open_hit["cache_decision"] == "HIT"
        db.get(EvalDataset, open_ds["id"]).allow_external_llm = False
        db.flush()
        invalid_egress = materialize_cached_run(db, ctx, open_target_run["id"], open_hit)
        assert (invalid_egress.status, invalid_egress.failure_reason) == (
            "ERROR",
            "CACHE_SOURCE_INVALID",
        )


def test_dataset_version_egress_ceiling_freeze_tighten_relax_and_republish(api, sample):
    """Dataset version publication freezes an egress ceiling while live tightening takes immediate effect."""
    from app.domains.evaluations.dispatch import effective_external_llm
    from app.models import EvalDatasetVersion

    app, request, run, version, *_ = api
    ctx, stage, _report = sample
    exported = request(
        "GET", f"/datasets/{version['dataset_id']}/versions/{version['version_tag']}/export"
    ).json()

    # 1. Historical restricted version remains blocked even after dataset relaxation.
    with app.state.sessions.begin() as db:
        ds = db.get(EvalDataset, version["dataset_id"])
        ver_v1 = db.get(EvalDatasetVersion, version["id"])
        assert effective_external_llm(ds, version=ver_v1) is False
        ds.sensitivity_level = "INTERNAL"
        ds.allow_external_llm = True
        db.flush()
        assert effective_external_llm(ds, version=ver_v1) is False

    # 2. Publishing a new version after relaxation records the new egress ceiling.
    ver_v2_data = request(
        "POST",
        f"/datasets/{version['dataset_id']}/versions/import",
        201,
        json={"version_tag": "v2-relaxed", "cases": exported["cases"]},
    ).json()
    with app.state.sessions.begin() as db:
        ds = db.get(EvalDataset, version["dataset_id"])
        ver_v1 = db.get(EvalDatasetVersion, version["id"])
        ver_v2 = db.get(EvalDatasetVersion, ver_v2_data["id"])
        assert effective_external_llm(ds, version=ver_v1) is False
        assert effective_external_llm(ds, version=ver_v2) is True

        # 3. Tightening dataset egress later immediately blocks the previously allowed v2.
        ds.allow_external_llm = False
        db.flush()
        assert effective_external_llm(ds, version=ver_v2) is False


def test_verification_only(api, sample):
    app, request, run, version, *_ = api
    ctx, stage, report = sample
    case = report["cases"][0]
    case.update(status="FAIL", failure_reason="failed")
    case["evidence_json"]["aof_trials"][1].update(
        status="FAIL", failure_reason="failed"
    )
    with app.state.sessions.begin() as db:
        db.get(PipelineRun, run["id"]).trigger_type = "REMEDIATION"
        db.flush()
        row = scheduled(db, ctx, report, stage)
        assert row.status == "COMPLETED"
        assert row.cache_key_sha256 is row.verified_evidence_sha256 is None
        rid = row.id
        failed = db.scalar(
            select(EvalCaseResult).where(
                EvalCaseResult.eval_run_id == rid, EvalCaseResult.status == "FAIL"
            )
        )
        fid = failed.id
    response = request(
        "POST",
        f"/runs/{run['id']}/gate-waiver",
        409,
        headers={"Idempotency-Key": str(uuid4())},
        json=dict(reason="manual review"),
    )
    assert response.json()["error"]["code"] == "VERIFICATION_ONLY"
    request(
        "POST",
        f"/eval-runs/{rid}/promote-failures",
        404,
        headers={"Idempotency-Key": str(uuid4())},
        json=dict(
            case_result_ids=[fid],
            dataset_id=version["dataset_id"],
            base_version_tag="v1",
            version_tag="new",
        ),
    )


def test_eval_plan_json_roundtrip_and_local_llm_worker_plan_and_trace_url_guard(authenticated):
    """Regressions for Review Round 1 P0/P1/P2/P3 fixes:
    1. eval_plan_json['engines_plan'] serializes metrics as JSON-native list (exact DB roundtrip match).
    2. Local-LLM restricted runs emit compiled EngineExecutionPlan with config_sha256 & is_local_llm=True.
    3. _safe_trace_url rejects userinfo/password URLs.
    """
    import base64
    from sqlalchemy.orm import Session
    from app.core.context import AccessContext, Principal
    from app.domains.evaluations.dispatch import parameters as dispatch_parameters, plan_evaluation
    from app.domains.evaluations.run_ingestion import _safe_trace_url
    from app.models import Workspace

    app, client, headers = authenticated
    wid = app.state.bootstrap_workspace_id
    uid = client.get("/api/v1/auth/me", headers=headers).json()["principal"]["id"]
    ctx = AccessContext(Principal(uid, wid), wid, "admin", str(uuid4()))

    # 1. Password-bearing trace URL rejected
    class _ObsStub:
        def __init__(self, url: str):
            self._url = url

        def trace_url_for(self, _ctx, _tid: str) -> str:
            return self._url

    assert _safe_trace_url(ctx, "t1", _ObsStub("https://:secret@langfuse.example/t/1")) is None
    assert _safe_trace_url(ctx, "t1", _ObsStub("https://user:pass@langfuse.example/t/1")) is None
    assert _safe_trace_url(ctx, "t1", _ObsStub("https://langfuse.example/t/1")) == "https://langfuse.example/t/1"

    # 2. Local-LLM restricted dataset plan roundtrip + compiled AOF_EVAL_ENGINES_PLAN_B64
    proj = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "local-plan-test", "name": "Local Plan Test"},
    ).json()
    ds = client.post(
        "/api/v1/datasets",
        headers=headers,
        json={
            "project_id": proj["id"],
            "name": "restricted-ds",
            "sensitivity_level": "RESTRICTED",
            "allow_external_llm": False,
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
                    "expected_contexts_json": ["ctx-1"],
                }
            ],
        },
    ).json()

    stage_cfg = {
        "stages": [
            {"key": "checkout", "enabled": True, "parameters": {}},
            {
                "key": "eval",
                "enabled": True,
                "parameters": {
                    "dataset_version_id": ver["id"],
                    "engines": [
                        {"provider": "deterministic", "metrics": ["ExactMatch"]},
                        {
                            "provider": "deepeval",
                            "metrics": ["Faithfulness"],
                            "config": {"judge_profile_id": "local-ollama"},
                        },
                    ],
                },
            },
            {"key": "gate", "enabled": True, "parameters": {}},
        ]
    }
    with Session(app.state.engine) as db:
        ws = db.get(Workspace, wid)
        assert ws is not None
        ws.model_settings_json = {
            "default_profile_id": "local-ollama",
            "profiles": [
                {
                    "id": "local-ollama",
                    "name": "Local Ollama",
                    "vendor": "ollama",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5:7b",
                    "is_local": True,
                }
            ],
        }
        db.flush()
        plan = plan_evaluation(db, ctx, proj["id"], "a" * 40, stage_cfg, [])
        assert plan == json.loads(json.dumps(plan))
        assert all(isinstance(ep["metrics"], list) for ep in plan["engines_plan"])

        params = dispatch_parameters(db, ctx, proj["id"], stage_cfg, eval_plan=plan)
        assert params["AOF_ALLOW_EXTERNAL_LLM"] == "false"
        decoded_plans = json.loads(
            base64.b64decode(params["AOF_EVAL_ENGINES_PLAN_B64"]).decode("utf-8")
        )
        by_prov = {item["provider"]: item for item in decoded_plans}
        assert by_prov["deterministic"]["config_sha256"]
        assert by_prov["deepeval"]["config_sha256"]
        assert by_prov["deepeval"]["resolved_version"] == "2.6.5"
        assert by_prov["deepeval"]["config"]["is_local_llm"] is True
