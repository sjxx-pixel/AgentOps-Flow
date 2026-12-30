"""Regression tests for upstream stage failure handling, Jenkins log cleanup, and toggleable AI evaluation."""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.core.context import AccessContext, Principal
from app.core.db import create_db_engine
from app.reconciliation import reconcile_once
from app.main import create_app
from app.models import Artifact, Base
from test_pipeline_runs_and_jenkins import API, MockJenkins
from test_projects_and_blueprints import create_project, git, initialize, record_tree, stage
from test_migration_0003_eval_cache_remediation import INI, seed_0001


class _RecordingJenkins(MockJenkins):
    def __init__(self) -> None:
        super().__init__()
        self.build_result = "SUCCESS"
        self.stages: list[dict] = []
        self.created_jobs: dict[str, str] = {}
        self.synced_credentials: list[str] = []
        self.eval_report_requests = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/createItem" and request.method == "POST":
            name = request.url.params.get("name", "")
            self.created_jobs[name] = request.content.decode("utf-8")
            return httpx.Response(200)
        if path.endswith("/config.xml") and request.method == "POST":
            parts = path.strip("/").split("/")
            if len(parts) >= 2 and parts[0] == "job":
                self.created_jobs[parts[1]] = request.content.decode("utf-8")
            return httpx.Response(200)
        if path == "/credentials/store/system/domain/_/createCredentials":
            self.synced_credentials.append(request.content.decode("utf-8"))
            return httpx.Response(200)
        if path.endswith("/buildWithParameters"):
            params = parse_qs(request.content.decode("utf-8"))
            self.actions = [
                {
                    "parameters": [
                        {"name": "CLIENT_RUN_TOKEN", "value": params["CLIENT_RUN_TOKEN"][0]}
                    ]
                }
            ]
            self.dispatch_calls += 1
            return httpx.Response(201, headers={"Location": "/queue/item/5/"})
        if path.endswith("/7/api/json"):
            return httpx.Response(
                200,
                json={
                    "actions": self.actions,
                    "building": False,
                    "result": self.build_result,
                },
            )
        if path.endswith("/wfapi/describe"):
            return httpx.Response(200, json={"stages": self.stages})
        if path.endswith("/artifact/eval_report.json"):
            self.eval_report_requests += 1
            return httpx.Response(404)
        return super().handle(request)


