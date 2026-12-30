"""Exercise generated Jenkins jobs and delivery authorization through the real reconciler."""

import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx
import pytest
from sqlalchemy import select

import test_eval_and_quality_gates as phase2
from test_projects_and_blueprints import stage
from test_multillm_and_baseline_gates import MODELS, PROFILE, credential

from app.adapters.ci import inject_eval_credentials
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.deployments import releases
from app.reconciliation import reconcile_once
from app.domains.pipelines.runs import create_remediation_run, load_run, scoped, stages
from app.models import (
    AuditEntry,
    DeploymentEnvironment,
    EvalCaseResult,
    EvalRun,
    PipelineRun,
    Release,
    WorkspaceMembership,
)

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api
BRANCH = "aof-remediation/abc"
REPO = "/mnt/demo-repos/verification/abc"
WHEN = "when { expression { return params.AOF_EVAL_CACHE_HIT != 'true' } }"
OPTIONS = {
    "AOF_EVAL_CONCURRENCY": "3",
    "AOF_EVAL_TRIALS": "3",
    "AOF_EVAL_CACHE_ENABLED": "true",
    "AOF_EVAL_CACHE_HIT": "false",
    "AOF_EVAL_AGGREGATION_POLICY": "strict-v1",
}


def test_invalid_and_existing_options(api):
    _, request, original, _, _, _ = api
    path = f"/projects/{original['project_id']}/pipeline-blueprints/preview"
    for mode, settings in [
        ("GENERATED", dict(eval_concurrency=True)),
        ("GENERATED", dict(eval_concurrency=17)),
        ("GENERATED", dict(total_trials=0)),
        ("GENERATED", dict(total_trials=6)),
        ("GENERATED", dict(allow_cache=1)),
        ("GENERATED", dict(aggregation_policy="mean")),
        ("EXISTING", dict(total_trials=3)),
        ("EXISTING", dict(allow_cache=True)),
        ("EXISTING", dict(eval_concurrency=1)),
    ]:
        result = request(
            "POST",
            path,
            422,
            json=dict(
                existing_jenkinsfile_mode=mode,
                commit_sha=original["commit_sha"],
                stages=[stage("checkout"), stage("eval", **settings)],
            ),
        )
        error = result.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        if mode == "EXISTING":
            assert "generated Jenkinsfile" in error["message"]


@pytest.fixture
def configured(api):
    app, request, original, version, _, jenkins = api
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": "cancel"},
        json={"version_no": original["version_no"]},
    )
    root = f"/projects/{original['project_id']}"
    profiles = [
        dict(
            PROFILE,
            id=role,
            name=f"Profile {role}",
            is_local=True,
            credential_id=credential(request, role, "llm", role + "-test-secret"),
        )
        for role in ("target", "judge")
    ]
    request("PUT", MODELS, json=dict(profiles=profiles))
    request(
        "PUT",
        root + "/quality-gate-policy",
        json=dict(
            expected_revision=1,
            enabled=True,
            block_warning=False,
            rules=[
                phase2.RULE,
                dict(
                    phase2.RULE,
                    id="tests",
                    source="TEST",
                    metric="passed",
                    threshold="2",
                ),
            ],
        ),
    )
    blueprint = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json=dict(
            expected_revision=1,
            existing_jenkinsfile_mode="GENERATED",
            stages=[
                stage("checkout"),
                stage("lint"),
                stage("unit_tests"),
                stage(
                    "eval",
                    dataset_version_id=version["id"],
                    total_trials=3,
                    eval_concurrency=3,
                    allow_cache=True,
                    aggregation_policy="strict-v1",
                    model_config_json=dict(
                        mode="local_rule",
                        target_profile_id="target",
                        judge_profile_id="judge",
                    ),
                ),
                stage("build_image"),
            ],
        ),
    ).json()
    wid = app.state.bootstrap_workspace_id
    with app.state.sessions() as db:
        actor = db.scalar(
            select(WorkspaceMembership.user_id).where(
                WorkspaceMembership.workspace_id == wid,
                WorkspaceMembership.role == "admin",
            )
        )
    ctx = AccessContext(Principal(actor, wid), wid, "admin", str(uuid4()))
    return SimpleNamespace(
        app=app,
        request=request,
        root=root,
        blueprint=blueprint,
        ctx=ctx,
        original=original,
        version=version,
        jenkins=jenkins,
    )


