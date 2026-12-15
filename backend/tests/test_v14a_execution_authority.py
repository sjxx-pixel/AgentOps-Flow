import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

import test_phase2_eval_and_gates as phase2
import test_phase3_delivery_and_rollback as phase3
from app.adapters.ci import CIUnavailable, JenkinsAdapter, ReportTooLarge
from app.adapters.deploy.provenance import BuildManifests
from app.adapters.protocols import ExecutionRef
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.domains.deployments.reconciler import reconcile_releases
from app.domains.evaluations.dispatch import plan_evaluation
from app.core.security_guards import controller_identity
from app.reconciliation import reconcile_once
from app.domains.quality_gates.engine import GateEngine
from app.models import (
    DeploymentEnvironment,
    EvalRun,
    PipelineBlueprint,
    PipelineRun,
    QualityGateDecision,
    Workspace,
    WorkspaceMembership,
)

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api
delivery = phase3.delivery


def _ctx(app) -> AccessContext:
    wid = app.state.bootstrap_workspace_id
    from app.models import User

    with app.state.sessions() as db:
        uid = db.scalar(
            select(User.id).where(User.workspace_id == wid).order_by(User.created_at)
        )
    return AccessContext(Principal(uid or str(uuid4()), wid), wid, "admin", str(uuid4()))


def _schedule_and_reconcile(app, request, root, version_id, report_builder, jenkins):
    stages = [
        dict(key="checkout", enabled=True, parameters={}),
        dict(key="eval", enabled=True, parameters={"dataset_version_id": version_id}),
    ]
    bps = request("GET", root + "/pipeline-blueprints").json()["items"]
    expected_rev = max((bp["revision"] for bp in bps), default=0)
    bp = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json=dict(
            existing_jenkinsfile_mode="GENERATED",
            expected_revision=expected_rev,
            stages=stages,
        ),
    ).json()
    run = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"blueprint_id": bp["id"]},
    ).json()
    report = report_builder(run["id"])

    def handle(req):
        path = req.url.path
        if path.endswith("/artifact/eval_report.json"):
            return httpx.Response(200, json=report)
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200, json=dict(building=False, result="SUCCESS", actions=jenkins.actions)
            )
        if path.endswith("wfapi/describe"):
            return httpx.Response(
                200,
                json=dict(
                    stages=[
                        dict(name="checkout", status="SUCCESS"),
                        dict(name="eval", status="SUCCESS"),
                    ]
                ),
            )
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(handle)
    for _ in range(5):
        reconcile_once(app)
    return bp, run


def test_ac46_server_controlled_origin_and_trust_classification(api, tmp_path):
    app, request, run, version, _, jenkins = api
    root = f"/projects/{run['project_id']}"
    request(
        "POST",
        f"/runs/{run['id']}/cancel",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"version_no": run["version_no"]},
    )

    # 1. Manual import gets server-controlled MANUAL_IMPORT / UNVERIFIED.
    manual = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    imported = request("POST", "/eval-runs/import", 201, json=manual).json()
    assert imported["origin"] == "MANUAL_IMPORT"
    assert imported["trust_level"] == "UNVERIFIED"
    assert imported["integrity_status"] == "VERIFIED"

    # 2. Client cannot spoof origin or trust_level inside report JSON.
    spoofed = json.loads(json.dumps(manual))
    spoofed["run"]["origin"] = "PLATFORM_RUNNER"
    spoofed["run"]["trust_level"] = "ATTESTED"
    request("POST", "/eval-runs/import", 422, json=spoofed)

    # 3. Scheduled runner gets REPOSITORY_RUNNER / SELF_REPORTED.
    _, sched_run = _schedule_and_reconcile(
        app,
        request,
        root,
        version["id"],
        lambda rid: phase2.demo_report(tmp_path, "healthy", rid, version["id"]),
        jenkins,
    )
    evals = request("GET", f"/eval-runs?pipeline_run_id={sched_run['id']}").json()["items"]
    assert len(evals) == 1
    assert evals[0]["origin"] == "REPOSITORY_RUNNER"
    assert evals[0]["trust_level"] == "SELF_REPORTED"
    assert evals[0]["integrity_status"] == "VERIFIED"

    # 4. Manual import can NEVER seed cache planning.
    with app.state.sessions() as db:
        bp = db.scalars(
            select(PipelineBlueprint)
            .where(PipelineBlueprint.project_id == run["project_id"])
            .order_by(PipelineBlueprint.revision.desc())
            .limit(1)
        ).one()
        cfg = json.loads(json.dumps(bp.stage_config_json))
        for stage in cfg["stages"]:
            if stage["key"] == "eval":
                stage["parameters"]["allow_cache"] = True
        manual_row = db.get(EvalRun, imported["id"])
        assert manual_row is not None
        # Even if manual row had cache hashes populated directly, source_query rejects MANUAL_IMPORT.
        plan = plan_evaluation(
            db, _ctx(app), run["project_id"], run["commit_sha"], cfg, []
        )
        assert plan["cache_decision"] == "MISS"
        manual_row.cache_key_sha256 = plan["cache_key_sha256"]
        manual_row.verified_evidence_sha256 = "f" * 64
        db.flush()
        plan_after = plan_evaluation(
            db, _ctx(app), run["project_id"], run["commit_sha"], cfg, []
        )
        assert plan_after["cache_decision"] == "MISS"