def _setup_eval_project(tmp_path: Path, *, with_existing_jenkinsfile: bool = False):
    repo = tmp_path / "repo"
    initialize(repo)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    if with_existing_jenkinsfile:
        (repo / "Jenkinsfile").write_text(
            "pipeline { agent any stages { stage('unit_tests') { steps { sh 'pytest' } } } }\n"
        )
    git(repo, "add", ".")
    sha = record_tree(repo, "Initial commit")
    password = "test-admin-password-123"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/app.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_password=SecretStr(password),
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
        local_git_roots=(repo.parent,),
    )
    app = create_app(settings)
    jenkins = _RecordingJenkins()
    stack = ExitStack()
    client = stack.enter_context(TestClient(app))
    app.state.ci.transport = httpx.MockTransport(jenkins.handle)
    headers = {"X-Workspace-Id": app.state.bootstrap_workspace_id}
    login = client.post(
        API + "/auth/login",
        headers=headers,
        json={"subject": settings.bootstrap_admin_subject, "password": password},
    )
    assert login.status_code == 200, login.text
    headers["Authorization"] = "Bearer " + login.json()["access_token"]
    assert (
        client.put(API + "/settings/jenkins", headers=headers, json={"url": "http://127.0.0.1:18080"}).status_code
        == 200
    )
    llm_cred = client.post(
        API + "/credentials",
        headers=headers,
        json={"name": "eval-key", "kind": "model", "secret": "sk-test-secret-key-9876543210"},
    )
    assert llm_cred.status_code == 201, llm_cred.text
    assert (
        client.put(
            API + "/settings/models",
            headers=headers,
            json={
                "default_profile_id": "local-judge",
                "profiles": [
                    {
                        "id": "local-judge",
                        "name": "Local Judge",
                        "vendor": "ollama",
                        "protocol": "openai_compatible",
                        "endpoint": "http://127.0.0.1:11434/v1",
                        "model": "qwen2.5:7b",
                        "is_local": True,
                        "credential_id": llm_cred.json()["id"],
                    }
                ],
            },
        ).status_code
        == 200
    )
    project = create_project(client, headers, repo.as_uri())
    root = f"{API}/projects/{project['id']}"
    dataset = client.post(
        API + "/datasets",
        headers=headers,
        json={
            "project_id": project["id"],
            "name": "core-eval",
            "sensitivity_level": "PUBLIC",
            "allow_external_llm": True,
        },
    )
    assert dataset.status_code == 201, dataset.text
    version = client.post(
        f"{API}/datasets/{dataset.json()['id']}/versions/import",
        headers=headers,
        json={
            "version_tag": "v1",
            "cases": [
                {
                    "case_key": "case-1",
                    "category": "qa",
                    "tags_json": [],
                    "is_critical": True,
                    "input_json": {"prompt": "hello"},
                    "expected_output_json": {"answer": "hi"},
                    "expected_tools_json": None,
                    "expected_contexts_json": None,
                }
            ],
        },
    )
    assert version.status_code == 201, version.text
    bp = client.post(
        root + "/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                stage("checkout"),
                stage("unit_tests"),
                stage(
                    "eval",
                    dataset_version_id=version.json()["id"],
                    model_config_json={
                        "mode": "live",
                        "target_profile_id": "local-judge",
                        "judge_profile_id": "local-judge",
                    },
                ),
            ],
        },
    )
    assert bp.status_code == 201, bp.text
    policy = client.put(
        root + "/quality-gate-policy",
        headers=headers,
        json={
            "expected_revision": 1,
            "enabled": True,
            "block_warning": False,
            "allow_skipped_eval": False,
            "rules": [
                {
                    "id": "unit-zero",
                    "source": "TEST",
                    "metric": "failed",
                    "comparison": "LE",
                    "threshold": "0",
                    "severity": "BLOCK",
                },
                {
                    "id": "critical-pass",
                    "source": "EVAL",
                    "metric": "CriticalCasePassRate",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                },
                {
                    "id": "faithfulness-delta",
                    "source": "BASELINE_DELTA",
                    "delta_mode": "RELATIVE",
                    "metric": "Faithfulness",
                    "comparison": "GE",
                    "threshold": "-0.05",
                    "severity": "BLOCK",
                },
            ],
        },
    )
    assert policy.status_code == 200, policy.text
    return stack, app, client, headers, jenkins, project, bp.json(), sha


def test_upstream_stage_failure_marks_eval_skipped_and_strips_jenkins_console_notes(tmp_path: Path):
    stack, app, client, headers, jenkins, project, bp, _ = _setup_eval_project(tmp_path)
    with stack:
        jenkins.build_result = "FAILURE"
        jenkins.stages = [
            {"name": "checkout", "status": "SUCCESS", "startTimeMillis": 1000, "durationMillis": 100},
            {"name": "unit_tests", "status": "FAILED", "startTimeMillis": 1100, "durationMillis": 900},
            # Real Jenkins wfapi/describe quirk: copies FAILED onto downstream skipped stages.
            {"name": "eval", "status": "FAILED", "startTimeMillis": 2000, "durationMillis": 50},
            {"name": "Declarative: Post Actions", "status": "UNSTABLE", "startTimeMillis": 2050, "durationMillis": 40},
        ]
        jenkins.report = {"passCount": 595, "failCount": 1, "skipCount": 0, "duration": 35.247}
        jenkins.log = (
            b"\x1b[8mha:////4Akup4w911DMqrOkJ+irYXEwFuw6ZXI0bDDm0S+Fb+r0AAAA=\x1b[0m"
            b"[Pipeline] stage\nFAILED tests/test_monitor.py::test_table\n"
            b'Stage "eval" skipped due to earlier failure(s)\n'
        )
        run = client.post(
            f"{API}/projects/{project['id']}/runs",
            headers=headers | {"Idempotency-Key": "upstream-fail-1"},
            json={"blueprint_id": bp["id"]},
        )
        assert run.status_code == 202, run.text
        run_id = run.json()["id"]
        for _ in range(5):
            reconcile_once(app)

        detail = client.get(f"{API}/runs/{run_id}", headers=headers).json()
        assert detail["run"]["status"] == "FAILED"
        statuses = {s["stage_key"]: s["status"] for s in detail["stages"]}
        assert statuses["unit_tests"] == "FAILED"
        assert statuses["eval"] == "SKIPPED"
        assert jenkins.eval_report_requests == 0

        eval_runs = client.get(
            API + "/eval-runs", headers=headers, params={"pipeline_run_id": run_id}
        ).json()
        assert eval_runs["total"] == 0
        assert client.get(f"{API}/runs/{run_id}/gate-decision", headers=headers).status_code == 404

        stream = client.get(f"{API}/runs/{run_id}/logs/stream?offset=0", headers=headers)
        assert stream.status_code == 200
        assert "ha:////" not in stream.text
        assert "FAILED tests/test_monitor.py::test_table" in stream.text


