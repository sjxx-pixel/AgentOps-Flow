"""Regression coverage for remediation, evaluator integrity and evidence disclosure."""

import json
import re
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest
import yaml
from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy import select

import test_eval_and_quality_gates as phase2
import test_delivery_and_rollback as phase3
import test_diagnostics as phase4
import test_migration_0003_eval_cache_remediation as migration
import test_orchestration_and_guards as jobs
import test_remediation_lifecycle as remediation
import test_statistical_eval_and_cache as stats
from test_projects_and_blueprints import stage
from test_multillm_and_baseline_gates import PROFILE

from app.adapters.ci import DispatchRejected, isolated_checkout
from app.adapters.protocols import EvalBinding
from app.core.redaction import Redactor
from app.domains.evaluations.dispatch import plan_evaluation
from app.domains.evaluations.runs import (
    aggregate,
    import_report,
    materialize_cached_run,
)
from app.reconciliation import reconcile_once
from app.domains.pipelines.runs import create_remediation_run
from app.models import (
    EvalDataset,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    Project,
    Workspace,
)
from app.models.base import utcnow

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api
configured = jobs.configured
delivery = phase3.delivery
diagnostic_run = phase4.diagnostic_run
flow = remediation.flow
populated = migration.populated
sample = stats.sample
ROOT = Path(__file__).resolve().parents[2]


def test_remote_branch_is_immutable_and_may_be_omitted(flow):
    path, row = remediation.proposed(flow)
    with flow.state.sessions.begin() as db:
        project = db.get(Project, row["project_id"])
        project.provider = "github"
        project.repository_url = "https://github.com/org/repo"
    body = dict(version_no=row["version_no"], commit_sha="c" * 40)
    for branch in ("main", "fix/review", "aof-remediation/someone-else"):
        flow.post(path + "/verify", dict(body, branch=branch), 422)
        assert flow.request("GET", path)["proposal_branch"] == row["proposal_branch"]
    started = flow.post(path + "/verify", body)
    assert started["proposal_branch"] == "aof-remediation/" + row["id"][:8]


def test_reserved_manual_default_and_retry(api):
    app, request, run, *_ = api
    root = f"/projects/{run['project_id']}/runs"
    body = {"blueprint_id": run["blueprint_id"]}

    def denied(path, data):
        error = request(
            "POST", path, 409, json=data, headers={"Idempotency-Key": str(uuid4())}
        )
        assert error.json()["error"]["code"] == "VERIFICATION_ONLY"

    denied(root, dict(body, branch=jobs.BRANCH))
    with app.state.sessions.begin() as db:
        db.get(Project, run["project_id"]).default_branch = jobs.BRANCH
        original = db.get(PipelineRun, run["id"])
        original.branch = jobs.BRANCH
        original.status = "FAILED"
    denied(root, body)
    denied(f"/runs/{run['id']}/retry", {})
    assert request("GET", root).json()["total"] == 1


def test_remediation_mount_and_canonical_paths():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_bytes())["services"]
    path = "/mnt/remediation-repos"
    mount = "aof_remediation_repos:" + path
    assert path in services["backend"]["environment"]["REMEDIATION_REPOS_DIR"]
    assert mount in services["backend"]["volumes"]
    assert mount + ":ro" in services["jenkins-agent-untrusted"]["volumes"]
    dockerfile = (ROOT / "infrastructure/docker/backend.Dockerfile").read_text()
    assert re.search(r"install -d -o aof -g aof .*?/mnt/remediation-repos", dockerfile)
    script = "        AOF_REPOSITORY_URL = ''"
    for root in (path, "/mnt/demo-repos"):
        for scheme in ("", "file://"):
            url = scheme + root + "/ws/candidate"
            assert url in isolated_checkout(script, url)
        for suffix in (
            "/../escape",
            "/x/./y",
            "//x",
            "/x/",
            "/%2e%2e/x",
            "/x?query",
            "/x\\y",
        ):
            with pytest.raises(DispatchRejected):
                isolated_checkout(script, root + suffix)
    for url in ("/mnt/remediation-repos-other/x", "file:///etc/x", "/mnt/other/x"):
        with pytest.raises(DispatchRejected):
            isolated_checkout(script, url)


