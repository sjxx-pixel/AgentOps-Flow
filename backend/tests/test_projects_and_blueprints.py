import base64
from dataclasses import replace
import os
from pathlib import Path
import shutil
import socket
import subprocess

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import delete, select

from app.adapters.detector import RuleBasedProjectDetector
from app.adapters.git.files import MAX_FILE_BYTES, MAX_FILES
from app.adapters.identity import password_hash
from app.adapters.protocols import RepoRef, SourceFile
from app.core.context import AccessContext, Principal
from app.main import create_app
from app.models import (
    AuditEntry,
    Project,
    QualityGatePolicy,
    User,
    Workspace,
    WorkspaceMembership,
)
from app.models.base import new_id

API = "/api/v1"
PROJECTS = API + "/projects"
DEMO = (
    Path(__file__).resolve().parents[2]
    / ".local"
    / "demo-repos"
    / "order-support-agent"
)


def git(repo, *args, input_bytes=None):
    env = os.environ | {
        "GIT_AUTHOR_NAME": "Tests",
        "GIT_AUTHOR_EMAIL": "test@localhost",
        "GIT_COMMITTER_NAME": "Tests",
        "GIT_COMMITTER_EMAIL": "test@localhost",
    }
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.autocrlf=false", *args],
        shell=False,
        env=env,
        input=input_bytes,
        capture_output=True,
        check=True,
    ).stdout


def initialize(repo):
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main", "--quiet")


def record_tree(repo, subject, parent=None):
    tree = git(repo, "write-tree").decode().strip()
    parents = ["-p", parent] if parent else []
    sha = git(repo, "commit-tree", tree, *parents, "-m", subject).decode().strip()
    git(repo, "update-ref", "refs/heads/main", sha)
    return sha


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "local git"
    initialize(repo)
    for path, content in {
        "pyproject.toml": b'[project]\nname = "api"\ndependencies = ["fastapi"]\n',
        "app/main.py": b'from fastapi import FastAPI\napp = FastAPI()\n@app.post("/chat")\ndef call(): pass\nraise RuntimeError("must not execute")\n',
        "eval/run_eval.py": b"def main(): pass\n",
        "eval/cases.jsonl": b'{"input":"query"}\n',
        "tests/test_api.py": b"import pytest\n",
        "Dockerfile": b"FROM scratch\n",
    }.items():
        filename = repo / path
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_bytes(content)
    git(repo, "add", ".")
    head = record_tree(repo, "Initial repository")
    git(repo, "update-ref", "refs/heads/feature/slash", head)
    return repo, head


def create_project(client, headers, repository_url, **changes):
    response = client.post(
        PROJECTS,
        headers=headers,
        json={
            "slug": "repo",
            "name": "Repository",
            "provider": "local",
            "repository_url": repository_url,
            "default_branch": "main",
        }
        | changes,
    )
    assert response.status_code == 201, response.text
    project = response.json()
    assert response.headers["location"] == f"{PROJECTS}/{project['id']}"
    return project


