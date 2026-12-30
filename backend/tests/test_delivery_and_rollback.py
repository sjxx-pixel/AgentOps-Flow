import hashlib
from io import BytesIO
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.adapters.ci import UnknownOutcome
from app.adapters.deploy import SubprocessComposeRunner
from app.adapters.protocols import DeploymentSnapshot, ExecutionRef, LookupResult
from app.core.context import AccessContext, Principal
from app.core.security_guards import controller_identity
from app.reconciliation import reconcile_once
from app.models import Artifact, PipelineRun, QualityGateDecision, QualityGatePolicy, Workspace
import test_eval_and_quality_gates as phase2

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api


class Target:
    """Exercise real manifest/argv rendering against a simulated Compose volume store."""

    def __init__(self, root, monkeypatch):
        self.root = root
        self.executions = {}
        self.bad = set()
        self.lose_ack = False
        self._real_run = subprocess.run
        monkeypatch.setattr("app.adapters.deploy.compose.subprocess.run", self.compose)

    def compose(self, argv, **kwargs):
        if not argv or argv[0] != "docker-compose":
            return self._real_run(argv, **kwargs)
        cwd = kwargs["cwd"]
        shell = kwargs["shell"]
        check = kwargs["check"]
        timeout = kwargs["timeout"]
        assert not shell and check and timeout > 0
        assert argv[:2] == ["docker-compose", "-p"]
        assert argv[3:] == [
            "-f",
            "compose.json",
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "60",
            "app",
        ]
        manifest = json.loads(Path(cwd, argv[4]).read_text())
        app = manifest["services"]["app"]
        assert app["volumes"] == ["app_data:/var/lib/aof-data"]
        assert app["environment"]["DEMO_DATA_DIR"] == "/var/lib/aof-data"
        assert all(p in str(app["healthcheck"]["test"]) for p in ("health", "ready"))
        assert app["cpus"] and app["mem_limit"]
        volume = self.root / manifest["volumes"]["app_data"]["name"]
        volume.mkdir(exist_ok=True)
        marker = volume / "marker"
        if not marker.exists():
            marker.write_text(str(uuid4()))
        self.marker = marker
        self.image = app["image"]

    def start(self, ctx, spec, token):
        assert token not in self.executions
        SubprocessComposeRunner().deploy(spec)
        self.executions[token] = spec
        if self.lose_ack:
            self.lose_ack = False
            raise UnknownOutcome()
        return self.find(ctx, token).ref

    def find(self, ctx, token):
        return LookupResult("FOUND", ExecutionRef("target", token, None, 1))

    def observe(self, ctx, ref):
        healthy = self.executions[ref.client_run_token].image_digest not in self.bad
        return DeploymentSnapshot(
            "HEALTHY" if healthy else "DEGRADED",
            {"passed": healthy},
            {"passed": healthy},
        )


@pytest.fixture
def delivery(api, tmp_path, monkeypatch):
    app, request, run, version, _, _ = api
    report = phase2.demo_report(tmp_path, "healthy", run["id"], version["id"])
    evaluation = request("POST", "/eval-runs/import", 201, json=report).json()
    root = f"/projects/{run['project_id']}"
    env = request(
        "POST",
        root + "/environments",
        201,
        json={"name": "Dev", "require_manual_approval": False},
    ).json()
    with app.state.sessions.begin() as db:
        row = db.get(PipelineRun, run["id"])
        row.status = "SUCCEEDED"
        pol = db.get(QualityGatePolicy, row.policy_id)
        pol.enabled = True
        pol.rules_json = [phase2.RULE]
        db.add(
            QualityGateDecision(
                workspace_id=row.workspace_id,
                pipeline_run_id=row.id,
                policy_id=row.policy_id,
                eval_run_id=evaluation["id"],
                verdict="PASS",
                comparability="NO_BASELINE",
                rule_results_json=[],
            )
        )
        ctx = AccessContext(
            Principal("fixture", row.workspace_id),
            row.workspace_id,
            "admin",
            "fixture",
        )
        tag = "demo:" + row.commit_sha
        real_digests = []
        for idx, seed_char in enumerate(("a", "b")):
            raw = json.dumps(
                {
                    "schemaVersion": 2,
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "config": {
                        "mediaType": "application/vnd.oci.image.config.v1+json",
                        "digest": "sha256:" + seed_char * 64,
                        "size": 128 + idx,
                    },
                    "layers": [
                        {
                            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                            "digest": "sha256:" + (seed_char * 63 + str(idx)),
                            "size": 1024 + idx,
                        }
                    ],
                    "annotations": {
                        "org.opencontainers.image.ref.name": tag,
                        "org.opencontainers.image.revision": row.commit_sha,
                    },
                }
            ).encode("utf-8")
            digest = hashlib.sha256(raw).hexdigest()
            stored = app.state.artifacts.put(ctx, BytesIO(raw), digest)
            real_digests.append(digest)
            db.add(
                Artifact(
                    workspace_id=row.workspace_id,
                    project_id=row.project_id,
                    pipeline_run_id=row.id,
                    name=tag,
                    content_sha256=stored.sha256,
                    size_bytes=stored.size_bytes,
                    media_type="application/vnd.oci.image.manifest.v1+json",
                    storage_key=stored.storage_key,
                )
            )
    target = Target(tmp_path, monkeypatch)
    target.digests = tuple(real_digests)
    app.state.deployment_provider = target
    body = dict(
        environment_id=env["id"],
        pipeline_run_id=run["id"],
        image_tag="demo:" + run["commit_sha"],
        image_digest=real_digests[0],
    )

    def post(path, payload, status=202, key=None):
        return request(
            "POST",
            path,
            status,
            json=payload,
            headers={"Idempotency-Key": key or str(uuid4())},
        ).json()

    def sweep(n):
        for _ in range(n):
            reconcile_once(app)

    return root, body, post, sweep, target