@pytest.mark.parametrize("local", [True, False])
def test_only_verification_jobs_can_use_candidate_mount_and_never_build(
    configured, local
):
    cfg = configured
    jobs_seen = []
    url = (
        "/mnt/remediation-repos/ws/candidate"
        if local
        else "https://github.com/team/repo"
    )
    with cfg.app.state.sessions.begin() as db:
        project = db.get(Project, cfg.original["project_id"])
        if not local:
            project.provider, project.repository_url = "github", url
        bp = db.get(PipelineBlueprint, cfg.blueprint["id"])
        assert "/mnt/remediation-repos/" not in bp.rendered_jenkinsfile
        assert "stage('build_image')" in bp.rendered_jenkinsfile
        bp.stage_config_json = dict(
            bp.stage_config_json,
            stages=[
                *bp.stage_config_json["stages"],
                *(
                    stage(k)
                    for k in (
                        "gate",
                        "deploy_test",
                        "smoke",
                        "manual_approval",
                        "deploy",
                        "health_check",
                        "rollback",
                    )
                ),
            ],
        )
        run = create_remediation_run(
            db,
            cfg.ctx,
            project.id,
            blueprint_id=bp.id,
            branch=jobs.BRANCH,
            commit_sha=cfg.original["commit_sha"],
            proposal_id=str(uuid4()),
            repo_url=url if local else None,
        )
        identifier = run.id

    def handle(req):
        if req.url.path == "/createItem":
            jobs_seen.append(
                ElementTree.fromstring(req.content).findtext("definition/script")
            )
            assert "-verify-" in req.url.params["name"]
        return cfg.jenkins.handle(req)

    cfg.app.state.ci.transport = httpx.MockTransport(handle)
    reconcile_once(cfg.app)
    with cfg.app.state.sessions() as db:
        assert db.get(PipelineRun, identifier).status == "QUEUED"
    (script,) = jobs_seen
    assert script is not None
    assert f"AOF_REPOSITORY_URL = '{url}'" in script
    assert ("/mnt/remediation-repos/*" in script) == local
    assert '[ "$repository" = "$path" ] || exit 2' in script
    assert re.findall(r"stage\('(\w+)'\)", script) == [
        "checkout",
        "lint",
        "unit_tests",
        "eval",
    ]
    assert "buildctl" not in script and "trusted-cd" not in script


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_cancel_wins_over_terminal_observation(flow, verdict):
    path, row = remediation.verifying(flow)
    flow.post(path + "/cancel", {"version_no": row["version_no"]})
    remediation.finish(flow, verdict=verdict)
    result = flow.request("GET", path)
    assert result["status"] == "CANCELLED" and result["failure_code"] is None
    flow.post(path + "/approve", remediation.approval(result), 409)


def test_failed_jenkins_evaluator_with_complete_report_cannot_seed_cache(
    configured, tmp_path, monkeypatch
):
    cfg = configured
    identifier = jobs.trigger(cfg)
    monkeypatch.setenv("AOF_EVAL_TRIALS", "3")
    report = phase2.demo_report(tmp_path, "healthy", identifier, cfg.version["id"])
    assert report["run"]["status"] == "COMPLETED"

    def handle(req):
        if req.url.path.endswith("/wfapi/describe"):
            return httpx.Response(
                200, json={"stages": [{"name": "eval", "status": "FAILED"}]}
            )
        if req.url.path.endswith("/artifact/eval_report.json"):
            return httpx.Response(200, json=report)
        return cfg.jenkins.handle(req)

    cfg.app.state.ci.transport = httpx.MockTransport(handle)
    reconcile_once(cfg.app)
    reconcile_once(cfg.app)
    with cfg.app.state.sessions() as db:
        row = db.scalars(
            select(EvalRun).where(EvalRun.pipeline_run_id == identifier)
        ).one()
        assert (row.status, row.failure_reason) == ("ERROR", "EVALUATOR_FAILURE")
        assert row.cache_key_sha256 is row.verified_evidence_sha256 is None
    again = jobs.trigger(cfg)
    reconcile_once(cfg.app)
    with cfg.app.state.sessions() as db:
        assert db.get(PipelineRun, again).eval_plan_json["cache_decision"] == "MISS"