def trigger(config):
    return config.request(
        "POST",
        config.root + "/runs",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"blueprint_id": config.blueprint["id"]},
    ).json()["id"]


def execute(config, identifier, tmp_path, monkeypatch, *, decision, passed=2):
    app, jenkins, ctx = config.app, config.jenkins, config.ctx
    hit = decision == "HIT"
    params, scripts, credentials, reports = {}, [], [], []
    jenkins.report = dict(passCount=passed, failCount=0, skipCount=0)

    def transport(req):
        path = req.url.path
        if path.startswith("/credentials/"):
            credentials.append(path)
        if path == "/createItem" or (
            path.endswith("/config.xml") and path.startswith("/job/") and req.method == "POST"
        ):
            scripts.append(ET.fromstring(req.content).findtext("definition/script"))
        if path.endswith("/buildWithParameters"):
            params.update({k: v[0] for k, v in parse_qs(req.content.decode()).items()})
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200,
                json=dict(building=False, result="SUCCESS", actions=jenkins.actions),
            )
        if path.endswith("/wfapi/describe"):
            return httpx.Response(
                200,
                json=dict(
                    stages=[
                        dict(
                            name=name,
                            status="NOT_EXECUTED" if hit and name == "eval" else "SUCCESS",
                        )
                        for name in (
                            "checkout",
                            "lint",
                            "unit_tests",
                            "eval",
                            "build_image",
                        )
                    ]
                ),
            )
        if path.endswith("/artifact/eval_report.json"):
            reports.append(path)
            if hit:
                pytest.fail("Cache hit requested Jenkins evaluation evidence")
            # Use the demo worker's real multi-trial report with the dispatched options.
            with monkeypatch.context() as env:
                for key in ("AOF_EVAL_TRIALS", "AOF_EVAL_CONCURRENCY"):
                    env.setenv(key, params[key])
                report = phase2.demo_report(tmp_path, "healthy", identifier, config.version["id"])
            return httpx.Response(200, json=report)
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(transport)
    reconcile_once(app)
    with app.state.sessions() as db:
        run = load_run(db, ctx, identifier)
        assert run.status == "QUEUED"
        plan = run.eval_plan_json
        assert plan["cache_decision"] == decision
    expected = OPTIONS | {
        "AOF_EVAL_CACHE_ENABLED": str(decision != "DISABLED").lower(),
        "AOF_EVAL_CACHE_HIT": str(hit).lower(),
    }
    assert expected.items() <= params.items()
    assert len(scripts) == 1
    script = scripts[0]
    before, rest = script.split("stage('eval')")
    body, after = rest.split("post {", 1)
    assert script.count(WHEN) == 1 and WHEN in body
    assert all(f"stage('{key}')" in before for key in ("checkout", "lint", "unit_tests"))
    assert ("stage('build_image')" in after) == (run.trigger_type != "REMEDIATION")
    for key in OPTIONS:
        assert f"string(name: '{key}'" in before
        assert f'{key} = "${{params.{key}}}"' in body
    if hit:
        assert not credentials and "withCredentials" not in script
        assert "AOF_DATASET_JSONL_B64" not in params and "AOF_EVAL_LLM_CONFIG_B64" not in params
    else:
        assert sum(path.endswith("createCredentials") for path in credentials) == 2
        assert params["AOF_DATASET_JSONL_B64"] and params["AOF_EVAL_LLM_CONFIG_B64"]
        assert "withCredentials" not in before + after
        assert body.index("steps {") < body.index("withCredentials") < body.index("sh '")
        assert all(f"AOF_{role}_LLM_API_KEY" in body for role in ("TARGET", "JUDGE"))
    reconcile_once(app)
    assert len(reports) == int(not hit)
    path = f"/runs/{identifier}"
    tests = config.request("GET", path + "/tests").json()
    assert tests["summary"]["passed"] == passed and tests["artifact_id"]
    gate = config.request("GET", path + "/gate-decision").json()["decision"]
    assert gate["verdict"] == ("PASS" if passed >= 2 else "FAIL")
    assert gate["rule_results_json"][1]["observed"] == str(passed)
    with app.state.sessions() as db:
        evaluation = db.scalars(scoped(ctx, EvalRun).where(EvalRun.pipeline_run_id == identifier)).one()
        assert evaluation.id == gate["eval_run_id"] and evaluation.total_trials == 3
        assert evaluation.status == "COMPLETED"
        statuses = {s.stage_key: s.status for s in stages(db, ctx, identifier)}
        assert statuses.pop("eval") == ("SKIPPED" if hit else "SUCCEEDED")
        assert set(statuses.values()) == {"SUCCEEDED"}
    return evaluation, plan, script


