from contextlib import ExitStack
import json
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.reconciliation import reconcile_once
from app.main import create_app
from test_projects_and_blueprints import (
    create_project,
    git,
    initialize,
    record_tree,
    stage,
)

API = "/api/v1"


class MockJenkins:
    def __init__(self):
        self.dispatch_calls = 0
        self.lookups = 0
        self.report_requests = 0
        self.log_offsets = []
        self.timeout = False
        self.running = False
        self.log = b""
        self.report = None
        self.actions = []

    def handle(self, request):
        path = request.url.path
        if (
            path == "/crumbIssuer/api/json"
            or path.endswith("/config.xml")
            or path == "/computer/trusted-cd-1/api/json"
            or path.endswith("/artifact/marker.txt")
        ):
            if request.method == "POST":
                return httpx.Response(200)
            return httpx.Response(404)
        if path == "/credentials/store/system/domain/_/createCredentials":
            assert request.method == "POST"
            return httpx.Response(200)
        if path == "/createItem":
            assert request.method == "POST"
            return httpx.Response(200)
        if path.endswith("/buildWithParameters"):
            assert request.method == "POST"
            self.dispatch_calls += 1
            params = parse_qs(request.content.decode())
            self.actions = [
                {
                    "parameters": [
                        {
                            "name": "CLIENT_RUN_TOKEN",
                            "value": params["CLIENT_RUN_TOKEN"][0],
                        }
                    ]
                }
            ]
            if self.timeout:
                raise httpx.ReadTimeout("Jenkins accepted the build", request=request)
            return httpx.Response(201, headers={"Location": "/queue/item/5/"})
        if path == "/queue/api/json":
            self.lookups += 1
            return httpx.Response(200, json={"items": []})
        if path == "/queue/item/5/api/json":
            return httpx.Response(
                200,
                json={
                    "actions": self.actions,
                    "executable": {"number": 7},
                },
            )
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200,
                json={
                    "actions": self.actions,
                    "building": self.running,
                    "result": "FAILURE",
                },
            )
        if (
            path.endswith("/api/json")
            and path.startswith("/job/")
            and path.count("/") == 4
        ):
            return httpx.Response(
                200,
                json={
                    "builds": [{"number": 7, "actions": self.actions}],
                },
            )
        if path.endswith("/wfapi/describe"):
            return httpx.Response(
                200,
                json={
                    "stages": [
                        {
                            "name": "checkout",
                            "status": "IN_PROGRESS" if self.running else "FAILED",
                        }
                    ]
                },
            )
        if path.endswith("/logText/progressiveText"):
            offset = int(request.url.params["start"])
            self.log_offsets.append(offset)
            return httpx.Response(
                200,
                content=self.log[offset:],
                headers={"X-Text-Size": str(len(self.log))},
            )
        if path.endswith("/testReport/api/json"):
            self.report_requests += 1
            if self.report is None:
                return httpx.Response(404)
            return httpx.Response(200, json=self.report)
        pytest.fail(f"Unexpected Jenkins request: {request.method} {path}")


@pytest.fixture
def pipeline(tmp_path):
    repo = tmp_path / "repository"
    initialize(repo)
    (repo / "pyproject.toml").write_text('[project]\nname = "test-api"\n')
    git(repo, "add", ".")
    record_tree(repo, "Initial repository")
    password = "local-pipeline-test-admin"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/test.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_password=SecretStr(password),
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
        local_git_roots=(repo.parent,),
    )
    app = create_app(settings)
    jenkins = MockJenkins()
    with ExitStack() as lifetime:
        client = lifetime.enter_context(TestClient(app))
        app.state.ci.transport = httpx.MockTransport(jenkins.handle)
        headers = {"X-Workspace-Id": app.state.bootstrap_workspace_id}
        login = client.post(
            API + "/auth/login",
            headers=headers,
            json={
                "subject": settings.bootstrap_admin_subject,
                "password": password,
            },
        )
        assert login.status_code == 200, login.text
        headers["Authorization"] = "Bearer " + login.json()["access_token"]
        response = client.put(
            API + "/settings/jenkins",
            headers=headers,
            json={
                "url": "http://127.0.0.1:18080",
            },
        )
        assert response.status_code == 200, response.text
        project = create_project(client, headers, repo.as_uri())
        project_url = f"{API}/projects/{project['id']}"
        blueprint = client.post(
            project_url + "/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": 0,
                "existing_jenkinsfile_mode": "GENERATED",
                "stages": [stage("checkout"), stage("unit_tests")],
            },
        )
        assert blueprint.status_code == 201, blueprint.text

        def trigger():
            response = client.post(
                project_url + "/runs",
                headers=headers | {"Idempotency-Key": "test-pipeline-run"},
                json={"blueprint_id": blueprint.json()["id"]},
            )
            assert response.status_code == 202, response.text
            return response.json()

        yield app, client, headers, jenkins, trigger, settings, lifetime.close