def test_real_evaluator_failure_still_produces_blocking_evaluator_failure(tmp_path: Path):
    stack, app, client, headers, jenkins, project, bp, _ = _setup_eval_project(tmp_path)
    with stack:
        jenkins.build_result = "FAILURE"
        jenkins.stages = [
            {"name": "checkout", "status": "SUCCESS"},
            {"name": "unit_tests", "status": "SUCCESS"},
            {"name": "eval", "status": "FAILED"},
        ]
        run = client.post(
            f"{API}/projects/{project['id']}/runs",
            headers=headers | {"Idempotency-Key": "real-eval-fail-1"},
            json={"blueprint_id": bp["id"]},
        )
        assert run.status_code == 202, run.text
        run_id = run.json()["id"]
        for _ in range(5):
            reconcile_once(app)

        detail = client.get(f"{API}/runs/{run_id}", headers=headers).json()
        assert detail["run"]["status"] == "GATE_BLOCKED"
        statuses = {s["stage_key"]: s["status"] for s in detail["stages"]}
        assert statuses["eval"] == "FAILED"
        decision = client.get(f"{API}/runs/{run_id}/gate-decision", headers=headers).json()["decision"]
        assert decision["verdict"] == "ERROR"
        assert decision["error_classification"] == "EVALUATOR_FAILURE"


def _register_image(app, project_id: str, run_obj: dict, digest_char: str) -> dict:
    tag = "demo:" + run_obj["commit_sha"]
    raw = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": "sha256:" + digest_char * 64,
                "size": 128,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": "sha256:" + (digest_char * 63 + "f"),
                    "size": 1024,
                }
            ],
            "annotations": {
                "org.opencontainers.image.ref.name": tag,
                "org.opencontainers.image.revision": run_obj["commit_sha"],
            },
        }
    ).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    ctx = AccessContext(
        Principal("fixture", app.state.bootstrap_workspace_id),
        app.state.bootstrap_workspace_id,
        "admin",
        "fixture",
    )
    stored = app.state.artifacts.put(ctx, BytesIO(raw), digest)
    with app.state.sessions.begin() as db:
        db.add(
            Artifact(
                workspace_id=app.state.bootstrap_workspace_id,
                project_id=project_id,
                pipeline_run_id=run_obj["id"],
                name=tag,
                content_sha256=stored.sha256,
                size_bytes=stored.size_bytes,
                media_type="application/vnd.oci.image.manifest.v1+json",
                storage_key=stored.storage_key,
            )
        )
    return {"image_tag": tag, "image_digest": stored.sha256}


