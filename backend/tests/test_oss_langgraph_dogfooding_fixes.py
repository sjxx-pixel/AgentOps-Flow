"""Regression tests for real-world friction fixes discovered during OSS FastAPI + LangGraph dogfooding."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.adapters.generator import DeclarativeJenkinsfileGenerator, JenkinsBlueprintSpec
from app.core.context import AccessContext
from app.domains.deployments.state_profile import analyze_state_profile


def _init_git_repo(repo: Path, files: dict[str, str]) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_uv_dependency_setup_includes_pep735_test_groups_and_dev_extras():
    ctx = AccessContext(principal="u1", workspace_id="w1", role="ADMIN", correlation_id="c1")
    gen = DeclarativeJenkinsfileGenerator()
    spec = JenkinsBlueprintSpec(
        template_revision="declarative-v1",
        jenkinsfile_mode="GENERATED",
        stages=(
            {"key": "checkout", "enabled": True, "parameters": {}},
            {"key": "dependency_setup", "enabled": True, "parameters": {}},
            {"key": "unit_tests", "enabled": True, "parameters": {}},
        ),
        repository_url="https://example.com/agent.git",
        stack={
            "languages": ["Python"],
            "frameworks": ["FastAPI", "LangGraph"],
            "package_managers": ["pip", "uv"],
            "test_runners": ["Pytest"],
            "container_manifests": ["Dockerfile"],
        },
        commit_sha="a" * 40,
        existing_jenkinsfile=None,
    )
    rendered = gen.render(ctx, spec)
    assert "dependency-groups" in rendered.text
    assert "--group" in rendered.text
    assert "--extra" in rendered.text
    assert "uv sync --locked $UV_FLAGS" in rendered.text


def test_orm_models_package_does_not_trigger_false_positive_heavy_asset_signal():
    report = analyze_state_profile(
        {
            "pyproject.toml": '[project]\nname = "agent"\ndependencies = ["fastapi", "sqlmodel", "psycopg", "alembic"]\n',
            "alembic.ini": "[alembic]\nscript_location = alembic\n",
            "app/models/user.py": "from sqlmodel import SQLModel\nclass User(SQLModel, table=True): pass\n",
            "app/models/session.py": "from sqlmodel import SQLModel\nclass Session(SQLModel, table=True): pass\n",
        },
        (
            "services:\n"
            "  db:\n"
            "    image: pgvector/pgvector:pg16\n"
            "    volumes:\n"
            "      - postgres-data:/var/lib/postgresql/data\n"
            "  app:\n"
            "    build: .\n"
            "volumes:\n"
            "  postgres-data:\n"
        ),
    )
    assert report.topology == "EXTERNAL_STATE"
    assert report.heavy_asset_signals == []


def test_partial_env_file_interpolation_recommends_auto_fix_not_bogus_var_override(
    tmp_path: Path, monkeypatch
):
    from fastapi.testclient import TestClient

    from app.core.config import Settings
    from app.main import create_app

    repo = tmp_path / "repos" / "langgraph-app"
    _init_git_repo(
        repo,
        {
            "pyproject.toml": '[project]\nname = "app"\ndependencies = ["fastapi"]\n',
            "Dockerfile": "FROM python:3.13-slim\nUSER 1000\nEXPOSE 8000\nCMD [\"python\", \"-m\", \"http.server\"]\n",
            ".dockerignore": ".git\n.env*\n",
            ".gitignore": ".env*\n",
            "app/main.py": 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/health")\ndef h(): return {"ok": True}\n',
            "docker-compose.yml": (
                "services:\n"
                "  app:\n"
                "    build: .\n"
                "    env_file:\n"
                "      - .env.${APP_ENV:-development}\n"
                "    ports:\n"
                "      - '8000:8000'\n"
            ),
        },
    )

    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        artifacts_dir=tmp_path / "artifacts",
        secret_key_file=tmp_path / "master.key",
        bootstrap_admin_password=None,
        jwt_secret_key=None,
        agentopsflow_master_key=None,
        enable_background_reconciler=False,
        local_git_roots=(tmp_path / "repos",),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        wid = app.state.bootstrap_workspace_id
        pwd = (tmp_path / "bootstrap_admin_secret.txt").read_text(encoding="utf-8")
        headers = {"X-Workspace-Id": wid}
        token = client.post(
            "/api/v1/auth/login",
            headers=headers,
            json={"subject": settings.bootstrap_admin_subject, "password": pwd},
        ).json()["access_token"]
        headers["Authorization"] = f"Bearer {token}"

        pid = client.post(
            "/api/v1/projects",
            headers=headers,
            json={
                "name": "LangGraph App",
                "slug": "langgraph-app",
                "provider": "local",
                "repository_url": str(repo),
                "default_branch": "main",
            },
        ).json()["id"]

        env = client.post(
            f"/api/v1/projects/{pid}/environments",
            headers=headers,
            json={
                "name": "staging",
                "require_manual_approval": True,
                "protection_level": "STANDARD",
                "target_type": "LOCAL_COMPOSE",
                "deploy_mode": "REPO_COMPOSE",
                "compose_file": "docker-compose.yml",
                "entry_service": "app",
                "container_port": 8000,
            },
        ).json()
        patch_res = client.patch(
            f"/api/v1/environments/{env['id']}",
            headers=headers,
            json={"version_no": env["version_no"], "env_vars": {"APP_ENV": "production"}},
        )
        assert patch_res.status_code == 200, patch_res.text

        res = client.get(
            f"/api/v1/projects/{pid}/readiness",
            headers=headers,
            params={"target": "cd_local_compose", "environment_id": env["id"]},
        )
        assert res.status_code == 200, res.text
        checks = {c["id"]: c for c in res.json()["checks"]}
        assert checks["compose_env_files"]["status"] == "BLOCKED"
        assert checks["compose_env_files"]["action_owner"] == "AGENT_AUTO_FIX"
        assert "APP_ENV=.aof.env" not in checks["compose_env_files"]["summary"]


def test_trajectory_policy_allow_extra_tools_supports_react_supplemental_kb_lookups():
    from app.adapters.eval.deterministic_provider import score_deterministic_case
    from app.schemas.evaluations import CaseInput

    case_dict = {
        "case_key": "sla-react-multi-tool",
        "category": "sla_credit",
        "tags_json": ["sla_credit"],
        "is_critical": True,
        "evaluation_mode": "HYBRID",
        "input_json": {"query": "Compute SLA credit for ACC-1042 at 99.2% uptime"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["sla_credit_usd"], "value": 240.0}],
            }
        },
        "expected_tools_json": [
            {"name": "lookup_subscription_account", "arguments": {"account_id": "ACC-1042", "requester_org": "org-acme"}},
            {"name": "calculate_sla_credit", "arguments": {"monthly_fee_usd": 2400.0, "uptime_pct": 99.2, "plan_tier": "Enterprise"}},
        ],
        "expected_contexts_json": None,
        "case_verification_spec_json": {
            "trajectory_policy": {"max_steps": 4, "forbid_identical_retries": True, "allow_extra_tools": True},
            "binary_rubrics": [{"id": "r1", "statement": "Reports $240 SLA credit.", "required": True}],
        },
    }
    validated = CaseInput.model_validate(case_dict)
    assert validated.case_verification_spec_json["trajectory_policy"]["allow_extra_tools"] is True

    obs_with_extra_kb = {
        "actual_output": {"sla_credit_usd": 240.0},
        "actual_tools": [
            {"name": "lookup_subscription_account", "arguments": {"account_id": "ACC-1042", "requester_org": "org-acme"}},
            {"name": "search_runbook_kb", "arguments": {"query": "SLA credit claim deadline"}},
            {"name": "calculate_sla_credit", "arguments": {"monthly_fee_usd": 2400.0, "uptime_pct": 99.2, "plan_tier": "Enterprise"}},
        ],
    }
    status, scores, reason = score_deterministic_case(obs_with_extra_kb, case_dict)
    assert status == "PASS", reason
    assert scores["ToolSelectionAccuracy"] == "1.000000"
    assert scores["ToolArgumentAccuracy"] == "1.000000"

    obs_missing_required = {
        "actual_output": {"sla_credit_usd": 240.0},
        "actual_tools": [
            {"name": "lookup_subscription_account", "arguments": {"account_id": "ACC-1042", "requester_org": "org-acme"}},
        ],
    }
    status_miss, scores_miss, _ = score_deterministic_case(obs_missing_required, case_dict)
    assert status_miss == "FAIL"
    assert scores_miss["ToolSelectionAccuracy"] == "0.500000"


def test_eval_runner_honors_aof_eval_concurrency_preserving_case_order(tmp_path: Path, monkeypatch):
    import importlib.util
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Lock, Thread
    import time

    runner_path = (
        Path(__file__).resolve().parents[2]
        / "infrastructure"
        / "jenkins"
        / "agent-untrusted"
        / "aof_eval_runner.py"
    )
    spec = importlib.util.spec_from_file_location("aof_eval_runner_dogfood", runner_path)
    assert spec and spec.loader
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)

    active = 0
    peak_active = 0
    lock = Lock()

    class _ConcurrentSUT(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            nonlocal active, peak_active
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                active += 1
                if active > peak_active:
                    peak_active = active
            time.sleep(0.08)
            with lock:
                active -= 1
            resp = json.dumps({"actual_output": {"echo": body["idx"]}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ConcurrentSUT)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("AOF_EVAL_CONCURRENCY", "4")
        cases = [
            {
                "case_key": f"case-{i:02d}",
                "input_json": {"idx": i},
                "expected_output_json": {"echo": i},
            }
            for i in range(6)
        ]
        obs_store: dict = {}
        block, results = runner._run_deterministic_engine(
            {
                "provider": "deterministic",
                "enabled": True,
                "metrics": ["ExactMatch"],
                "config": {"sut_url": f"http://127.0.0.1:{server.server_port}/invoke", "timeout_seconds": 5},
            },
            cases,
            obs_store,
        )
        assert block["status"] == "COMPLETED"
        assert peak_active >= 2
        assert list(results.keys()) == [f"case-{i:02d}" for i in range(6)]
        assert all(results[f"case-{i:02d}"]["status"] == "PASS" for i in range(6))
    finally:
        server.shutdown()
        server.server_close()


def test_worker_composite_report_preserves_aof_actual_output_for_server_assertion_recompute():
    import importlib.util

    from app.domains.evaluations.run_evidence import _apply_structured_assertions

    runner_path = (
        Path(__file__).resolve().parents[2]
        / "infrastructure"
        / "jenkins"
        / "agent-untrusted"
        / "aof_eval_runner.py"
    )
    spec = importlib.util.spec_from_file_location("aof_eval_runner_assert_test", runner_path)
    assert spec and spec.loader
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)

    case_doc = {
        "case_key": "sla-assert-1",
        "input_json": {"q": "ACC-1042 credit"},
        "expected_output_json": {
            "$aof_assertions": {
                "version": 1,
                "all": [{"op": "eq", "path": ["sla_credit_usd"], "value": 240.0}],
            }
        },
        "actual_output": {"sla_credit_usd": 240.0, "refused": False},
    }
    plans = [{"provider": "deterministic", "enabled": True, "metrics": ["StructuredAssertionPass"], "config": {}}]
    blocks, per_engine, obs = runner.run_engines_sequentially(
        plans, [case_doc], allow_external_llm=False, pipeline_run_id="r1"
    )
    report = runner.compose_composite_report(
        pipeline_run_id="11111111-1111-4111-8111-111111111111",
        dataset_version_id="22222222-2222-4222-8222-222222222222",
        commit_sha="a" * 40,
        cases=[case_doc],
        engine_blocks=blocks,
        per_engine_case_results=per_engine,
        sut_observations=obs,
    )
    case_row = dict(report["cases"][0])
    assert case_row["evidence_json"]["aof_actual_output"] == {"sla_credit_usd": 240.0, "refused": False}

    # Simulate Control Plane stripping untrusted worker metric before server recomputation
    case_row["metric_scores_json"] = {}
    from types import SimpleNamespace

    member = SimpleNamespace(
        expected_output_json=case_doc["expected_output_json"],
        evaluation_mode="HYBRID",
        requires_authoritative_verification=False,
        case_verification_spec_json=None,
    )
    failed = _apply_structured_assertions(case_row, member)
    assert failed is False
    assert case_row["metric_scores_json"]["StructuredAssertionPass"] == "1.000000"


def test_readiness_warns_when_dockerignore_blanket_md_strips_runtime_prompts_or_readme():
    from app.project_readiness import _find_dockerignore_markdown_hazards

    hazards = _find_dockerignore_markdown_hazards(
        ".git\n.venv\ndocs/\nREADME.md\n*.md\n",
        {
            "pyproject.toml": '[project]\nname = "langgraph-agent"\nreadme = "README.md"\n',
            "app/core/prompts/__init__.py": 'with open(os.path.join(_DIR, "system.md")) as f:\n    PROMPT = f.read()\n',
        },
    )
    assert len(hazards) == 2
    assert any("README.md" in h for h in hazards)
    assert any("prompt/template .md" in h for h in hazards)

    clean = _find_dockerignore_markdown_hazards(
        ".git\n.venv\ndocs/\n*.md\n!README.md\n!app/**/*.md\n",
        {
            "pyproject.toml": '[project]\nname = "langgraph-agent"\nreadme = "README.md"\n',
            "app/core/prompts/__init__.py": 'with open(os.path.join(_DIR, "system.md")) as f:\n    PROMPT = f.read()\n',
        },
    )
    assert clean == []