def test_ac47_manual_and_scheduled_import_key_isolation(api, tmp_path):
    app, request, original, version, _, jenkins = api
    root = f"/projects/{original['project_id']}"
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"version_no": original["version_no"]},
    )
    request(
        "PUT",
        root + "/quality-gate-policy",
        json=dict(
            expected_revision=1,
            enabled=True,
            block_warning=False,
            rules=[phase2.RULE | {"threshold": "1.000000"}],
        ),
    )
    stages = [
        dict(key="checkout", enabled=True, parameters={}),
        dict(key="eval", enabled=True, parameters={"dataset_version_id": version["id"]}),
    ]
    bp = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json=dict(existing_jenkinsfile_mode="GENERATED", expected_revision=1, stages=stages),
    ).json()
    run = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"blueprint_id": bp["id"]},
    ).json()

    # Pre-emptively manually import a passing report with identical evaluator/config binding.
    manual_pass = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    manual_row = request("POST", "/eval-runs/import", 201, json=manual_pass).json()
    assert manual_row["origin"] == "MANUAL_IMPORT"

    # Scheduled Jenkins build returns a REGRESSED report under the exact same evaluator/config hash.
    scheduled_fail = phase2.demo_report(tmp_path, "regressed", run["id"], version["id"])
    assert scheduled_fail["run"]["evaluator_type"] == manual_pass["run"]["evaluator_type"]
    assert scheduled_fail["run"]["eval_config_hash"] == manual_pass["run"]["eval_config_hash"]

    def handle(req):
        path = req.url.path
        if path.endswith("/artifact/eval_report.json"):
            return httpx.Response(200, json=scheduled_fail)
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200, json=dict(building=False, result="SUCCESS", actions=jenkins.actions)
            )
        if path.endswith("wfapi/describe"):
            return httpx.Response(
                200, json=dict(stages=[dict(name="eval", status="SUCCESS")])
            )
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(handle)
    for _ in range(5):
        reconcile_once(app)

    # Both rows coexist cleanly under distinct origins; GateDecision uses scheduled REPOSITORY_RUNNER!
    items = request("GET", f"/eval-runs?pipeline_run_id={run['id']}").json()["items"]
    by_origin = {item["origin"]: item for item in items}
    assert set(by_origin) == {"MANUAL_IMPORT", "REPOSITORY_RUNNER"}
    decision = request("GET", f"/runs/{run['id']}/gate-decision").json()["decision"]
    assert decision["eval_run_id"] == by_origin["REPOSITORY_RUNNER"]["id"]
    assert decision["verdict"] == "FAIL"
    assert request("GET", f"/runs/{run['id']}").json()["run"]["status"] == "GATE_BLOCKED"


def test_ac48_protected_baseline_eligibility(api, tmp_path):
    app, request, original, version, _, jenkins = api
    root = f"/projects/{original['project_id']}"
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"version_no": original["version_no"]},
    )
    proj = request("GET", root).json()

    # 1. Manual import rejected as Baseline.
    manual = request(
        "POST",
        "/eval-runs/import",
        201,
        json=phase2.demo_report(tmp_path, "healthy", original["id"], version["id"]),
    ).json()
    res = request(
        "PATCH",
        root,
        409,
        json={"version_no": proj["version_no"], "baseline_eval_run_id": manual["id"]},
    ).json()
    assert res["error"]["code"] == "BASELINE_INELIGIBLE"

    # 2. Scheduled REPOSITORY_RUNNER EvalRun accepted as Baseline.
    _, sched_run = _schedule_and_reconcile(
        app,
        request,
        root,
        version["id"],
        lambda rid: phase2.demo_report(tmp_path, "healthy", rid, version["id"]),
        jenkins,
    )
    sched_eval = request("GET", f"/eval-runs?pipeline_run_id={sched_run['id']}").json()["items"][0]
    ok = request(
        "PATCH",
        root,
        200,
        json={"version_no": proj["version_no"], "baseline_eval_run_id": sched_eval["id"]},
    ).json()
    assert ok["baseline_eval_run_id"] == sched_eval["id"]

    # 3. LEGACY / UNVERIFIED EvalRun rejected as Baseline.
    with app.state.sessions.begin() as db:
        legacy_row = db.get(EvalRun, manual["id"])
        assert legacy_row is not None
        legacy_row.origin = "LEGACY"
        legacy_row.trust_level = "UNVERIFIED"
    res2 = request(
        "PATCH",
        root,
        409,
        json={"version_no": ok["version_no"], "baseline_eval_run_id": manual["id"]},
    ).json()
    assert res2["error"]["code"] == "BASELINE_INELIGIBLE"

    # 4. Cache row with no valid source rejected as Baseline.
    with app.state.sessions.begin() as db:
        bad_cache = EvalRun(
            workspace_id=app.state.bootstrap_workspace_id,
            project_id=original["project_id"],
            pipeline_run_id=original["id"],
            dataset_version_id=version["id"],
            evaluator_type="cached-check",
            evaluator_version="1",
            eval_config_hash="9" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"Faithfulness": "1.000000"},
            status="COMPLETED",
            origin="CACHE",
            trust_level="SELF_REPORTED",
            integrity_status="VERIFIED",
            cache_source_eval_run_id=None,
        )
        db.add(bad_cache)
        db.flush()
        bad_cache_id = bad_cache.id
    res3 = request(
        "PATCH",
        root,
        409,
        json={"version_no": ok["version_no"], "baseline_eval_run_id": bad_cache_id},
    ).json()
    assert res3["error"]["code"] == "BASELINE_INELIGIBLE"


def test_ac49_existing_jenkinsfile_delivery_exclusion_and_webhook_sha_guard(api, delivery):
    app, request, run, _, _, _ = api
    root, body, post, _, _ = delivery
    pid = run["project_id"]

    # 1. Mark blueprint as EXISTING -> delivery MUST be blocked with UNTRUSTED_EXECUTION_AUTHORITY.
    with app.state.sessions.begin() as db:
        bp = db.get(PipelineBlueprint, run["blueprint_id"])
        assert bp is not None
        bp.existing_jenkinsfile_mode = "EXISTING"
        bp.stage_config_json = {**bp.stage_config_json, "commit_sha": run["commit_sha"]}
        bp.rendered_jenkinsfile = "pipeline { agent any stages { stage('s') { steps { echo 'ok' } } } }"
    blocked = post(root + "/releases", body, status=409)
    assert blocked["error"]["code"] == "UNTRUSTED_EXECUTION_AUTHORITY"

    # 2. Webhook targeting an EXISTING blueprint with mismatched SHA must be rejected (422).
    hook_secret = "existing-hook-secret"
    hook_cred = request(
        "POST",
        "/credentials",
        201,
        json={"name": "hook-existing", "kind": "webhook", "secret": hook_secret},
    ).json()["id"]
    proj = request("GET", root).json()
    request(
        "PATCH",
        root,
        200,
        json={
            "version_no": proj["version_no"],
            "webhook_credential_id": hook_cred,
            "webhook_blueprint_id": run["blueprint_id"],
            "webhook_branch_filter": run["branch"],
        },
    )
    other_sha = ("f" if run["commit_sha"][0] != "f" else "e") * 40
    payload = json.dumps({"ref": f"refs/heads/{run['branch']}", "after": other_sha}).encode()
    sig = "sha256=" + hmac.new(hook_secret.encode(), payload, hashlib.sha256).hexdigest()
    res = request(
        "POST",
        f"/webhooks/github/{pid}",
        422,
        content=payload,
        headers={
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": f"deliv-{uuid4()}",
            "X-Hub-Signature-256": sig,
        },
    )
    assert "Repository Jenkinsfile differs" in res.text