def test_per_run_eval_toggle_respects_policy_and_protected_environment_guards(tmp_path: Path):
    stack, app, client, headers, jenkins, project, bp, sha = _setup_eval_project(
        tmp_path, with_existing_jenkinsfile=True
    )
    with stack:
        root = f"{API}/projects/{project['id']}"
        jenkins.build_result = "SUCCESS"
        jenkins.stages = [
            {"name": "checkout", "status": "SUCCESS"},
            {"name": "unit_tests", "status": "SUCCESS"},
            {"name": "eval", "status": "NOT_EXECUTED"},
        ]
        jenkins.report = {"passCount": 596, "failCount": 0, "skipCount": 0, "duration": 30.0}

        # 1. With allow_skipped_eval=False (default), run_eval=False CANNOT bypass admin's EVAL policy.
        blocked_run = client.post(
            root + "/runs",
            headers=headers | {"Idempotency-Key": "skip-eval-strict"},
            json={"blueprint_id": bp["id"], "run_eval": False},
        )
        assert blocked_run.status_code == 202, blocked_run.text
        blocked_id = blocked_run.json()["id"]
        for _ in range(5):
            reconcile_once(app)

        assert any(name.endswith("-noeval") for name in jenkins.created_jobs)
        noeval_xml = next(xml for name, xml in jenkins.created_jobs.items() if name.endswith("-noeval"))
        assert "when { expression { return false } }" in noeval_xml
        assert not jenkins.synced_credentials
        assert jenkins.eval_report_requests == 0

        blocked_detail = client.get(f"{API}/runs/{blocked_id}", headers=headers).json()
        assert blocked_detail["run"]["status"] == "GATE_BLOCKED"
        assert {s["stage_key"]: s["status"] for s in blocked_detail["stages"]}["eval"] == "SKIPPED"
        strict_dec = client.get(f"{API}/runs/{blocked_id}/gate-decision", headers=headers).json()["decision"]
        assert strict_dec["verdict"] == "ERROR"
        assert strict_dec["error_classification"] == "MISSING_REPORT"
        assert strict_dec["eval_run_id"] is None

        # 2. Admin enables allow_skipped_eval=True while keeping all AI rules intact.
        pol = client.get(root + "/quality-gate-policy", headers=headers).json()
        updated_pol = client.put(
            root + "/quality-gate-policy",
            headers=headers,
            json={
                "expected_revision": pol["revision"],
                "enabled": True,
                "block_warning": False,
                "allow_skipped_eval": True,
                "rules": pol["rules_json"],
            },
        )
        assert updated_pol.status_code == 200, updated_pol.text
        assert updated_pol.json()["allow_skipped_eval"] is True

        ok_run = client.post(
            root + "/runs",
            headers=headers | {"Idempotency-Key": "skip-eval-allowed"},
            json={"blueprint_id": bp["id"], "run_eval": False},
        )
        assert ok_run.status_code == 202, ok_run.text
        ok_id = ok_run.json()["id"]
        for _ in range(5):
            reconcile_once(app)

        ok_detail = client.get(f"{API}/runs/{ok_id}", headers=headers).json()
        assert ok_detail["run"]["status"] == "SUCCEEDED"
        assert {s["stage_key"]: s["status"] for s in ok_detail["stages"]}["eval"] == "SKIPPED"
        ok_dec = client.get(f"{API}/runs/{ok_id}/gate-decision", headers=headers).json()["decision"]
        assert ok_dec["verdict"] == "SKIPPED"
        assert ok_dec["comparability"] == "NO_BASELINE"
        assert ok_dec["eval_run_id"] is None
        by_rule = {item["id"]: item for item in ok_dec["rule_results_json"]}
        assert by_rule["unit-zero"]["outcome"] == "PASS"
        assert by_rule["critical-pass"]["outcome"] == "SKIPPED"
        assert by_rule["critical-pass"]["reason"] == "EVAL_SKIPPED"
        assert by_rule["faithfulness-delta"]["outcome"] == "SKIPPED"

        # 3. Protected environment STILL blocks skipped-eval delivery; standard environment admits it.
        std_env = client.post(
            root + "/environments",
            headers=headers,
            json={
                "name": "dev-standard",
                "protection_level": "STANDARD",
                "allow_skipped_gate": True,
                "require_evaluation": False,
                "require_manual_approval": False,
            },
        )
        assert std_env.status_code == 201, std_env.text
        prod_env = client.post(
            root + "/environments",
            headers=headers,
            json={
                "name": "prod-protected",
                "protection_level": "PROTECTED",
                "require_manual_approval": True,
            },
        )
        assert prod_env.status_code == 201, prod_env.text
        img = _register_image(app, project["id"], ok_detail["run"], "a")
        prod_rel = client.post(
            root + "/releases",
            headers=headers | {"Idempotency-Key": "rel-prod-blocked"},
            json={"environment_id": prod_env.json()["id"], "pipeline_run_id": ok_id, **img},
        )
        assert prod_rel.status_code == 409, prod_rel.text
        assert prod_rel.json()["error"]["code"] == "GATE_BLOCKED"
        std_rel = client.post(
            root + "/releases",
            headers=headers | {"Idempotency-Key": "rel-dev-ok"},
            json={"environment_id": std_env.json()["id"], "pipeline_run_id": ok_id, **img},
        )
        assert std_rel.status_code == 202, std_rel.text

        # 4. Retry preserves run_eval=False, and EXISTING Jenkinsfile rejects run_eval=False.
        retried = client.post(
            f"{API}/runs/{ok_id}/retry",
            headers=headers | {"Idempotency-Key": "retry-skip-eval"},
            json={},
        )
        assert retried.status_code == 202, retried.text
        retried_detail = client.get(f"{API}/runs/{retried.json()['id']}", headers=headers).json()
        assert {s["stage_key"]: s["status"] for s in retried_detail["stages"]}["eval"] == "SKIPPED"

        # 5. Even with allow_skipped_eval=True, failing TEST rules still block the gate as FAIL.
        jenkins.report = {"passCount": 595, "failCount": 1, "skipCount": 0, "duration": 30.0}
        test_fail_run = client.post(
            root + "/runs",
            headers=headers | {"Idempotency-Key": "skip-eval-test-fail"},
            json={"blueprint_id": bp["id"], "run_eval": False},
        )
        assert test_fail_run.status_code == 202, test_fail_run.text
        test_fail_id = test_fail_run.json()["id"]
        for _ in range(5):
            reconcile_once(app)
        assert client.get(f"{API}/runs/{test_fail_id}", headers=headers).json()["run"]["status"] == "GATE_BLOCKED"
        tf_dec = client.get(f"{API}/runs/{test_fail_id}/gate-decision", headers=headers).json()["decision"]
        assert tf_dec["verdict"] == "FAIL"
        assert {item["id"]: item["outcome"] for item in tf_dec["rule_results_json"]} == {
            "unit-zero": "FAIL",
            "critical-pass": "SKIPPED",
            "faithfulness-delta": "SKIPPED",
        }

        existing_bp = client.post(
            root + "/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": bp["revision"],
                "existing_jenkinsfile_mode": "EXISTING",
                "commit_sha": sha,
                "stages": [stage("checkout"), stage("unit_tests")],
            },
        )
        assert existing_bp.status_code == 201, existing_bp.text
        rejected = client.post(
            root + "/runs",
            headers=headers | {"Idempotency-Key": "existing-skip-reject"},
            json={"blueprint_id": existing_bp.json()["id"], "commit_sha": sha, "run_eval": False},
        )
        assert rejected.status_code == 422, rejected.text


