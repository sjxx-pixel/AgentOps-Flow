"""Batch 3 regression tests for Local LLM Egress, Model Connection Probe,
Docker Eval Loopback Rewrite, MCP Poll Tool & Cold-Wake Timeout,
Desktop Paths, and Structured Pydantic Field-Level Validation Errors.
"""

from __future__ import annotations

import base64
from datetime import timedelta
import gzip
import importlib.util
import inspect
import io
import json
from pathlib import Path
import tarfile
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.adapters.protocols import PatchProposalOutput, SourceFile
from app.api.deps import access
from app.core.context import AccessContext, Principal
from app.core.errors import ServiceError
from app.desktop_ipc import _build_desktop_settings
from app.domains.projects.snapshots import create_snapshot_from_staged_file
from app.domains.remediations.proposals import verification_inputs
from app.domains.remediations.reconciler import reconcile_remediations
from app.mcp.__main__ import _wake_desktop_background
from app.models import (
    AuditEntry,
    AuthorizedRoot,
    DevelopmentHost,
    DevelopmentHostCommand,
    EvalCase,
    EvalCaseResult,
    EvalDataset,
    EvalDatasetVersion,
    EvalRun,
    LocalProjectBinding,
    PipelineBlueprint,
    PipelineRun,
    Project,
    QualityGatePolicy,
    RemediationProposal,
    StageExecution,
    Workspace,
)
from app.models.base import new_id, utcnow

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_RUNNER_PATH = (
    REPO_ROOT / "infrastructure" / "jenkins" / "agent-untrusted" / "aof_eval_runner.py"
)