def test_ac50_empty_policy_guard_and_protected_skipped_delivery_admission(api, delivery):
    app, request, run, _, _, _ = api
    root, body, post, _, _ = delivery

    # 1. API rejects enabled=True with empty rules.
    request(
        "PUT",
        root + "/quality-gate-policy",
        422,
        json={"expected_revision": 1, "enabled": True, "block_warning": False, "rules": []},
    )

    # 2. Pure GateEngine fails closed on persisted empty enabled policy.
    empty_policy = SimpleNamespace(enabled=True, block_warning=False, rules_json=[])
    outcome = GateEngine.evaluate(empty_policy, target=phase2.EVIDENCE)
    assert outcome.verdict == "ERROR"
    assert outcome.classification == "EMPTY_POLICY"
    assert outcome.delivery == "GATE_BLOCKED"

    # 3. EnvironmentCreate rejects require_evaluation + allow_skipped_gate.
    request(
        "POST",
        root + "/environments",
        422,
        json={
            "name": "bad-env",
            "require_manual_approval": False,
            "require_evaluation": True,
            "allow_skipped_gate": True,
        },
    )

    # 4. Production defaults to PROTECTED & allow_skipped_gate=False, blocking SKIPPED decisions.
    prod = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "Production", "require_manual_approval": False},
    ).json()
    assert prod["protection_level"] == "PROTECTED"
    assert prod["allow_skipped_gate"] is False
    with app.state.sessions.begin() as db:
        db.scalars(select(QualityGateDecision)).one().verdict = "SKIPPED"
    blocked_prod = post(root + "/releases", body | {"environment_id": prod["id"]}, status=409)
    assert blocked_prod["error"]["code"] == "GATE_BLOCKED"

    # 5. require_evaluation=True rejects MANUAL_IMPORT even on PASS, and allows SELF_REPORTED.
    strict_env = request(
        "POST",
        root + "/environments",
        201,
        json={
            "name": "staging-strict",
            "require_manual_approval": False,
            "protection_level": "PROTECTED",
            "require_evaluation": True,
            "minimum_evidence_trust": "SELF_REPORTED",
        },
    ).json()
    with app.state.sessions.begin() as db:
        db.scalars(select(QualityGateDecision)).one().verdict = "PASS"
    # Delivery fixture imported eval via MANUAL_IMPORT (UNVERIFIED) -> blocked!
    blocked_manual = post(
        root + "/releases", body | {"environment_id": strict_env["id"]}, status=409
    )
    assert blocked_manual["error"]["code"] == "GATE_BLOCKED"
    # Promote the eval record to REPOSITORY_RUNNER + SELF_REPORTED -> permitted!
    with app.state.sessions.begin() as db:
        ev = db.scalars(select(EvalRun)).one()
        ev.origin = "REPOSITORY_RUNNER"
        ev.trust_level = "SELF_REPORTED"
    allowed = post(root + "/releases", body | {"environment_id": strict_env["id"]}, status=202)
    assert allowed["status"] == "DEPLOYING"


def test_ac51_oci_manifest_byte_exact_verification(api):
    app, _, run, _, _, jenkins = api
    ctx = _ctx(app)
    tag = "demo:" + run["commit_sha"]
    fake_digest = "a" * 64
    forged_raw = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "annotations": {
                "org.opencontainers.image.ref.name": tag,
                "org.opencontainers.image.revision": run["commit_sha"],
                "org.opencontainers.image.digest": f"sha256:{fake_digest}",
            },
        }
    ).encode()
    assert hashlib.sha256(forged_raw).hexdigest() != fake_digest

    valid_raw = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": "sha256:" + "1" * 64,
                "size": 128,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": "sha256:" + "2" * 64,
                    "size": 1024,
                }
            ],
            "annotations": {
                "org.opencontainers.image.ref.name": tag,
                "org.opencontainers.image.revision": run["commit_sha"],
            },
        }
    ).encode()
    valid_digest = hashlib.sha256(valid_raw).hexdigest()

    current_payload = {"bytes": forged_raw}

    def handle(req):
        if req.url.path.endswith("/7/artifact/aof-image-manifest.json"):
            return httpx.Response(200, content=current_payload["bytes"])
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(handle)
    with app.state.sessions.begin() as db:
        row = db.get(PipelineRun, run["id"])
        ws = db.get(Workspace, app.state.bootstrap_workspace_id)
        assert row is not None and ws is not None
        row.external_build_number = 7
        row.controller_identity_sha256 = controller_identity(
            ws.jenkins_settings_json["url"]
        )
        token = row.client_run_token

    manifests = BuildManifests(app.state.ci, app.state.artifacts)
    # Annotation digest cannot bypass byte-exact SHA-256 check!
    assert manifests.fetch(ctx, token, 7, run["commit_sha"], tag, fake_digest) is None

    # Malformed annotations (null / list) and incomplete manifests missing config/layers are cleanly rejected (F22).
    for bad_doc in (
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:" + "1" * 64, "size": 10},
            "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": "sha256:" + "2" * 64, "size": 20}],
            "annotations": None,
        },
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:" + "1" * 64, "size": 10},
            "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": "sha256:" + "2" * 64, "size": 20}],
            "annotations": ["not", "a", "dict"],
        },
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "annotations": {
                "org.opencontainers.image.ref.name": tag,
                "org.opencontainers.image.revision": run["commit_sha"],
            },
        },
    ):
        raw_bad = json.dumps(bad_doc).encode()
        current_payload["bytes"] = raw_bad
        assert (
            manifests.fetch(
                ctx, token, 7, run["commit_sha"], tag, hashlib.sha256(raw_bad).hexdigest()
            )
            is None
        )

    # Mismatched annotation digest on otherwise byte-matching payload is also rejected.
    mismatched_anno = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": "sha256:" + "1" * 64,
                "size": 128,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": "sha256:" + "2" * 64,
                    "size": 1024,
                }
            ],
            "annotations": {
                "org.opencontainers.image.ref.name": tag,
                "org.opencontainers.image.revision": run["commit_sha"],
                "org.opencontainers.image.digest": "sha256:" + "0" * 64,
            },
        }
    ).encode()
    current_payload["bytes"] = mismatched_anno
    assert (
        manifests.fetch(
            ctx, token, 7, run["commit_sha"], tag, hashlib.sha256(mismatched_anno).hexdigest()
        )
        is None
    )

    # Exact byte match succeeds with consistent sha256 and stored bytes verify cleanly.
    current_payload["bytes"] = valid_raw
    stored = manifests.fetch(ctx, token, 7, run["commit_sha"], tag, valid_digest)
    assert stored is not None and stored.sha256 == valid_digest
    assert manifests.verify_stored(ctx, stored, run["commit_sha"], tag, valid_digest) is True

    # Switched Jenkins controller URL rejects OCI manifest retrieval (F20).
    with app.state.sessions.begin() as db:
        ws = db.get(Workspace, app.state.bootstrap_workspace_id)
        orig_url = ws.jenkins_settings_json["url"]
        ws.jenkins_settings_json = {**ws.jenkins_settings_json, "url": "http://127.0.0.1:29999"}
    with pytest.raises(ServiceError) as exc_info:
        manifests.fetch(ctx, token, 7, run["commit_sha"], tag, valid_digest)
    assert exc_info.value.status == 503
    with app.state.sessions.begin() as db:
        ws = db.get(Workspace, app.state.bootstrap_workspace_id)
        ws.jenkins_settings_json = {**ws.jenkins_settings_json, "url": orig_url}