def test_blueprint_without_eval_stage_succeeds_when_allow_skipped_eval_enabled(tmp_path: Path):
    stack, app, client, headers, jenkins, project, bp, _ = _setup_eval_project(tmp_path)
    with stack:
        root = f"{API}/projects/{project['id']}"
        pol = client.get(root + "/quality-gate-policy", headers=headers).json()
        assert (
            client.put(
                root + "/quality-gate-policy",
                headers=headers,
                json={
                    "expected_revision": pol["revision"],
                    "enabled": True,
                    "block_warning": False,
                    "allow_skipped_eval": True,
                    "rules": pol["rules_json"],
                },
            ).status_code
            == 200
        )
        bp_no_eval = client.post(
            root + "/pipeline-blueprints",
            headers=headers,
            json={
                "expected_revision": bp["revision"],
                "existing_jenkinsfile_mode": "GENERATED",
                "stages": [stage("checkout"), stage("unit_tests")],
            },
        )
        assert bp_no_eval.status_code == 201, bp_no_eval.text
        jenkins.build_result = "SUCCESS"
        jenkins.stages = [
            {"name": "checkout", "status": "SUCCESS"},
            {"name": "unit_tests", "status": "SUCCESS"},
        ]
        jenkins.report = {"passCount": 596, "failCount": 0, "skipCount": 0, "duration": 30.0}
        run = client.post(
            root + "/runs",
            headers=headers | {"Idempotency-Key": "bp-no-eval-1"},
            json={"blueprint_id": bp_no_eval.json()["id"]},
        )
        assert run.status_code == 202, run.text
        run_id = run.json()["id"]
        for _ in range(5):
            reconcile_once(app)
        assert client.get(f"{API}/runs/{run_id}", headers=headers).json()["run"]["status"] == "SUCCEEDED"
        dec = client.get(f"{API}/runs/{run_id}/gate-decision", headers=headers).json()["decision"]
        assert dec["verdict"] == "SKIPPED"
        assert dec["eval_run_id"] is None