def test_parameterized_cache_and_script_overrides(configured, tmp_path, monkeypatch):
    cfg = configured

    def trigger(profile):
        return cfg.request(
            "POST",
            cfg.root + "/runs",
            202,
            headers={"Idempotency-Key": str(uuid4())},
            json=dict(
                blueprint_id=cfg.blueprint["id"],
                parameters={"AGENT_PROFILE": profile, "X": "1"},
            ),
        ).json()["id"]

    _, first, _ = jobs.execute(
        cfg, trigger("healthy"), tmp_path, monkeypatch, decision="MISS"
    )
    changed = trigger("regressed")
    reconcile_once(cfg.app)
    with cfg.app.state.sessions() as db:
        run = db.get(PipelineRun, changed)
        assert run.eval_plan_json["cache_decision"] == "MISS"
        assert run.eval_plan_json["cache_key_sha256"] != first["cache_key_sha256"]
        original = cfg.blueprint["stage_config_json"]["stages"]

        def decision(stages):
            return plan_evaluation(
                db,
                cfg.ctx,
                run.project_id,
                run.commit_sha,
                {"stages": stages},
                [],
                parameters_json={"X": "1", "AGENT_PROFILE": "healthy"},
            )["cache_decision"]

        assert decision(original) == "HIT"
        stale = plan_evaluation(
            db,
            cfg.ctx,
            run.project_id,
            run.commit_sha,
            {"stages": original},
            [],
            parameters_json={"X": "1", "AGENT_PROFILE": "healthy"},
        )
        run.eval_plan_json = stale
        invalid = materialize_cached_run(db, cfg.ctx, run.id, stale)
        assert invalid.failure_reason == "CACHE_SOURCE_INVALID"
        assert (
            decision([*original, stage("dependency_setup", script="echo setup")])
            == "MISS"
        )
        assert (
            decision(
                [
                    dict(s, parameters=dict(s["parameters"], script="echo eval"))
                    if s["key"] == "eval"
                    else s
                    for s in original
                ]
            )
            == "MISS"
        )


def _import(db, ctx, report, stage, plan):
    header = report["run"]
    return import_report(
        db,
        ctx,
        json.dumps(report).encode(),
        EvalBinding(header["pipeline_run_id"], header["dataset_version_id"], 1),
        Redactor(),
        scheduled=True,
        stage=stage,
        eval_plan=plan,
    )


def test_live_target_and_judge_match_model_and_profile(api, sample):
    from app.core.errors import ServiceError

    app, request, run, version, *_ = api
    ctx, params, report = sample
    profiles = [
        dict(PROFILE, id=role, name=f"Profile {role}", model=role + "-model")
        for role in ("target", "judge")
    ]
    request("PUT", "/settings/models", json={"profiles": profiles})
    params["model_config_json"] = dict(
        mode="live", target_profile_id="target", judge_profile_id="judge"
    )
    exported = request(
        "GET", f"/datasets/{version['dataset_id']}/versions/{version['version_tag']}/export"
    ).json()

    # Relaxing dataset config must NOT retroactively grant external LLM egress to a
    # historical version whose publication manifest froze inherited_allow_external_llm=False.
    with app.state.sessions.begin() as db:
        dataset = db.get(EvalDataset, version["dataset_id"])
        dataset.sensitivity_level = "INTERNAL"
        dataset.allow_external_llm = True
        db.flush()
        with pytest.raises(ServiceError) as frozen_exc:
            plan_evaluation(
                db, ctx, run["project_id"], run["commit_sha"], stats.config(params), []
            )
        assert frozen_exc.value.status == 422 and str(frozen_exc.value) == "EGRESS_DENIED"

    # Publishing a new dataset version after relaxation records the new egress ceiling.
    live_version = request(
        "POST",
        f"/datasets/{version['dataset_id']}/versions/import",
        201,
        json={"version_tag": "v-live-egress", "cases": exported["cases"]},
    ).json()
    params = dict(params, dataset_version_id=live_version["id"])
    report["run"]["dataset_version_id"] = live_version["id"]

    with app.state.sessions.begin() as db:
        plan = plan_evaluation(
            db, ctx, run["project_id"], run["commit_sha"], stats.config(params), []
        )
        db.get(PipelineRun, run["id"]).eval_plan_json = plan
        valid = {
            p["id"]: {"profile_id": p["id"], "model": p["model"]} for p in profiles
        }
        for role, field, value in (
            ("target", "model", "different"),
            ("judge", "model", "different"),
            ("target", "profile_id", "judge"),
            ("judge", "profile_id", "target"),
        ):
            with db.begin_nested() as txn:
                report["run"]["model_config_json"] = dict(valid, mode="live") | {
                    role: valid[role] | {field: value}
                }
                row = _import(db, ctx, report, params, plan)
                assert (row.status, row.failure_reason) == (
                    "ERROR",
                    "EVALUATOR_FAILURE",
                )
                assert row.cache_key_sha256 is row.verified_evidence_sha256 is None
                txn.rollback()
        # A replacement model under the same profile ID cannot change an in-flight pin.
        with db.begin_nested() as txn:
            db.get(Workspace, ctx.workspace_id).model_settings_json = {
                "profiles": [dict(profiles[0], model="replacement"), profiles[1]]
            }
            db.flush()
            report["run"]["model_config_json"] = dict(
                valid,
                mode="live",
                target=dict(profile_id="target", model="replacement"),
            )
            row = _import(db, ctx, report, params, plan)
            assert row.failure_reason == "EVALUATOR_FAILURE"
            assert row.cache_key_sha256 is row.verified_evidence_sha256 is None
            txn.rollback()
        report["run"]["model_config_json"] = dict(valid, mode="live")
        assert _import(db, ctx, report, params, plan).verified_evidence_sha256

        # Tightening dataset egress live immediately blocks even a previously allowed version.
        with db.begin_nested() as txn:
            db.get(EvalDataset, version["dataset_id"]).allow_external_llm = False
            db.flush()
            with pytest.raises(ServiceError) as tightened_exc:
                plan_evaluation(
                    db, ctx, run["project_id"], run["commit_sha"], stats.config(params), []
                )
            assert tightened_exc.value.status == 422 and str(tightened_exc.value) == "EGRESS_DENIED"
            txn.rollback()