def test_ac52_immutable_automation_webhook_idempotency_and_dispatch_drift(api, delivery):
    app, request, run, _, _, _ = api
    root, body, post, _, target = delivery
    pid = run["project_id"]

    # 1. Operator cannot modify webhook_blueprint_id or webhook_branch_filter (admin-only).
    proj = request("GET", root).json()
    with app.state.sessions.begin() as db:
        membership = db.scalars(
            select(WorkspaceMembership).where(WorkspaceMembership.role == "admin")
        ).one()
        mid = membership.id
        membership.role = "operator"
    request(
        "PATCH",
        root,
        403,
        json={"version_no": proj["version_no"], "webhook_branch_filter": "evil"},
    )
    request(
        "PATCH",
        root,
        403,
        json={"version_no": proj["version_no"], "webhook_blueprint_id": run["blueprint_id"]},
    )
    with app.state.sessions.begin() as db:
        db.get(WorkspaceMembership, mid).role = "admin"

    # 2. Webhook idempotency checks canonical payload digest (U05).
    hook_secret = "idem-secret-v14a"
    hook_cred = request(
        "POST",
        "/credentials",
        201,
        json={"name": "hook-idem", "kind": "webhook", "secret": hook_secret},
    ).json()["id"]
    request(
        "PATCH",
        root,
        200,
        json={
            "version_no": proj["version_no"],
            "webhook_credential_id": hook_cred,
            "webhook_branch_filter": run["branch"],
            "webhook_blueprint_id": run["blueprint_id"],
        },
    )
    ts_ms = str(int(time.time() * 1000))

    def sign(body_bytes):
        return base64.b64encode(
            hmac.new(
                hook_secret.encode(),
                f"{ts_ms}\n{hook_secret}".encode(),
                hashlib.sha256,
            ).digest()
        ).decode()

    p1 = json.dumps({"ref": f"refs/heads/{run['branch']}", "after": run["commit_sha"]}).encode()
    p2 = json.dumps({"ref": f"refs/heads/{run['branch']}", "after": "2" * 40}).encode()
    p_meta = json.dumps(
        {"ref": f"refs/heads/{run['branch']}", "after": run["commit_sha"], "extra": "tampered"}
    ).encode()
    p_other_branch = json.dumps(
        {"ref": "refs/heads/other-branch", "after": run["commit_sha"]}
    ).encode()
    deliv = f"gitee-idem-{uuid4()}"
    r1 = request(
        "POST",
        f"/webhooks/gitee/{pid}",
        202,
        content=p1,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": sign(p1),
            "X-Gitee-Delivery": deliv,
        },
    ).json()
    # Exact replay -> 202 + replayed=True.
    r1_replay = request(
        "POST",
        f"/webhooks/gitee/{pid}",
        202,
        content=p1,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": sign(p1),
            "X-Gitee-Delivery": deliv,
        },
    ).json()
    assert r1_replay["run_id"] == r1["run_id"] and r1_replay["replayed"] is True
    # Mutated commit_sha, extra metadata, or different branch under same delivery_id -> 409 CONFLICT (F17)!
    for mutated in (p2, p_meta, p_other_branch):
        request(
            "POST",
            f"/webhooks/gitee/{pid}",
            409,
            content=mutated,
            headers={
                "X-Gitee-Event": "Push Hook",
                "X-Gitee-Timestamp": ts_ms,
                "X-Gitee-Token": sign(mutated),
                "X-Gitee-Delivery": deliv,
            },
        )
    # Forged Gitee push claiming a non-existent commit SHA with a fresh delivery ID -> 422 (F18)!
    request(
        "POST",
        f"/webhooks/gitee/{pid}",
        422,
        content=p2,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": sign(p2),
            "X-Gitee-Delivery": f"gitee-forged-{uuid4()}",
        },
    )

    # 3. Release approval rejects drifted environment config (U02).
    prod = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "Production", "require_manual_approval": True},
    ).json()
    rel = post(root + "/releases", body | {"environment_id": prod["id"]}, status=202)
    assert rel["status"] == "PENDING_APPROVAL"
    prod_latest = next(
        e
        for e in request("GET", root + "/environments").json()["items"]
        if e["id"] == prod["id"]
    )
    request(
        "PATCH",
        f"/environments/{prod['id']}",
        200,
        json={"version_no": prod_latest["version_no"], "container_port": 9090},
    )
    drift_approve = post(
        f"/releases/{rel['id']}/approve", {"version_no": rel["version_no"]}, status=409
    )
    assert drift_approve["error"]["code"] == "AUTHORIZATION_DRIFT"

    # 4. Dispatch reconciler rechecks snapshot before provider.start() and fails cleanly on drift (U02).
    dev_env_id = body["environment_id"]
    rel2 = post(root + "/releases", body, status=202)
    assert rel2["status"] == "DEPLOYING"
    with app.state.sessions.begin() as db:
        env_row = db.get(DeploymentEnvironment, dev_env_id)
        assert env_row is not None
        env_row.health_path = "/tampered-health"
    start_spy = Mock(wraps=target.start)
    target.start = start_spy
    reconcile_releases(app.state, _ctx(app))
    start_spy.assert_not_called()
    settled = request("GET", f"/releases/{rel2['id']}").json()
    assert settled["status"] == "FAILED"
    assert (settled["health_check_json"] or {}).get("recovery") == "AUTHORIZATION_DRIFT"
    # Mutex released cleanly.
    env_after = request("GET", root + "/environments").json()["items"]
    dev_after = next(item for item in env_after if item["id"] == dev_env_id)
    assert dev_after["locked_by_release_id"] is None

    # 5. Auto-deploy skips if project's approved automation policy drifted after webhook trigger (U01).
    from app.domains.pipelines.reconciler import _maybe_auto_deploy

    repo_env = request(
        "POST",
        root + "/environments",
        201,
        json={
            "name": "auto-staging",
            "require_manual_approval": False,
            "deploy_mode": "REPO_COMPOSE",
            "entry_service": "app",
        },
    ).json()
    proj_now = request("GET", root).json()
    proj_auto = request(
        "PATCH",
        root,
        200,
        json={
            "version_no": proj_now["version_no"],
            "auto_deploy_environment_id": repo_env["id"],
        },
    ).json()
    p3 = json.dumps({"ref": f"refs/heads/{run['branch']}", "after": run["commit_sha"]}).encode()
    # F18: Reusing the same Gitee timestamp under a distinct delivery ID returns 409 Conflict!
    request(
        "POST",
        f"/webhooks/gitee/{pid}",
        409,
        content=p3,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": sign(p3),
            "X-Gitee-Delivery": f"gitee-ts-replay-{uuid4()}",
        },
    )
    # F17: Replaying an accepted delivery ID with X-Gitee-Ping: true and altered payload returns 409!
    request(
        "POST",
        f"/webhooks/gitee/{pid}",
        409,
        content=b"{}",
        headers={
            "X-Gitee-Ping": "true",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": sign(b"{}"),
            "X-Gitee-Delivery": deliv,
        },
    )
    ts_ms_2 = str(int(ts_ms) + 1)
    sig_2 = base64.b64encode(
        hmac.new(
            hook_secret.encode(),
            f"{ts_ms_2}\n{hook_secret}".encode(),
            hashlib.sha256,
        ).digest()
    ).decode()
    r3 = request(
        "POST",
        f"/webhooks/gitee/{pid}",
        202,
        content=p3,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms_2,
            "X-Gitee-Token": sig_2,
            "X-Gitee-Delivery": f"gitee-auto-{uuid4()}",
        },
    ).json()
    with app.state.sessions.begin() as db:
        wh_run = db.get(PipelineRun, r3["run_id"])
        assert wh_run is not None and wh_run.automation_policy_sha256 is not None
        wh_run.status = "SUCCEEDED"
        db.add(
            QualityGateDecision(
                workspace_id=wh_run.workspace_id,
                pipeline_run_id=wh_run.id,
                policy_id=wh_run.policy_id,
                eval_run_id=None,
                verdict="SKIPPED",
                comparability="NO_BASELINE",
                rule_results_json=[],
            )
        )
    # Drift webhook_branch_filter after trigger -> auto-deploy must NOT create a Release!
    request(
        "PATCH",
        root,
        200,
        json={"version_no": proj_auto["version_no"], "webhook_branch_filter": "release-only"},
    )
    before_count = request("GET", root + "/releases").json()["total"]
    _maybe_auto_deploy(app.state, _ctx(app), r3["run_id"])
    assert request("GET", root + "/releases").json()["total"] == before_count