def _load_eval_runner():
    spec = importlib.util.spec_from_file_location("aof_eval_runner_b3", EVAL_RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_tar_gz(tmp_path: Path) -> Path:
    archive_path = tmp_path / "snap.tar.gz"
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            data = b"print('hello')\n"
            info = tarfile.TarInfo(name="app.py")
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    archive_path.write_bytes(buf.getvalue())
    return archive_path


def _seed_restricted_run(app, wid: str, *, status: str = "FAILED", engines=None):
    with app.state.sessions.begin() as db:
        proj = Project(
            id=new_id(),
            workspace_id=wid,
            slug=f"proj-{uuid4().hex[:8]}",
            name="B3 Test Project",
            provider="local",
            repository_url="/tmp/demo",
            default_branch="main",
            status="ACTIVE",
        )
        db.add(proj)
        db.flush()

        ds = EvalDataset(
            id=new_id(),
            workspace_id=wid,
            project_id=proj.id,
            name="Restricted Dataset",
            allow_external_llm=False,
            sensitivity_level="RESTRICTED",
        )
        db.add(ds)
        db.flush()

        dv = EvalDatasetVersion(
            id=new_id(),
            workspace_id=wid,
            dataset_id=ds.id,
            version_tag="v1",
            content_sha256="a" * 64,
            case_count=1,
            critical_case_count=1,
        )
        db.add(dv)
        db.flush()

        case = EvalCase(
            id=new_id(),
            workspace_id=wid,
            dataset_version_id=dv.id,
            case_key="c1",
            category="unit",
            tags_json=[],
            is_critical=True,
            input_json={"q": "hi"},
            expected_output_json={"a": "hello"},
        )
        db.add(case)

        eval_params: dict = {"dataset_version_id": dv.id}
        if engines is not None:
            eval_params["engines"] = engines

        bp = PipelineBlueprint(
            id=new_id(),
            workspace_id=wid,
            project_id=proj.id,
            revision=1,
            existing_jenkinsfile_mode="GENERATED",
            stage_config_json={
                "stages": [
                    {"key": "unit_tests", "enabled": True, "parameters": {}},
                    {"key": "eval", "enabled": True, "parameters": eval_params},
                ]
            },
            template_version="v1",
            rendered_jenkinsfile="pipeline {}",
        )
        db.add(bp)
        db.flush()

        policy = QualityGatePolicy(
            id=new_id(),
            workspace_id=wid,
            project_id=proj.id,
            revision=1,
            enabled=True,
            block_warning=False,
            allow_skipped_eval=False,
            rules_json=[
                {
                    "id": "r1",
                    "source": "TEST",
                    "metric": "passed",
                    "comparison": "GE",
                    "threshold": "1",
                    "severity": "BLOCK",
                }
            ],
        )
        db.add(policy)
        db.flush()

        run = PipelineRun(
            id=new_id(),
            workspace_id=wid,
            project_id=proj.id,
            blueprint_id=bp.id,
            policy_id=policy.id,
            branch="main",
            commit_sha="b" * 40,
            client_run_token=new_id(),
            parameters_json={},
            status=status,
            trigger_type="MANUAL",
            test_summary_json={"passed": 0, "failed": 1, "errors": 0},
        )
        db.add(run)
        db.flush()

        stage = StageExecution(
            id=new_id(),
            workspace_id=wid,
            pipeline_run_id=run.id,
            stage_key="unit_tests",
            ordinal=1,
            status="FAILED",
        )
        db.add(stage)

        er = EvalRun(
            id=new_id(),
            workspace_id=wid,
            project_id=proj.id,
            pipeline_run_id=run.id,
            dataset_version_id=dv.id,
            commit_sha="b" * 40,
            evaluator_type="deterministic",
            evaluator_version="1.0.0",
            eval_config_hash="c" * 64,
            trial_index=1,
            total_trials=1,
            status="COMPLETED",
            origin="REPOSITORY_RUNNER",
        )
        db.add(er)
        db.flush()

        db.add(
            EvalCaseResult(
                id=new_id(),
                workspace_id=wid,
                eval_run_id=er.id,
                case_id=case.id,
                input_hash="d" * 64,
                status="PASS",
                review_status="UNREVIEWED",
                metric_scores_json={"ExactMatch": "1.000000"},
            )
        )
        return proj.id, bp.id, run.id, er.id


# ---------------------------------------------------------------------------
# 1. P1-9: Local LLM Egress Bypass (Diagnostics + Remediations + Composable Engines)
# ---------------------------------------------------------------------------


def test_diagnostics_local_llm_bypasses_egress_while_external_still_denied(
    authenticated, monkeypatch
):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    _, _, fast_run_id, fast_eval_id = _seed_restricted_run(app, wid, status="FAILED")
    _, _, deep_run_id, deep_eval_id = _seed_restricted_run(app, wid, status="GATE_BLOCKED")

    cred = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "cloud-key", "kind": "model", "secret": "sk-test-secret-12345"},
    )
    assert cred.status_code == 201
    cred_id = cred.json()["id"]

    # Configure local fast profile (is_local=True, loopback) + external deep profile (is_local=False)
    save = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "default_profile_id": "local-ollama",
            "profiles": [
                {
                    "id": "local-ollama",
                    "name": "Local Ollama",
                    "vendor": "ollama",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5:7b",
                    "is_local": True,
                },
                {
                    "id": "cloud-gpt",
                    "name": "Cloud GPT",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "gpt-4.1",
                    "credential_id": cred_id,
                    "is_local": False,
                },
            ],
            "diagnostic_routing": {
                "fast_profile_id": "local-ollama",
                "deep_profile_id": "cloud-gpt",
            },
        },
    )
    assert save.status_code == 200

    called_urls: list[str] = []

    def _mock_llm(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        content = json.dumps(
            {
                "hypotheses": ["Local LLM diagnosed unit test failure"],
                "root_cause_category": "UNIT_TEST_FAILURE",
                "confidence": 0.9,
                "recommended_fixes": ["Fix test assertion"],
                "suggested_cases": [],
            }
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]},
        )

    app.state.llm.transport = httpx.MockTransport(_mock_llm)

    # FAST run routes to local-ollama (is_local=True + loopback) -> succeeds despite restricted dataset!
    ok = client.post(
        f"/api/v1/runs/{fast_run_id}/diagnostics",
        headers=headers,
        json={"eval_run_id": fast_eval_id, "use_model": True},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["facts_json"]["selected_profile_id"] == "local-ollama"
    assert len(called_urls) == 1

    # DEEP run routes to cloud-gpt (is_local=False) -> denied BEFORE opening secrets or HTTP!
    def _no_secret_open(*_args, **_kwargs):
        raise AssertionError("secrets.open must not be called when external egress is denied")

    monkeypatch.setattr(app.state.secrets, "open", _no_secret_open)
    denied = client.post(
        f"/api/v1/runs/{deep_run_id}/diagnostics",
        headers=headers,
        json={"eval_run_id": deep_eval_id, "use_model": True},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "EGRESS_DENIED"
    assert len(called_urls) == 1


def test_remediation_local_llm_egress_bypass_and_composable_engines_check(authenticated):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    proj_id, bp_id, run_id, eval_id = _seed_restricted_run(app, wid, status="FAILED")

    save = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "default_profile_id": "local-vllm",
            "profiles": [
                {
                    "id": "local-vllm",
                    "name": "Local vLLM",
                    "vendor": "custom",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:8000/v1",
                    "model": "qwen2.5-coder",
                    "is_local": True,
                },
                {
                    "id": "cloud-judge",
                    "name": "Cloud Judge",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:8000/v1",
                    "model": "gpt-4.1",
                    "is_local": False,
                },
            ],
        },
    )
    assert save.status_code == 200

    # Create offline diagnostic report first
    diag = client.post(
        f"/api/v1/runs/{run_id}/diagnostics",
        headers=headers,
        json={"eval_run_id": eval_id, "use_model": False},
    )
    assert diag.status_code == 201
    report_id = diag.json()["id"]

    # Propose remediation with local-vllm on restricted dataset -> allowed (202)!
    prop_resp = client.post(
        f"/api/v1/diagnostics/{report_id}/remediations",
        headers={**headers, "Idempotency-Key": f"rem-{uuid4()}"},
        json={"source_paths": ["app/main.py"]},
    )
    assert prop_resp.status_code == 202, prop_resp.text
    proposal_id = prop_resp.json()["id"]

    # Reconcile remediation with mocked local git + mocked local model -> PROPOSED (not EGRESS_DENIED!)
    mock_git = MagicMock()
    mock_git.read_source_files.return_value = (
        SourceFile("app/main.py", b"x = 1\n"),
    )
    mock_model = MagicMock()
    mock_model.propose_patch.return_value = PatchProposalOutput(
        summary="Fix value",
        patch_unified_diff=(
            "diff --git a/app/main.py b/app/main.py\n"
            "--- a/app/main.py\n"
            "+++ b/app/main.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-x = 1\n"
            "+x = 2\n"
        ),
    )
    app.state.remediation_git = mock_git
    app.state.llm.configured = lambda cfg, redactor: mock_model

    admin_id = client.get("/api/v1/auth/me", headers=headers).json()["principal"]["id"]
    ctx = AccessContext(Principal(admin_id, wid), wid, "admin", new_id())
    reconcile_remediations(app.state, ctx)

    fetched = client.get(f"/api/v1/remediations/{proposal_id}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "PROPOSED"
    assert fetched.json()["failure_code"] is None

    # Verify composable stage["engines"] egress checks inside verification_inputs():
    with app.state.sessions.begin() as db:
        bp = db.get(PipelineBlueprint, bp_id)
        proposal = db.get(RemediationProposal, proposal_id)
        assert bp is not None and proposal is not None
        dv_id = bp.stage_config_json["stages"][1]["parameters"]["dataset_version_id"]

        # 1) DeepEval with cloud judge profile -> 403 EGRESS_DENIED
        bp.stage_config_json = {
            "stages": [
                {"key": "unit_tests", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": dv_id,
                        "engines": [
                            {
                                "provider": "deepeval",
                                "enabled": True,
                                "metrics": ["Faithfulness"],
                                "config": {"judge_profile_id": "cloud-judge"},
                            }
                        ],
                    },
                },
            ]
        }
        db.flush()
        with pytest.raises(ServiceError) as exc_cloud:
            verification_inputs(db, ctx, proposal)
        assert exc_cloud.value.status == 403 and exc_cloud.value.code == "EGRESS_DENIED"

        # 2) Promptfoo with redteam plugins and no local judge -> 403 EGRESS_DENIED
        bp.stage_config_json = {
            "stages": [
                {"key": "unit_tests", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": dv_id,
                        "engines": [
                            {
                                "provider": "promptfoo",
                                "enabled": True,
                                "metrics": ["RedTeamPassRate"],
                                "config": {"plugins": ["pii"], "target_url": "http://127.0.0.1:9000"},
                            }
                        ],
                    },
                },
            ]
        }
        db.flush()
        with pytest.raises(ServiceError) as exc_pf:
            verification_inputs(db, ctx, proposal)
        assert exc_pf.value.status == 403 and exc_pf.value.code == "EGRESS_DENIED"

        # 3) DeepEval with local-vllm (is_local=True + loopback) -> ALLOWED!
        bp.stage_config_json = {
            "stages": [
                {"key": "unit_tests", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": dv_id,
                        "engines": [
                            {
                                "provider": "deepeval",
                                "enabled": True,
                                "metrics": ["Faithfulness"],
                                "config": {"judge_profile_id": "local-vllm"},
                            }
                        ],
                    },
                },
            ]
        }
        db.flush()
        verified_bp, _ = verification_inputs(db, ctx, proposal)
        assert verified_bp.id == bp_id

        # 4) Deterministic engine only -> ALLOWED!
        bp.stage_config_json = {
            "stages": [
                {"key": "unit_tests", "enabled": True, "parameters": {}},
                {
                    "key": "eval",
                    "enabled": True,
                    "parameters": {
                        "dataset_version_id": dv_id,
                        "engines": [
                            {
                                "provider": "deterministic",
                                "enabled": True,
                                "metrics": [],
                                "config": {},
                            }
                        ],
                    },
                },
            ]
        }
        db.flush()
        verified_bp2, _ = verification_inputs(db, ctx, proposal)
        assert verified_bp2.id == bp_id