@pytest.mark.parametrize("indirect", [False, True])
def test_baseline_egress_before_credentials_and_transport(
    diagnostic_run, monkeypatch, indirect
):
    app, request, run, ctx, *_ = diagnostic_run
    phase4.configure(app, ctx, "http://127.0.0.1:11434/v1")
    restricted, _ = phase4.add_evaluation(app, request, run, ctx, allowed=False)
    allowed, _ = phase4.add_evaluation(app, request, run, ctx, allowed=True)
    with app.state.sessions.begin() as db:
        current = db.get(PipelineRun, run["id"])
        previous = PipelineRun(
            workspace_id=ctx.workspace_id,
            project_id=current.project_id,
            blueprint_id=current.blueprint_id,
            policy_id=current.policy_id,
            branch=current.branch,
            client_run_token=str(uuid4()),
            parameters_json={},
            status="SUCCEEDED",
            trigger_type="MANUAL",
        )
        db.add(previous)
        db.flush()
        db.get(EvalRun, restricted).pipeline_run_id = previous.id
        current.baseline_eval_run_id = restricted
        if indirect:
            baseline = db.get(EvalRun, allowed)
            baseline.pipeline_run_id = previous.id
            baseline.cache_source_eval_run_id = restricted
            current.baseline_eval_run_id = allowed

    monkeypatch.setattr(app.state.secrets, "open", phase4.unexpected)
    monkeypatch.setattr(httpx.Client, "__init__", phase4.unexpected)
    response = request(
        "POST",
        f"/runs/{run['id']}/diagnostics",
        403,
        json={"use_model": True}
        if indirect
        else {"use_model": True, "eval_run_id": allowed},
    )
    assert response["error"]["code"] == "EGRESS_DENIED"


def test_half_even_means_from_trial_sums():
    # The two trial means recur in decimal. Every case and the grand mean
    # equal 0.4999985 exactly before rounding.
    pairs = [("0.000001", "0.999996"), ("0", "0.999997"), ("0", "0.999997")]
    results: list[dict] = [
        dict(
            case_key=str(i),
            metric_scores_json={},
            evidence_json={
                "aof_trials": [
                    {"metric_scores_json": {"score": score}} for score in pair
                ]
            },
        )
        for i, pair in enumerate(pairs)
    ]
    members = {r["case_key"]: SimpleNamespace(is_critical=False) for r in results}
    data: dict = dict(total_trials=2, metrics_json={"score": None})
    aggregate(data, results, members, SimpleNamespace(critical_case_count=0))
    assert data["metrics_json"]["score"] == "0.499998"
    for row in [data, *results]:
        assert row["trial_stats_json"]["metrics"]["score"]["mean"] == "0.499998"
    assert all(r["metric_scores_json"]["score"] == "0.499998" for r in results)