def test_migration_0006_populated_roundtrip_and_pg_ddl(tmp_path: Path):
    url = f"sqlite:///{tmp_path}/populated_0006.db"
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001")
    engine = create_db_engine(url)
    try:
        with engine.begin() as conn:
            seed_0001(conn)
        command.upgrade(cfg, "0005")
        command.upgrade(cfg, "0006")
        with engine.connect() as conn:
            cols = {c["name"] for c in sa.inspect(conn).get_columns("quality_gate_policies")}
            assert "allow_skipped_eval" in cols
            assert MigrationContext.configure(conn).get_current_revision() == "0006"
            rows = conn.execute(
                sa.text("SELECT allow_skipped_eval FROM quality_gate_policies")
            ).fetchall()
            assert len(rows) >= 1
            assert all(r[0] in (0, False) for r in rows)

        command.downgrade(cfg, "0005")
        with engine.connect() as conn:
            cols = {c["name"] for c in sa.inspect(conn).get_columns("quality_gate_policies")}
            assert "allow_skipped_eval" not in cols
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []
    finally:
        engine.dispose()

    pg_out = StringIO()
    pg_cfg = Config(str(INI), output_buffer=pg_out)
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql://localhost/test")
    command.upgrade(pg_cfg, "0005:0006", sql=True)
    ddl_up = pg_out.getvalue()
    assert "ADD COLUMN allow_skipped_eval BOOLEAN DEFAULT false NOT NULL" in ddl_up

    pg_down = StringIO()
    pg_cfg.output_buffer = pg_down
    command.downgrade(pg_cfg, "0006:0005", sql=True)
    assert "DROP COLUMN allow_skipped_eval" in pg_down.getvalue()


def test_remote_commits_fetches_only_requested_page_and_respects_count_headers():
    from app.adapters.git.remote import RemoteGitRepository
    from app.adapters.protocols import PageRequest

    head_sha = "a" * 40
    calls: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"name": "main", "commit": {"sha": head_sha}})
        if request.url.path.endswith("/commits"):
            params = dict(request.url.params)
            calls.append(params)
            per_page = int(params["per_page"])
            rows = [
                {
                    "sha": f"{idx:040x}",
                    "commit": {
                        "message": f"commit {idx}\n\ndetails",
                        "committer": {"date": "2026-12-14T07:00:00Z"},
                    },
                }
                for idx in range(1, per_page + 1)
            ]
            return httpx.Response(200, json=rows, headers={"total_count": "163"})
        raise AssertionError(f"Unexpected path: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        repo = RemoteGitRepository(client, "https://gitee.com/api/v5/repos/org/demo", {})
        page = repo.commits("main", PageRequest(page=1, page_size=20))

    assert len(calls) == 1
    assert calls[0] == {"sha": head_sha, "page": "1", "per_page": "20"}
    assert page.total == 163
    assert len(page.items) == 20
    assert page.items[0].subject == "commit 1"


def test_diagnostics_console_tail_strips_historical_jenkins_console_notes(tmp_path: Path):
    from app.core.redaction import Redactor
    from app.domains.diagnostics.evidence import console_tail

    ctx = AccessContext(Principal("diag", "ws-1"), "ws-1", "admin", "corr-1")
    journal_path = tmp_path / "ws-1" / "journals" / "run-old.jsonl"
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {
            "event": "log_chunk",
            "data": {
                "offset": 1,
                "stage_key": None,
                "text": "\x1b[8mha:////4Akup4w9AAAA=\x1b[0mFAILED tests/test_demo.py::test_x\n",
            },
        }
    )
    journal_path.write_text(line + "\n", encoding="utf-8")
    tail = console_tail(tmp_path, ctx, "run-old", Redactor([]))
    assert "ha:////" not in tail
    assert "FAILED tests/test_demo.py::test_x" in tail
