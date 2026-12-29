"""Phase 6 v1.1 verification: port/Compose detection, Compose security guard,
configurable probes (/ready optional), encrypted .env bundles & redaction,
private GitHub/Gitee Jenkins checkout, REMOTE_SSH_COMPOSE, and signed Webhooks (AC21-AC26).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx
import pytest

from app.adapters.deploy import JenkinsComposeDeploymentAdapter
from app.adapters.deploy.compose_guard import validate_repo_compose
from app.adapters.detector import RuleBasedProjectDetector
from app.adapters.protocols import SourceFile
from app.core.context import AccessContext, Principal
from app.domains.pipelines.journal import redactor_for
from app.reconciliation import reconcile_once
from app.models.base import new_id
from test_projects_and_blueprints import create_project, git, initialize, record_tree

API = "/api/v1"


def test_ac21_port_and_compose_detection_and_override(authenticated, tmp_path):
    _, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    ctx = AccessContext(Principal(new_id(), wid), wid, "operator", new_id())
    detector = RuleBasedProjectDetector()

    compose_yaml = b"""
services:
  mysql:
    image: mysql:8.0
    ports: ["3306:3306"]
  redis:
    image: redis:7-alpine
    ports: ["6379:6379"]
  backend:
    build: ./backend
    expose: ["8008"]
  nginx:
    image: nginx:1.27-alpine
    ports:
      - "127.0.0.1:18088:80/tcp"
    depends_on: [backend]
"""
    detected = detector.detect(
        ctx,
        (
            SourceFile("docker-compose.yml", compose_yaml),
            SourceFile("backend/Dockerfile", b"FROM python:3.12-slim\nEXPOSE 8008\n"),
            SourceFile("backend/app.py", b"import fastapi\n"),
        ),
    )
    assert detected.detected_port == 80
    assert detected.entry_service == "nginx"
    assert detected.compose_files == ("docker-compose.yml",)
    assert set(detected.compose_services) == {"mysql", "redis", "backend", "nginx"}

    # Dockerfile EXPOSE fallback when no Compose file exists
    df_only = detector.detect(
        ctx, (SourceFile("Dockerfile", b"FROM node:22-alpine\nEXPOSE 3000/tcp\n"),)
    )
    assert df_only.detected_port == 3000
    assert df_only.entry_service is None

    # Default 8080 fallback when neither Compose nor Dockerfile declares a port
    default_only = detector.detect(ctx, (SourceFile("main.py", b"print('ok')\n"),))
    assert default_only.detected_port == 8080

    # End-to-end API detection + user override persistence
    repo = tmp_path / "multi-stack"
    repo.mkdir()
    (repo / "docker-compose.yml").write_bytes(compose_yaml)
    (repo / "Dockerfile").write_bytes(b"FROM python:3.12-slim\nEXPOSE 8008\n")
    initialize(repo)
    git(repo, "add", ".")
    record_tree(repo, "Initial multi-container stack")
    authenticated[0].state.git.roots += (repo.parent,)

    proj = create_project(client, headers, str(repo))
    pid = proj["id"]
    det_res = client.post(
        f"{API}/projects/{pid}/detect-stack",
        headers=headers,
        json={"version_no": proj["version_no"]},
    )
    assert det_res.status_code == 200, det_res.text
    body = det_res.json()
    assert body["detected"]["detected_port"] == 80
    assert body["effective"]["container_port"] == 80
    assert body["effective"]["entry_service"] == "nginx"

    ovr = client.put(
        f"{API}/projects/{pid}/stack-profile",
        headers=headers,
        json={
            "version_no": body["version_no"],
            "overrides": {"container_port": 8008, "entry_service": "backend"},
        },
    )
    assert ovr.status_code == 200, ovr.text
    assert ovr.json()["effective"]["container_port"] == 8008
    assert ovr.json()["effective"]["entry_service"] == "backend"


def test_ac23_ac25_compose_guard_and_encrypted_env_redaction(authenticated, monkeypatch):
    app, client, headers = authenticated
    monkeypatch.setattr(
        "app.core.security_guards.socket.getaddrinfo",
        lambda host, port, *a, **k: [(0, 0, 0, "", ("93.184.216.34", port))],
    )
    wid = headers["X-Workspace-Id"]
    me = client.get(f"{API}/auth/me", headers=headers).json()
    ctx = AccessContext(Principal(me["principal"]["id"], wid), wid, "admin", new_id())

    safe_compose = """