def test_lineage_and_verified_pin(api, delivery):
    _, request, run, version, _, _ = api
    root, body, post, sweep, target = delivery
    assert (
        post(root + "/releases", body | {"image_digest": "c" * 64}, 409)["error"][
            "code"
        ]
        == "IMAGE_UNVERIFIED"
    )
    post(root + "/releases", body | {"image_tag": "demo;echo"}, 422)
    row = post(root + "/releases", body)
    target.lose_ack = True
    sweep(3)
    lineage = request("GET", "/releases/" + row["id"] + "/lineage").json()
    assert (
        lineage["release"]["status"] == "HEALTHY"
        and "client_run_token" not in lineage["release"]
    )
    assert (
        lineage["pipeline_run"]["commit_sha"] == row["commit_sha"] == run["commit_sha"]
    )
    assert lineage["environment"]["current_healthy_release_id"] == row["id"]
    assert lineage["gate_decision"]["eval_run_id"] == lineage["eval_run"]["id"]
    assert (
        lineage["dataset_version"]["id"]
        == lineage["eval_run"]["dataset_version_id"]
        == version["id"]
    )
    forward = request("GET", "/runs/" + run["id"] + "/lineage").json()
    assert forward["releases"] == [lineage["release"]]
    assert target.image == body["image_tag"] + "@sha256:" + body["image_digest"]
    assert len(target.executions) == 1


def test_production_approval_rechecks_gate(api, delivery):
    app, request, _, _, _, _ = api
    root, body, post, _, _ = delivery
    prod = post(
        root + "/environments",
        {"name": "Production", "require_manual_approval": False},
        201,
    )
    body = body | {"environment_id": prod["id"]}
    first, second = (post(root + "/releases", body) for _ in range(2))
    assert first["status"] == second["status"] == "PENDING_APPROVAL"
    approval = "/releases/" + first["id"] + "/approve"
    for verdict in ("FAIL", "ERROR", "PASS"):
        with app.state.sessions.begin() as db:
            db.scalars(select(QualityGateDecision)).one().verdict = verdict
        if verdict != "PASS":
            assert (
                post(approval, {"version_no": first["version_no"]}, 409)["error"][
                    "code"
                ]
                == "GATE_BLOCKED"
            )
            assert (
                post(root + "/releases", body, 409)["error"]["code"] == "GATE_BLOCKED"
            )
    assert post(approval, {"version_no": first["version_no"]})["approved_by"]
    assert post(root + "/releases", body, 409)["error"]["code"] == "ENVIRONMENT_LOCKED"
    assert (
        post(
            "/releases/" + second["id"] + "/approve",
            {"version_no": second["version_no"]},
            409,
        )["error"]["code"]
        == "ENVIRONMENT_LOCKED"
    )


def test_concurrent_commands_and_automatic_volume_preserving_rollback(
    api, delivery, pipeline
):
    _, request, _, _, _, _ = api
    root, body, post, sweep, target = delivery
    path = root + "/releases"
    first = post(path, body)
    sweep(2)
    marker = target.marker.read_text()
    bad = body | {"image_digest": target.digests[1]}
    target.bad.add(bad["image_digest"])
    barrier = Barrier(2)

    def compete(key):
        barrier.wait()
        # The response order is intentionally unspecified.
        _, client, headers, *_ = pipeline
        return client.post(
            "/api/v1" + path, json=bad, headers=headers | {"Idempotency-Key": key}
        )

    # Request helper checks status, so collect raw responses for the race.
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(compete, ("one", "two")))
    assert sorted(r.status_code for r in replies) == [202, 409]
    winner = next(r for r in replies if r.status_code == 202)
    second = winner.json()
    assert (
        next(r.json() for r in replies if r.status_code == 409)["error"]["code"]
        == "ENVIRONMENT_LOCKED"
    )
    assert post(path, bad, key=winner.request.headers["Idempotency-Key"]) == second
    assert (
        post("/releases/" + first["id"] + "/rollback", {}, 409)["error"]["code"]
        == "ENVIRONMENT_LOCKED"
    )
    sweep(2)
    original = "/releases/" + second["id"]
    assert request("GET", original).json()["status"] == "ROLLING_BACK"
    rollback = request("GET", path).json()["items"][0]
    assert (
        rollback["is_rollback"]
        and rollback["rollback_target_release_id"] == first["id"]
    )
    assert rollback["rollback_of_release_id"] == second["id"]
    sweep(2)
    assert request("GET", original).json()["status"] == "ROLLED_BACK"
    env = request("GET", root + "/environments").json()["items"][0]
    assert (
        env["current_healthy_release_id"] == rollback["id"]
        and env["locked_by_release_id"] is None
    )
    assert request("GET", "/releases/" + rollback["id"]).json()["status"] == "HEALTHY"
    assert target.image.endswith("@sha256:" + body["image_digest"])
    assert len(target.executions) == 3 and target.marker.read_text() == marker