def get_run(client, headers, run_id):
    response = client.get(f"{API}/runs/{run_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["run"]


def test_duplicate_trigger_dispatches_once_and_omits_token(pipeline):
    app, client, headers, jenkins, trigger, _, _ = pipeline
    original = trigger()
    reconcile_once(app)
    assert trigger() == original
    reconcile_once(app)
    detail = get_run(client, headers, original["id"])
    assert "client_run_token" not in original
    assert "client_run_token" not in detail
    assert jenkins.dispatch_calls == 1


def test_read_timeout_recovers_by_token_without_redispatch(pipeline):
    app, client, headers, jenkins, trigger, _, _ = pipeline
    jenkins.timeout = True
    run_id = trigger()["id"]
    reconcile_once(app)
    assert get_run(client, headers, run_id)["status"] == "TRIGGERING"
    reconcile_once(app)
    recovered = get_run(client, headers, run_id)
    assert recovered["status"] == "QUEUED"
    assert recovered["external_build_number"] == 7
    assert jenkins.lookups == jenkins.dispatch_calls == 1


def test_missing_junit_settles_failed_on_first_terminal_observation(pipeline):
    app, client, headers, jenkins, trigger, _, _ = pipeline
    run_id = trigger()["id"]
    reconcile_once(app)
    assert get_run(client, headers, run_id)["status"] == "QUEUED"
    reconcile_once(app)
    assert get_run(client, headers, run_id)["status"] == "FAILED"
    assert jenkins.report_requests == 1
    assert (
        client.get(f"{API}/runs/{run_id}/tests", headers=headers).json()["summary"]
        is None
    )


def test_restart_resumes_redaction_and_sse_cursor_and_imports_junit(pipeline):
    app, client, headers, jenkins, trigger, settings, stop = pipeline
    secret = "mock-jenkins-secret-123456"
    response = client.post(
        API + "/credentials",
        headers=headers,
        json={
            "name": "test-jenkins",
            "kind": "jenkins",
            "secret": secret,
        },
    )
    assert response.status_code == 201, response.text
    jenkins.report = {"totalCount": 10, "failCount": 2, "skipCount": 1}
    jenkins.running = True
    jenkins.log = b"before " + secret[:12].encode()
    first_offset = len(jenkins.log)
    run_id = trigger()["id"]
    reconcile_once(app)
    reconcile_once(app)
    assert get_run(client, headers, run_id)["status"] == "RUNNING"
    assert jenkins.log_offsets == [0]
    journal_path = (
        settings.artifacts_dir
        / headers["X-Workspace-Id"]
        / "journals"
        / f"{run_id}.jsonl"
    )
    first_events = journal_path.read_text().splitlines()
    cursor = max(
        json.loads(line).get("data", {}).get("offset", 0) for line in first_events
    )
    assert cursor > 0
    assert secret[:12] not in journal_path.read_text()

    stop()
    jenkins.running = False
    jenkins.log += secret[12:].encode() + b" after\n"
    restarted = create_app(settings)
    with TestClient(restarted) as resumed:
        restarted.state.ci.transport = httpx.MockTransport(jenkins.handle)
        reconcile_once(restarted)
        assert get_run(resumed, headers, run_id)["status"] == "FAILED"
        assert jenkins.log_offsets == [0, first_offset, len(jenkins.log)]
        assert jenkins.dispatch_calls == 1
        stream = f"{API}/runs/{run_id}/logs/stream"
        full = resumed.get(stream, headers=headers)
        tail = resumed.get(
            stream + "?offset=0", headers=headers | {"Last-Event-ID": str(cursor)}
        )
        assert full.status_code == tail.status_code == 200
        frames = full.text.strip().split("\n\n")
        assert tail.text.strip().split("\n\n") == frames[cursor:]
        assert f"id: {cursor + 1}\n" in tail.text
        assert "event: done" in tail.text
        assert secret[:12] not in full.text and secret[12:] not in full.text
        assert "******** after" in tail.text
        summary = resumed.get(f"{API}/runs/{run_id}/tests", headers=headers).json()[
            "summary"
        ]
        assert summary == {
            "passed": 7,
            "failed": 2,
            "skipped": 1,
            "errors": 0,
            "duration_ms": None,
        }