# ---------------------------------------------------------------------------
# 2. P1-9: POST /api/v1/settings/models/test (Admin-only, SSRF, Redaction)
# ---------------------------------------------------------------------------


def test_model_connection_probe_saved_unsaved_ssrf_rbac_and_redaction(authenticated):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]
    secret_key = "sk-live-super-secret-token-99887766"

    cred = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "llm-key", "kind": "model", "secret": secret_key},
    )
    assert cred.status_code == 201
    cred_id = cred.json()["id"]

    jenkins_cred = client.post(
        "/api/v1/credentials",
        headers=headers,
        json={"name": "jk-key", "kind": "jenkins", "secret": "admin:token123"},
    )
    assert jenkins_cred.status_code == 201
    jenkins_cred_id = jenkins_cred.json()["id"]

    saved = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "default_profile_id": "ollama-main",
            "profiles": [
                {
                    "id": "ollama-main",
                    "name": "Ollama Main",
                    "vendor": "ollama",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5:7b",
                    "credential_id": cred_id,
                    "is_local": True,
                }
            ],
        },
    )
    assert saved.status_code == 200

    seen_requests: list[httpx.Request] = []
    mode = {"behavior": "ok"}

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        if mode["behavior"] == "timeout":
            raise httpx.ReadTimeout("timed out")
        if mode["behavior"] == "auth_error":
            return httpx.Response(401, json={"error": {"message": f"Invalid key {secret_key}"}})
        if mode["behavior"] == "server_error_echo_secret":
            return httpx.Response(
                500, json={"error": {"message": f"Backend failed with {secret_key}"}}
            )
        if req.url.path.endswith("/v1beta/models/gemini-2.5-pro"):
            return httpx.Response(200, json={"name": "models/gemini-2.5-pro"})
        return httpx.Response(200, json={"data": [{"id": "qwen2.5:7b"}]})

    app.state.llm.transport = httpx.MockTransport(_handler)

    # 1) Saved profile probe succeeds and verifies model availability
    r1 = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={"profile_id": "ollama-main"},
    )
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["ok"] is True
    assert b1["status_code"] == 200
    assert isinstance(b1["latency_ms"], int) and b1["latency_ms"] >= 0
    assert "model available" in b1["message"]
    assert b1["resolved_endpoint"] == "http://127.0.0.1:11434/v1/models"
    assert secret_key not in json.dumps(b1)
    assert seen_requests[-1].headers["authorization"] == f"Bearer {secret_key}"

    # 2) Unsaved Anthropic form values using alias fields (provider + api_key_credential_id)
    r2 = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={
            "provider": "anthropic_messages",
            "endpoint": "http://127.0.0.1:8081",
            "model": "claude-sonnet-4",
            "api_key_credential_id": cred_id,
            "is_local": True,
        },
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert r2.json()["resolved_endpoint"] == "http://127.0.0.1:8081/v1/models"
    assert seen_requests[-1].headers["x-api-key"] == secret_key
    assert seen_requests[-1].headers["anthropic-version"] == "2023-06-01"

    # 3) Unsaved Gemini form values (key in header, NEVER in URL)
    r3 = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={
            "protocol": "gemini_generate_content",
            "endpoint": "http://127.0.0.1:8082/v1beta",
            "model": "gemini-2.5-pro",
            "credential_id": cred_id,
            "is_local": True,
        },
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["ok"] is True
    assert r3.json()["resolved_endpoint"] == "http://127.0.0.1:8082/v1beta/models/gemini-2.5-pro"
    assert secret_key not in r3.json()["resolved_endpoint"]
    assert seen_requests[-1].headers["x-goog-api-key"] == secret_key

    # 4) Secret redaction on upstream 500 error echoing API key
    mode["behavior"] = "server_error_echo_secret"
    r4 = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={"profile_id": "ollama-main"},
    )
    assert r4.status_code == 200
    assert r4.json()["ok"] is False
    assert r4.json()["status_code"] == 500
    assert secret_key not in r4.json()["message"]
    assert "********" in r4.json()["message"]

    # 5) Auth error (401)
    mode["behavior"] = "auth_error"
    r5 = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={"profile_id": "ollama-main"},
    )
    assert r5.status_code == 200
    assert r5.json()["ok"] is False
    assert r5.json()["status_code"] == 401
    assert secret_key not in r5.json()["message"]

    # 6) Timeout
    mode["behavior"] = "timeout"
    r6 = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={"profile_id": "ollama-main"},
    )
    assert r6.status_code == 200
    assert r6.json()["ok"] is False
    assert r6.json()["status_code"] is None
    assert "timed out" in r6.json()["message"].lower()

    # 7) SSRF blocked: cloud metadata IP (169.254.169.254) -> 422 before transport!
    before_count = len(seen_requests)
    r_ssrf = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={
            "endpoint": "http://169.254.169.254/latest/meta-data",
            "is_local": False,
        },
    )
    assert r_ssrf.status_code == 422
    assert len(seen_requests) == before_count

    # 8) is_local=True with non-local endpoint -> 422 before transport!
    r_nonlocal = client.post(
        "/api/v1/settings/models/test",
        headers=headers,
        json={
            "endpoint": "https://api.openai.com/v1",
            "is_local": True,
        },
    )
    assert r_nonlocal.status_code == 422
    assert len(seen_requests) == before_count

    # 9) Unknown profile -> 404; incompatible credential kind -> 422
    assert (
        client.post(
            "/api/v1/settings/models/test",
            headers=headers,
            json={"profile_id": "missing-prof"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/settings/models/test",
            headers=headers,
            json={
                "endpoint": "http://127.0.0.1:11434/v1",
                "credential_id": jenkins_cred_id,
                "is_local": True,
            },
        ).status_code
        == 422
    )

    # 10) Non-admin gets 403 FORBIDDEN
    op_ctx = AccessContext(Principal("op-1", wid), wid, "operator", new_id())
    app.dependency_overrides[access] = lambda: op_ctx
    try:
        r_op = client.post(
            "/api/v1/settings/models/test",
            headers=headers,
            json={"profile_id": "ollama-main"},
        )
        assert r_op.status_code == 403
    finally:
        del app.dependency_overrides[access]

    # 11) Audit trail recorded
    with app.state.sessions() as db:
        audits = db.scalars(
            select(AuditEntry).where(
                AuditEntry.workspace_id == wid,
                AuditEntry.operation == "POST /settings/models/test",
            )
        ).all()
        assert len(audits) >= 6


# ---------------------------------------------------------------------------
# 3. P1-9: Docker Eval Loopback Rewrite
# ---------------------------------------------------------------------------


def test_docker_eval_loopback_rewrite(monkeypatch):
    mod = _load_eval_runner()

    # Outside Docker: loopback URLs remain untouched (preserves host unit tests)
    monkeypatch.delenv("AOF_DOCKER_HOST_ALIAS", raising=False)
    monkeypatch.setattr(mod, "_docker_host_alias", lambda: None)
    assert mod.rewrite_docker_loopback_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1"
    assert mod.rewrite_docker_loopback_url("http://localhost:8000/v1") == "http://localhost:8000/v1"
    assert mod.rewrite_docker_loopback_url("http://[::1]:11434/v1") == "http://[::1]:11434/v1"

    # Inside Docker (via AOF_DOCKER_HOST_ALIAS env): loopback hosts rewrite to host.docker.internal
    monkeypatch.undo()
    monkeypatch.setenv("AOF_DOCKER_HOST_ALIAS", "host.docker.internal")
    assert (
        mod.rewrite_docker_loopback_url("http://127.0.0.1:11434/v1")
        == "http://host.docker.internal:11434/v1"
    )
    assert (
        mod.rewrite_docker_loopback_url("http://localhost:8000/v1/chat/completions")
        == "http://host.docker.internal:8000/v1/chat/completions"
    )
    assert (
        mod.rewrite_docker_loopback_url("http://[::1]:11434/v1")
        == "http://host.docker.internal:11434/v1"
    )
    assert (
        mod.rewrite_docker_loopback_url("https://localhost/v1")
        == "https://host.docker.internal/v1"
    )
    # Non-loopback endpoints are NEVER rewritten
    assert (
        mod.rewrite_docker_loopback_url("https://api.openai.com/v1")
        == "https://api.openai.com/v1"
    )
    assert (
        mod.rewrite_docker_loopback_url("http://192.168.1.50:11434/v1")
        == "http://192.168.1.50:11434/v1"
    )

    # _load_llm_config_from_env + _engine_subprocess_env rewrite OPENAI_BASE_URL
    cfg_payload = {
        "judge": {"endpoint": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b", "is_local": True},
        "target": {"endpoint": "http://localhost:8000/v1", "model": "my-agent", "is_local": True},
    }
    monkeypatch.setenv(
        "AOF_EVAL_LLM_CONFIG_B64",
        base64.b64encode(json.dumps(cfg_payload).encode("utf-8")).decode("ascii"),
    )
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    loaded = mod._load_llm_config_from_env()
    assert loaded["judge"]["endpoint"] == "http://host.docker.internal:11434/v1"
    assert loaded["target"]["endpoint"] == "http://host.docker.internal:8000/v1"

    env = mod._engine_subprocess_env(
        {"judge": {"endpoint": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"}}
    )
    assert env["OPENAI_BASE_URL"] == "http://host.docker.internal:11434/v1"


# ---------------------------------------------------------------------------
# 4. P1-10: MCP get_host_command, list_source_snapshots, & 60s Cold-Wake Timeout
# ---------------------------------------------------------------------------


def test_mcp_get_host_command_and_list_source_snapshots_and_wake_timeout(
    authenticated, tmp_path: Path
):
    app, client, headers = authenticated
    wid = headers["X-Workspace-Id"]

    # 1) Cold-wake default timeout increased to 60s
    assert inspect.signature(_wake_desktop_background).parameters["wait_seconds"].default == 60.0

    # Create a viewer MCP token
    tok_resp = client.post(
        "/api/v1/agent-tokens",
        headers=headers,
        json={"name": "b3-viewer", "role": "viewer"},
    )
    assert tok_resp.status_code == 201
    viewer_token = tok_resp.json()["token"]

    # Seed a LOCAL_ONLY project + second project + host + root + binding + command + snapshot
    with app.state.sessions.begin() as db:
        proj_a = Project(
            id=new_id(),
            workspace_id=wid,
            slug="local-a",
            name="Local A",
            provider=None,
            repository_url=None,
            default_branch=None,
            status="ACTIVE",
        )
        proj_b = Project(
            id=new_id(),
            workspace_id=wid,
            slug="local-b",
            name="Local B",
            provider=None,
            repository_url=None,
            default_branch=None,
            status="ACTIVE",
        )
        other_ws = Workspace(id=new_id(), slug="other-ws", name="Other WS")
        db.add_all([proj_a, proj_b, other_ws])
        db.flush()

        host = DevelopmentHost(
            id=new_id(),
            workspace_id=wid,
            name="dev-pc",
            os_family="WINDOWS",
            status="ONLINE",
        )
        other_host = DevelopmentHost(
            id=new_id(),
            workspace_id=other_ws.id,
            name="other-pc",
            os_family="LINUX",
            status="ONLINE",
        )
        db.add_all([host, other_host])
        db.flush()

        root = AuthorizedRoot(
            id=new_id(),
            workspace_id=wid,
            host_id=host.id,
            opaque_root_key="root-a",
            display_label="Root A",
        )
        other_root = AuthorizedRoot(
            id=new_id(),
            workspace_id=other_ws.id,
            host_id=other_host.id,
            opaque_root_key="root-other",
            display_label="Other Root",
        )
        db.add_all([root, other_root])
        db.flush()

        binding = LocalProjectBinding(
            id=new_id(),
            workspace_id=wid,
            project_id=proj_a.id,
            host_id=host.id,
            authorized_root_id=root.id,
            relative_path="app",
        )
        db.add(binding)

        cmd = DevelopmentHostCommand(
            id=new_id(),
            workspace_id=wid,
            host_id=host.id,
            command_type="OBSERVE",
            target_type="AUTHORIZED_ROOT",
            target_id=root.id,
            client_run_token=new_id(),
            payload_json={"project_id": proj_a.id, "secret_env": "ghp_secretpayload123456"},
            status="SUCCEEDED",
            expires_at=utcnow() + timedelta(minutes=5),
            result_json={
                "ports": [{"port": 8000, "available": True}],
                "note": "leaked ghp_1234567890abcdefghij123456",
            },
            error_code=None,
        )
        other_cmd = DevelopmentHostCommand(
            id=new_id(),
            workspace_id=other_ws.id,
            host_id=other_host.id,
            command_type="OBSERVE",
            target_type="AUTHORIZED_ROOT",
            target_id=other_root.id,
            client_run_token=new_id(),
            payload_json={},
            status="SUCCEEDED",
            expires_at=utcnow() + timedelta(minutes=5),
            result_json={"secret": "cross-ws"},
            error_code=None,
        )
        db.add_all([cmd, other_cmd])
        proj_a_id, proj_b_id, cmd_id, other_cmd_id = proj_a.id, proj_b.id, cmd.id, other_cmd.id

    # Create a real SourceSnapshot for proj_a
    archive = _make_tar_gz(tmp_path)
    admin_id = client.get("/api/v1/auth/me", headers=headers).json()["principal"]["id"]
    admin_ctx = AccessContext(Principal(admin_id, wid), wid, "admin", new_id())
    with app.state.sessions() as db:
        snap = create_snapshot_from_staged_file(
            db, admin_ctx, app.state.artifacts, proj_a_id, archive, label="v1-local"
        )

    def _mcp_call(tool_name: str, arguments: dict):
        return client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {viewer_token}", "Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
        ).json()

    # 2) get_host_command returns sanitized status/result (no payload_json, secret redacted)
    res_ok = _mcp_call("get_host_command", {"command_id": cmd_id, "project_id": proj_a_id})
    payload = json.loads(res_ok["result"]["content"][0]["text"])
    assert payload["id"] == cmd_id
    assert payload["status"] == "SUCCEEDED"
    assert "payload_json" not in payload
    assert payload["result_json"]["ports"] == [{"port": 8000, "available": True}]
    assert "ghp_1234567890" not in payload["result_json"]["note"]
    assert "********" in payload["result_json"]["note"]

    # 3) get_host_command enforces workspace and project scoping
    res_cross_ws = _mcp_call("get_host_command", {"command_id": other_cmd_id})
    assert res_cross_ws["result"]["isError"] is True
    res_wrong_proj = _mcp_call("get_host_command", {"command_id": cmd_id, "project_id": proj_b_id})
    assert res_wrong_proj["result"]["isError"] is True

    # 4) list_source_snapshots returns project snapshots
    res_snaps = _mcp_call("list_source_snapshots", {"project_id": proj_a_id})
    snaps_body = json.loads(res_snaps["result"]["content"][0]["text"])
    assert snaps_body["total"] == 1
    assert snaps_body["items"][0]["id"] == snap.id
    assert snaps_body["items"][0]["label"] == "v1-local"


# ---------------------------------------------------------------------------
# 5. P1-10: Desktop Paths (_build_desktop_settings)
# ---------------------------------------------------------------------------


def test_desktop_settings_sets_git_mirrors_and_ca_bundles_under_data_dir(tmp_path: Path):
    settings = _build_desktop_settings(tmp_path)
    expected_workspaces = tmp_path / "workspaces"
    assert settings.git_mirrors_dir == expected_workspaces / "git-mirrors"
    assert settings.git_ca_bundles_dir == expected_workspaces / "ca-bundles"
    assert settings.remediation_repos_dir == expected_workspaces / "remediation-repos"
    assert settings.artifacts_dir == tmp_path / "artifacts"


# ---------------------------------------------------------------------------
# 6. P1-11: Structured Pydantic Field-Level Validation Errors (No Secret Echo)
# ---------------------------------------------------------------------------


def test_pydantic_validation_errors_are_structured_and_never_echo_secrets(authenticated):
    _, client, headers = authenticated

    # Non-ASCII slug produces structured details.errors + clear message
    r_slug = client.post(
        "/api/v1/projects",
        headers=headers,
        json={"slug": "中文项目名", "name": "Chinese Project"},
    )
    assert r_slug.status_code == 422
    err = r_slug.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert err["message"].startswith("Invalid request: slug — ")
    assert "中文项目名" not in err["message"]
    errors = err["details"]["errors"]
    assert isinstance(errors, list) and len(errors) == 1
    assert errors[0]["field"] == "slug"
    assert errors[0]["loc"] == ["body", "slug"]
    assert errors[0]["type"]
    assert errors[0]["message"]
    assert "input" not in errors[0]

    # Secret / password validation failure NEVER echoes raw secret value
    short_secret = "pw!123"
    r_pw = client.post(
        "/api/v1/auth/password",
        headers=headers,
        json={"new_password": short_secret},
    )
    assert r_pw.status_code == 422
    pw_err = r_pw.json()["error"]
    assert short_secret not in json.dumps(pw_err)
    assert pw_err["details"]["errors"][0]["field"] == "new_password"
    assert pw_err["details"]["errors"][0]["loc"] == ["body", "new_password"]

    # Nested array field error formats dot path cleanly
    r_nested = client.put(
        "/api/v1/settings/models",
        headers=headers,
        json={
            "profiles": [
                {
                    "id": "bad id with spaces!",
                    "name": "Bad",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5",
                }
            ]
        },
    )
    assert r_nested.status_code == 422
    nested_err = r_nested.json()["error"]
    assert nested_err["details"]["errors"][0]["field"] == "profiles.0.id"
    assert nested_err["details"]["errors"][0]["loc"] == ["body", "profiles", "0", "id"]
    assert "bad id with spaces!" not in json.dumps(nested_err)