def test_first_failure_settles_without_recovery(api, delivery):
    _, request, *_ = api
    root, body, post, sweep, target = delivery
    target.bad.add(body["image_digest"])
    row = post(root + "/releases", body)
    sweep(3)
    row = request("GET", "/releases/" + row["id"]).json()
    assert (
        row["status"] == "FAILED"
        and "NO_HEALTHY_TARGET" in row["health_check_json"]["recovery"]
    )
    env = request("GET", root + "/environments").json()["items"][0]
    assert (
        env["current_healthy_release_id"]
        is env["locked_by_release_id"]
        is env["locked_until"]
        is None
    )


def test_manual_rollback_races_with_release(pipeline, delivery):
    root, body, post, sweep, target = delivery
    path = root + "/releases"
    first = post(path, body)
    sweep(2)
    second = post(path, body | {"image_digest": target.digests[1]})
    sweep(2)
    _, client, headers, *_ = pipeline
    barrier = Barrier(2)

    def compete(command):
        url, payload = command
        barrier.wait()
        return client.post(
            "/api/v1" + url,
            headers=headers | {"Idempotency-Key": str(uuid4())},
            json=payload,
        )

    rollback = "/releases/" + second["id"] + "/rollback"
    with ThreadPoolExecutor(2) as pool:
        created, restored = pool.map(compete, [(path, body), (rollback, {})])
    assert sorted([created.status_code, restored.status_code]) == [202, 409]
    loser = created if created.status_code == 409 else restored
    assert loser.json()["error"]["code"] == "ENVIRONMENT_LOCKED"
    if restored.status_code == 202:
        assert restored.json()["rollback_target_release_id"] == first["id"]


def test_failed_recovery_records_both_outcomes(api, delivery):
    _, request, *_ = api
    root, body, post, sweep, target = delivery
    path = root + "/releases"
    post(path, body)
    sweep(2)
    target.bad.update(target.digests)
    subject = post(path, body | {"image_digest": target.digests[1]})
    sweep(4)
    rollback, failed, _ = request("GET", path).json()["items"]
    assert rollback["is_rollback"] and failed["id"] == subject["id"]
    assert failed["status"] == rollback["status"] == "FAILED"
    assert failed["health_check_json"]["rollback_release_id"] == rollback["id"]
    assert (
        request("GET", root + "/environments").json()["items"][0]["locked_until"]
        is None
    )


def test_archived_image_and_trusted_jenkins_job(api, delivery):
    import hashlib
    import httpx
    from xml.etree import ElementTree as ET
    from app.adapters.deploy import JenkinsComposeDeploymentAdapter

    app, request, run, _, _, jenkins = api
    root, body, post, sweep, _ = delivery
    raw = json.dumps(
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
                "org.opencontainers.image.ref.name": body["image_tag"],
                "org.opencontainers.image.revision": run["commit_sha"],
            },
        }
    ).encode()
    digest = hashlib.sha256(raw).hexdigest()
    with app.state.sessions.begin() as db:
        row = db.get(PipelineRun, run["id"])
        row.external_build_number = 7
        ws = db.get(Workspace, row.workspace_id)
        row.controller_identity_sha256 = controller_identity(
            (ws.jenkins_settings_json or {})["url"]
        )

    def respond(req):
        path = req.url.path
        if path.endswith("/7/artifact/aof-image-manifest.json"):
            return httpx.Response(200, content=raw)
        if path == "/createItem":
            xml = ET.fromstring(req.content)
            assert xml.findtext("assignedNode") == "trusted-cd"
            script = xml.findtext("definition/script")
            assert "skipDefaultCheckout()" in script and "label 'trusted-cd'" in script
            assert (
                "--wait-timeout" in script and "docker-compose -p aof-target-" in script
            )
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200, json={"actions": jenkins.actions, "result": "SUCCESS"}
            )
        if path.endswith("/wfapi/describe"):
            return httpx.Response(
                200, json={"stages": [{"name": "verify-health", "status": "SUCCESS"}]}
            )
        return jenkins.handle(req)

    transport = httpx.MockTransport(respond)
    app.state.ci.transport = transport
    app.state.deployment_provider = JenkinsComposeDeploymentAdapter(
        app.state.sessions, app.state.secrets, transport
    )
    row = post(root + "/releases", body | {"image_digest": digest})
    sweep(2)
    assert request("GET", "/releases/" + row["id"]).json()["status"] == "HEALTHY"
    assert jenkins.dispatch_calls == 1