def test_ac53_report_too_large_terminal_error_and_controller_identity_binding(api):
    app, request, original, version, _, jenkins = api
    root = f"/projects/{original['project_id']}"
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"version_no": original["version_no"]},
    )
    request(
        "PUT",
        root + "/quality-gate-policy",
        json=dict(
            expected_revision=1,
            enabled=True,
            block_warning=False,
            rules=[phase2.RULE],
        ),
    )
    stages = [
        dict(key="checkout", enabled=True, parameters={}),
        dict(key="eval", enabled=True, parameters={"dataset_version_id": version["id"]}),
    ]
    bp = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json=dict(existing_jenkinsfile_mode="GENERATED", expected_revision=1, stages=stages),
    ).json()
    run = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": str(uuid4())},
        json={"blueprint_id": bp["id"]},
    ).json()

    # 1. Oversized report raises ReportTooLarge out of JenkinsAdapter._client -> deterministic ERROR (not retry loop).
    def handle_oversized(req):
        path = req.url.path
        if path.endswith("/artifact/eval_report.json"):
            return httpx.Response(200, content=b"x" * (32 * 1024**2 + 16))
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200, json=dict(building=False, result="SUCCESS", actions=jenkins.actions)
            )
        if path.endswith("wfapi/describe"):
            return httpx.Response(
                200, json=dict(stages=[dict(name="eval", status="SUCCESS")])
            )
        return jenkins.handle(req)

    app.state.ci.transport = httpx.MockTransport(handle_oversized)
    for _ in range(5):
        reconcile_once(app)

    run_state = request("GET", f"/runs/{run['id']}").json()["run"]
    assert run_state["status"] == "GATE_BLOCKED"
    decision = request("GET", f"/runs/{run['id']}/gate-decision").json()["decision"]
    assert decision["verdict"] == "ERROR"
    evals = request("GET", f"/eval-runs?pipeline_run_id={run['id']}").json()["items"]
    assert evals[0]["failure_reason"] == "REPORT_TOO_LARGE"
    assert evals[0]["integrity_status"] == "FAILED"

    # 2. Controller identity persisted on PipelineRun prevents observing a switched Jenkins controller (U06).
    with app.state.sessions() as db:
        row = db.get(PipelineRun, run["id"])
        ws = db.get(Workspace, app.state.bootstrap_workspace_id)
        assert row is not None and ws is not None
        expected_ctrl = controller_identity(ws.jenkins_settings_json["url"])
        assert row.controller_identity_sha256 == expected_ctrl
        token = row.client_run_token
        bnum = row.external_build_number

    # Direct ReportTooLarge propagation check on adapter.
    adapter = JenkinsAdapter(
        app.state.sessions, app.state.secrets, httpx.MockTransport(handle_oversized)
    )
    with pytest.raises(ReportTooLarge):
        adapter.report(
            _ctx(app),
            ExecutionRef("job", token, None, bnum, controller_identity_sha256=expected_ctrl),
            "eval_report.json",
        )

    # Controller URL normalization preserves case-sensitive path while normalizing host/scheme (F19).
    assert controller_identity("HTTPS://Jenkins.Example.com:443/CI/") == controller_identity(
        "https://jenkins.example.com/CI"
    )
    assert controller_identity("https://jenkins.example.com/CI") != controller_identity(
        "https://jenkins.example.com/ci"
    )

    # Missing/malformed controller identity fails closed (F19).
    with app.state.sessions.begin() as db:
        db.get(PipelineRun, run["id"]).controller_identity_sha256 = None
    with pytest.raises(CIUnavailable, match="controller identity"):
        adapter.observe(_ctx(app), ExecutionRef("job", token, None, bnum))

    # Switch workspace Jenkins URL -> observe() MUST fail closed with CIUnavailable!
    with app.state.sessions.begin() as db:
        db.get(PipelineRun, run["id"]).controller_identity_sha256 = expected_ctrl
        ws = db.get(Workspace, app.state.bootstrap_workspace_id)
        assert ws is not None
        ws.jenkins_settings_json = {**ws.jenkins_settings_json, "url": "http://127.0.0.1:28080"}
    with pytest.raises(CIUnavailable, match="controller endpoint changed"):
        adapter.observe(
            _ctx(app),
            ExecutionRef("job", token, None, bnum, controller_identity_sha256=expected_ctrl),
        )