def test_cache_hit_reuses_only_evaluation(configured, tmp_path, monkeypatch):
    cfg = configured
    rendered = cfg.blueprint["rendered_jenkinsfile"]
    wrapped = inject_eval_credentials(rendered, {"judge": "test-judge"})
    assert WHEN in wrapped and wrapped.count("withCredentials") == 1
    first, _, _ = execute(cfg, trigger(cfg), tmp_path, monkeypatch, decision="MISS")
    second, plan, _ = execute(cfg, trigger(cfg), tmp_path, monkeypatch, decision="HIT", passed=1)
    assert first.id != second.id and first.pipeline_run_id != second.pipeline_run_id
    assert second.cache_source_eval_run_id == plan["cache_source_eval_run_id"] == first.id
    assert second.trial_stats_json == first.trial_stats_json
    with cfg.app.state.sessions() as db:

        def cases(identifier):
            return {
                row.case_id: row.id
                for row in db.scalars(
                    scoped(cfg.ctx, EvalCaseResult).where(EvalCaseResult.eval_run_id == identifier)
                )
            }

        source, target = cases(first.id), cases(second.id)
        assert len(source) == cfg.version["case_count"]
        assert source.keys() == target.keys() and set(source.values()).isdisjoint(target.values())


def test_dispatch_uses_pinned_resource_rules(configured):
    cfg = configured
    path = cfg.root + "/quality-gate-policy"
    resource = dict(phase2.RULE, metric="p95_latency_ms", comparison="LE")
    cfg.request(
        "PUT",
        path,
        json=dict(
            expected_revision=2,
            enabled=True,
            block_warning=False,
            rules=[resource],
        ),
    )
    identifier = trigger(cfg)
    cfg.request(
        "PUT",
        path,
        json=dict(
            expected_revision=3,
            enabled=True,
            block_warning=False,
            rules=[phase2.RULE],
        ),
    )
    reconcile_once(cfg.app)
    with cfg.app.state.sessions() as db:
        run = load_run(db, cfg.ctx, identifier)
        assert run.status == "QUEUED"
        assert run.eval_plan_json["cache_decision"] == "BYPASS"


def verification(db, cfg, proposal):
    return create_remediation_run(
        db,
        cfg.ctx,
        cfg.original["project_id"],
        blueprint_id=cfg.blueprint["id"],
        branch=BRANCH,
        commit_sha=cfg.original["commit_sha"],
        proposal_id=proposal,
        repo_url=REPO,
    )


