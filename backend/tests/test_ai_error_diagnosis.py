"""Tests for AI error root-cause diagnosis, model readiness, path/secret scrubbing, and cloud confirmation."""

from __future__ import annotations

from decimal import Decimal
import test_eval_and_quality_gates as phase2

from app.adapters.llm import ModelSuggestions

pytest_plugins = ["test_pipeline_runs_and_jenkins"]
api = phase2.api


def _create_cred(request, name: str, secret: str) -> str:
    return request(
        "POST", "/credentials", 201, json=dict(name=name, kind="model", secret=secret)
    ).json()["id"]


def test_model_readiness_unconfigured_local_cloud_and_explain_error_flows(api, monkeypatch):
    app, request, *_ = api

    # 1. Unconfigured workspace -> UNCONFIGURED + 503 AI_MODEL_UNCONFIGURED
    r0 = request("GET", "/diagnostics/model-readiness", 200).json()
    assert r0["status"] == "UNCONFIGURED"
    assert r0["recommended_profile"] is None
    assert r0["has_local_model"] is False
    assert r0["has_cloud_model"] is False

    err0 = request(
        "POST",
        "/diagnostics/explain-error",
        503,
        json={"error_code": "PROCESS_EXITED_NONZERO", "title": "Process exited unexpectedly"},
    ).json()
    assert err0["error"]["code"] == "AI_MODEL_UNCONFIGURED"

    # Preview still works even when unconfigured and strips secrets + Windows/POSIX host paths
    secret_val = "sk-live-secret-token-999999"
    _create_cred(request, "known-secret", secret_val)
    prev = request(
        "POST",
        "/diagnostics/explain-error",
        200,
        json={
            "error_code": "PROCESS_EXITED_NONZERO",
            "title": "Service crashed",
            "source": "local_runtime",
            "preview_only": True,
            "context_json": {
                "service": "backend",
                "api_key": "should-be-masked",
                "venv": r"D:\Users\alice\proj\.venv\Scripts\python.exe",
            },
            "log_lines": [
                rf"File C:\Users\alice\work\app.py, line 10 with token {secret_val}",
                "File /home/alice/work/main.py: ModuleNotFoundError: No module named 'fastapi'",
            ],
        },
    ).json()
    assert prev["mode"] == "PREVIEW"
    preview_str = str(prev["redacted_payload_preview"])
    assert secret_val not in preview_str
    assert "should-be-masked" not in preview_str
    assert r"C:\Users\alice" not in preview_str
    assert r"D:\Users\alice" not in preview_str
    assert "/home/alice" not in preview_str
    assert "<HOST_PATH>" in preview_str

    # 2. Configure local Ollama model -> LOCAL_READY + direct call without allow_cloud_send
    captured_inputs = []

    class _FakeProvider:
        def diagnose(self, ctx, inp, policy):
            captured_inputs.append(inp)
            return ModelSuggestions(
                hypotheses=("Missing dependency fastapi in active Python environment.",),
                recommended_fixes=("Install fastapi via pip install fastapi or switch Python environment.",),
                suggested_cases=(),
                root_cause_category="MISSING_DEPENDENCY",
                confidence=Decimal("0.92"),
            )

    monkeypatch.setattr(app.state.llm, "configured", lambda cfg, redactor: _FakeProvider())

    request(
        "PUT",
        "/settings/models",
        200,
        json={
            "default_profile_id": "ollama-local",
            "profiles": [
                {
                    "id": "ollama-local",
                    "name": "Local Ollama",
                    "vendor": "ollama",
                    "protocol": "openai_compatible",
                    "endpoint": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5-coder:7b",
                    "is_local": True,
                }
            ],
        },
    )

    r_local = request("GET", "/diagnostics/model-readiness", 200).json()
    assert r_local["status"] == "LOCAL_READY"
    assert r_local["has_local_model"] is True
    assert r_local["recommended_profile"]["id"] == "ollama-local"

    res_local = request(
        "POST",
        "/diagnostics/explain-error",
        200,
        json={
            "error_code": "PROCESS_EXITED_NONZERO",
            "title": "Service crashed",
            "source": "local_runtime",
            "log_lines": ["ModuleNotFoundError: No module named 'fastapi'"],
        },
    ).json()
    assert res_local["mode"] == "LOCAL_LLM"
    assert res_local["is_local"] is True
    assert res_local["root_cause_category"] == "MISSING_DEPENDENCY"
    assert "Missing dependency fastapi" in res_local["hypotheses"][0]
    assert len(captured_inputs) == 1

    # 3. Configure cloud model as default -> CLOUD_READY requires explicit allow_cloud_send=True
    cloud_cred = _create_cred(request, "cloud-key", "sk-cloud-test-token-12345")
    request(
        "PUT",
        "/settings/models",
        200,
        json={
            "default_profile_id": "cloud-gpt",
            "profiles": [
                {
                    "id": "cloud-gpt",
                    "name": "Cloud Model",
                    "vendor": "openai",
                    "protocol": "openai_compatible",
                    "endpoint": "https://93.184.216.34/v1",
                    "model": "gpt-4o-mini",
                    "credential_id": cloud_cred,
                    "is_local": False,
                }
            ],
        },
    )

    r_cloud = request("GET", "/diagnostics/model-readiness", 200).json()
    assert r_cloud["status"] == "CLOUD_READY"
    assert r_cloud["has_cloud_model"] is True
    assert r_cloud["external_llm_allowed"] is True

    need_confirm = request(
        "POST",
        "/diagnostics/explain-error",
        409,
        json={
            "error_code": "PROCESS_EXITED_NONZERO",
            "title": "Service crashed",
            "allow_cloud_send": False,
        },
    ).json()
    assert need_confirm["error"]["code"] == "CLOUD_CONFIRMATION_REQUIRED"

    res_cloud = request(
        "POST",
        "/diagnostics/explain-error",
        200,
        json={
            "error_code": "PROCESS_EXITED_NONZERO",
            "title": "Service crashed",
            "allow_cloud_send": True,
        },
    ).json()
    assert res_cloud["mode"] == "CLOUD_LLM"
    assert res_cloud["is_local"] is False

    # 4. Restricted project dataset blocks cloud explain (403 EGRESS_DENIED)
    proj = request(
        "POST",
        "/projects",
        201,
        json={"slug": "restricted-diag", "name": "Restricted Project"},
    ).json()
    request(
        "POST",
        "/datasets",
        201,
        json={
            "project_id": proj["id"],
            "name": "Secret Cases",
            "sensitivity_level": "RESTRICTED",
            "allow_external_llm": False,
        },
    )
    r_restricted = request(
        "GET", f"/diagnostics/model-readiness?project_id={proj['id']}", 200
    ).json()
    assert r_restricted["external_llm_allowed"] is False

    denied = request(
        "POST",
        "/diagnostics/explain-error",
        403,
        json={
            "error_code": "PROCESS_EXITED_NONZERO",
            "title": "Service crashed",
            "project_id": proj["id"],
            "allow_cloud_send": True,
        },
    ).json()
    assert denied["error"]["code"] == "EGRESS_DENIED"