def add_workspace(app, client, role="admin"):
    password = "a-second-workspace-password"
    with app.state.sessions.begin() as db:
        other = Workspace(slug="other", name="Other Workspace")
        db.add(other)
        db.flush()
        user = User(
            workspace_id=other.id,
            identity_provider="local",
            enabled=True,
            display_name="Other",
            subject="other",
            password_hash=password_hash(password.encode()),
        )
        db.add(user)
        db.flush()
        db.add(WorkspaceMembership(workspace_id=other.id, user_id=user.id, role=role))
        headers = {"X-Workspace-Id": other.id}
    response = client.post(
        API + "/auth/login",
        headers=headers,
        json={"subject": "other", "password": password},
    )
    assert response.status_code == 200
    return headers | {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_public_bootstrap_context(platform):
    app, client, settings = platform
    response = client.get(API + "/auth/bootstrap-context")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    with app.state.sessions() as db:
        workspace = db.get(Workspace, app.state.bootstrap_workspace_id)
        assert response.json() == {
            "single_workspace_id": workspace.id,
            "single_workspace_name": workspace.name,
        }
    assert (
        client.post(
            API + "/auth/login",
            json={
                "subject": settings.bootstrap_admin_subject,
                "password": "invalid",
            },
        ).status_code
        == 400
    )
    add_workspace(app, client)
    assert client.get(API + "/auth/bootstrap-context").json() == {
        "single_workspace_id": None,
        "single_workspace_name": None,
    }
    with app.state.sessions.begin() as db:
        for table in (AuditEntry, WorkspaceMembership, User, Workspace):
            db.execute(delete(table))
    assert client.get(API + "/auth/bootstrap-context").json() == {
        "single_workspace_id": None,
        "single_workspace_name": None,
    }


def test_local_git_and_stack_overrides(authenticated, platform, repository):
    app, client, headers = authenticated
    repo, sha = repository
    app.state.git.roots += (repo.parent,)
    project = create_project(client, headers, repo.as_uri())
    assert project["version_no"] == 1
    endpoint = PROJECTS + "/" + project["id"]
    with app.state.sessions() as db:
        policy = db.scalar(
            select(QualityGatePolicy).where(
                QualityGatePolicy.workspace_id == project["workspace_id"],
                QualityGatePolicy.project_id == project["id"],
            )
        )
        assert policy.revision == 1 and not policy.enabled
        assert db.scalar(
            select(AuditEntry.id).where(
                AuditEntry.resource_id == project["id"],
                AuditEntry.operation == "POST /projects",
            )
        )
    assert client.get(PROJECTS, headers=headers).json()["items"] == [project]
    assert client.get(endpoint, headers=headers).json() == project
    assert (
        client.post(
            PROJECTS,
            headers=headers,
            json={
                key: project[key]
                for key in (
                    "name",
                    "slug",
                    "provider",
                    "repository_url",
                    "default_branch",
                )
            },
        ).status_code
        == 409
    )
    assert (
        client.get(endpoint + "/stack-profile", headers=headers).json()["detected"]
        is None
    )

    connection = client.post(endpoint + "/test-connection", headers=headers, json={})
    assert connection.status_code == 200, connection.text
    assert connection.json()["reachable"] is True and connection.json()[
        "checked_at"
    ].endswith("Z")
    branches = client.get(endpoint + "/branches?page_size=1", headers=headers).json()
    assert branches == {
        "total": 2,
        "page": 1,
        "page_size": 1,
        "items": [{"name": "feature/slash", "head_sha": sha}],
    }
    commits = client.get(endpoint + "/commits", headers=headers).json()
    assert commits["total"] == 1
    assert commits["items"][0]["sha"] == sha
    assert commits["items"][0]["subject"] == "Initial repository"
    assert commits["items"][0]["committed_at"].endswith("Z")
    assert (
        client.get(endpoint + "/commits?branch=missing", headers=headers).status_code
        == 404
    )

    detected = client.post(
        endpoint + "/detect-stack", headers=headers, json={"version_no": 1}
    )
    assert detected.status_code == 200, detected.text
    view = detected.json()
    assert view["commit_sha"] == sha
    expected = {
        ("languages", "Python", "app/main.py"),
        ("frameworks", "FastAPI", "pyproject.toml"),
        ("frameworks", "HTTP API Agent", "app/main.py"),
        ("frameworks", "Evaluation Script", "eval/run_eval.py"),
        ("test_runners", "Pytest", "tests/test_api.py"),
        ("container_manifests", "Dockerfile", "Dockerfile"),
    }
    assert expected <= {
        (item["field"], item["value"], item["path"])
        for item in view["detected"]["evidence"]
    }
    assert view["detected"]["truncated"] is False

    override = {"frameworks": ["Confirmed Agent"], "test_runners": []}
    updated = client.put(
        endpoint + "/stack-profile",
        headers=headers,
        json={
            "version_no": view["version_no"],
            "overrides": override,
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["effective"]["frameworks"] == override["frameworks"]
    assert updated.json()["effective"]["test_runners"] == []
    restarted = create_app(platform[2])
    with TestClient(restarted) as other_client:
        assert (
            other_client.get(endpoint + "/stack-profile", headers=headers).json()
            == updated.json()
        )
    rescanned = client.post(
        endpoint + "/detect-stack",
        headers=headers,
        json={
            "version_no": updated.json()["version_no"],
            "branch": "feature/slash",
        },
    ).json()
    assert rescanned["overrides"] == override
    assert rescanned["commit_sha"] == sha
    stale = client.patch(
        endpoint, headers=headers, json={"version_no": 1, "name": "Stale"}
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "STALE_VERSION"
    invalid_baseline = client.patch(
        endpoint,
        headers=headers,
        json={
            "version_no": rescanned["version_no"],
            "baseline_eval_run_id": new_id(),
        },
    )
    assert invalid_baseline.status_code == 422
    archived = client.patch(
        endpoint,
        headers=headers,
        json={
            "version_no": rescanned["version_no"],
            "name": "Archived",
            "status": "ARCHIVED",
            "default_branch": "feature/slash",
            "credential_id": None,
            "baseline_eval_run_id": None,
        },
    )
    assert archived.status_code == 200 and archived.json()["status"] == "ARCHIVED"
    assert (
        client.put(
            endpoint + "/stack-profile",
            headers=headers,
            json={
                "version_no": archived.json()["version_no"],
                "overrides": {"unsupported": []},
            },
        ).status_code
        == 422
    )


def test_official_demo(authenticated, tmp_path):
    app, client, headers = authenticated
    # Always copy the version-controlled demo fixture into an isolated tmp_path repo so
    # host .local/demo-repos ACLs or working-directory resolution never destabilize the test.
    repo = tmp_path / "order-support-agent"
    shutil.copytree(
        DEMO.parents[2] / "examples" / "order-support-agent",
        repo,
        ignore=shutil.ignore_patterns(
            ".pytest_cache", "__pycache__", "*.pyc", "eval_report*.json", "junit*.xml"
        ),
    )
    initialize(repo)
    git(repo, "add", ".")
    record_tree(repo, "Seed Order Support Agent")
    app.state.git.roots += (repo.parent,)
    project = create_project(client, headers, str(repo))
    endpoint = PROJECTS + "/" + project["id"]
    conn = client.post(endpoint + "/test-connection", headers=headers, json={})
    assert conn.status_code == 200, conn.text
    result = client.post(
        endpoint + "/detect-stack", headers=headers, json={"version_no": 1}
    )
    assert result.status_code == 200, result.text
    assert {"FastAPI", "HTTP API Agent", "Evaluation Script"}.issubset(
        result.json()["effective"]["frameworks"]
    )
    assert "Pytest" in result.json()["effective"]["test_runners"]


def test_detection_does_not_overwrite_concurrent_edit(
    authenticated, repository, monkeypatch
):
    app, client, headers = authenticated
    repo, _ = repository
    app.state.git.roots += (repo.parent,)
    project = create_project(client, headers, str(repo))
    detect = app.state.project_detector.detect

    def concurrent_edit(ctx, files):
        with app.state.sessions.begin() as db:
            current = db.get(Project, project["id"])
            current.name = "Updated during detection"
        return detect(ctx, files)

    monkeypatch.setattr(app.state.project_detector, "detect", concurrent_edit)
    endpoint = f"{PROJECTS}/{project['id']}"
    result = client.post(
        endpoint + "/detect-stack", headers=headers, json={"version_no": 1}
    )
    assert (
        result.status_code == 409 and result.json()["error"]["code"] == "STALE_VERSION"
    )
    assert (
        client.get(endpoint + "/stack-profile", headers=headers).json()["detected"]
        is None
    )
    assert (
        client.get(endpoint, headers=headers).json()["name"]
        == "Updated during detection"
    )


def test_manifest_limits_and_jail(authenticated, repository):
    app, client, headers = authenticated
    repo, parent = repository
    for filename, content in {
        "00/requirements.txt": b"deepeval\n#" + b"x" * MAX_FILE_BYTES,
        "app/00_exact.py": b"import langchain\n#"
        + b"x" * (MAX_FILE_BYTES - len(b"import langchain\n#")),
        **{f"app/z{i:02d}.py": b"pass\n" for i in range(70)},
    }.items():
        path = repo / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    git(repo, "add", ".")
    target = (
        git(repo, "hash-object", "-w", "--stdin", input_bytes=b"import langgraph\n")
        .decode()
        .strip()
    )
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{target},app/01_link.py")
    sha = record_tree(repo, "Oversized and extra entries", parent)
    rejected = client.post(
        PROJECTS,
        headers=headers,
        json={
            "slug": "escaped",
            "name": "Outside",
            "provider": "local",
            "repository_url": repo.as_uri(),
            "default_branch": "main",
        },
    )
    assert rejected.status_code == 422

    app.state.git.roots += (repo.parent,)
    project = create_project(client, headers, str(repo))
    response = client.post(
        f"{PROJECTS}/{project['id']}/detect-stack",
        headers=headers,
        json={"version_no": 1},
    )
    assert response.status_code == 200, response.text
    data = response.json()["detected"]
    assert data["truncated"] is True
    assert (
        "DeepEval" not in data["frameworks"] and "LangGraph" not in data["frameworks"]
    )
    assert "LangChain" in data["frameworks"]
    ctx = AccessContext(
        Principal(new_id(), project["workspace_id"]),
        project["workspace_id"],
        "admin",
        new_id(),
    )
    files = app.state.git.manifests(ctx, RepoRef(repo.as_uri(), None), sha)
    assert len(files) == MAX_FILES
    assert [file.path for file in files] == sorted(file.path for file in files)
    assert not {"app/01_link.py", "00/requirements.txt"}.intersection(
        file.path for file in files
    )
    assert max(len(file.content) for file in files) == MAX_FILE_BYTES


@pytest.mark.parametrize(
    "host, api_host, prefix, scheme",
    [
        ("github.com", "api.github.com", "", "Bearer"),
        ("gitee.com", "gitee.com", "/api/v5", "token"),
    ],
)
def test_remote_git(authenticated, monkeypatch, caplog, host, api_host, prefix, scheme):
    caplog.set_level("INFO")
    app, client, headers = authenticated
    sha, oid = "a" * 40, "b" * 40
    pat = "synthetic-pat-AOF-700"
    provider_body = "external provider's internal failure"
    branch_row = {"name": "feature/slash", "commit": {"sha": sha}}
    credential = client.post(
        API + "/credentials",
        headers=headers,
        json={
            "name": "Repository PAT",
            "kind": "git",
            "secret": pat,
        },
    ).json()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        ],
    )

    def handle(request):
        assert request.url.host == api_host and request.method == "GET"
        assert pat not in str(request.url)
        parts = request.url.path.removeprefix(prefix + "/repos/team/").split("/", 1)
        repo, path = parts[0], parts[1] if len(parts) > 1 else ""
        if repo == "denied":
            return httpx.Response(403, json={"message": f"{provider_body} {pat}"})
        if repo == "redirect":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/"})
        assert request.headers.get("authorization") == (
            f"{scheme} {pat}" if repo == "private" else None
        )
        if not path:
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "branches":
            return httpx.Response(
                200,
                json=[
                    {"name": "main", "commit": {"sha": sha}},
                    branch_row,
                ],
            )
        if path == "branches/feature/slash":
            assert request.url.raw_path.endswith(b"feature%2Fslash")
            return httpx.Response(200, json=branch_row)
        if path == "branches/main":
            return httpx.Response(200, json={"name": "main", "commit": {"sha": sha}})
        if path == "commits":
            assert request.url.params["sha"] == sha
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": sha,
                        "commit": {
                            "message": "Subject\n\nExtra detail",
                            "committer": {"date": "2025-01-01T00:00:00Z"},
                        },
                    }
                ],
            )
        if path == f"commits/{sha}":
            return httpx.Response(200, json={"sha": sha})
        if path == f"git/trees/{sha}":
            assert request.url.params.get("recursive") == "1"
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {
                            "mode": "100644",
                            "type": "blob",
                            "path": "requirements.txt",
                            "size": 7,
                            "sha": oid,
                        },
                        {
                            "mode": "120000",
                            "type": "blob",
                            "path": "app/link.py",
                            "size": 7,
                            "sha": oid,
                        },
                        {
                            "mode": "100644",
                            "type": "blob",
                            "path": "app/large.py",
                            "size": MAX_FILE_BYTES + 1,
                            "sha": oid,
                        },
                    ]
                },
            )
        if path == f"git/blobs/{oid}":
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(b"fastapi").decode(),
                },
            )
        return httpx.Response(404)

    app.state.git.transport = httpx.MockTransport(handle)
    for name in ("public", "private", "denied", "redirect"):
        project = create_project(
            client,
            headers,
            f"https://{host}/team/{name}.git",
            slug=name,
            provider=host.split(".")[0],
            credential_id=None if name == "public" else credential["id"],
        )
        endpoint = PROJECTS + "/" + project["id"]
        result = client.post(endpoint + "/test-connection", headers=headers, json={})
        assert result.status_code == {"denied": 422, "redirect": 503}.get(name, 200)
        assert pat not in result.text and provider_body not in result.text
        if name == "private":
            branches = client.get(endpoint + "/branches", headers=headers)
            assert branches.json()["items"][0] == {
                "name": "feature/slash",
                "head_sha": sha,
            }
            commits = client.get(
                endpoint + "/commits",
                headers=headers,
                params={"branch": "feature/slash"},
            )
            assert commits.json()["items"][0]["subject"] == "Subject"
            scanned = client.post(
                endpoint + "/detect-stack", headers=headers, json={"version_no": 1}
            )
            assert scanned.status_code == 200, scanned.text
            assert scanned.json()["effective"]["frameworks"] == ["FastAPI"]
            assert scanned.json()["detected"]["truncated"] is True
            assert pat not in scanned.text
            private_endpoint = endpoint

    other = add_workspace(app, client)
    for suffix in ("", "/branches", "/stack-profile", "/pipeline-blueprints"):
        result = client.get(private_endpoint + suffix, headers=other)
        assert (
            result.status_code == 404 and result.json()["error"]["code"] == "NOT_FOUND"
        )
    assert client.get(PROJECTS, headers=other).json()["total"] == 0
    assert (
        client.post(
            PROJECTS,
            headers=other,
            json={
                "slug": "misbound",
                "name": "Other",
                "provider": host.split(".")[0],
                "repository_url": f"https://{host}/team/public",
                "default_branch": "main",
                "credential_id": credential["id"],
            },
        ).status_code
        == 404
    )
    assert pat not in caplog.text and provider_body not in caplog.text