def test_verification_has_no_delivery_authority(configured, tmp_path, monkeypatch):
    cfg = configured
    app, request, ctx = cfg.app, cfg.request, cfg.ctx
    # Seed eligible evidence for the exact commit before verification.
    execute(cfg, trigger(cfg), tmp_path, monkeypatch, decision="MISS")
    env_id = request(
        "POST",
        cfg.root + "/environments",
        201,
        json=dict(
            name="staging",
            require_manual_approval=False,
            deploy_mode="REPO_COMPOSE",
            entry_service="app",
        ),
    ).json()["id"]
    project = request("GET", cfg.root).json()
    version = request(
        "PATCH",
        cfg.root,
        json=dict(
            version_no=project["version_no"],
            auto_deploy_environment_id=env_id,
        ),
    ).json()["version_no"]

    proposal = str(uuid4())
    with app.state.sessions() as db:
        discarded = verification(db, cfg, proposal).id
        db.rollback()
    with app.state.sessions.begin() as db:
        assert db.scalar(scoped(ctx, PipelineRun).where(PipelineRun.id == discarded)) is None
        run = verification(db, cfg, proposal)
        identifier = run.id
        assert run.trigger_type == "REMEDIATION" and run.status == "CREATED"
        assert len(stages(db, ctx, identifier)) == 4
        assert db.scalar(scoped(ctx, AuditEntry).where(AuditEntry.resource_id == identifier))

    with monkeypatch.context() as patch:
        create = Mock(wraps=releases.create)
        patch.setattr(releases, "create", create)
        evaluation, plan, script = execute(cfg, identifier, tmp_path, monkeypatch, decision="DISABLED")
        create.assert_not_called()
    assert plan["allow_cache"] is False and plan["cache_source_eval_run_id"] is None
    assert plan["remediation_proposal_id"] == proposal and plan["remediation_repo_url"] == REPO
    assert evaluation.cache_source_eval_run_id is None and evaluation.cache_key_sha256 is None
    assert f"AOF_REPOSITORY_URL = '{REPO}'" in script
    assert request("GET", cfg.root).json()["repository_url"] == project["repository_url"]
    assert request("GET", cfg.root + "/releases").json()["total"] == 0

    def forbidden(method, path, **body):
        error = request(method, path, 409, headers={"Idempotency-Key": str(uuid4())}, json=body)
        assert error.json()["error"]["code"] == "VERIFICATION_ONLY"

    forbidden(
        "POST",
        cfg.root + "/releases",
        environment_id=env_id,
        pipeline_run_id=identifier,
    )
    forbidden("PATCH", cfg.root, version_no=version, baseline_eval_run_id=evaluation.id)
    forbidden("POST", f"/runs/{identifier}/retry")

    # ORM before_insert guard rejects direct Release creation for verification runs;
    # bypass ORM listeners with a Core insert to also prove approval & reconciler guards.
    with app.state.sessions.begin() as db:
        run = load_run(db, ctx, identifier)
        assert run.status == "SUCCEEDED"
        env = db.scalars(scoped(ctx, DeploymentEnvironment).where(DeploymentEnvironment.id == env_id)).one()
        with pytest.raises(ServiceError) as orm_blocked:
            releases.new_release(db, ctx, env, run, "repo-compose:abc", "a" * 64)
        assert orm_blocked.value.status == 409 and orm_blocked.value.code == "VERIFICATION_ONLY"
    with app.state.sessions.begin() as db:
        run = load_run(db, ctx, identifier)
        release_id = str(uuid4())
        db.execute(
            Release.__table__.insert().values(
                id=release_id,
                workspace_id=ctx.workspace_id,
                project_id=run.project_id,
                environment_id=env_id,
                pipeline_run_id=run.id,
                commit_sha=run.commit_sha,
                image_tag="repo-compose:abc",
                image_digest="a" * 64,
                status="PENDING_APPROVAL",
                is_rollback=False,
                client_run_token=str(uuid4()),
                version_no=1,
            )
        )
        version = 1
    forbidden("POST", f"/releases/{release_id}/approve", version_no=version)

    # Even with the mutex acquired outside approval, no deployment may start.
    with app.state.sessions.begin() as db:
        env = db.scalars(scoped(ctx, DeploymentEnvironment).where(DeploymentEnvironment.id == env_id)).one()
        releases.start(env, releases.release(db, ctx, release_id))
    provider = Mock()
    monkeypatch.setattr(app.state, "deployment_provider", provider)
    reconcile_once(app)
    provider.start.assert_not_called()
    with app.state.sessions() as db:
        row = db.scalars(scoped(ctx, Release).where(Release.id == release_id)).one()
        assert row.status == "FAILED" and row.health_check_json["recovery"] == "VERIFICATION_ONLY"
        assert (
            db.scalar(
                scoped(ctx, DeploymentEnvironment).where(DeploymentEnvironment.id == env_id)
            ).locked_by_release_id
            is None
        )


def test_reserved_push_ignored_even_when_filter_matches(api):
    _, request, original, *_ = api
    pid = original["project_id"]
    root = f"/projects/{pid}"
    secret = "test-webhook-secret"
    request(
        "PATCH",
        root,
        json=dict(
            version_no=request("GET", root).json()["version_no"],
            webhook_credential_id=credential(request, "hook", "webhook", secret),
            webhook_branch_filter=BRANCH,
        ),
    )
    payload = json.dumps(dict(ref="refs/heads/" + BRANCH, after=original["commit_sha"])).encode()
    signature = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    count = request("GET", root + "/runs").json()["total"]
    for provider, headers in [
        (
            "github",
            {"X-Github-Event": "push", "X-Hub-Signature-256": "sha256=" + signature},
        ),
        ("gitee", {"X-Gitee-Event": "Push Hook", "X-Gitee-Token": secret}),
    ]:
        result = request("POST", f"/webhooks/{provider}/{pid}", headers=headers, content=payload)
        assert result.json()["triggered"] is False
    assert request("GET", root + "/runs").json()["total"] == count
