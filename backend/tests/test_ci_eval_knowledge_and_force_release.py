"""Regression tests for P0-01 (CI generator), P0-02 (composable eval creds & failure reasons),
P0-11 (SQLite knowledge write locking), and P0-10 (UNKNOWN runtime force-release).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import threading
import time

import httpx
import pytest
from sqlalchemy import event, select

from app.adapters.ci import DispatchRejected
from app.adapters.generator import (
    DeclarativeJenkinsfileGenerator,
    JenkinsBlueprintSpec,
    TEMPLATE_VERSION,
    recommended_ci_stages,
)
from app.core.context import AccessContext, Principal
from app.models import (
    AuditEntry,
    DevelopmentHostCommand,
    PortLease,
    User,
    WorkspaceMembership,
)
from app.models.base import new_id
from app.reconciliation import reconcile_once
from app.adapters.identity import password_hash

from test_projects_and_blueprints import (
    API,
    PROJECTS,
    create_project,
    git,
    initialize,
    record_tree,
    stage,
)
import test_phase2_eval_and_gates as phase2
from test_v12_multillm_and_gates import MODELS, PROFILE, credential
from test_v15_p10b_local_workspace_runtime import Workspace as LocalWorkspaceFixture

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api


def _ctx() -> AccessContext:
    wid = new_id()
    return AccessContext(Principal(new_id(), wid), wid, "operator", new_id())


def _render(
    *,
    stack: dict[str, list[str]],
    stages: tuple[dict, ...],
    detected_paths: tuple[str, ...] = (),
    stack_detected: bool = False,
) -> str:
    spec = JenkinsBlueprintSpec(
        stages=stages,
        jenkinsfile_mode="GENERATED",
        template_revision=TEMPLATE_VERSION,
        repository_url="https://example.com/org/repo.git",
        stack=stack,
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
        detected_paths=detected_paths,
        stack_detected=stack_detected,
    )
    return DeclarativeJenkinsfileGenerator().render(_ctx(), spec).text


# ---------------------------------------------------------------------------
# P0-01: CI Generator fixes
# ---------------------------------------------------------------------------


def test_p0_01_integration_tests_detect_dir_and_handle_pytest_exit_5():
    stack = {
        "languages": ["Python"],
        "frameworks": ["FastAPI"],
        "package_managers": ["pip"],
        "test_runners": ["Pytest"],
        "container_manifests": [],
    }
    text = _render(
        stack=stack,
        stages=(stage("checkout"), stage("integration_tests")),
    )
    assert "if [ -d tests/integration ]; then" in text
    assert "elif [ -d integration_tests ]; then" in text
    assert "pytest tests/integration --junitxml=junit-integration.xml || rc=$?" in text
    assert "pytest -m integration --junitxml=junit-integration.xml || rc=$?" in text
    assert 'if [ "$rc" -eq 5 ]; then' in text
    assert 'if [ "$rc" -ne 0 ]; then exit "$rc"; fi' in text


@pytest.mark.parametrize(
    ("subdir", "manager", "expected_exec"),
    [
        ("web", "npm", "npm ci"),
        ("web", "pnpm", "pnpm install --frozen-lockfile"),
        ("client", "yarn", "yarn install --frozen-lockfile"),
        ("apps/portal", "bun", "bun install --frozen-lockfile"),
    ],
)
def test_p0_01_dynamic_frontend_dir_and_package_managers(
    subdir: str, manager: str, expected_exec: str
):
    stack = {
        "languages": ["Python", "TypeScript"],
        "frameworks": ["FastAPI", "Vue"],
        "package_managers": ["pip", manager],
        "test_runners": ["Pytest", "Vitest"],
        "container_manifests": [],
    }
    text = _render(
        stack=stack,
        stages=(
            stage("checkout"),
            stage("dependency_setup"),
            stage("lint"),
            stage("unit_tests"),
            stage("integration_tests"),
        ),
        detected_paths=(f"{subdir}/package.json",),
    )
    assert f"{subdir}/package.json" in text
    assert f'NODE_DIR={subdir}' in text or f"NODE_DIR='{subdir}'" in text
    assert expected_exec in text
    assert 'PM="' + manager + '"' in text
    assert '*/package.json */*/package.json' in text
    assert 'OUT_FILE="$ROOT_DIR/junit-frontend.xml"' in text
    assert "elif [ -f frontend/package.json ]" not in text


def test_p0_01_python_pyproject_optional_extras_and_requirements_glob(tmp_path):
    stack = {
        "languages": ["Python"],
        "frameworks": ["FastAPI"],
        "package_managers": ["pip"],
        "test_runners": ["Pytest"],
        "container_manifests": [],
    }
    text = _render(
        stack=stack,
        stages=(stage("checkout"), stage("dependency_setup")),
        detected_paths=("pyproject.toml", "requirements-web.txt", "backend/requirements-dev.txt"),
    )
    assert "if [ -f .python-version ]; then uv venv --seed .venv;" in text
    assert "optional-dependencies" in text
    assert '".[$EXTRAS]"' in text
    assert "requirements.txt requirements-*.txt requirements_*.txt" in text
    assert "backend/requirements-dev.txt" in text

    # Execute the exact tomllib extraction logic against a real pyproject.toml
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "sample"\n'
        '[project.optional-dependencies]\n'
        'dev = ["pytest"]\n'
        'web = ["fastapi"]\n'
        'docs = ["mkdocs"]\n',
        encoding="utf-8",
    )
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                'import pathlib, tomllib; '
                'd=tomllib.loads(pathlib.Path("pyproject.toml").read_text(encoding="utf-8"))'
                '.get("project",{}).get("optional-dependencies",{}); '
                'want={"dev","test","tests","testing","web","api","server","app","ci"}; '
                'print(",".join(k for k in d if k.lower() in want))'
            ),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert set(probe.stdout.strip().split(",")) == {"dev", "web"}


def test_p0_01_build_image_disabled_without_dockerfile_and_docker_fallback(
    authenticated, tmp_path
):
    app, client, headers = authenticated
    # Recommended stages helper disables build_image without Dockerfile
    no_df = recommended_ci_stages({"container_manifests": []})
    with_df = recommended_ci_stages({"container_manifests": ["Dockerfile"]})
    assert next(s for s in no_df if s["key"] == "build_image")["enabled"] is False
    assert next(s for s in with_df if s["key"] == "build_image")["enabled"] is True

    # Repo without Dockerfile
    repo = tmp_path / "no-docker-repo"
    initialize(repo)
    (repo / "pyproject.toml").write_text('[project]\nname = "nodocker"\n')
    git(repo, "add", ".")
    record_tree(repo, "Initial")
    app.state.git.roots += (repo.parent,)

    project = create_project(client, headers, str(repo), slug="no-docker")
    endpoint = f"{PROJECTS}/{project['id']}"
    assert (
        client.post(f"{endpoint}/detect-stack", headers=headers, json={"version_no": 1}).status_code
        == 200
    )

    # Default build_image without Dockerfile is rejected after stack detection
    rejected = client.post(
        f"{endpoint}/pipeline-blueprints/preview",
        headers=headers,
        json={
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [stage("checkout"), stage("build_image")],
        },
    )
    assert rejected.status_code == 422, rejected.text
    assert "Dockerfile" in rejected.json()["error"]["message"]

    # Explicit custom script override is still allowed
    custom_ok = client.post(
        f"{endpoint}/pipeline-blueprints/preview",
        headers=headers,
        json={
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                stage("checkout"),
                stage("build_image", script="docker build -f custom/Dockerfile ."),
            ],
        },
    )
    assert custom_ok.status_code == 200, custom_ok.text

    # Add Dockerfile, re-detect stack, verify docker build fallback when BUILDKIT_HOST absent
    (repo / "Dockerfile").write_text("FROM python:3.12-slim\n")
    git(repo, "add", "Dockerfile")
    record_tree(repo, "Add Dockerfile")
    stack_resp = client.post(
        f"{endpoint}/detect-stack", headers=headers, json={"version_no": 2}
    )
    assert stack_resp.status_code == 200, stack_resp.text
    ok = client.post(
        f"{endpoint}/pipeline-blueprints/preview",
        headers=headers,
        json={
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [stage("checkout"), stage("build_image")],
        },
    )
    assert ok.status_code == 200, ok.text
    rendered = ok.json()["rendered_jenkinsfile"]
    assert ': "${BUILDKIT_HOST:?' not in rendered
    assert 'if [ -n "${BUILDKIT_HOST:-}" ] && command -v buildctl' in rendered
    assert 'elif command -v docker >/dev/null 2>&1; then' in rendered
    assert 'docker build -f "$DOCKERFILE"' in rendered


# ---------------------------------------------------------------------------
# P0-02: Composable Eval Credentials Sync & Redacted Pre-Dispatch Failure Reasons
# ---------------------------------------------------------------------------


def test_p0_02_sync_eval_credentials_resolves_composable_engines(api):
    app, request, original, version, _, jenkins = api
    root = f"/projects/{original['project_id']}"
    request(
        "POST",
        f"/runs/{original['id']}/cancel",
        202,
        headers={"Idempotency-Key": "cancel-orig"},
        json={"version_no": original["version_no"]},
    )
    profiles = [
        dict(
            PROFILE,
            id=role,
            name=f"Composable {role}",
            is_local=True,
            credential_id=credential(request, f"comp-{role}", "llm", f"secret-{role}-xyz"),
        )
        for role in ("target", "judge")
    ]
    request("PUT", MODELS, json=dict(profiles=profiles))

    # Blueprint uses ONLY composable engines (no legacy model_config_json)
    bp = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json=dict(
            expected_revision=1,
            existing_jenkinsfile_mode="GENERATED",
            stages=[
                stage("checkout"),
                stage("unit_tests"),
                stage(
                    "eval",
                    dataset_version_id=version["id"],
                    engines=[
                        {
                            "provider": "deepeval",
                            "enabled": True,
                            "metrics": ["Faithfulness"],
                            "config": {
                                "target_profile_id": "target",
                                "judge_profile_id": "judge",
                            },
                        },
                        {
                            "provider": "promptfoo",
                            "enabled": True,
                            "metrics": ["PiiLeakagePassRate"],
                            "config": {
                                "judge_profile_id": "judge",
                                "suites": ["redteam_pii"],
                            },
                        },
                    ],
                ),
            ],
        ),
    ).json()

    created_creds: list[str] = []
    orig_handle = jenkins.handle

    def wrapped_handle(req: httpx.Request):
        if req.url.path == "/credentials/store/system/domain/_/createCredentials":
            created_creds.append(req.content.decode("utf-8"))
        return orig_handle(req)

    app.state.ci.transport = httpx.MockTransport(wrapped_handle)

    triggered = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": "composable-eval-run"},
        json={"blueprint_id": bp["id"]},
    ).json()
    reconcile_once(app)

    detail = request("GET", f"/runs/{triggered['id']}", 200).json()
    assert detail["run"]["status"] == "QUEUED", detail
    assert detail["run"]["failure_reason"] is None
    assert len(created_creds) == 2


def test_p0_02_pre_dispatch_failure_reason_surfaced_and_redacted(api, monkeypatch):
    app, request, original, version, _, _ = api
    root = f"/projects/{original['project_id']}"
    secret_val = "sk-topsecret-eval-token-8888"
    credential(request, "leak-guard", "llm", secret_val)

    bp = request(
        "POST",
        root + "/pipeline-blueprints",
        201,
        json=dict(
            expected_revision=1,
            existing_jenkinsfile_mode="GENERATED",
            stages=[stage("checkout"), stage("unit_tests")],
        ),
    ).json()

    def reject_dispatch(*_args, **_kwargs):
        raise DispatchRejected(
            f"Evaluation credential rejected: Bearer {secret_val} token=inline-secret-42"
        )

    monkeypatch.setattr(app.state.ci, "dispatch", reject_dispatch)

    triggered = request(
        "POST",
        root + "/runs",
        202,
        headers={"Idempotency-Key": "dispatch-fail-run"},
        json={"blueprint_id": bp["id"]},
    ).json()
    reconcile_once(app)

    detail = request("GET", f"/runs/{triggered['id']}", 200).json()
    run_obj = detail["run"]
    assert run_obj["status"] == "FAILED"
    assert run_obj["failure_reason"] is not None
    assert "Evaluation credential rejected" in run_obj["failure_reason"]
    assert secret_val not in run_obj["failure_reason"]
    assert "inline-secret-42" not in run_obj["failure_reason"]
    assert "********" in run_obj["failure_reason"]

    # Also exposed on list endpoint
    listed = request("GET", f"{root}/runs", 200).json()["items"]
    matched = next(item for item in listed if item["id"] == triggered["id"])
    assert matched["failure_reason"] == run_obj["failure_reason"]


# ---------------------------------------------------------------------------
# P0-11: SQLite Knowledge Write Locking (immediate_write_transaction)
# ---------------------------------------------------------------------------


def test_p0_11_knowledge_host_companion_uses_immediate_tx_and_survives_concurrent_poll(
    authenticated,
):
    ws = LocalWorkspaceFixture(authenticated)
    app, client, headers = ws.app, ws.client, ws.headers

    # Seed host ONLINE via one poll
    ws.post("/companion/poll", {"observations": []})

    begin_stmts: list[str] = []

    @event.listens_for(app.state.engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, *_args):
        upper = statement.strip().upper()
        if upper.startswith("BEGIN"):
            begin_stmts.append(upper)

    try:
        # Create HOST_COMPANION_ROOT knowledge source
        src_resp = client.post(
            f"{API}/knowledge/sources",
            headers=headers,
            json={
                "name": "Concurrent Host Docs",
                "connector_kind": "LOCAL_FILE",
                "authority_tier": "T1",
                "sensitivity_level": "INTERNAL",
                "allow_external_llm": False,
                "config_json": {
                    "file_boundary_kind": "HOST_COMPANION_ROOT",
                    "host_id": ws.host,
                    "authorized_root_id": ws.root,
                    "relative_path": "docs",
                    "allowed_extensions": [".md"],
                    "max_depth": 2,
                },
            },
        )
        assert src_resp.status_code == 201, src_resp.text
        source_id = src_resp.json()["id"]
        assert any("IMMEDIATE" in s for s in begin_stmts), begin_stmts

        # Verify queue_knowledge_read + consume_knowledge_read_result + capture_snapshot under concurrent hostd poll
        stop_poller = threading.Event()
        poller_errors: list[str] = []

        def hostd_poller():
            while not stop_poller.is_set():
                try:
                    resp = client.post(
                        "/api/v1/local-workspace/companion/poll",
                        headers=ws.device(),
                        json={"observations": []},
                    )
                    if resp.status_code != 200:
                        poller_errors.append(f"poll {resp.status_code}: {resp.text}")
                        time.sleep(0.02)
                        continue
                    for cmd in resp.json().get("commands", []):
                        if (cmd.get("payload_json") or {}).get("mode") == "knowledge_read":
                            res = client.post(
                                f"/api/v1/local-workspace/companion/commands/{cmd['id']}/result",
                                headers=ws.device(),
                                json={
                                    "status": "SUCCEEDED",
                                    "result_json": {
                                        "mode": "knowledge_read",
                                        "ok": True,
                                        "coverage_status": "COMPLETE",
                                        "observed_total_items": 1,
                                        "truncated": False,
                                        "source_version_label": "hostd:v1",
                                        "items": [
                                            {
                                                "external_id": "docs/guide.md",
                                                "title": "guide.md",
                                                "locator": "host://root/docs/guide.md",
                                                "content_text": "# Guide\nHello world",
                                                "metadata": {"extension": ".md"},
                                            }
                                        ],
                                    },
                                },
                            )
                            if res.status_code != 200:
                                poller_errors.append(
                                    f"result {res.status_code}: {res.text}"
                                )
                except Exception as exc:
                    poller_errors.append(str(exc))
                time.sleep(0.01)

        poller_thread = threading.Thread(target=hostd_poller, daemon=True)
        poller_thread.start()
        try:
            def run_op(idx: int) -> int:
                if idx % 2 == 0:
                    r = client.post(
                        f"{API}/knowledge/sources/{source_id}/test-connection",
                        headers=headers,
                    )
                else:
                    r = client.post(
                        f"{API}/knowledge/sources/{source_id}/snapshots",
                        headers=headers,
                        json={},
                    )
                return r.status_code

            with ThreadPoolExecutor(max_workers=4) as pool:
                statuses = list(pool.map(run_op, range(8)))
            assert statuses == [200, 201, 200, 201, 200, 201, 200, 201], statuses
            assert not poller_errors, poller_errors
        finally:
            stop_poller.set()
            poller_thread.join(timeout=5)
    finally:
        event.remove(app.state.engine, "before_cursor_execute", _capture)


# ---------------------------------------------------------------------------
# P0-10: Audited Operator/Admin Force-Release on UNKNOWN Runtimes
# ---------------------------------------------------------------------------


def _viewer_headers(app, client) -> dict[str, str]:
    wid = app.state.bootstrap_workspace_id
    pw = "viewer-test-password-123"
    with app.state.sessions.begin() as db:
        user = User(
            workspace_id=wid,
            identity_provider="local",
            enabled=True,
            display_name="Viewer",
            subject="viewer-p010",
            password_hash=password_hash(pw.encode()),
        )
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=wid, user_id=user.id, role="viewer"))
    login = client.post(
        f"{API}/auth/login",
        headers={"X-Workspace-Id": wid},
        json={"subject": "viewer-p010", "password": pw},
    )
    assert login.status_code == 200, login.text
    return {
        "X-Workspace-Id": wid,
        "Authorization": "Bearer " + login.json()["access_token"],
    }


def test_p0_10_force_release_unknown_runtime_releases_lease_and_unblocks_lifecycle(
    authenticated,
):
    ws = LocalWorkspaceFixture(authenticated)
    app, client, headers = ws.app, ws.client, ws.headers
    ws.bind()
    binding_id = ws.get("/bindings")[0]["id"]
    service_id = ws.service.rsplit("/", 1)[-1]
    rt = ws.post(f"/services/{service_id}/start", {}, key="start-p010")
    polled = ws.post("/companion/poll", {"observations": []})
    start_cmd = polled["commands"][0]
    ws.post(
        f"/companion/commands/{start_cmd['id']}/result",
        {
            "status": "SUCCEEDED",
            "observation": {
                "runtime_id": rt["id"],
                "client_run_token": rt["client_run_token"],
                "status": "RUNNING",
                "health_status": "HEALTHY",
                "os_pid": 43210,
                "process_started_at": "2026-01-01T00:00:00Z",
                "os_group_id": "grp-43210",
            },
        },
    )

    # Cannot force-release while RUNNING
    running_view = ws.get(f"/runtimes/{rt['id']}")
    assert running_view["status"] == "RUNNING"
    assert running_view["port_lease"] is not None
    not_unknown = client.post(
        f"{API}/local-workspace/runtimes/{rt['id']}/force-release",
        headers=headers,
        json={"version_no": running_view["version_no"], "reason": "Premature attempt"},
    )
    assert not_unknown.status_code == 409
    assert not_unknown.json()["error"]["code"] == "RUNTIME_NOT_UNKNOWN"

    # Revoke host -> runtime transitions to UNKNOWN, lease still held
    host_view = ws.get(f"/hosts/{ws.host}")
    ws.post(f"/hosts/{ws.host}/revoke", {"version_no": host_view["version_no"]})
    unknown_view = ws.get(f"/runtimes/{rt['id']}")
    assert unknown_view["status"] == "UNKNOWN"
    assert unknown_view["port_lease"] is not None

    # Clicking Stop leaves a PENDING STOP command on the revoked host
    ws.post(f"/runtimes/{rt['id']}/stop", {}, key="stop-on-revoked")

    # Service & binding deletion are blocked before force-release
    assert (
        client.delete(
            f"{API}/local-workspace/services/{service_id}", headers=headers
        ).status_code
        == 409
    )
    assert (
        client.delete(
            f"{API}/local-workspace/bindings/{binding_id}", headers=headers
        ).status_code
        == 409
    )

    # RBAC: viewer gets 403
    viewer_hdrs = _viewer_headers(app, client)
    assert (
        client.post(
            f"{API}/local-workspace/runtimes/{rt['id']}/force-release",
            headers=viewer_hdrs,
            json={"version_no": unknown_view["version_no"], "reason": "Viewer attempt"},
        ).status_code
        == 403
    )

    # Validation: blank reason rejected with 422
    assert (
        client.post(
            f"{API}/local-workspace/runtimes/{rt['id']}/force-release",
            headers=headers,
            json={"version_no": unknown_view["version_no"], "reason": "   "},
        ).status_code
        == 422
    )

    # Stale version rejected with 409 STALE_VERSION
    stale = client.post(
        f"{API}/local-workspace/runtimes/{rt['id']}/force-release",
        headers=headers,
        json={"version_no": unknown_view["version_no"] + 99, "reason": "Stale test"},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "STALE_VERSION"

    # Admin/Operator force-release succeeds
    released = client.post(
        f"{API}/local-workspace/runtimes/{rt['id']}/force-release",
        headers=headers,
        json={
            "version_no": unknown_view["version_no"],
            "reason": "Host permanently offline after revocation",
        },
    )
    assert released.status_code == 200, released.text
    body = released.json()
    assert body["status"] == "EXITED"
    assert body["health_status"] == "UNKNOWN"
    assert body["failure_reason"] == "FORCE_RELEASED_BY_OPERATOR"
    assert body["finished_at"] is not None
    assert body["port_lease"] is None
    assert body["version_no"] == unknown_view["version_no"] + 1

    # Verify DB: lease deleted, STOP command expired, audit entry recorded
    with app.state.sessions() as db:
        leases = db.scalars(
            select(PortLease).where(PortLease.runtime_id == rt["id"])
        ).all()
        assert leases == []
        stop_cmds = db.scalars(
            select(DevelopmentHostCommand).where(
                DevelopmentHostCommand.target_id == rt["id"],
                DevelopmentHostCommand.command_type == "STOP",
            )
        ).all()
        assert len(stop_cmds) == 1
        assert stop_cmds[0].status == "EXPIRED"
        assert stop_cmds[0].error_code == "FORCE_RELEASED_BY_OPERATOR"
        audit_row = db.scalar(
            select(AuditEntry).where(
                AuditEntry.operation == "runtime.force_release",
                AuditEntry.resource_type == "development_runtime",
                AuditEntry.resource_id == rt["id"],
            )
        )
        assert audit_row is not None
        assert audit_row.details_json["from_status"] == "UNKNOWN"
        assert audit_row.details_json["to_status"] == "EXITED"
        assert audit_row.details_json["host_status"] == "REVOKED"
        assert audit_row.details_json["released_leases"] == 1
        assert audit_row.details_json["expired_commands"] == 1
        assert audit_row.details_json["reason"] == "Host permanently offline after revocation"

    # Re-calling on already EXITED runtime fails with 409 RUNTIME_NOT_UNKNOWN
    again = client.post(
        f"{API}/local-workspace/runtimes/{rt['id']}/force-release",
        headers=headers,
        json={"version_no": body["version_no"]},
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "RUNTIME_NOT_UNKNOWN"

    # Now service and binding deletion are unblocked!
    assert (
        client.delete(
            f"{API}/local-workspace/services/{service_id}", headers=headers
        ).status_code
        == 204
    )
    assert (
        client.delete(
            f"{API}/local-workspace/bindings/{binding_id}", headers=headers
        ).status_code
        == 204
    )