def stage(key, **parameters):
    return {"key": key, "enabled": True, "parameters": parameters}


def test_blueprint_preview_and_revision_save(authenticated, repository):
    app, client, headers = authenticated
    repo, no_jenkinsfile = repository
    app.state.git.roots += (repo.parent,)
    project = create_project(client, headers, str(repo))
    endpoint = PROJECTS + "/" + project["id"]
    assert (
        client.post(
            endpoint + "/detect-stack", headers=headers, json={"version_no": 1}
        ).status_code
        == 200
    )
    url = endpoint + "/pipeline-blueprints"
    generated = {
        "existing_jenkinsfile_mode": "GENERATED",
        "stages": [
            stage("checkout"),
            stage("dependency_setup"),
            stage("lint", script="printf '%s' ok"),
            stage("unit_tests", timeout_minutes=4),
            stage("eval"),
        ],
    }
    preview = client.post(url + "/preview", headers=headers, json=generated)
    assert preview.status_code == 200, preview.text
    preview = preview.json()
    assert not preview["existing_jenkinsfile_detected"]
    assert preview["commit_sha"] == no_jenkinsfile
    rendered = preview["rendered_jenkinsfile"]
    for value in (
        "untrusted-eval",
        "/opt/aof-pybase/bin/python",
        "junit-unit.xml",
        "timeout(time: 4",
        "/opt/aof/aof_eval_runner.py",
        "--output eval_report.json",
        r"printf \'%s\' ok",
    ):
        assert value in rendered
    assert client.get(url, headers=headers).json()["total"] == 0

    saved = client.post(
        url,
        headers=headers,
        json=generated | {"expected_revision": 0, "schedule_cron": "H 5 * * *"},
    )
    assert saved.status_code == 201, saved.text
    assert (
        saved.json()["revision"] == 1
        and saved.json()["rendered_jenkinsfile"] == rendered
    )
    assert saved.json()["schedule_cron"] == "H 5 * * *"
    assert (
        client.post(
            url, headers=headers, json=generated | {"expected_revision": 0}
        ).status_code
        == 409
    )
    for stages in (
        [stage("unknown")],
        [stage("checkout"), stage("checkout")],
        [stage("unit_tests")],
        [stage("checkout"), stage("gate"), stage("deploy", script="forbidden")],
        [stage("checkout"), stage("deploy")],
        [stage("checkout", timeout_minutes=True)],
    ):
        assert (
            client.post(
                url + "/preview", headers=headers, json=generated | {"stages": stages}
            ).status_code
            == 422
        )

    content = b"\xef\xbb\xbf// Existing Jenkinsfile\r\npipeline { agent none }\n// no final newline"
    (repo / "Jenkinsfile").write_bytes(content)
    git(repo, "add", "Jenkinsfile")
    pinned = record_tree(repo, "Add Jenkinsfile", no_jenkinsfile)
    (repo / "Jenkinsfile").write_bytes(b"// uncommitted workspace change")

    with_file = client.post(url + "/preview", headers=headers, json=generated).json()
    assert (
        with_file["existing_jenkinsfile_detected"] and with_file["commit_sha"] == pinned
    )
    old_commit = client.post(
        url + "/preview",
        headers=headers,
        json=generated | {"commit_sha": no_jenkinsfile},
    ).json()
    assert not old_commit["existing_jenkinsfile_detected"]

    existing = {
        "existing_jenkinsfile_mode": "EXISTING",
        "stages": [],
        "commit_sha": pinned,
    }
    assert (
        client.post(
            url + "/preview",
            headers=headers,
            json=existing
            | {
                "commit_sha": None,
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            url + "/preview",
            headers=headers,
            json=existing
            | {
                "commit_sha": no_jenkinsfile,
            },
        ).status_code
        == 422
    )
    preview = client.post(url + "/preview", headers=headers, json=existing)
    assert preview.status_code == 200, preview.text
    assert preview.json()["rendered_jenkinsfile"].encode() == content
    saved = client.post(url, headers=headers, json=existing | {"expected_revision": 1})
    assert saved.status_code == 201, saved.text
    assert saved.json()["stage_config_json"]["commit_sha"] == pinned
    assert saved.json()["rendered_jenkinsfile"].encode() == content
    listed = client.get(url, headers=headers).json()["items"]
    assert [item["revision"] for item in listed] == [2, 1]
    assert listed[0]["rendered_jenkinsfile"].encode() == content
    assert git(repo, "show", f"{pinned}:Jenkinsfile") == content
    assert (repo / "Jenkinsfile").read_bytes() == b"// uncommitted workspace change"
    assert git(repo, "rev-parse", "HEAD").decode().strip() == pinned


def test_detector_verifies_framework_evidence():
    wid = new_id()
    ctx = AccessContext(Principal(new_id(), wid), wid, "operator", new_id())
    files = (
        SourceFile("app/fastapi.py", b'# import fastapi\ntext = "import deepeval"\n'),
        SourceFile("src/main.ts", b'import { createApp } from "vue";'),
        SourceFile("src/server.js", b'import { createServer } from "node:http";'),
        SourceFile(
            "app/agent.py",
            b'from langchain_core.tools import tool\nfrom langgraph.graph import StateGraph\nfrom llama_index import core\nimport httpx\nhttpx.post("https://host/v1/workflows/run")',
        ),
        SourceFile(
            "package.json",
            b'{"dependencies":{"react":"19"}, "devDependencies":{"vitest":"2"}, "packageManager":"pnpm@9"}',
        ),
        SourceFile(
            "tests/test_eval.py",
            b"from deepeval import assert_test\ndef test_eval(): pass\n",
        ),
        SourceFile("compose.dev.yaml", b"services: {}"),
        SourceFile("Jenkinsfile", b"// Jenkinsfile"),
    )
    detector = RuleBasedProjectDetector()
    result = detector.detect(ctx, files)
    assert result == detector.detect(
        replace(ctx, correlation_id=new_id()), tuple(reversed(files))
    )
    assert result.languages == ("JavaScript", "Python", "TypeScript")
    assert set(result.frameworks) == {
        "DeepEval",
        "Dify API",
        "Evaluation Script",
        "LangChain",
        "LangGraph",
        "LlamaIndex",
        "Node.js",
        "React",
        "Vue",
    }
    assert result.test_runners == ("Vitest",)
    assert result.package_managers == ("pnpm",)
    assert result.container_manifests == ("Docker Compose", "Jenkinsfile")
    assert [
        row["value"] for row in result.evidence if row["path"] == "app/fastapi.py"
    ] == ["Python"]


def test_python_version_file_triggers_uv_venv_in_blueprint_preview(
    authenticated, tmp_path
):
    app, client, headers = authenticated
    repo = tmp_path / "pinned-py311"
    initialize(repo)
    (repo / ".python-version").write_bytes(b"3.11\n")
    (repo / "requirements.txt").write_bytes(b"pytest\n")
    git(repo, "add", ".")
    record_tree(repo, "Pin Python 3.11 via .python-version")
    app.state.git.roots += (repo.parent,)

    project = create_project(client, headers, str(repo), slug="pinned-py311")
    endpoint = f"{PROJECTS}/{project['id']}"
    detected = client.post(
        f"{endpoint}/detect-stack", headers=headers, json={"version_no": 1}
    )
    assert detected.status_code == 200, detected.text
    evidence = {
        (item["field"], item["value"], item["path"])
        for item in detected.json()["detected"]["evidence"]
    }
    assert ("languages", "Python", ".python-version") in evidence

    preview = client.post(
        f"{endpoint}/pipeline-blueprints/preview",
        headers=headers,
        json={
            "existing_jenkinsfile_mode": "GENERATED",
            "stages": [
                stage("checkout"),
                stage("dependency_setup"),
                stage("unit_tests"),
            ],
        },
    )
    assert preview.status_code == 200, preview.text
    rendered = preview.json()["rendered_jenkinsfile"]
    assert "if [ -f .python-version ]; then uv venv --seed .venv;" in rendered
    assert (
        "else /opt/aof-pybase/bin/python -m venv --system-site-packages .venv; fi"
        in rendered
    )


def test_lockfile_not_truncated_and_manifests_prioritized():
    from app.adapters.git.files import Blob, scan_files

    # 1. Oversized lockfile (e.g. package-lock.json > 256 KiB) is recognized by name
    #    without downloading its body or spuriously setting truncated=True.
    read_paths: list[str] = []
    blobs_small = [
        Blob("frontend/package-lock.json", "oid1", MAX_FILE_BYTES + 100_000),
        Blob("frontend/package.json", "oid2", 128),
        Blob("docker-compose.yml", "oid3", 256),
    ]

    def reader(blob: Blob) -> bytes:
        read_paths.append(blob.path)
        return b"{}"

    scan_small = scan_files(blobs_small, reader)
    assert scan_small.truncated is False
    assert "frontend/package-lock.json" not in read_paths
    assert [f.path for f in scan_small.files] == [
        "docker-compose.yml",
        "frontend/package-lock.json",
        "frontend/package.json",
    ]

    # 2. When candidate source files exceed MAX_FILES, core manifests are prioritized
    #    over alphabetical app/ source files while output stays sorted and bounded.
    blobs_many = [Blob(f"app/a{i:02d}.py", f"s{i}", 16) for i in range(70)] + [
        Blob("requirements.txt", "req", 32),
        Blob("docker-compose.yml", "dc", 32),
    ]
    scan_many = scan_files(blobs_many, lambda _b: b"pass\n")
    paths_many = [f.path for f in scan_many.files]
    assert scan_many.truncated is True
    assert len(paths_many) == MAX_FILES
    assert paths_many == sorted(paths_many)
    assert "requirements.txt" in paths_many and "docker-compose.yml" in paths_many


def test_concurrent_branches_and_commits_do_not_hit_sqlite_busy(
    authenticated, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone
    from app.adapters.protocols import Branch, Commit, Page as AdapterPage

    app, client, headers = authenticated
    monkeypatch.setattr(
        "app.core.security_guards.socket.getaddrinfo",
        lambda host, port, *a, **k: [(0, 0, 0, "", ("93.184.216.34", port))],
    )
    cred = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "gitee-pat", "kind": "gitee", "secret": "gitee-test-token"},
    )
    assert cred.status_code == 201, cred.text
    created = client.post(
        PROJECTS,
        headers=headers,
        json={
            "slug": "concurrent-sqlite",
            "name": "Concurrent SQLite",
            "provider": "gitee",
            "repository_url": "https://gitee.com/example/concurrent-demo.git",
            "default_branch": "main",
            "credential_id": cred.json()["id"],
        },
    )
    assert created.status_code == 201, created.text
    pid = created.json()["id"]

    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        app.state.git,
        "branches",
        lambda ctx, repo, page: AdapterPage((Branch("main", "a" * 40),), 1, 1, 20),
    )
    monkeypatch.setattr(
        app.state.git,
        "commits",
        lambda ctx, repo, branch, page: AdapterPage(
            (Commit("a" * 40, "test commit", now),), 1, 1, 20
        ),
    )

    def hit(endpoint: str) -> int:
        res = client.get(f"{PROJECTS}/{pid}/{endpoint}", headers=headers)
        return res.status_code

    endpoints = ["branches", "commits?branch=main&page_size=20"] * 8
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(hit, endpoints))
    assert statuses == [200] * len(endpoints)


