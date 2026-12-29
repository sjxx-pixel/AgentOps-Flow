"""Tests for v1.7 CI/CD Onboarding Readiness engine, REST API, and MCP `get_project_readiness` tool."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.main import create_app
from app.models import (
    DeploymentEnvironment,
    EvalDataset,
    PipelineBlueprint,
    Workspace,
)


def _git(repo_dir: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True)


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "ci@example.com")
    _git(repo_dir, "config", "user.name", "CI")


def _commit_all(repo_dir: Path, msg: str) -> None:
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-m", msg)


def _make_app(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path}/readiness.db",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        local_git_roots=(tmp_path / "repos",),
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
    )
    app = create_app(settings)
    return app, settings


def _login(client: TestClient, app, settings: Settings) -> tuple[str, dict[str, str]]:
    ws_id = app.state.bootstrap_workspace_id
    password = (settings.secret_key_file.parent / "bootstrap_admin_secret.txt").read_text()
    headers = {"X-Workspace-Id": ws_id}
    res = client.post(
        "/api/v1/auth/login",
        headers=headers,
        json={"subject": settings.bootstrap_admin_subject, "password": password},
    )
    assert res.status_code == 200
    headers["Authorization"] = "Bearer " + res.json()["access_token"]
    return ws_id, headers


def test_readiness_local_only_tracked_dotenv_compose_guard_and_templates(tmp_path):
    repo_dir = tmp_path / "repos" / "bare-app"
    _init_repo(repo_dir)
    (repo_dir / "app.py").write_text("print('hello')\n", encoding="utf-8")
    (repo_dir / ".env").write_text(
        "SUPER_SECRET=sk-TrackedDotenvCanary999\n", encoding="utf-8"
    )
    _commit_all(repo_dir, "initial bare commit with tracked .env")

    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        _, headers = _login(client, app, settings)

        # 1. LOCAL_ONLY project -> git_binding is USER_INPUT_IN_CHAT and starter templates returned.
        loc = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"slug": "local-only-demo", "name": "Local Only Demo"},
        )
        assert loc.status_code == 201, loc.text
        local_pid = loc.json()["id"]
        loc_r = client.get(
            f"/api/v1/projects/{local_pid}/readiness?target=cd_local_compose&enable_eval=true",
            headers=headers,
        )
        assert loc_r.status_code == 200, loc_r.text
        loc_body = loc_r.json()
        assert loc_body["source_kind"] == "LOCAL_ONLY"
        assert loc_body["overall_status"] == "BLOCKED"
        chat_ids = {c["id"] for c in loc_body["action_groups"]["user_input_in_chat"]}
        assert "git_binding" in chat_ids
        tpl_paths = {t["path"] for t in loc_body["recommended_templates"]}
        assert {"Dockerfile", "docker-compose.yml"}.issubset(tpl_paths)
        # While git_binding is BLOCKED on LOCAL_ONLY projects, never emit broken /pipeline or /deployments console_path
        loc_checks = {c["id"]: c for c in loc_body["checks"]}
        assert loc_checks["git_binding"]["console_path"] == f"/projects/{local_pid}"
        assert loc_checks["pipeline_blueprint"]["console_path"] is None
        assert loc_checks["deployment_environment"]["console_path"] is None
        assert loc_checks["eval_blueprint_stage"]["console_path"] is None
        for chk in loc_body["checks"]:
            cpath = chk.get("console_path") or ""
            assert not cpath.endswith("/pipeline"), chk
            assert not cpath.endswith("/deployments"), chk

        # 2. Bare Git project with tracked .env -> blocks dotenv_hygiene, zero secret leakage.
        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={
                "slug": "bare-app",
                "name": "Bare App",
                "provider": "local",
                "repository_url": str(repo_dir),
                "default_branch": "main",
            },
        )
        assert proj.status_code == 201, proj.text
        pid = proj.json()["id"]

        r1 = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose",
            headers=headers,
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert "sk-TrackedDotenvCanary999" not in json.dumps(body1)
        checks1 = {c["id"]: c for c in body1["checks"]}
        assert checks1["dockerfile"]["status"] == "BLOCKED"
        assert checks1["compose_manifest"]["status"] == "BLOCKED"
        assert checks1["dotenv_hygiene"]["status"] == "BLOCKED"
        assert checks1["dotenv_hygiene"]["sensitive"] is True
        assert any(m["id"] == "dotenv_hygiene" for m in body1["missing_sensitive_items"])

        # 3. Add unsafe docker-compose.yml (privileged: true) + .env.example + remove .env ->
        #    compose_guard dry-run blocks BEFORE first push AND reports missing env keys!
        (repo_dir / ".env").unlink()
        (repo_dir / ".gitignore").write_text(".env\n", encoding="utf-8")
        (repo_dir / ".env.example").write_text(
            "REDIS_PASS=changeme\nAPP_ENV=staging\n", encoding="utf-8"
        )
        (repo_dir / "docker-compose.yml").write_text(
            "services:\n"
            "  api:\n"
            "    build: .\n"
            "    privileged: true\n"
            "    environment:\n"
            "      - DB_PASSWORD=${DB_PASSWORD}\n"
            "      - API_SECRET=${API_SECRET:?required}\n"
            "      - LOG_LEVEL=${LOG_LEVEL:-info}\n",
            encoding="utf-8",
        )
        _commit_all(repo_dir, "unsafe compose and env.example")

        r2 = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose",
            headers=headers,
        )
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        checks2 = {c["id"]: c for c in body2["checks"]}
        assert checks2["dotenv_hygiene"]["status"] == "PASS"
        assert checks2["compose_guard"]["status"] == "BLOCKED"
        assert checks2["compose_guard"]["action_owner"] == "AGENT_AUTO_FIX"
        assert "privileged" in checks2["compose_guard"]["summary"].lower()

        env_sens = next(
            m for m in body2["missing_sensitive_items"] if m["id"] == "env_bundle_keys"
        )
        assert env_sens["missing_keys"] == ["API_SECRET", "DB_PASSWORD", "REDIS_PASS"]
        assert env_sens["console_path"] == f"/projects/{pid}/deployments"
        # LOG_LEVEL has a default value and APP_ENV has a concrete value, so neither is forced missing
        assert "LOG_LEVEL" not in env_sens["missing_keys"]
        assert "APP_ENV" not in env_sens["missing_keys"]


def test_readiness_env_bundle_key_diff_cascade_switches_ssh_and_mcp_tool(tmp_path):
    repo_dir = tmp_path / "repos" / "ready-app"
    _init_repo(repo_dir)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "ready-app"\ndependencies = ["fastapi"]\n', encoding="utf-8"
    )
    (repo_dir / "app.py").write_text(
        'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/health")\ndef health(): return {"ok": True}\n',
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_health.py").write_text(
        "def test_ok(): assert True\n", encoding="utf-8"
    )
    (repo_dir / "Dockerfile").write_text(
        "FROM python:3.12-slim\nEXPOSE 8000\n", encoding="utf-8"
    )
    (repo_dir / ".dockerignore").write_text(".git\n.env\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text(".env\n", encoding="utf-8")
    (repo_dir / ".env.example").write_text(
        "DB_PASSWORD=changeme\nAPI_SECRET=replace_me\n", encoding="utf-8"
    )
    (repo_dir / "docker-compose.yml").write_text(
        "services:\n"
        "  api:\n"
        "    build: .\n"
        '    ports:\n      - "127.0.0.1:8000:8000"\n'
        "    environment:\n"
        "      - DB_PASSWORD=${DB_PASSWORD}\n"
        "      - API_SECRET=${API_SECRET}\n"
        "    volumes:\n"
        "      - app_data:/app/data\n"
        "volumes:\n"
        "  app_data:\n",
        encoding="utf-8",
    )
    _commit_all(repo_dir, "compliant repo ready for CI/CD")

    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={
                "slug": "ready-app",
                "name": "Ready App",
                "provider": "local",
                "repository_url": str(repo_dir),
                "default_branch": "main",
            },
        )
        assert proj.status_code == 201, proj.text
        pid = proj.json()["id"]

        # Seed PipelineBlueprint + Jenkins URL + LOCAL_COMPOSE env with partial env_bundle
        with Session(app.state.engine) as db:
            ws = db.get(Workspace, ws_id)
            assert ws is not None
            ws.jenkins_settings_json = {"url": "http://127.0.0.1:18080"}
            db.add(
                PipelineBlueprint(
                    workspace_id=ws_id,
                    project_id=pid,
                    revision=1,
                    existing_jenkinsfile_mode="GENERATED",
                    template_version="v1",
                    stage_config_json={
                        "stages": [
                            {"key": "checkout", "enabled": True},
                            {"key": "unit_tests", "enabled": True},
                        ]
                    },
                    rendered_jenkinsfile="pipeline { agent any stages { stage('test') { steps { echo 'ok' } } } }",
                )
            )
            db.commit()

        secret_db_val = "SuperSecretDbPasswordValue_NEVER_LEAK"
        env_res = client.post(
            f"/api/v1/projects/{pid}/environments",
            headers=headers,
            json={
                "name": "staging",
                "require_manual_approval": False,
                "deploy_mode": "REPO_COMPOSE",
                "target_type": "LOCAL_COMPOSE",
                "compose_file": "docker-compose.yml",
                "entry_service": "api",
                "container_port": 8000,
                "probe_mode": "HTTP",
                "health_path": "/health",
                "env_vars": {"DB_PASSWORD": secret_db_val},
            },
        )
        assert env_res.status_code == 201, env_res.text
        env_id = env_res.json()["id"]
        env_ver = env_res.json()["version_no"]

        # 1. Partial env_bundle -> flags ONLY API_SECRET missing and NEVER leaks DB_PASSWORD value!
        vw_tok = client.post(
            "/api/v1/agent-tokens",
            headers=headers,
            json={"name": "Readiness Viewer", "role": "viewer"},
        ).json()["token"]

        mcp_r1 = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {vw_tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_project_readiness",
                    "arguments": {
                        "project_id": pid,
                        "target": "cd_local_compose",
                        "enable_eval": False,
                        "enable_repair": False,
                    },
                },
            },
        )
        assert mcp_r1.status_code == 200, mcp_r1.text
        assert secret_db_val not in mcp_r1.text
        sc1 = mcp_r1.json()["result"]["structuredContent"]
        assert sc1["overall_status"] == "BLOCKED"
        chk1 = {c["id"]: c for c in sc1["checks"]}
        assert chk1["compose_guard"]["status"] == "PASS"
        assert chk1["health_probe"]["status"] == "PASS"
        assert chk1["env_bundle_keys"]["details"]["missing_env_keys"] == ["API_SECRET"]
        assert chk1["env_bundle_keys"]["details"]["configured_env_keys"] == ["DB_PASSWORD"]
        # Eval & Repair checks MUST be absent when switches are false
        assert "eval_dataset" not in chk1
        assert "repair_guardrails" not in chk1

        # 2. Complete env_bundle -> overall_status == READY & missing_sensitive_items == []
        patch_env = client.patch(
            f"/api/v1/environments/{env_id}",
            headers=headers,
            json={
                "version_no": env_ver,
                "env_vars": {
                    "DB_PASSWORD": secret_db_val,
                    "API_SECRET": "SuperSecretApiKey_NEVER_LEAK",
                },
            },
        )
        assert patch_env.status_code == 200, patch_env.text

        r_ready = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose",
            headers=headers,
        )
        assert r_ready.status_code == 200
        assert secret_db_val not in r_ready.text
        assert "SuperSecretApiKey_NEVER_LEAK" not in r_ready.text
        body_ready = r_ready.json()
        assert body_ready["overall_status"] == "READY"
        assert body_ready["missing_sensitive_items"] == []

        # 3. Cascade switches: enable_eval=True & enable_repair=True
        with Session(app.state.engine) as db:
            db.add(
                EvalDataset(
                    workspace_id=ws_id,
                    project_id=pid,
                    name="eval-ds",
                    sensitivity_level="INTERNAL",
                    allow_external_llm=True,
                )
            )
            db.commit()

        r_eval = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose&enable_eval=true&enable_repair=true",
            headers=headers,
        )
        assert r_eval.status_code == 200
        body_eval = r_eval.json()
        chk_eval = {c["id"]: c for c in body_eval["checks"]}
        assert chk_eval["eval_dataset"]["status"] == "BLOCKED"
        assert chk_eval["eval_blueprint_stage"]["status"] == "BLOCKED"
        assert chk_eval["eval_llm_credential"]["status"] == "BLOCKED"
        assert any(m["id"] == "eval_llm_credential" and m["console_path"] == "/settings" for m in body_eval["missing_sensitive_items"])
        assert chk_eval["repair_guardrails"]["status"] == "PASS"
        assert chk_eval["repair_guardrails"]["details"]["max_autonomous_passes_per_failure"] == 1

        # 4. Remote SSH target without SSH env -> surfaces ssh credential guidance in missing_sensitive_items
        r_ssh = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_remote_ssh",
            headers=headers,
        )
        assert r_ssh.status_code == 200
        body_ssh = r_ssh.json()
        assert body_ssh["overall_status"] == "BLOCKED"
        assert any(
            m["id"] == "ssh_target_config" and m["kind"] == "ssh" and m["console_path"] == "/settings"
            for m in body_ssh["missing_sensitive_items"]
        )
        # Ensure we didn't accidentally mutate DB (read-only check)
        with Session(app.state.engine) as db:
            envs = db.scalars(select(DeploymentEnvironment).where(DeploymentEnvironment.project_id == pid)).all()
            assert len(envs) == 1


def test_readiness_composed_engines_and_model_credential_kind(tmp_path):
    repo_dir = tmp_path / "repos" / "eval-ready"
    _init_repo(repo_dir)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "eval-ready"\ndependencies = ["fastapi"]\n', encoding="utf-8"
    )
    (repo_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    _commit_all(repo_dir, "initial eval repo")

    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={
                "slug": "eval-ready",
                "name": "Eval Ready",
                "provider": "local",
                "repository_url": str(repo_dir),
                "default_branch": "main",
            },
        )
        assert proj.status_code == 201, proj.text
        pid = proj.json()["id"]

        # 1. Deterministic-only composed engine: zero LLM credential required even with dataset!
        with Session(app.state.engine) as db:
            ws = db.get(Workspace, ws_id)
            assert ws is not None
            ws.jenkins_settings_json = {"url": "http://127.0.0.1:18080"}
            db.add(
                EvalDataset(
                    workspace_id=ws_id,
                    project_id=pid,
                    name="det-ds",
                    sensitivity_level="INTERNAL",
                    allow_external_llm=False,
                )
            )
            db.add(
                PipelineBlueprint(
                    workspace_id=ws_id,
                    project_id=pid,
                    revision=1,
                    existing_jenkinsfile_mode="GENERATED",
                    template_version="v1",
                    stage_config_json={
                        "stages": [
                            {"key": "checkout", "enabled": True},
                            {"key": "unit_tests", "enabled": True},
                            {
                                "key": "eval",
                                "enabled": True,
                                "parameters": {
                                    "engines": [
                                        {"provider": "deterministic", "enabled": True, "metrics": ["ExactMatch"]}
                                    ]
                                },
                            },
                        ]
                    },
                    rendered_jenkinsfile="pipeline {}",
                )
            )
            db.commit()

        r_det = client.get(
            f"/api/v1/projects/{pid}/readiness?target=ci_only&enable_eval=true",
            headers=headers,
        )
        assert r_det.status_code == 200, r_det.text
        chk_det = {c["id"]: c for c in r_det.json()["checks"]}
        assert chk_det["eval_blueprint_stage"]["status"] == "PASS"
        assert chk_det["eval_blueprint_stage"]["details"]["engines"] == ["deterministic"]
        assert "eval_llm_credential" not in chk_det

        # 2. Add DeepEval composed engine + allow_external_llm=True dataset + Vault credential kind="model"
        #    (verifies the 'llm' vs 'model' credential-kind consistency fix!).
        cred_resp = client.post(
            "/api/v1/credentials",
            headers=headers,
            json={"name": "Model API Key", "kind": "model", "secret": "sk-model-kind-check-123456"},
        )
        assert cred_resp.status_code == 201, cred_resp.text
        model_cred_id = cred_resp.json()["id"]

        with Session(app.state.engine) as db:
            ds = db.scalar(select(EvalDataset).where(EvalDataset.project_id == pid))
            assert ds is not None
            ds.allow_external_llm = True
            ws = db.get(Workspace, ws_id)
            assert ws is not None
            ws.model_settings_json = {
                "default_profile_id": "judge-main",
                "profiles": [
                    {
                        "id": "judge-main",
                        "name": "Judge Main",
                        "endpoint": "https://api.example.com/v1",
                        "model": "gpt-4o-mini",
                        "credential_id": model_cred_id,
                        "is_local": False,
                    }
                ],
            }
            db.add(
                PipelineBlueprint(
                    workspace_id=ws_id,
                    project_id=pid,
                    revision=2,
                    existing_jenkinsfile_mode="GENERATED",
                    template_version="v1",
                    stage_config_json={
                        "stages": [
                            {"key": "checkout", "enabled": True},
                            {"key": "unit_tests", "enabled": True},
                            {
                                "key": "eval",
                                "enabled": True,
                                "parameters": {
                                    "engines": [
                                        {"provider": "deterministic", "enabled": True},
                                        {
                                            "provider": "deepeval",
                                            "enabled": True,
                                            "version": "2.4.0",
                                            "metrics": ["Faithfulness"],
                                            "config": {"judge_profile_id": "judge-main"},
                                        },
                                    ]
                                },
                            },
                        ]
                    },
                    rendered_jenkinsfile="pipeline {}",
                )
            )
            db.commit()

        r_deep = client.get(
            f"/api/v1/projects/{pid}/readiness?target=ci_only&enable_eval=true",
            headers=headers,
        )
        assert r_deep.status_code == 200, r_deep.text
        chk_deep = {c["id"]: c for c in r_deep.json()["checks"]}
        assert chk_deep["eval_blueprint_stage"]["details"]["engines"] == ["deterministic", "deepeval"]
        assert chk_deep["eval_blueprint_stage"]["details"]["engine_versions"]["deepeval"] == "2.4.0"
        assert chk_deep["eval_llm_credential"]["status"] == "PASS"

        # 3. Restrict dataset allow_external_llm=False with non-local profile -> blocks egress!
        with Session(app.state.engine) as db:
            ds = db.scalar(select(EvalDataset).where(EvalDataset.project_id == pid))
            assert ds is not None
            ds.allow_external_llm = False
            db.commit()
        r_egress = client.get(
            f"/api/v1/projects/{pid}/readiness?target=ci_only&enable_eval=true",
            headers=headers,
        )
        assert r_egress.status_code == 200
        chk_egress = {c["id"]: c for c in r_egress.json()["checks"]}
        assert chk_egress["eval_llm_credential"]["status"] == "BLOCKED"
        assert "egress" in chk_egress["eval_llm_credential"]["summary"].lower()


def test_readiness_local_only_copy_and_hydrated_starter_templates(tmp_path):
    """Task 1: LOCAL_ONLY copy guides to Local Source Snapshot and hydrates starter templates generically."""
    import io
    import tarfile

    from app.models import (
        AuthorizedRoot,
        DevelopmentHost,
        DevelopmentService,
        LocalProjectBinding,
    )

    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        ws_id, headers = _login(client, app, settings)
        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={"slug": "local-hydrated", "name": "Local Hydrated App"},
        )
        assert proj.status_code == 201, proj.text
        pid = proj.json()["id"]

        # 1. Pre-snapshot LOCAL_ONLY readiness must NOT tell user "Attach a Git repository first"
        #    or "review git diff".
        pre = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose&enable_eval=true",
            headers=headers,
        )
        assert pre.status_code == 200, pre.text
        pre_body = pre.json()
        pre_checks = {c["id"]: c for c in pre_body["checks"]}
        for cid in ("pipeline_blueprint", "deployment_environment", "eval_blueprint_stage"):
            action_text = (pre_checks[cid].get("console_action") or "").lower()
            assert "attach a git repository first" not in action_text, pre_checks[cid]
            assert "snapshot" in action_text, pre_checks[cid]
        for step in pre_body["next_steps"]:
            assert "git diff" not in step.lower(), step

        # 2. Upload a snapshot with pyproject.toml ([optional-dependencies].web) + requirements-web.txt
        #    and NO requirements.txt, plus a bound DevelopmentService with custom uvicorn factory & port 8765.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            files = {
                "pyproject.toml": (
                    b'[project]\nname = "sample-svc"\nversion = "0.1.0"\n'
                    b'dependencies = ["pydantic"]\n'
                    b'[project.optional-dependencies]\nweb = ["fastapi", "uvicorn"]\ndev = ["pytest"]\n'
                ),
                "requirements-web.txt": b"uvicorn>=0.30\n",
                "svc_pkg/__init__.py": b"",
                "svc_pkg/server.py": (
                    b"from fastapi import FastAPI\n"
                    b"def create_app():\n"
                    b"    app = FastAPI()\n"
                    b'    @app.get("/health")\n'
                    b"    def health(): return {'ok': True}\n"
                    b"    return app\n"
                ),
            }
            for rel, data in files.items():
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        buf.seek(0)
        snap = client.post(
            f"/api/v1/projects/{pid}/snapshots/upload",
            headers=headers,
            files={"file": ("v1.tar.gz", buf.getvalue(), "application/gzip")},
            data={"label": "v1"},
        )
        assert snap.status_code == 201, snap.text

        with Session(app.state.engine) as db:
            host = DevelopmentHost(
                workspace_id=ws_id,
                name="dev-box",
                os_family="WINDOWS",
                status="ONLINE",
            )
            db.add(host)
            db.flush()
            root = AuthorizedRoot(
                workspace_id=ws_id,
                host_id=host.id,
                opaque_root_key="root-1",
                display_label="Projects",
            )
            db.add(root)
            db.flush()
            binding = LocalProjectBinding(
                workspace_id=ws_id,
                project_id=pid,
                host_id=host.id,
                authorized_root_id=root.id,
                relative_path="sample-svc",
            )
            db.add(binding)
            db.flush()
            db.add(
                DevelopmentService(
                    workspace_id=ws_id,
                    binding_id=binding.id,
                    name="backend-api",
                    service_kind="BACKEND",
                    relative_root=".",
                    launch_profile_json={
                        "executable": "D:\\secret-host\\sample\\.venv\\Scripts\\python.exe",
                        "args": ["-m", "uvicorn", "svc_pkg.server:create_app", "--factory"],
                        "port": 8765,
                    },
                )
            )
            db.commit()

        post = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose",
            headers=headers,
        )
        assert post.status_code == 200, post.text
        post_body = post.json()
        tpls = {t["path"]: t["content"] for t in post_body["recommended_templates"]}
        df = tpls["Dockerfile"]
        compose = tpls["docker-compose.yml"]
        assert "requirements.txt" not in df
        assert "pip install --no-cache-dir .[web] -r requirements-web.txt" in df
        assert '"svc_pkg.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8765"' in df
        assert "EXPOSE 8765" in df
        assert "secret-host" not in df
        assert "127.0.0.1:8765:8765" in compose
        assert "  backend-api:" in compose
        for step in post_body["next_steps"]:
            assert "git diff" not in step.lower()


def test_readiness_dood_relative_binds_env_file_and_protected_digest_lock(tmp_path, monkeypatch):
    """Tasks 3 & 4: P0-05 DooD relative bind mounts, P0-06 env_file, P0-07 PROTECTED digest lock."""
    repo_dir = tmp_path / "repos" / "compose-checks"
    _init_repo(repo_dir)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "compose-checks"\ndependencies = ["fastapi"]\n', encoding="utf-8"
    )
    (repo_dir / "Dockerfile").write_text("FROM python:3.12-slim\nEXPOSE 8008\n", encoding="utf-8")
    (repo_dir / ".dockerignore").write_text(".git\n.env\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text(".env\n.env.prod\n", encoding="utf-8")
    (repo_dir / "deploy").mkdir()
    (repo_dir / "deploy" / "db.cnf").write_text("[mysqld]\nmax_connections=100\n", encoding="utf-8")
    (repo_dir / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: mysql:8.0\n"
        "    volumes:\n"
        "      - ./deploy/db.cnf:/etc/mysql/conf.d/custom.cnf:ro\n"
        "  api:\n"
        "    build: .\n"
        "    env_file:\n"
        "      - path: ${ENV_FILE:-.env.prod}\n"
        "        required: true\n"
        "    healthcheck:\n"
        '      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8008/health"]\n'
        "    ports:\n"
        '      - "127.0.0.1:8008:8008"\n',
        encoding="utf-8",
    )
    _commit_all(repo_dir, "compose with relative bind, required env_file, and build directive")

    app, settings = _make_app(tmp_path)
    with TestClient(app) as client:
        _, headers = _login(client, app, settings)
        proj = client.post(
            "/api/v1/projects",
            headers=headers,
            json={
                "slug": "compose-checks",
                "name": "Compose Checks",
                "provider": "local",
                "repository_url": str(repo_dir),
                "default_branch": "main",
            },
        )
        assert proj.status_code == 201, proj.text
        pid = proj.json()["id"]

        # Create a STANDARD env with manual approval AND a PROTECTED prod env
        std_env = client.post(
            f"/api/v1/projects/{pid}/environments",
            headers=headers,
            json={
                "name": "staging",
                "require_manual_approval": True,
                "protection_level": "STANDARD",
                "deploy_mode": "REPO_COMPOSE",
                "target_type": "LOCAL_COMPOSE",
                "compose_file": "docker-compose.yml",
                "entry_service": "api",
                "container_port": 8008,
            },
        ).json()
        assert std_env["protection_level"] == "STANDARD"
        assert std_env["require_manual_approval"] is True

        prod_env = client.post(
            f"/api/v1/projects/{pid}/environments",
            headers=headers,
            json={
                "name": "prod",
                "require_manual_approval": True,
                "deploy_mode": "REPO_COMPOSE",
                "target_type": "LOCAL_COMPOSE",
                "compose_file": "docker-compose.yml",
                "entry_service": "api",
                "container_port": 8008,
            },
        ).json()
        assert prod_env["protection_level"] == "PROTECTED"

        # 1. Without AOF_RELEASE_STAGING_DIR on STANDARD env:
        #    - compose_guard PASS (STANDARD allows build: and non-digest images)
        #    - compose_dood_bind_mounts BLOCKED (P0-05)
        #    - compose_env_files BLOCKED with ENV_FILE guidance (P0-06)
        #    - health_probe PASS (detected from compose healthcheck URL)
        monkeypatch.delenv("AOF_RELEASE_STAGING_DIR", raising=False)
        r_std = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose&environment_id={std_env['id']}",
            headers=headers,
        )
        assert r_std.status_code == 200, r_std.text
        chk_std = {c["id"]: c for c in r_std.json()["checks"]}
        assert chk_std["compose_guard"]["status"] == "PASS"
        assert chk_std["compose_guard"]["details"]["require_digest_locked"] is False
        assert chk_std["compose_dood_bind_mounts"]["status"] == "BLOCKED"
        assert chk_std["compose_dood_bind_mounts"]["details"]["relative_bind_mounts"][0]["source"] == "./deploy/db.cnf"
        assert chk_std["compose_env_files"]["status"] == "BLOCKED"
        assert chk_std["compose_env_files"]["action_owner"] == "USER_ACTION_IN_UI"
        assert chk_std["compose_env_files"]["details"]["missing_env_file_vars"] == ["ENV_FILE"]
        assert chk_std["health_probe"]["status"] == "PASS"

        # 2. On PROTECTED prod env -> compose_guard MUST be BLOCKED (aligns with release creation 422, P0-07)!
        r_prod = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose&environment_id={prod_env['id']}",
            headers=headers,
        )
        assert r_prod.status_code == 200, r_prod.text
        chk_prod = {c["id"]: c for c in r_prod.json()["checks"]}
        assert chk_prod["compose_guard"]["status"] == "BLOCKED"
        assert chk_prod["compose_guard"]["details"]["require_digest_locked"] is True
        assert "digest-locked" in chk_prod["compose_guard"]["summary"].lower() or "build" in chk_prod["compose_guard"]["summary"].lower()

        # 3. Configure AOF_RELEASE_STAGING_DIR + set ENV_FILE=.aof.env on staging ->
        #    both compose_dood_bind_mounts and compose_env_files turn PASS!
        monkeypatch.setenv("AOF_RELEASE_STAGING_DIR", "/var/lib/aof-releases")
        patch_res = client.patch(
            f"/api/v1/environments/{std_env['id']}",
            headers=headers,
            json={"version_no": std_env["version_no"], "env_vars": {"ENV_FILE": ".aof.env"}},
        )
        assert patch_res.status_code == 200, patch_res.text
        r_fixed = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_local_compose&environment_id={std_env['id']}",
            headers=headers,
        )
        assert r_fixed.status_code == 200, r_fixed.text
        chk_fixed = {c["id"]: c for c in r_fixed.json()["checks"]}
        assert chk_fixed["compose_dood_bind_mounts"]["status"] == "PASS"
        assert chk_fixed["compose_env_files"]["status"] == "PASS"

        # 4. On cd_remote_ssh target, DooD relative bind mount check is NOT triggered.
        monkeypatch.delenv("AOF_RELEASE_STAGING_DIR", raising=False)
        r_ssh = client.get(
            f"/api/v1/projects/{pid}/readiness?target=cd_remote_ssh",
            headers=headers,
        )
        assert r_ssh.status_code == 200, r_ssh.text
        chk_ssh = {c["id"]: c for c in r_ssh.json()["checks"]}
        assert "compose_dood_bind_mounts" not in chk_ssh