services:
  nginx:
    image: nginx:1.27-alpine
    ports: ["18089:80"]
    volumes:
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
  backend:
    build: ./backend
    volumes:
      - app_storage:/var/lib/storage
      - /data/models/bge-m3:/models/bge-m3:ro
volumes:
  app_storage: {}
"""
    # Unapproved host bind mount /data/models/bge-m3 rejected by default
    with pytest.raises(ValueError, match="allowed_bind_prefixes"):
        validate_repo_compose(safe_compose, "nginx", ())

    # Approved prefix /data/models permits /data/models/bge-m3
    parsed = validate_repo_compose(safe_compose, "nginx", ("/data/models",))
    assert "nginx" in parsed["services"]

    # Escape primitives unconditionally blocked
    for unsafe in (
        "services:\n  app:\n    image: alpine\n    privileged: true\n",
        "services:\n  app:\n    image: alpine\n    network_mode: host\n",
        "services:\n  app:\n    image: alpine\n    cap_add: [SYS_ADMIN]\n",
        "services:\n  app:\n    image: alpine\n    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n",
        "services:\n  app:\n    image: alpine\n    volumes: ['../../etc/passwd:/etc/passwd']\n",
    ):
        with pytest.raises(ValueError):
            validate_repo_compose(unsafe, "app", ("/data/models",))

    # Create project & REPO_COMPOSE environment with encrypted .env secrets & optional /ready
    proj = client.post(
        f"{API}/projects",
        headers=headers,
        json={
            "slug": f"env-sec-{uuid4().hex[:6]}",
            "name": "Encrypted Env Project",
            "provider": "github",
            "repository_url": "https://github.com/octocat/Hello-World",
            "default_branch": "main",
        },
    )
    assert proj.status_code == 201, proj.text
    pid = proj.json()["id"]

    ds_key = "sk-DeepSeekLiveSecret987654"
    db_pass = "MysqlProdPass_654321"
    env_res = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "staging-compose",
            "require_manual_approval": False,
            "deploy_mode": "REPO_COMPOSE",
            "target_type": "LOCAL_COMPOSE",
            "compose_file": "docker-compose.yml",
            "entry_service": "nginx",
            "container_port": 80,
            "probe_mode": "HTTP",
            "health_path": "/healthz",
            "env_vars": {"DEEPSEEK_API_KEY": ds_key, "MYSQL_PASSWORD": db_pass},
            "allowed_bind_prefixes": ["/data/models", "/opt/storage"],
        },
    )
    assert env_res.status_code == 201, env_res.text
    env_body = env_res.json()
    assert env_body["ready_path"] is None
    assert env_body["env_keys"] == ["DEEPSEEK_API_KEY", "MYSQL_PASSWORD"]
    assert ds_key not in env_res.text and db_pass not in env_res.text

    # Redactor automatically scrubs all encrypted .env values, including after rotation!
    redactor = redactor_for(app.state, ctx)
    assert redactor.redact(f"key={ds_key} db={db_pass}") == "key=******** db=********"

    new_jwt = "JwtRotatedSecret_112233"
    patch_res = client.patch(
        f"{API}/environments/{env_body['id']}",
        headers=headers,
        json={
            "version_no": env_body["version_no"],
            "container_port": 8008,
            "env_vars": {"ADMIN_JWT_SECRET": new_jwt},
            "env_vars_mode": "REPLACE",
        },
    )
    assert patch_res.status_code == 200, patch_res.text
    assert patch_res.json()["container_port"] == 8008
    assert patch_res.json()["env_keys"] == ["ADMIN_JWT_SECRET"]
    redactor_after = redactor_for(app.state, ctx)
    assert redactor_after.redact(f"old={ds_key} new={new_jwt}") == "old=******** new=********"

    # Non-secret plain .env config values must NOT be over-redacted into global logs/reports,
    # while credentialed DSNs and high-entropy opaque secrets still get scrubbed!
    opaque_secret = "Xy9$kL2mP8qR4tV7wZ1n"
    redis_dsn = "redis://:SuperSecret99@redis:6379/0"
    patch_mixed = client.patch(
        f"{API}/environments/{env_body['id']}",
        headers=headers,
        json={
            "version_no": patch_res.json()["version_no"],
            "env_vars": {
                "LLM_PROVIDER": "deepseek",
                "DEEPSEEK_MODEL": "deepseek-flash",
                "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
                "BGE_M3_MODEL_PATH": "/opt/demo-agent/models/bge-m3",
                "ENABLE_AUTH": "true",
                "DEEPSEEK_API_KEY": ds_key,
                "REDIS_URL": redis_dsn,
                "CUSTOM_OPAQUE": opaque_secret,
            },
        },
    )
    assert patch_mixed.status_code == 200, patch_mixed.text
    redactor_mixed = redactor_for(app.state, ctx)
    sample = (
        f"provider=deepseek model=deepseek-flash url=https://api.deepseek.com "
        f"path=/opt/demo-agent/models/bge-m3 enabled=true key={ds_key} "
        f"redis={redis_dsn} custom={opaque_secret}"
    )
    assert redactor_mixed.redact(sample) == (
        "provider=deepseek model=deepseek-flash url=https://api.deepseek.com "
        "path=/opt/demo-agent/models/bge-m3 enabled=true key=******** "
        "redis=******** custom=********"
    )


def test_ac24_ac26_private_git_checkout_remote_ssh_and_signed_webhooks(
    authenticated, tmp_path, monkeypatch
):
    app, client, headers = authenticated
    monkeypatch.setattr(
        "app.core.security_guards.socket.getaddrinfo",
        lambda host, port, *a, **k: [(0, 0, 0, "", ("93.184.216.34", port))],
    )

    # 1. Create Gitee PAT, SSH private key, Webhook secret, and Jenkins credentials
    gitee_pat = "gitee_pat_PrivateRepoToken12345"
    git_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "gitee-pat", "kind": "gitee", "secret": gitee_pat},
    ).json()
    ssh_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA=\n-----END OPENSSH PRIVATE KEY-----"
    ssh_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "staging-ssh", "kind": "ssh", "secret": ssh_key},
    ).json()
    hook_secret = "GiteeWebhookSigningSecret_2026"
    hook_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "gitee-hook", "kind": "webhook", "secret": hook_secret},
    ).json()
    j_cred = client.post(
        f"{API}/credentials",
        headers=headers,
        json={"name": "j-admin", "kind": "jenkins", "secret": "admin:jtoken"},
    ).json()
    assert (
        client.put(
            f"{API}/settings/jenkins",
            headers=headers,
            json={"url": "https://jenkins.example.com", "credential_id": j_cred["id"]},
        ).status_code
        == 200
    )

    # Mock Git provider for private Gitee repo
    sha = "d" * 40
    sha2 = "e" * 40

    def mock_git(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p.endswith("/oschina/private-agent"):
            return httpx.Response(200, json={"default_branch": "main"})
        if p.endswith("/branches/main"):
            return httpx.Response(200, json={"name": "main", "commit": {"sha": sha}})
        if p.endswith("/branches"):
            return httpx.Response(200, json=[{"name": "main", "commit": {"sha": sha}}])
        if p.endswith(f"/commits/{sha}") or p.endswith(f"/commits/{sha2}"):
            c_sha = sha2 if p.endswith(sha2) else sha
            return httpx.Response(
                200,
                json={
                    "sha": c_sha,
                    "commit": {
                        "message": "feat: multi-container agent",
                        "committer": {"date": "2026-12-12T00:00:00Z"},
                    },
                },
            )
        if p.endswith("/commits"):
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": sha,
                        "commit": {
                            "message": "feat: multi-container agent",
                            "committer": {"date": "2026-12-12T00:00:00Z"},
                        },
                    }
                ],
            )
        if "/git/trees/" in p:
            return httpx.Response(200, json={"tree": [], "truncated": False})
        raise AssertionError(f"Unhandled mock Git path: {req.method} {p}")

    git_transport = httpx.MockTransport(mock_git)
    app.state.git.transport = git_transport

    proj = client.post(
        f"{API}/projects",
        headers=headers,
        json={
            "slug": "private-gitee-agent",
            "name": "Private Gitee Multi-Container Agent",
            "provider": "gitee",
            "repository_url": "https://gitee.com/oschina/private-agent",
            "default_branch": "main",
            "credential_id": git_cred["id"],
        },
    )
    assert proj.status_code == 201, proj.text
    pid = proj.json()["id"]
    pver = proj.json()["version_no"]

    bp = client.post(
        f"{API}/projects/{pid}/pipeline-blueprints",
        headers=headers,
        json={
            "expected_revision": 0,
            "existing_jenkinsfile_mode": "GENERATED",
            "branch": "main",
            "stages": [
                {"key": "checkout", "enabled": True, "parameters": {"timeout_minutes": 5}},
                {"key": "unit_tests", "enabled": True, "parameters": {"timeout_minutes": 5}},
            ],
        },
    )
    assert bp.status_code == 201, bp.text
    bp_id = bp.json()["id"]

    # Create REMOTE_SSH_COMPOSE environment
    remote_env = client.post(
        f"{API}/projects/{pid}/environments",
        headers=headers,
        json={
            "name": "prod-ssh-staging",
            "require_manual_approval": False,
            "deploy_mode": "REPO_COMPOSE",
            "target_type": "REMOTE_SSH_COMPOSE",
            "compose_file": "docker-compose.yml",
            "entry_service": "nginx",
            "container_port": 80,
            "probe_mode": "HTTP",
            "health_path": "/health",
            "env_vars": {"DEEPSEEK_API_KEY": "sk-RemoteSecret777"},
            "ssh_host": "203.0.113.10",
            "ssh_port": 22,
            "ssh_user": "ubuntu",
            "ssh_credential_id": ssh_cred["id"],
            "ssh_known_hosts": "203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestHostKeyFingerprint",
            "remote_deploy_dir": "/opt/agentopsflow/private-agent",
        },
    )
    assert remote_env.status_code == 201, remote_env.text
    env_id = remote_env.json()["id"]

    # Bind Webhook secret & auto-deploy environment onto project
    patched = client.patch(
        f"{API}/projects/{pid}",
        headers=headers,
        json={
            "version_no": pver,
            "webhook_credential_id": hook_cred["id"],
            "webhook_branch_filter": "main",
            "webhook_blueprint_id": bp_id,
            "auto_deploy_environment_id": env_id,
        },
    )
    assert patched.status_code == 200, patched.text

    # 2. Test Gitee Webhook: reject forged signature (401), ignore non-main branch, accept HMAC Push & replay idempotently
    push_payload = json.dumps({"ref": "refs/heads/main", "after": sha, "hook_id": 99}).encode()
    forged = client.post(
        f"{API}/webhooks/gitee/{pid}",
        content=push_payload,
        headers={"X-Gitee-Event": "Push Hook", "X-Gitee-Token": "wrong-token"},
    )
    assert forged.status_code == 401

    ts_ms = str(int(time.time() * 1000))
    valid_gitee_sig = base64.b64encode(
        hmac.new(
            hook_secret.encode(),
            f"{ts_ms}\n{hook_secret}".encode(),
            hashlib.sha256,
        ).digest()
    ).decode()
    feature_push = json.dumps({"ref": "refs/heads/feature-x", "after": sha}).encode()
    ignored = client.post(
        f"{API}/webhooks/gitee/{pid}",
        content=feature_push,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": valid_gitee_sig,
        },
    )
    assert ignored.status_code == 200 and ignored.json()["triggered"] is False

    accepted = client.post(
        f"{API}/webhooks/gitee/{pid}",
        content=push_payload,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": valid_gitee_sig,
            "X-Gitee-Delivery": "delivery-gitee-001",
        },
    )
    assert accepted.status_code == 202, accepted.text
    run_id = accepted.json()["run_id"]
    assert accepted.json()["run"]["trigger_type"] == "WEBHOOK"

    replayed = client.post(
        f"{API}/webhooks/gitee/{pid}",
        content=push_payload,
        headers={
            "X-Gitee-Event": "Push Hook",
            "X-Gitee-Timestamp": ts_ms,
            "X-Gitee-Token": valid_gitee_sig,
            "X-Gitee-Delivery": "delivery-gitee-001",
        },
    )
    assert replayed.status_code == 202 and replayed.json()["run_id"] == run_id

    # Also verify GitHub X-Hub-Signature-256 HMAC merged PR webhook
    gh_pr_payload = json.dumps(
        {
            "action": "closed",
            "pull_request": {
                "merged": True,
                "merge_commit_sha": "e" * 40,
                "base": {"ref": "main"},
            },
        }
    ).encode()
    gh_sig = (
        "sha256="
        + hmac.new(hook_secret.encode(), gh_pr_payload, hashlib.sha256).hexdigest()
    )
    assert (
        client.post(
            f"{API}/webhooks/github/{pid}",
            content=gh_pr_payload,
            headers={
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "gh-deliv-1",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
        ).status_code
        == 401
    )
    gh_ok = client.post(
        f"{API}/webhooks/github/{pid}",
        content=gh_pr_payload,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "gh-deliv-1",
            "X-Hub-Signature-256": gh_sig,
        },
    )
    assert gh_ok.status_code == 202 and gh_ok.json()["triggered"] is True

    # 3. Reconcile CI + Auto-Deploy -> verify Jenkins receives private Git credential sync + SSH CD job without raw secrets in job XML!
    synced_creds: list[tuple[str, str]] = []
    created_jobs: dict[str, str] = {}
    queue_to_build: dict[str, tuple[str, int, str]] = {}
    build_tokens: dict[tuple[str, int], str] = {}
    seq = 0

    def mock_jenkins(req: httpx.Request) -> httpx.Response:
        nonlocal seq
        p = req.url.path
        if p == "/crumbIssuer/api/json" or p == "/computer/trusted-cd-1/api/json":
            return httpx.Response(404)
        if p.startswith("/credentials/store/system/domain/_/credential/") and p.endswith("/config.xml"):
            return httpx.Response(404)
        if p == "/credentials/store/system/domain/_/createCredentials":
            root = ET.fromstring(req.content)
            synced_creds.append((root.findtext("id") or "", root.findtext("username") or ""))
            return httpx.Response(200)
        if p.endswith("/config.xml"):
            if req.method == "GET":
                name = p.split("/")[2]
                return httpx.Response(200 if name in created_jobs else 404)
            return httpx.Response(200)
        if p == "/createItem":
            name = req.url.params["name"]
            xml = ET.fromstring(req.content)
            created_jobs[name] = xml.findtext("definition/script") or ""
            return httpx.Response(200)
        if p.endswith("/buildWithParameters"):
            job = p.split("/")[2]
            from urllib.parse import parse_qs

            token = parse_qs(req.content.decode())["CLIENT_RUN_TOKEN"][0]
            seq += 1
            qid = str(10 + seq)
            queue_to_build[qid] = (job, seq, token)
            build_tokens[(job, seq)] = token
            return httpx.Response(201, headers={"Location": f"/queue/item/{qid}/"})
        if p.startswith("/queue/item/") and p.endswith("/api/json"):
            qid = p.split("/")[3]
            _, bnum, _ = queue_to_build[qid]
            return httpx.Response(200, json={"executable": {"number": bnum}})
        if p.endswith("/api/json") and p.startswith("/job/") and p.split("/")[3].isdigit():
            job = p.split("/")[2]
            bnum = int(p.split("/")[3])
            tok = build_tokens.get((job, bnum), "")
            return httpx.Response(
                200,
                json={
                    "building": False,
                    "result": "SUCCESS",
                    "timestamp": 1700000000000,
                    "duration": 1000,
                    "actions": [{"parameters": [{"name": "CLIENT_RUN_TOKEN", "value": tok}]}],
                },
            )
        if p.endswith("/wfapi/describe"):
            job = p.split("/")[2]
            if job.startswith("aof-cd-"):
                return httpx.Response(
                    200,
                    json={
                        "stages": [
                            {"name": "deploy", "status": "SUCCESS"},
                            {"name": "verify-health", "status": "SUCCESS"},
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "stages": [
                        {"name": "checkout", "status": "SUCCESS"},
                        {"name": "unit_tests", "status": "SUCCESS"},
                    ]
                },
            )
        if p.endswith("/logText/progressiveText"):
            start = int(req.url.params.get("start", "0"))
            body = b"ok\n" if start == 0 else b""
            return httpx.Response(200, content=body, headers={"X-Text-Size": "3"})
        if p.endswith("/testReport/api/json"):
            return httpx.Response(
                200,
                json={"passCount": 1, "failCount": 0, "skipCount": 0, "suites": []},
            )
        if p.endswith("/artifact/marker.txt"):
            return httpx.Response(404)
        raise AssertionError(f"Unhandled mock Jenkins path: {req.method} {p}")

    j_transport = httpx.MockTransport(mock_jenkins)
    app.state.ci.transport = j_transport
    app.state.deployment_provider = JenkinsComposeDeploymentAdapter(
        app.state.sessions, app.state.secrets, j_transport
    )

    for _ in range(6):
        reconcile_once(app)

    # Verify private Git credential synced with 'oauth2' for Gitee and injected ONLY via withCredentials
    assert any(cid.startswith("aof-git-") and user == "oauth2" for cid, user in synced_creds)
    ci_scripts = [s for name, s in created_jobs.items() if not name.startswith("aof-cd-")]
    assert ci_scripts and "withCredentials" in ci_scripts[0] and "GIT_ASKPASS" in ci_scripts[0]
    assert gitee_pat not in ci_scripts[0]

    # Verify auto-deploy triggered REMOTE_SSH_COMPOSE release and settled HEALTHY with zero plaintext SSH key or .env secret in job script!
    cd_scripts = [s for name, s in created_jobs.items() if name.startswith("aof-cd-")]
    assert len(cd_scripts) >= 1
    assert "AOF_SSH_KEY_B64" in cd_scripts[0] and "AOF_ENV_B64" in cd_scripts[0]
    assert "sk-RemoteSecret777" not in cd_scripts[0] and "PRIVATE KEY" not in cd_scripts[0]

    releases_list = client.get(f"{API}/projects/{pid}/releases", headers=headers).json()["items"]
    auto_rel = next(r for r in releases_list if r["pipeline_run_id"] == run_id)
    assert auto_rel["status"] == "HEALTHY"
    assert auto_rel["image_tag"] == f"repo-compose:{sha[:12]}"


def test_nonempty_sqlite_upgrade_downgrade_0001_0002(tmp_path):
    """Regression test for ISS-011: populated v1.0 SQLite DB with active Releases referencing
    deployment_environments and projects must upgrade 0001 -> 0002, pass foreign_key_check,
    and support downgrade/re-upgrade without IntegrityError."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    import sqlite3
    import uuid

    db_file = tmp_path / "populated_v1.db"
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "0001")
    wid = str(uuid.uuid4())
    pid = str(uuid.uuid4())
    bpid = str(uuid.uuid4())
    polid = str(uuid.uuid4())
    runid = str(uuid.uuid4())
    envid = str(uuid.uuid4())
    relid = str(uuid.uuid4())
    now = "2026-12-12T00:00:00+00:00"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO workspaces (id, slug, name, jenkins_settings_json, model_settings_json, created_at) "
            "VALUES (?, 'default', 'Default', '{}', '{}', ?)",
            (wid, now),
        )
        conn.execute(
            "INSERT INTO projects (id, workspace_id, slug, name, provider, repository_url, default_branch, status, stack_overrides_json, version_no, created_at) "
            "VALUES (?, ?, 'demo', 'Demo', 'local', '/mnt/demo-repos/demo', 'main', 'ACTIVE', '{}', 1, ?)",
            (pid, wid, now),
        )
        conn.execute(
            "INSERT INTO pipeline_blueprints (id, workspace_id, project_id, revision, existing_jenkinsfile_mode, stage_config_json, template_version, rendered_jenkinsfile, version_no, created_at) "
            "VALUES (?, ?, ?, 1, 'GENERATED', '[]', 'v1', 'pipeline {}', 1, ?)",
            (bpid, wid, pid, now),
        )
        conn.execute(
            "INSERT INTO quality_gate_policies (id, workspace_id, project_id, revision, enabled, block_warning, rules_json, created_at) "
            "VALUES (?, ?, ?, 1, 0, 0, '{}', ?)",
            (polid, wid, pid, now),
        )
        conn.execute(
            "INSERT INTO pipeline_runs (id, workspace_id, project_id, blueprint_id, policy_id, trigger_type, branch, commit_sha, client_run_token, parameters_json, status, version_no, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'MANUAL', 'main', ?, 'tok-1', '{}', 'SUCCEEDED', 1, ?)",
            (runid, wid, pid, bpid, polid, "a" * 40, now),
        )
        conn.execute(
            "INSERT INTO deployment_environments (id, workspace_id, project_id, name, compose_project_name, require_manual_approval, version_no, created_at) "
            "VALUES (?, ?, ?, 'staging', 'aof-demo-staging', 0, 1, ?)",
            (envid, wid, pid, now),
        )
        conn.execute(
            "INSERT INTO releases (id, workspace_id, project_id, environment_id, pipeline_run_id, commit_sha, image_tag, image_digest, client_run_token, status, is_rollback, version_no, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'demo:1', ?, 'rel-tok-1', 'HEALTHY', 0, 1, ?)",
            (relid, wid, pid, envid, runid, "a" * 40, "b" * 64, now),
        )
        conn.commit()
    finally:
        conn.close()

    # Upgrade 0001 -> 0002 on populated DB, downgrade 0002 -> 0001, and re-upgrade 0001 -> 0002!
    command.upgrade(cfg, "0002")
    conn = sqlite3.connect(db_file)
    try:
        row = conn.execute(
            "SELECT deploy_mode, ready_path FROM deployment_environments WHERE id = ?",
            (envid,),
        ).fetchone()
        assert row == ("MANAGED_IMAGE", "/ready")
    finally:
        conn.close()
    command.downgrade(cfg, "0001")
    command.upgrade(cfg, "0002")