def test_v14a_audit_hardening_regressions_f01_to_f24(api, delivery):
    """Targeted regression tests for independent gpt-6.3-astra audit findings V14A-F01..F24."""
    from app.core.redaction import StreamingRedactor
    from app.domains.diagnostics.evidence import collect_records
    from app.domains.evaluations.runs import import_report, serialize_eval_run
    from app.domains.quality_gates.policy import evaluate_run_gate as evaluate_gate
    from app.domains.pipelines.runs import Runs
    from app.models import AuditEntry, QualityGatePolicy, Release, User
    from app.adapters.protocols import EvalBinding

    app, request, run, version, _, _ = api
    root, body, post, sweep, target = delivery
    pid = run["project_id"]
    ctx = _ctx(app)

    # F04 + N02: integrity_reasons_json, prompt_version, evaluator_type, AND metric keys must NEVER expose unredacted secrets.
    canary = "sk-audit-REDACTION-canary-987654"
    err_report = phase2.demo_report(Path(app.state.artifacts.root), "healthy", run["id"], version["id"])
    err_report["run"]["status"] = "ERROR"
    err_report["run"]["eval_config_hash"] = "9" * 64
    err_report["run"]["evaluator_type"] = f"eval-{canary}"
    err_report["run"]["prompt_version"] = f"prompt-{canary}"
    err_report["run"]["failure_reason"] = f"worker crashed near {canary}"
    err_report["run"]["metrics_json"][f"secret_{canary}"] = "0.500000"
    with app.state.sessions.begin() as db:
        redactor = StreamingRedactor([canary])
        raw_err = json.dumps(err_report).encode("utf-8")
        err_row = import_report(
            db,
            ctx,
            raw_err,
            EvalBinding(run["id"], version["id"], 1),
            redactor,
            scheduled=False,
        )
        # Re-importing the exact same redacted report must deduplicate cleanly instead of 409 conflict!
        err_row_dup = import_report(
            db,
            ctx,
            raw_err,
            EvalBinding(run["id"], version["id"], 1),
            redactor,
            scheduled=False,
        )
        assert err_row_dup.id == err_row.id
        view = serialize_eval_run(err_row, None).model_dump(mode="json")
        assert canary not in json.dumps(view)
        assert view["integrity_reasons_json"] == ["REPORT_STATUS_NOT_COMPLETED"]

    # F21: Manual ERROR import must NOT contaminate default diagnostics when a decision-bound eval exists.
    with app.state.sessions() as db:
        p_row = db.get(PipelineRun, run["id"])
        ev = collect_records(db, ctx, p_row, None, StreamingRedactor([]))
        assert ev.category != "EVALUATOR_OR_MODEL_ERROR"

    # F05: Historical empty-policy PASS cannot authorize delivery.
    with app.state.sessions.begin() as db:
        pol = db.get(QualityGatePolicy, run["policy_id"])
        orig_rules = list(pol.rules_json)
        pol.enabled = True
        pol.rules_json = []
    blocked_empty = post(root + "/releases", body, status=409)
    assert blocked_empty["error"]["code"] == "GATE_BLOCKED"
    with app.state.sessions.begin() as db:
        db.get(QualityGatePolicy, run["policy_id"]).rules_json = orig_rules

    # F06: Migrated LEGACY/UNVERIFIED baseline fails closed in GateEngine instead of producing DIRECT PASS.
    with app.state.sessions.begin() as db:
        legacy_base = EvalRun(
            id=str(uuid4()),
            workspace_id=ctx.workspace_id,
            project_id=pid,
            pipeline_run_id=run["id"],
            dataset_version_id=version["id"],
            commit_sha=run["commit_sha"],
            evaluator_type="legacy-demo",
            evaluator_version="1",
            eval_config_hash="e" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"CriticalCasePassRate": "0.500000"},
            status="COMPLETED",
            origin="LEGACY",
            trust_level="UNVERIFIED",
            integrity_status="UNKNOWN",
            report_sha256="f" * 64,
        )
        db.add(legacy_base)
        db.flush()
        p_row = db.get(PipelineRun, run["id"])
        p_row.baseline_eval_run_id = legacy_base.id
        target_eval = db.scalars(
            select(EvalRun).where(
                EvalRun.pipeline_run_id == run["id"], EvalRun.status == "COMPLETED", EvalRun.id != legacy_base.id
            )
        ).first()
        delta_policy = QualityGatePolicy(
            workspace_id=ctx.workspace_id,
            project_id=pid,
            revision=99,
            enabled=True,
            block_warning=False,
            rules_json=[dict(phase2.RULE, source="BASELINE_DELTA", threshold="0")],
        )
        db.add(delta_policy)
        db.flush()
        dec, delivery_status = evaluate_gate(db, ctx, p_row, delta_policy, False, target_eval)
        assert dec.verdict == "ERROR" and dec.error_classification == "INCOMPATIBLE_BASELINE"
        assert dec.comparability == "INCOMPATIBLE"
        assert dec.rule_results_json[0]["reason"].startswith("BASELINE_INELIGIBLE:")
        assert delivery_status == "GATE_BLOCKED"
        p_row.baseline_eval_run_id = None
        dec_no_base, delivery_no_base = evaluate_gate(db, ctx, p_row, delta_policy, False, target_eval)
        assert dec_no_base.verdict == "ERROR" and dec_no_base.comparability == "NO_BASELINE"
        assert dec_no_base.rule_results_json[0]["reason"] == "INCOMPATIBLE_BASELINE"
        assert delivery_no_base == "GATE_BLOCKED"

    # F07: UNKNOWN integrity scheduled run cannot produce cache HIT.
    with app.state.sessions.begin() as db:
        unk = EvalRun(
            id=str(uuid4()),
            workspace_id=ctx.workspace_id,
            project_id=pid,
            pipeline_run_id=run["id"],
            dataset_version_id=version["id"],
            commit_sha=run["commit_sha"],
            evaluator_type="demo",
            evaluator_version="1",
            eval_config_hash="a" * 64,
            trial_index=1,
            total_trials=1,
            metrics_json={"CriticalCasePassRate": "1.000000"},
            status="COMPLETED",
            origin="REPOSITORY_RUNNER",
            trust_level="SELF_REPORTED",
            integrity_status="UNKNOWN",
            cache_key_sha256="9" * 64,
            verified_evidence_sha256="8" * 64,
            report_sha256="7" * 64,
        )
        db.add(unk)
        db.flush()
        stage_cfg = {
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": version["id"],
                        "allow_cache": True,
                        "total_trials": 1,
                    },
                },
            ]
        }
        plan = plan_evaluation(db, ctx, pid, run["commit_sha"], stage_cfg, [])
        assert plan["cache_decision"] != "HIT"

    # F08: Promoting STANDARD -> PROTECTED defaults allow_skipped_gate to False unless explicitly set.
    std_env = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "promo-test", "require_manual_approval": False},
    ).json()
    assert std_env["protection_level"] == "STANDARD" and std_env["allow_skipped_gate"] is True
    promoted = request(
        "PATCH",
        f"/environments/{std_env['id']}",
        200,
        json={"version_no": std_env["version_no"], "protection_level": "PROTECTED"},
    ).json()
    assert promoted["protection_level"] == "PROTECTED" and promoted["allow_skipped_gate"] is False

    # F11: Credential rotation validates env_bundle JSON mapping strictly.
    env_cred = request(
        "POST",
        "/credentials",
        201,
        json={"name": "env-b", "kind": "env_bundle", "secret": json.dumps({"FOO": "bar"})},
    ).json()
    request(
        "PUT",
        f"/credentials/{env_cred['id']}",
        422,
        json={"secret": '["not", "a", "dict"]'},
    )

    # F10 + F12 + F24: Pre-dispatch failure audits release.failed AND does NOT block rollback of deployed release!
    first = post(root + "/releases", body)
    sweep(2)
    second = post(root + "/releases", body | {"image_digest": target.digests[1]})
    sweep(2)
    # Create third release, then remove its artifact from disk -> pre-dispatch F01 rejects without calling provider!
    third = post(root + "/releases", body)
    art_path = Path(app.state.artifacts.root) / ctx.workspace_id / body["image_digest"]
    backup_bytes = art_path.read_bytes()
    art_path.unlink()
    try:
        reconcile_releases(app.state, ctx)
    finally:
        art_path.write_bytes(backup_bytes)
    third_state = request("GET", f"/releases/{third['id']}").json()
    assert third_state["status"] == "FAILED"
    assert third_state["health_check_json"]["recovery"] == "IMAGE_UNVERIFIED"
    # F24: AuditEntry written for pre-dispatch release failure!
    with app.state.sessions() as db:
        audit_row = db.scalar(
            select(AuditEntry).where(
                AuditEntry.workspace_id == ctx.workspace_id,
                AuditEntry.operation == "release.failed",
                AuditEntry.resource_id == third["id"],
            )
        )
        assert audit_row is not None and audit_row.details_json["reason"] == "IMAGE_UNVERIFIED"
    # F12: Actual deployed release (`second`) can STILL be rolled back cleanly!
    rb = post(f"/releases/{second['id']}/rollback", {}, status=202)
    assert rb["is_rollback"] and rb["rollback_target_release_id"] == first["id"]
    sweep(2)
    assert request("GET", f"/releases/{rb['id']}").json()["status"] == "HEALTHY"

    # F02: Cross-mode rollback (REPO_COMPOSE -> MANAGED_IMAGE) is rejected with 409 INCOMPATIBLE_ROLLBACK!
    with app.state.sessions.begin() as db:
        rel_first = db.get(Release, first["id"])
        rel_first.deploy_mode = "REPO_COMPOSE"
    rb_bad_mode = post(f"/releases/{rb['id']}/rollback", {}, status=409)
    assert rb_bad_mode["error"]["code"] == "INCOMPATIBLE_ROLLBACK"

    # F09: Legacy pending release with NULL snapshots fails closed on approval!
    prod = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "Production", "require_manual_approval": True},
    ).json()
    pending = post(root + "/releases", body | {"environment_id": prod["id"]}, status=202)
    with app.state.sessions.begin() as db:
        p_rel = db.get(Release, pending["id"])
        p_rel.environment_config_sha256 = None
        p_rel.authorization_snapshot_sha256 = None
        db.flush()
        pending_ver = p_rel.version_no
    null_snap = post(
        f"/releases/{pending['id']}/approve", {"version_no": pending_ver}, status=409
    )
    assert null_snap["error"]["code"] == "AUTHORIZATION_DRIFT"

    # F10: Rotating env_bundle changes environment_config_digest and invalidates pending approval!
    pending2 = post(root + "/releases", body | {"environment_id": prod["id"]}, status=202)
    prod_row = next(
        e for e in request("GET", root + "/environments").json()["items"] if e["id"] == prod["id"]
    )
    patched_env = request(
        "PATCH",
        f"/environments/{prod['id']}",
        200,
        json={"version_no": prod_row["version_no"], "env_vars": {"API_KEY": "v1"}},
    ).json()
    pending3 = post(root + "/releases", body | {"environment_id": prod["id"]}, status=202)
    prod_row2 = next(
        e for e in request("GET", root + "/environments").json()["items"] if e["id"] == prod["id"]
    )
    request(
        "PATCH",
        f"/environments/{prod['id']}",
        200,
        json={"version_no": prod_row2["version_no"], "env_vars": {"API_KEY": "v2"}},
    )
    rot_drift = post(
        f"/releases/{pending3['id']}/approve", {"version_no": pending3["version_no"]}, status=409
    )
    assert rot_drift["error"]["code"] == "AUTHORIZATION_DRIFT"
    _ = (pending2, patched_env)

    # F15: Runs.trigger must NOT hold an open DB transaction during external Git inspection!
    tx_states: list[bool] = []
    orig_branch_head = app.state.git.branch_head
    with app.state.sessions() as db:
        runs_svc = Runs(db, app.state.git)

        def spy_branch_head(c, repo, branch):
            tx_states.append(db.in_transaction())
            return orig_branch_head(c, repo, branch)

        app.state.git.branch_head = spy_branch_head
        try:
            from app.schemas.runs import TriggerRun

            runs_svc.trigger(
                ctx,
                pid,
                TriggerRun(blueprint_id=run["blueprint_id"], branch=run["branch"]),
                f"f15-check-{uuid4()}",
            )
        finally:
            app.state.git.branch_head = orig_branch_head
    assert tx_states == [False]

    # F16: Webhook machine principal with 'viewer' membership is rejected (403), never hardcoded operator!
    hook_secret = "viewer-check-secret"
    hook_cred = request(
        "POST",
        "/credentials",
        201,
        json={"name": "hook-viewer-test", "kind": "webhook", "secret": hook_secret},
    ).json()["id"]
    proj_cur = request("GET", root).json()
    request(
        "PATCH",
        root,
        200,
        json={
            "version_no": proj_cur["version_no"],
            "webhook_credential_id": hook_cred,
            "webhook_branch_filter": run["branch"],
        },
    )
    with app.state.sessions.begin() as db:
        reconciler_uid = db.scalar(
            select(User.id).where(
                User.workspace_id == ctx.workspace_id,
                User.subject == "system-reconciler",
            )
        )
        m = db.scalar(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == ctx.workspace_id,
                WorkspaceMembership.user_id == reconciler_uid,
            )
        )
        orig_role = m.role
        m.role = "viewer"
    try:
        gh_body = json.dumps({"ref": f"refs/heads/{run['branch']}", "after": run["commit_sha"]}).encode()
        gh_sig = "sha256=" + hmac.new(hook_secret.encode(), gh_body, hashlib.sha256).hexdigest()
        request(
            "POST",
            f"/webhooks/github/{pid}",
            403,
            content=gh_body,
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": f"viewer-denied-{uuid4()}",
                "X-Hub-Signature-256": gh_sig,
            },
        )
    finally:
        with app.state.sessions.begin() as db:
            m = db.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.workspace_id == ctx.workspace_id,
                    WorkspaceMembership.user_id == reconciler_uid,
                )
            )
            m.role = orig_role

    # F03: Retargeting Project.auto_deploy_environment_id from env A to env B blocks approval of A!
    from app.domains.deployments.releases import resolve_effective_automation_policy
    from app.models import Project as ProjectModel

    env_a = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "auto-env-a", "require_manual_approval": True},
    ).json()
    env_b = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "auto-env-b", "require_manual_approval": True},
    ).json()
    proj_cur2 = request("GET", root).json()
    proj_a = request(
        "PATCH",
        root,
        200,
        json={
            "version_no": proj_cur2["version_no"],
            "webhook_blueprint_id": run["blueprint_id"],
            "auto_deploy_environment_id": env_a["id"],
        },
    ).json()
    with app.state.sessions() as db:
        p_obj = db.get(ProjectModel, pid)
        e_a = db.get(DeploymentEnvironment, env_a["id"])
        e_b = db.get(DeploymentEnvironment, env_b["id"])
        dig_a, _, _ = resolve_effective_automation_policy(db, ctx, p_obj, env=e_a)
        dig_b, _, _ = resolve_effective_automation_policy(db, ctx, p_obj, env=e_b)
        assert dig_a is not None and dig_b is None
    # Retarget project from A -> B -> resolve(env=e_a) MUST return None!
    request(
        "PATCH",
        root,
        200,
        json={
            "version_no": proj_a["version_no"],
            "auto_deploy_environment_id": env_b["id"],
        },
    )
    with app.state.sessions() as db:
        p_obj = db.get(ProjectModel, pid)
        e_a = db.get(DeploymentEnvironment, env_a["id"])
        dig_after, _, _ = resolve_effective_automation_policy(db, ctx, p_obj, env=e_a)
        assert dig_after is None

    # F10: Active deployment lock fences automation field updates on Project (409 ENVIRONMENT_LOCKED).
    locked_rel = post(root + "/releases", body, status=202)
    assert locked_rel["status"] == "DEPLOYING"
    proj_locked = request("GET", root).json()
    fence_resp = request(
        "PATCH",
        root,
        409,
        json={"version_no": proj_locked["version_no"], "auto_deploy_environment_id": None},
    ).json()
    assert fence_resp["error"]["code"] == "ENVIRONMENT_LOCKED"
    sweep(2)

    # N05: Release create idempotency replay succeeds even if external Git/artifacts are unreachable.
    replay_key = f"n05-replay-{uuid4()}"
    rel_orig = post(root + "/releases", body, status=202, key=replay_key)
    sweep(2)
    orig_git = app.state.git
    app.state.git = None
    try:
        rel_replayed = post(root + "/releases", body, status=202, key=replay_key)
        assert rel_replayed["id"] == rel_orig["id"]
    finally:
        app.state.git = orig_git

    # N04: CREATED -> SYNC_ERROR is a valid transition on exhausted transient inspection failures.
    from app.domains.pipelines.state_machine import transition as pipeline_transition

    dummy_run = SimpleNamespace(status="CREATED")
    pipeline_transition(dummy_run, "SYNC_ERROR")
    assert dummy_run.status == "SYNC_ERROR"

    # F19/F20: Admin-authorized audited HTTP recovery resolves legacy controller-unbound DEPLOYING & VERIFYING_HEALTH releases.
    for target_status in ("DEPLOYING", "VERIFYING_HEALTH"):
        legacy_rel = post(root + "/releases", body, status=202)
        with app.state.sessions.begin() as db:
            l_row = db.get(Release, legacy_rel["id"])
            l_row.controller_identity_sha256 = None
            l_row.status = target_status
            db.flush()
            l_ver = l_row.version_no
        # Requires confirm_quiescent=True (422 otherwise).
        post(
            f"/releases/{legacy_rel['id']}/recover",
            {"version_no": l_ver, "reason": "Confirmed quiescent", "confirm_quiescent": False},
            status=422,
        )
        recovered = post(
            f"/releases/{legacy_rel['id']}/recover",
            {
                "version_no": l_ver,
                "reason": f"Verified quiescent ({target_status})",
                "confirm_quiescent": True,
            },
            status=202,
        )
        assert recovered["status"] == "FAILED"
        assert recovered["health_check_json"]["recovery"] == "ADMIN_RECOVERED_LEGACY_CONTROLLER"
        with app.state.sessions() as db:
            rec_audit = db.scalar(
                select(AuditEntry).where(
                    AuditEntry.workspace_id == ctx.workspace_id,
                    AuditEntry.operation == "release.admin_recovered",
                    AuditEntry.resource_id == legacy_rel["id"],
                )
            )
            assert rec_audit is not None and rec_audit.details_json["confirm_quiescent"] is True