def test_both_lineages_use_public_eval_view(api, delivery):
    app, request, run, *_ = api
    root, body, post, *_ = delivery
    release = post(root + "/releases", body)
    with app.state.sessions.begin() as db:
        evaluation = db.scalars(
            select(EvalRun).where(EvalRun.pipeline_run_id == run["id"])
        ).one()
        evaluation.cache_key_sha256 = "1" * 64
        evaluation.verified_evidence_sha256 = "2" * 64
        db.get(PipelineRun, run["id"]).eval_plan_json = {"cache_decision": "MISS"}
        identifier = evaluation.id
    public = request("GET", f"/eval-runs/{identifier}").json()
    assert public["cache_status"] == "MISS"
    for path in (f"/runs/{run['id']}", f"/releases/{release['id']}"):
        response = request("GET", path + "/lineage")
        assert response.json()["eval_run"] == public
        assert "cache_key_sha256" not in response.text
        assert "verified_evidence_sha256" not in response.text


def test_only_eligible_miss_publishes_and_status_is_persisted(api, sample):
    app, request, run, *_ = api
    ctx, params, report = sample
    expected = {}
    for decision in (None, "DISABLED", "BYPASS", "MISS"):
        new = stats.another(request, run)
        report["run"]["pipeline_run_id"] = new["id"]
        with app.state.sessions.begin() as db:
            pipeline = db.get(PipelineRun, new["id"])
            stage_params = dict(params, allow_cache=decision != "DISABLED")
            rules = [{"metric": "p95_latency_ms"}] if decision == "BYPASS" else []
            plan = None
            if decision:
                plan = plan_evaluation(
                    db,
                    ctx,
                    pipeline.project_id,
                    pipeline.commit_sha,
                    stats.config(stage_params),
                    rules,
                )
                assert plan["cache_decision"] == decision
                pipeline.eval_plan_json = plan
            row = _import(db, ctx, report, stage_params, plan)
            assert row.status == "COMPLETED"
            assert (
                bool(row.cache_key_sha256)
                == bool(row.verified_evidence_sha256)
                == (decision == "MISS")
            )
            expected[row.id] = decision
            identifier = row.id
        assert (
            request("GET", f"/eval-runs/{identifier}").json()["cache_status"]
            == decision
        )
    rows = request("GET", "/eval-runs").json()["items"]
    assert {r["id"]: r["cache_status"] for r in rows} == expected


def test_downgrade_preserves_review_only_proposals(populated):
    cfg, engine = populated
    command.upgrade(cfg, "0003")
    now = utcnow().isoformat()
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO remediation_proposals (id, created_at, workspace_id, version_no, "
                "project_id, source_run_id, diagnostic_report_id, requested_by, status, routing_tier, "
                "model_profile_id, model_config_sha256, target_branch, proposal_branch, base_commit_sha, "
                "source_paths_json, patch_unified_diff, patch_sha256, touched_files_json, review_only, "
                "approved_by, approved_at) VALUES ('review', :now, 'ws', 1, 'project', 'MANUAL', "
                "'report', 'actor', 'APPROVED', 'FAST', 'fast', :c0, 'main', 'aof-remediation/review', "
                ":ca, '[\"app.py\"]', 'diff', :c1, '[\"app.py\"]', 1, 'actor', :now)"
            ),
            {"now": now, "c0": "0" * 64, "ca": "a" * 40, "c1": "1" * 64},
        )
    with pytest.raises(RuntimeError, match="remediation proposals"):
        command.downgrade(cfg, "0002")
    with engine.connect() as conn:
        review_only = conn.scalar(
            sa.text("SELECT review_only FROM remediation_proposals WHERE id = 'review'")
        )
        assert review_only in (1, True)

    sql = StringIO()
    offline = Config(str(migration.INI), output_buffer=sql)
    offline.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.downgrade(offline, "0003:0002", sql=True)
    guard, _ = sql.getvalue().split("DROP TABLE remediation_proposals")
    assert "FROM remediation_proposals" in guard and "FROM pipeline_runs" in guard
    assert guard.count("RAISE EXCEPTION") == 2
